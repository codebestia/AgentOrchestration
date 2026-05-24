import pytest

from src.agent.registry import AgentRegistry, AgentStatus, RegistryResolutionError


def test_mid_run_registry_update_is_rejected_and_attempt_stays_pinned():
    registry = AgentRegistry()
    agent_id = registry.register(
        "worker-a",
        "worker.processor",
        {
            "handler_id": "handler-v1",
            "policy_version": "policy-a",
            "task_types": ["summarize"],
            "private_token": "do-not-log",
        },
    )
    registry.update_status(agent_id, AgentStatus.RUNNING)

    first = registry.resolve_handler(
        attempt_id="attempt-1",
        agent_type="worker.processor",
        task_type="summarize",
        required_policy="policy-a",
        authorized_handlers={"handler-v1"},
    )

    updated = registry.update_handler(
        agent_id,
        {
            "handler_id": "handler-v2",
            "policy_version": "policy-b",
            "task_types": ["summarize"],
        },
    )
    second = registry.resolve_handler(
        attempt_id="attempt-1",
        agent_type="worker.processor",
        task_type="summarize",
        required_policy="policy-a",
        authorized_handlers={"handler-v1"},
    )

    assert not updated
    assert second == first
    assert registry.get(agent_id)["handler"]["handler_id"] == "handler-v1"

    audit = registry.audit_records()
    assert any(record["decision"] == "registry_update_rejected" for record in audit)
    assert all("private_token" not in str(record) for record in audit)


def test_policy_violating_resolution_is_rejected_before_pinning():
    registry = AgentRegistry()
    agent_id = registry.register(
        "worker-a",
        "worker.processor",
        {"handler_id": "handler-v1", "policy_version": "policy-a", "task_types": ["summarize"]},
    )
    registry.update_status(agent_id, AgentStatus.RUNNING)

    with pytest.raises(RegistryResolutionError):
        registry.resolve_handler(
            attempt_id="attempt-2",
            agent_type="worker.processor",
            task_type="summarize",
            required_policy="policy-b",
        )

    assert registry.complete_resolution("attempt-2") is False
    assert registry.get(agent_id)["status"] == AgentStatus.RUNNING.value
    assert any(record["reason"] == "policy_mismatch" for record in registry.audit_records())


def test_safe_post_attempt_update_invalidates_affected_resolution_cache():
    registry = AgentRegistry()
    agent_id = registry.register(
        "worker-a",
        "worker.processor",
        {"handler_id": "handler-v1", "policy_version": "policy-a", "task_types": ["summarize"]},
    )
    registry.update_status(agent_id, AgentStatus.RUNNING)

    registry.resolve_handler("attempt-3", "worker.processor", "summarize", required_policy="policy-a")
    assert registry.complete_resolution("attempt-3")

    assert registry.update_handler(
        agent_id,
        {"handler_id": "handler-v2", "policy_version": "policy-b", "task_types": ["summarize"]},
    )

    with pytest.raises(RegistryResolutionError):
        registry.resolve_handler("attempt-4", "worker.processor", "summarize", required_policy="policy-a")

    resolved = registry.resolve_handler("attempt-5", "worker.processor", "summarize", required_policy="policy-b")
    assert resolved.handler_id == "handler-v2"
    assert resolved.policy_version == "policy-b"
