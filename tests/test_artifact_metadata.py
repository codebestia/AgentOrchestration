from pathlib import Path

import pytest

from src.artifacts.metadata import ArtifactMetadataStore, ArtifactScope, ArtifactScopeError
from src.artifacts.static_checks import find_unscoped_artifact_lookup_calls


def test_lookup_includes_tenant_workspace_and_artifact_predicates():
    store = ArtifactMetadataStore()
    scope = ArtifactScope(tenant_id="tenant-a", workspace_id="workspace-a")

    store.save_metadata(scope, "artifact-1", {"name": "report.csv"})
    record = store.get_metadata(scope, "artifact-1")

    assert record is not None
    assert record.metadata == {"name": "report.csv"}
    assert store.last_lookup_predicate == {
        "tenant_id": "tenant-a",
        "workspace_id": "workspace-a",
        "artifact_id": "artifact-1",
    }


def test_identifier_collision_across_workspaces_returns_only_scoped_metadata():
    store = ArtifactMetadataStore()
    workspace_a = ArtifactScope(tenant_id="tenant-a", workspace_id="workspace-a")
    workspace_b = ArtifactScope(tenant_id="tenant-a", workspace_id="workspace-b")

    store.save_metadata(workspace_a, "artifact-1", {"owner": "workspace-a"})
    store.save_metadata(workspace_b, "artifact-1", {"owner": "workspace-b"})

    assert store.get_metadata(workspace_a, "artifact-1").metadata == {"owner": "workspace-a"}
    assert store.get_metadata(workspace_b, "artifact-1").metadata == {"owner": "workspace-b"}


def test_identifier_collision_across_tenants_returns_only_scoped_metadata():
    store = ArtifactMetadataStore()
    tenant_a = ArtifactScope(tenant_id="tenant-a", workspace_id="workspace-a")
    tenant_b = ArtifactScope(tenant_id="tenant-b", workspace_id="workspace-a")

    store.save_metadata(tenant_a, "artifact-1", {"tenant": "a"})
    store.save_metadata(tenant_b, "artifact-1", {"tenant": "b"})

    assert store.get_metadata(tenant_a, "artifact-1").metadata == {"tenant": "a"}
    assert store.get_metadata(tenant_b, "artifact-1").metadata == {"tenant": "b"}


def test_lookup_rejects_missing_authorized_scope():
    store = ArtifactMetadataStore()

    with pytest.raises(ArtifactScopeError):
        store.get_metadata(ArtifactScope(tenant_id="", workspace_id="workspace-a"), "artifact-1")

    with pytest.raises(ArtifactScopeError):
        store.get_metadata(ArtifactScope(tenant_id="tenant-a", workspace_id=""), "artifact-1")


def test_static_check_flags_direct_unscoped_lookup_calls(tmp_path):
    unsafe_file = tmp_path / "unsafe_artifacts.py"
    unsafe_file.write_text(
        "def load(client, artifact_id):\n"
        "    return client.get_artifact_metadata_by_id(artifact_id)\n"
    )

    violations = find_unscoped_artifact_lookup_calls([unsafe_file])

    assert len(violations) == 1
    assert "get_artifact_metadata_by_id" in violations[0]


def test_static_check_passes_for_tracked_source():
    source_files = [Path(path) for path in Path("src").rglob("*.py")]

    assert find_unscoped_artifact_lookup_calls(source_files) == []
