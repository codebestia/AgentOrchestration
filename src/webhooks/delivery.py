"""Webhook endpoint validation, registration, and delivery."""

import hashlib
import hmac
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urlparse
from uuid import uuid4


class WebhookValidationError(ValueError):
    """Raised when a webhook request fails closed before side effects."""


class EndpointStatus(Enum):
    ACTIVE = "active"
    DISABLED = "disabled"


class DeliveryStatus(Enum):
    PENDING = "pending"
    DELIVERED = "delivered"
    RETRYING = "retrying"
    FAILED = "failed"
    GONE = "gone"


@dataclass
class WebhookEndpoint:
    id: str
    workspace_id: str
    url: str
    secret: str
    events: Set[str]
    status: EndpointStatus = EndpointStatus.ACTIVE
    version: int = 1
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    disabled_reason: Optional[str] = None


@dataclass
class DeliveryRecord:
    id: str
    workspace_id: str
    endpoint_id: str
    endpoint_version: int
    event_id: str
    event_type: str
    status: DeliveryStatus
    attempts: int = 0
    response_status: Optional[int] = None
    next_retry_at: Optional[float] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "workspace_id": self.workspace_id,
            "endpoint_id": self.endpoint_id,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "status": self.status.value,
            "attempts": self.attempts,
            "response_status": self.response_status,
            "next_retry_at": self.next_retry_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class TransportResponse:
    status_code: int


Transport = Callable[[str, Dict[str, Any], Dict[str, str]], TransportResponse]


class WebhookRegistry:
    def __init__(self):
        self._endpoints: Dict[str, WebhookEndpoint] = {}

    def register(
        self,
        workspace_id: str,
        url: str,
        secret: str,
        events: Iterable[str],
    ) -> WebhookEndpoint:
        self._validate_endpoint_url(url)
        if not workspace_id:
            raise WebhookValidationError("workspace_id is required")
        if not secret:
            raise WebhookValidationError("secret is required")
        event_set = set(events)
        if not event_set:
            raise WebhookValidationError("at least one event is required")

        endpoint = WebhookEndpoint(
            id=str(uuid4()),
            workspace_id=workspace_id,
            url=url,
            secret=secret,
            events=event_set,
        )
        self._endpoints[endpoint.id] = endpoint
        return endpoint

    def get(self, endpoint_id: str, workspace_id: str) -> WebhookEndpoint:
        endpoint = self._endpoints.get(endpoint_id)
        if not endpoint or endpoint.workspace_id != workspace_id:
            raise WebhookValidationError("endpoint not found in workspace")
        return endpoint

    def rotate(self, endpoint_id: str, workspace_id: str, url: str, secret: str) -> WebhookEndpoint:
        self._validate_endpoint_url(url)
        endpoint = self.get(endpoint_id, workspace_id)
        if endpoint.status is EndpointStatus.DISABLED:
            raise WebhookValidationError("endpoint is disabled")
        endpoint.url = url
        endpoint.secret = secret
        endpoint.version += 1
        endpoint.updated_at = time.time()
        return endpoint

    def disable(self, endpoint_id: str, workspace_id: str, reason: str) -> WebhookEndpoint:
        endpoint = self.get(endpoint_id, workspace_id)
        endpoint.status = EndpointStatus.DISABLED
        endpoint.disabled_reason = reason
        endpoint.updated_at = time.time()
        return endpoint

    def _validate_endpoint_url(self, url: str) -> None:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not host:
            raise WebhookValidationError("webhook endpoint must be an absolute https URL")
        if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
            raise WebhookValidationError("webhook endpoint host is not allowed")


class WebhookDeliveryService:
    def __init__(
        self,
        registry: WebhookRegistry,
        transport: Transport,
        max_attempts: int = 3,
        retry_delay: float = 1.0,
    ):
        self.registry = registry
        self.transport = transport
        self.max_attempts = max_attempts
        self.retry_delay = retry_delay
        self._records: Dict[Tuple[str, str, str], DeliveryRecord] = {}

    def deliver(
        self,
        workspace_id: str,
        endpoint_id: str,
        event_id: str,
        event_type: str,
        data: Dict[str, Any],
        endpoint_version: Optional[int] = None,
    ) -> DeliveryRecord:
        key = (workspace_id, endpoint_id, event_id)
        existing = self._records.get(key)
        if existing and existing.status in {DeliveryStatus.DELIVERED, DeliveryStatus.GONE, DeliveryStatus.FAILED}:
            return existing

        endpoint = self._validate_delivery_scope(workspace_id, endpoint_id, event_type, endpoint_version)
        record = existing or DeliveryRecord(
            id=str(uuid4()),
            workspace_id=workspace_id,
            endpoint_id=endpoint_id,
            endpoint_version=endpoint.version,
            event_id=event_id,
            event_type=event_type,
            status=DeliveryStatus.PENDING,
        )
        self._records[key] = record

        if record.attempts >= self.max_attempts:
            record.status = DeliveryStatus.FAILED
            record.updated_at = time.time()
            return record

        payload = self._build_payload(event_id, event_type, data)
        headers = self._build_headers(endpoint, event_id, payload)
        response = self.transport(endpoint.url, payload, headers)

        record.attempts += 1
        record.response_status = response.status_code
        record.updated_at = time.time()

        if 200 <= response.status_code < 300:
            record.status = DeliveryStatus.DELIVERED
            record.next_retry_at = None
        elif response.status_code == 410:
            self.registry.disable(endpoint.id, endpoint.workspace_id, reason="gone")
            record.status = DeliveryStatus.GONE
            record.next_retry_at = None
        elif record.attempts >= self.max_attempts:
            record.status = DeliveryStatus.FAILED
            record.next_retry_at = None
        else:
            record.status = DeliveryStatus.RETRYING
            record.next_retry_at = time.time() + self.retry_delay
        return record

    def get_record(self, workspace_id: str, endpoint_id: str, event_id: str) -> Optional[DeliveryRecord]:
        return self._records.get((workspace_id, endpoint_id, event_id))

    def _validate_delivery_scope(
        self,
        workspace_id: str,
        endpoint_id: str,
        event_type: str,
        endpoint_version: Optional[int],
    ) -> WebhookEndpoint:
        endpoint = self.registry.get(endpoint_id, workspace_id)
        if endpoint.status is not EndpointStatus.ACTIVE:
            raise WebhookValidationError("endpoint is disabled")
        if endpoint_version is not None and endpoint_version != endpoint.version:
            raise WebhookValidationError("endpoint version is stale")
        if event_type not in endpoint.events:
            raise WebhookValidationError("endpoint is not subscribed to event")
        return endpoint

    def _build_payload(self, event_id: str, event_type: str, data: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": event_id,
            "type": event_type,
            "data": data,
        }

    def _build_headers(
        self,
        endpoint: WebhookEndpoint,
        event_id: str,
        payload: Dict[str, Any],
    ) -> Dict[str, str]:
        payload_bytes = repr(payload).encode("utf-8")
        signature = hmac.new(endpoint.secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
        return {
            "X-Agent-Orchestrator-Event": event_id,
            "X-Agent-Orchestrator-Signature": signature,
        }
