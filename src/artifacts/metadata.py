"""Scoped artifact metadata storage."""

import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple


class ArtifactScopeError(ValueError):
    """Raised when artifact metadata is requested without a complete scope."""


@dataclass(frozen=True)
class ArtifactScope:
    tenant_id: str
    workspace_id: str

    def validate(self) -> None:
        if not self.tenant_id:
            raise ArtifactScopeError("tenant_id is required")
        if not self.workspace_id:
            raise ArtifactScopeError("workspace_id is required")


@dataclass
class ArtifactMetadata:
    artifact_id: str
    tenant_id: str
    workspace_id: str
    metadata: Dict[str, Any]
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class ArtifactMetadataStore:
    def __init__(self):
        self._records: Dict[Tuple[str, str, str], ArtifactMetadata] = {}
        self.last_lookup_predicate: Optional[Dict[str, str]] = None

    def save_metadata(
        self,
        scope: ArtifactScope,
        artifact_id: str,
        metadata: Dict[str, Any],
    ) -> ArtifactMetadata:
        scope.validate()
        if not artifact_id:
            raise ArtifactScopeError("artifact_id is required")

        key = self._key(scope, artifact_id)
        existing = self._records.get(key)
        if existing:
            existing.metadata = dict(metadata)
            existing.updated_at = time.time()
            return existing

        record = ArtifactMetadata(
            artifact_id=artifact_id,
            tenant_id=scope.tenant_id,
            workspace_id=scope.workspace_id,
            metadata=dict(metadata),
        )
        self._records[key] = record
        return record

    def get_metadata(self, scope: ArtifactScope, artifact_id: str) -> Optional[ArtifactMetadata]:
        scope.validate()
        if not artifact_id:
            raise ArtifactScopeError("artifact_id is required")

        self.last_lookup_predicate = {
            "tenant_id": scope.tenant_id,
            "workspace_id": scope.workspace_id,
            "artifact_id": artifact_id,
        }
        return self._records.get(self._key(scope, artifact_id))

    def _key(self, scope: ArtifactScope, artifact_id: str) -> Tuple[str, str, str]:
        return (scope.tenant_id, scope.workspace_id, artifact_id)
