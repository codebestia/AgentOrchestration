import pytest

from src.webhooks.delivery import (
    DeliveryStatus,
    EndpointStatus,
    TransportResponse,
    WebhookDeliveryService,
    WebhookRegistry,
    WebhookValidationError,
)


class RecordingTransport:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []

    def __call__(self, url, payload, headers):
        self.calls.append({"url": url, "payload": payload, "headers": headers})
        return TransportResponse(self.statuses.pop(0))


def test_valid_delivery_records_success_without_internal_fields():
    registry = WebhookRegistry()
    endpoint = registry.register("workspace-a", "https://hooks.example.com/events", "secret", ["run.done"])
    transport = RecordingTransport([204])
    delivery = WebhookDeliveryService(registry, transport)

    record = delivery.deliver("workspace-a", endpoint.id, "evt-1", "run.done", {"result": "ok"})

    assert record.status is DeliveryStatus.DELIVERED
    assert record.attempts == 1
    assert transport.calls[0]["url"] == endpoint.url
    assert transport.calls[0]["payload"] == {
        "id": "evt-1",
        "type": "run.done",
        "data": {"result": "ok"},
    }
    assert "workspace_id" not in transport.calls[0]["payload"]
    assert "endpoint_id" not in transport.calls[0]["payload"]
    assert "secret" not in transport.calls[0]["payload"]
    assert "X-Agent-Orchestrator-Signature" in transport.calls[0]["headers"]


def test_rejected_delivery_fails_closed_before_dispatch_or_recording_success():
    registry = WebhookRegistry()
    endpoint = registry.register("workspace-a", "https://hooks.example.com/events", "secret", ["run.done"])
    transport = RecordingTransport([204])
    delivery = WebhookDeliveryService(registry, transport)

    with pytest.raises(WebhookValidationError):
        delivery.deliver("workspace-a", endpoint.id, "evt-2", "run.started", {})

    assert transport.calls == []
    assert delivery.get_record("workspace-a", endpoint.id, "evt-2") is None


def test_retry_behavior_is_bounded_and_idempotent():
    registry = WebhookRegistry()
    endpoint = registry.register("workspace-a", "https://hooks.example.com/events", "secret", ["run.done"])
    transport = RecordingTransport([503, 204, 204])
    delivery = WebhookDeliveryService(registry, transport, max_attempts=3)

    first = delivery.deliver("workspace-a", endpoint.id, "evt-3", "run.done", {"attempt": 1})
    second = delivery.deliver("workspace-a", endpoint.id, "evt-3", "run.done", {"attempt": 1})
    third = delivery.deliver("workspace-a", endpoint.id, "evt-3", "run.done", {"attempt": 1})

    assert first is second is third
    assert third.status is DeliveryStatus.DELIVERED
    assert third.attempts == 2
    assert len(transport.calls) == 2


def test_workspace_isolation_blocks_cross_workspace_delivery():
    registry = WebhookRegistry()
    endpoint = registry.register("workspace-a", "https://hooks.example.com/events", "secret", ["run.done"])
    transport = RecordingTransport([204])
    delivery = WebhookDeliveryService(registry, transport)

    with pytest.raises(WebhookValidationError):
        delivery.deliver("workspace-b", endpoint.id, "evt-4", "run.done", {})

    assert transport.calls == []
    assert delivery.get_record("workspace-b", endpoint.id, "evt-4") is None


def test_gone_response_disables_endpoint_and_is_idempotent():
    registry = WebhookRegistry()
    endpoint = registry.register("workspace-a", "https://hooks.example.com/events", "secret", ["run.done"])
    transport = RecordingTransport([410, 204])
    delivery = WebhookDeliveryService(registry, transport)

    first = delivery.deliver("workspace-a", endpoint.id, "evt-5", "run.done", {})
    second = delivery.deliver("workspace-a", endpoint.id, "evt-5", "run.done", {})

    assert first is second
    assert first.status is DeliveryStatus.GONE
    assert first.attempts == 1
    assert endpoint.status is EndpointStatus.DISABLED
    assert endpoint.disabled_reason == "gone"
    assert len(transport.calls) == 1

    with pytest.raises(WebhookValidationError):
        delivery.deliver("workspace-a", endpoint.id, "evt-6", "run.done", {})


def test_rotated_endpoint_rejects_stale_delivery_before_dispatch():
    registry = WebhookRegistry()
    endpoint = registry.register("workspace-a", "https://hooks.example.com/events", "secret", ["run.done"])
    stale_version = endpoint.version
    registry.rotate(endpoint.id, "workspace-a", "https://hooks.example.com/rotated", "new-secret")
    transport = RecordingTransport([204])
    delivery = WebhookDeliveryService(registry, transport)

    with pytest.raises(WebhookValidationError):
        delivery.deliver(
            "workspace-a",
            endpoint.id,
            "evt-7",
            "run.done",
            {},
            endpoint_version=stale_version,
        )

    assert transport.calls == []
    assert delivery.get_record("workspace-a", endpoint.id, "evt-7") is None
