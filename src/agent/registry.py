"""Agent Registry — Manages agent lifecycle and metadata."""

import json
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Tuple


class AgentStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPED = "stopped"
    FAILED = "failed"
    TERMINATED = "terminated"


class RegistryResolutionError(ValueError):
    """Raised when handler resolution would violate registry policy."""


@dataclass(frozen=True)
class ResolutionRecord:
    attempt_id: str
    agent_id: str
    agent_type: str
    handler_id: str
    policy_version: str
    task_type: str
    agent_version: str
    resolved_at: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "agent_id": self.agent_id,
            "agent_type": self.agent_type,
            "handler_id": self.handler_id,
            "policy_version": self.policy_version,
            "task_type": self.task_type,
            "agent_version": self.agent_version,
            "resolved_at": self.resolved_at,
        }


class AgentRegistry:
    def __init__(self, storage_backend: str = "memory"):
        self.storage_backend = storage_backend
        self._agents: Dict[str, Dict[str, Any]] = {}
        self._index: Dict[str, List[str]] = {}
        self._resolution_cache: Dict[str, ResolutionRecord] = {}
        self._active_attempts_by_agent: Dict[str, Set[str]] = {}
        self._audit_records: List[Dict[str, Any]] = []

    def register(self, name: str, agent_type: str, config: Optional[Dict] = None) -> str:
        agent_id = str(uuid.uuid4())
        timestamp = time.time()
        self._agents[agent_id] = {
            "id": agent_id,
            "name": name,
            "type": agent_type,
            "status": AgentStatus.PENDING.value,
            "config": config or {},
            "created_at": timestamp,
            "updated_at": timestamp,
            "version": "1.0.0",
            "handler": self._handler_config(agent_id, config or {}),
            "metrics": {"tasks_completed": 0, "errors": 0, "uptime": 0},
        }
        group = agent_type.split(".")[0]
        if group not in self._index:
            self._index[group] = []
        self._index[group].append(agent_id)
        return agent_id

    def get(self, agent_id: str) -> Optional[Dict[str, Any]]:
        return self._agents.get(agent_id)

    def list(self, status: Optional[AgentStatus] = None, group: Optional[str] = None) -> List[Dict[str, Any]]:
        agents = self._agents.values()
        if status:
            agents = [a for a in agents if a["status"] == status.value]
        if group:
            agent_ids = self._index.get(group, [])
            agents = [a for a in agents if a["id"] in agent_ids]
        return list(agents)

    def update_status(self, agent_id: str, status: AgentStatus) -> bool:
        if agent_id not in self._agents:
            return False
        self._agents[agent_id]["status"] = status.value
        self._agents[agent_id]["updated_at"] = time.time()
        return True

    def update_handler(self, agent_id: str, handler_config: Dict[str, Any]) -> bool:
        agent = self._agents.get(agent_id)
        if not agent:
            return False

        current = agent["handler"]
        proposed = self._handler_config(agent_id, {**current, **handler_config})
        if self._handler_change_affects_active_attempts(agent_id, current, proposed):
            self._audit(
                "registry_update_rejected",
                agent_id=agent_id,
                reason="active_resolution_pin",
                active_attempts=len(self._active_attempts_by_agent.get(agent_id, set())),
            )
            return False

        agent["handler"] = proposed
        agent["updated_at"] = time.time()
        self._invalidate_resolution_cache(agent_id)
        self._audit("registry_update_applied", agent_id=agent_id, reason="handler_changed")
        return True

    def resolve_handler(
        self,
        attempt_id: str,
        agent_type: str,
        task_type: str,
        required_policy: Optional[str] = None,
        authorized_handlers: Optional[Set[str]] = None,
    ) -> ResolutionRecord:
        cached = self._resolution_cache.get(attempt_id)
        if cached:
            if cached.agent_type != agent_type or cached.task_type != task_type:
                self._audit("resolution_rejected", reason="attempt_conflict")
                raise RegistryResolutionError("attempt is already pinned to another resolution")
            self._audit("resolution_cache_hit", agent_id=cached.agent_id, reason="attempt_pinned")
            return cached

        candidates = self.list(status=AgentStatus.RUNNING, group=agent_type.split(".")[0])
        for agent in candidates:
            if agent["type"] != agent_type:
                continue
            handler = agent["handler"]
            if task_type not in handler["task_types"]:
                continue
            if required_policy and handler["policy_version"] != required_policy:
                self._audit("resolution_rejected", agent_id=agent["id"], reason="policy_mismatch")
                continue
            if authorized_handlers is not None and handler["handler_id"] not in authorized_handlers:
                self._audit("resolution_rejected", agent_id=agent["id"], reason="handler_not_authorized")
                continue

            record = ResolutionRecord(
                attempt_id=attempt_id,
                agent_id=agent["id"],
                agent_type=agent["type"],
                handler_id=handler["handler_id"],
                policy_version=handler["policy_version"],
                task_type=task_type,
                agent_version=agent["version"],
                resolved_at=time.time(),
            )
            self._resolution_cache[attempt_id] = record
            self._active_attempts_by_agent.setdefault(agent["id"], set()).add(attempt_id)
            self._audit("resolution_pinned", agent_id=agent["id"], reason="policy_allowed")
            return record

        self._audit("resolution_rejected", reason="no_eligible_handler")
        raise RegistryResolutionError("no eligible handler for attempt")

    def complete_resolution(self, attempt_id: str) -> bool:
        record = self._resolution_cache.pop(attempt_id, None)
        if not record:
            return False
        attempts = self._active_attempts_by_agent.get(record.agent_id)
        if attempts:
            attempts.discard(attempt_id)
            if not attempts:
                self._active_attempts_by_agent.pop(record.agent_id, None)
        self._audit("resolution_completed", agent_id=record.agent_id, reason="attempt_finished")
        return True

    def audit_records(self) -> List[Dict[str, Any]]:
        return list(self._audit_records)

    def delete(self, agent_id: str) -> bool:
        if agent_id not in self._agents:
            return False
        if self._active_attempts_by_agent.get(agent_id):
            self._audit("registry_delete_rejected", agent_id=agent_id, reason="active_resolution_pin")
            return False
        agent = self._agents.pop(agent_id)
        group = agent["type"].split(".")[0]
        if group in self._index and agent_id in self._index[group]:
            self._index[group].remove(agent_id)
        return True

    def count(self) -> int:
        return len(self._agents)

    def _handler_config(self, agent_id: str, config: Dict[str, Any]) -> Dict[str, Any]:
        task_types = config.get("task_types") or config.get("capabilities") or ["default"]
        return {
            "handler_id": config.get("handler_id", agent_id),
            "policy_version": config.get("policy_version", "default"),
            "task_types": sorted(set(task_types)),
        }

    def _handler_change_affects_active_attempts(
        self,
        agent_id: str,
        current: Dict[str, Any],
        proposed: Dict[str, Any],
    ) -> bool:
        if not self._active_attempts_by_agent.get(agent_id):
            return False
        return current != proposed

    def _invalidate_resolution_cache(self, agent_id: str) -> None:
        affected = [
            attempt_id
            for attempt_id, record in self._resolution_cache.items()
            if record.agent_id == agent_id
        ]
        for attempt_id in affected:
            self._resolution_cache.pop(attempt_id, None)
        if affected:
            self._active_attempts_by_agent.pop(agent_id, None)
            self._audit(
                "resolution_cache_invalidated",
                agent_id=agent_id,
                reason="handler_changed",
                affected_attempts=len(affected),
            )

    def _audit(self, decision: str, reason: str, agent_id: Optional[str] = None, **details: Any) -> None:
        record: Dict[str, Any] = {
            "decision": decision,
            "reason": reason,
            "timestamp": time.time(),
        }
        if agent_id:
            record["agent_id"] = agent_id
        record.update(details)
        self._audit_records.append(record)

# 2019-01-29T11:24:49 update

# 2019-04-09T13:38:38 update

# 2019-04-11T11:24:12 update

# 2019-06-26T17:03:48 update

# 2019-07-03T14:55:48 update

# 2019-07-18T18:18:47 update

# 2019-11-05T11:27:19 update

# 2019-11-20T11:35:05 update

# 2019-11-23T15:28:54 update

# 2020-03-13T09:23:07 update

# 2020-03-30T19:31:18 update

# 2020-04-22T15:03:30 update

# 2020-07-21T10:00:48 update

# 2020-09-10T09:02:08 update

# 2020-09-10T13:39:12 update

# 2020-09-22T16:27:52 update

# 2020-10-15T10:33:14 update

# 2021-05-13T11:15:56 update

# 2021-07-07T14:57:13 update

# 2021-07-13T15:15:19 update

# 2021-07-27T10:18:16 update

# 2022-03-11T15:24:11 update

# 2022-09-22T13:24:20 update

# 2022-11-01T12:20:40 update

# 2023-01-30T12:32:27 update

# 2023-03-10T09:43:50 update

# 2023-05-10T14:28:01 update

# 2023-05-11T20:04:46 update

# 2023-05-30T17:00:59 update

# 2023-07-13T17:54:32 update

# 2023-07-20T19:04:20 update

# 2023-07-31T17:00:02 update

# 2023-09-05T19:42:07 update

# 2024-01-02T10:29:47 update

# 2024-09-17T12:45:29 update

# 2024-09-17T11:51:01 update

# 2024-11-06T18:20:15 update

# 2025-01-12T15:13:14 update

# 2025-01-14T20:24:39 update

# 2025-03-26T20:21:27 update

# 2025-04-10T18:27:06 update

# 2025-06-19T20:34:58 update

# 2025-06-21T20:23:53 update

# 2025-06-24T20:30:30 update

# 2025-07-03T13:28:03 update

# 2025-07-24T17:42:21 update

# 2025-08-19T17:42:23 update

# 2025-08-21T11:06:52 update

# 2025-10-24T09:10:08 update

# 2025-12-18T19:34:38 update

# 2026-02-06T11:22:22 update

# 2026-02-13T15:42:04 update

# 2026-04-10T08:16:30 update

# 2026-04-29T18:16:11 update
