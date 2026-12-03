import json
import logging

import pytest
import structlog

from app.approvals.policy import approval_policy
from app.core.logging import configure_logging, redact
from app.core.security import ApiKeyAuthenticator, Permission, Principal
from app.domain.enums import RiskLevel
from app.domain.errors import Forbidden, Unauthenticated
from app.tools.implementations import build_registry


def test_api_keys_authenticate_and_map_roles() -> None:
    auth = ApiKeyAuthenticator(
        "ana:operator:aaaaaaaaaaaaaaaa, ben:approver+viewer:bbbbbbbbbbbbbbbb"
    )
    ana = auth.authenticate("aaaaaaaaaaaaaaaa")
    assert ana.subject == "ana" and ana.has(Permission.TICKETS_WRITE)
    assert not ana.has(Permission.APPROVALS_DECIDE)
    assert not ana.has(Permission.NOTIFICATIONS_SEND)
    ben = auth.authenticate("bbbbbbbbbbbbbbbb")
    assert ben.has(Permission.APPROVALS_DECIDE) and not ben.has(Permission.EXECUTIONS_CREATE)
    with pytest.raises(Unauthenticated):
        auth.authenticate("wrong-key-wrong-key")
    with pytest.raises(Unauthenticated):
        auth.authenticate(None)


@pytest.mark.parametrize(
    "spec", ["ana:operator", "ana:superuser:aaaaaaaaaaaaaaaa", "ana:operator:short"]
)
def test_bad_api_key_specs_rejected(spec: str) -> None:
    with pytest.raises(ValueError, match=r"API_KEYS|role|16 characters"):
        ApiKeyAuthenticator(spec)


def test_principal_round_trip_and_require() -> None:
    p = Principal.from_roles("x", ("viewer",))
    assert Principal.from_dict(p.to_dict()) == p
    with pytest.raises(Forbidden):
        p.require(Permission.EXECUTIONS_CREATE)


def test_redaction_of_nested_secrets_and_emails() -> None:
    out = redact(
        {
            "api_key": "sk-abcdefghijklmnop",
            "nested": {"Authorization": "Bearer abc.def", "note": "mail ops@acme.example now"},
            "list": ["token sk-1234567890abcdefgh"],
        }
    )
    dumped = json.dumps(out)
    assert "sk-" not in dumped and "abc.def" not in dumped and "ops@acme" not in dumped


def test_logs_never_contain_keys(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", json=True)
    structlog.reset_defaults()
    configure_logging("INFO", json=True)
    log = structlog.get_logger("t")
    log.info("x", openai_api_key="sk-live-abcdefghijklmnop", detail="Bearer sk-abcdefghijklmnopq")
    out = capsys.readouterr().out
    assert "abcdefghijklmnop" not in out and "[REDACTED]" in out
    logging.getLogger().handlers.clear()


def test_approval_policy() -> None:
    reg = build_registry()
    low = reg.get("get_customer_orders")
    ticket = reg.get("create_support_ticket")
    notify = reg.get("send_notification")
    assert not approval_policy(low, min_risk=RiskLevel.MEDIUM, planned_tools=[]).required
    assert approval_policy(ticket, min_risk=RiskLevel.MEDIUM, planned_tools=[ticket.name]).required
    assert approval_policy(notify, min_risk=RiskLevel.HIGH, planned_tools=[notify.name]).required
    # MEDIUM tickets below a HIGH threshold run without approval when they were planned...
    assert not approval_policy(
        ticket, min_risk=RiskLevel.HIGH, planned_tools=[ticket.name]
    ).required
    # ...but an unplanned side effect always needs a human.
    unplanned = approval_policy(ticket, min_risk=RiskLevel.HIGH, planned_tools=[])
    assert unplanned.required and "not in the plan" in unplanned.reason
