"""Composition root: the one place that knows concrete classes (dependency injection)."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine

from app.agents.executor import ToolExecutor
from app.agents.nodes import AgentNodes, AgentRuntime
from app.agents.orchestrator import Orchestrator
from app.agents.planner import Planner
from app.agents.service import AgentService
from app.approvals.service import ApprovalService
from app.core.clock import Clock, SystemClock
from app.core.config import Settings
from app.core.security import ApiKeyAuthenticator
from app.infrastructure.database.session import create_engine, create_session_factory
from app.infrastructure.redis.coordination import (
    Coordinator,
    InMemoryCoordinator,
    RedisCoordinator,
)
from app.infrastructure.repositories.uow import UnitOfWorkFactory
from app.llm.base import LLMProvider
from app.llm.gateway import LLMGateway
from app.llm.mock_provider import MockLLMProvider
from app.memory.long_term import LongTermMemory
from app.tools.implementations import build_registry
from app.tools.registry import ToolRegistry


@dataclass
class Container:
    settings: Settings
    engine: AsyncEngine
    uow_factory: UnitOfWorkFactory
    coordinator: Coordinator
    registry: ToolRegistry
    llm: LLMProvider
    orchestrator: Orchestrator
    service: AgentService
    memory: LongTermMemory
    authenticator: ApiKeyAuthenticator
    clock: Clock

    async def close(self) -> None:
        await self.service.shutdown()
        await self.coordinator.close()
        await self.engine.dispose()


def build_llm(settings: Settings) -> LLMProvider:
    if settings.llm_provider == "openai":
        if not settings.openai_configured:
            raise RuntimeError("LLM_PROVIDER=openai requires OPENAI_API_KEY")
        from app.llm.openai_provider import OpenAIProvider

        assert settings.openai_api_key is not None
        return OpenAIProvider(
            api_key=settings.openai_api_key.get_secret_value(),
            model=settings.openai_model,
            base_url=settings.openai_base_url,
            timeout_s=settings.llm_timeout_s,
            max_retries=settings.llm_max_retries,
            temperature=settings.llm_temperature,
        )
    return MockLLMProvider(default_threshold=settings.delay_threshold_days)


def build_container(
    settings: Settings,
    *,
    clock: Clock | None = None,
    llm: LLMProvider | None = None,
    registry: ToolRegistry | None = None,
    coordinator: Coordinator | None = None,
    engine: AsyncEngine | None = None,
) -> Container:
    clock = clock or SystemClock()
    engine = engine or create_engine(settings.database_url, echo=settings.database_echo)
    uow_factory = UnitOfWorkFactory(create_session_factory(engine), clock)
    coord: Coordinator
    if coordinator is not None:
        coord = coordinator
    elif settings.redis_url:
        coord = RedisCoordinator.from_url(settings.redis_url)
    else:
        coord = InMemoryCoordinator()
    registry = registry or build_registry(
        ticket_risk=settings.ticket_risk_level, disabled=set(settings.disabled_tools)
    )
    llm = llm or build_llm(settings)
    gateway = LLMGateway(
        llm, timeout_s=settings.llm_timeout_s, pricing_overrides=settings.llm_pricing_overrides
    )
    executor = ToolExecutor(
        registry=registry,
        uow_factory=uow_factory,
        clock=clock,
        max_retries=settings.tool_max_retries,
        loop_max_repeats=settings.agent_loop_max_repeats,
        delay_threshold_days=settings.delay_threshold_days,
    )
    memory = LongTermMemory(clock, settings.memory_retention_days)
    runtime = AgentRuntime(
        settings=settings,
        gateway=gateway,
        registry=registry,
        executor=executor,
        planner=Planner(gateway, registry),
        memory=memory,
        clock=clock,
        uow_factory=uow_factory,
    )
    orchestrator = Orchestrator(AgentNodes(runtime), uow_factory, clock)
    service = AgentService(
        settings=settings,
        orchestrator=orchestrator,
        approvals=ApprovalService(clock, allow_self_approval=settings.allow_self_approval),
        uow_factory=uow_factory,
        coordinator=coord,
        clock=clock,
        provider_name=llm.name,
        model=llm.model,
    )
    return Container(
        settings=settings,
        engine=engine,
        uow_factory=uow_factory,
        coordinator=coord,
        registry=registry,
        llm=llm,
        orchestrator=orchestrator,
        service=service,
        memory=memory,
        authenticator=ApiKeyAuthenticator(settings.api_keys.get_secret_value()),
        clock=clock,
    )
