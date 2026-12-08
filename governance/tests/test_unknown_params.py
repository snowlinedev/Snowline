"""Unknown tool parameters are rejected, not dropped (Snowline#312).

`revise_artifact(body=...)` used to run with `body` silently discarded and mint
a permanent empty version. The rejection lives in `text_args` and is installed
on every surface, so these tests cover a write on main, shadow and remote, and
the `revise_artifact` content rules (alias, conflict, metadata-only).
"""

from __future__ import annotations

import anyio
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from snowline_governance import artifacts
from snowline_governance.artifacts import ArtifactVersion
from snowline_governance.mcp_surface import (
    build_main_surface,
    build_remote_surface,
    build_shadow_surface,
)

TREE = {"acme": None, "acme/widget": "acme"}


class _NoMilestones:
    pass


def _main(stub_scope_client):
    return build_main_surface(
        scope_client=stub_scope_client(TREE), milestone_client=_NoMilestones()
    )


def _call(surface, tool, **args):
    return anyio.run(surface.call_tool, tool, args)


def _versions(db_session, artifact_id):
    db_session.expire_all()
    return (
        db_session.query(ArtifactVersion)
        .filter_by(artifact_id=artifact_id)
        .order_by(ArtifactVersion.created_at)
        .all()
    )


def test_unknown_param_on_revise_artifact_names_it_and_lists_valid(
    db_session, stub_scope_client
):
    art = artifacts.register_artifact(db_session, body="v1")
    db_session.commit()
    with pytest.raises(ToolError) as e:
        _call(_main(stub_scope_client), "revise_artifact",
              artifact_id=art["id"], bodyy="x")
    msg = str(e.value)
    assert "'bodyy'" in msg and "body_snapshot" in msg and "metadata_only" in msg
    assert len(_versions(db_session, art["id"])) == 1


def test_unknown_param_on_other_main_write(stub_scope_client):
    with pytest.raises(ToolError) as e:
        _call(_main(stub_scope_client), "record_decision",
              scope="acme", decision="d", reason="typo")
    assert "'reason'" in str(e.value) and "rationale" in str(e.value)


def test_unknown_param_on_remote_write(stub_scope_client):
    surface = build_remote_surface(scope_client=stub_scope_client(TREE))
    with pytest.raises(ToolError) as e:
        _call(surface, "record_decision",
              scope="acme", decision="d", reason="typo")
    assert "'reason'" in str(e.value) and "rationale" in str(e.value)


def test_unknown_param_on_shadow_write(stub_scope_client):
    surface = build_shadow_surface(scope_client=stub_scope_client(TREE))
    with pytest.raises(ToolError) as e:
        _call(surface, "create_branch", scope="acme", name="n", bogus=1)
    assert "'bogus'" in str(e.value) and "narrative_notes" in str(e.value)


def test_every_tool_on_every_surface_rejects_unknown(stub_scope_client):
    for surface in (
        _main(stub_scope_client),
        build_remote_surface(scope_client=stub_scope_client(TREE)),
        build_shadow_surface(scope_client=stub_scope_client(TREE)),
    ):
        for tool in surface._tool_manager.list_tools():
            with pytest.raises(ValueError, match="unknown parameter"):
                tool.fn_metadata.pre_parse_json({"zz_not_a_param": 1})


def test_original_failure_body_alias_now_stores_content(
    db_session, stub_scope_client
):
    art = artifacts.register_artifact(db_session, body="v1")
    db_session.commit()
    _call(_main(stub_scope_client), "revise_artifact",
          artifact_id=art["id"], body="# v2 content")
    vs = _versions(db_session, art["id"])
    assert len(vs) == 2
    assert vs[-1].body_snapshot == "# v2 content"


def test_revision_without_content_is_refused(db_session, stub_scope_client):
    art = artifacts.register_artifact(db_session, body="v1")
    db_session.commit()
    with pytest.raises(ToolError) as e:
        _call(_main(stub_scope_client), "revise_artifact",
              artifact_id=art["id"], summary="oops")
    assert "body_snapshot" in str(e.value) and "metadata_only" in str(e.value)
    assert len(_versions(db_session, art["id"])) == 1


def test_metadata_only_revision_is_allowed(db_session, stub_scope_client):
    art = artifacts.register_artifact(db_session, body="v1")
    db_session.commit()
    _call(_main(stub_scope_client), "revise_artifact",
          artifact_id=art["id"], summary="restamp", metadata_only=True)
    vs = _versions(db_session, art["id"])
    assert len(vs) == 2 and vs[-1].body_snapshot is None


def test_conflicting_body_and_body_snapshot_refused(db_session, stub_scope_client):
    art = artifacts.register_artifact(db_session, body="v1")
    db_session.commit()
    with pytest.raises(ToolError, match="different"):
        _call(_main(stub_scope_client), "revise_artifact",
              artifact_id=art["id"], body="a", body_snapshot="b")
    assert len(_versions(db_session, art["id"])) == 1


def test_same_body_and_body_snapshot_accepted(db_session, stub_scope_client):
    art = artifacts.register_artifact(db_session, body="v1")
    db_session.commit()
    _call(_main(stub_scope_client), "revise_artifact",
          artifact_id=art["id"], body="same", body_snapshot="same")
    assert _versions(db_session, art["id"])[-1].body_snapshot == "same"
