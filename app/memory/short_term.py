"""Short-term memory is the execution state itself (see app.agents.state).

It lives for one execution, is persisted after every graph node so an interrupted run can
resume, and is never shared between executions. Re-exported here for discoverability.
"""

from app.agents.state import AgentState, initial_state, upsert_action

__all__ = ["AgentState", "initial_state", "upsert_action"]
