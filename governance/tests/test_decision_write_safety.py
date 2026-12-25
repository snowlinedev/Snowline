"""Decision-write safety (snowlinedev/Snowline#200): decision writes refuse
leaked tool-call markup before anything is stored, and the write result echoes
enough to verify what was stored without a second call."""

from __future__ import annotations

import json
import uuid

import anyio
import pytest

from snowline_governance import decisions
from snowline_governance.mcp_surface import build_main_surface, build_remote_surface
from snowline_governance.models import Decision

TREE = {"acme": None, "acme/widget": "acme"}
SCOPE = "acme/widget"

# Built by concatenation so this file never contains a literal wrapper tag.
_LT = "<"
_NS = "antml" + ":"

# One sample per refused pattern; each must be refused in either field.
MARKUP_SAMPLES = [
    "use postgres</decision>",
    "use postgres</rationale>",
    "use postgres</scope>",
    "use postgres</prior_decision_id>",
    "use postgres <decision> more",
    "<rationale>because it is solid",
    "x\n" + _LT + 'parameter name="rationale">because',
    "because" + _LT + "/parameter>",
    _LT + 'invoke name="record_decision">',
    "trailing " + _LT + "/invoke>",
    _LT + _NS + "invoke",
    _LT + "/" + _NS + "parameter>",
    _LT + "function_calls>",
    "end" + _LT + "/function_calls>",
]

# The incident: rationale and tool-call markup absorbed into `decision`,
# rationale null.
INCIDENT = (
    "Adopt a single release train for all plugins.\n"
    "Rationale: per-plugin trains drifted and broke pairing.\n"
    + _LT + "/parameter>\n"
    + _LT + 'parameter name="rationale">Per-plugin trains drifted.'
)

LEGIT = [
    "Allow <br> in rendered descriptions; strip every other tag.",
    "Return List<int> from the batch API, not Map<String, List<int>>.",
    "Templates use this shape:\n```html\n<div class=\"card\"><p>hi</p></div>\n```",
    "The rationale for this is in the linked spec; keep it short.",
    "Rationale: we already depend on postgres everywhere.",
    "Branch addresses are `<scope>:<name>`; decision ids are UUIDs.",
    "Wrap tool calls (e.g. invoke, parameter) in the client, not the server.",
]


def _sid(slug: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"scope:{slug}")


def _count(db_session) -> int:
    db_session.expire_all()
    return db_session.query(Decision).count()


def _payload(result) -> dict:
    content = result[0] if isinstance(result, tuple) else result
    return json.loads(content[0].text)


def _seed(db_session) -> str:
    rec = decisions.record_decision(db_session, SCOPE, _sid(SCOPE), "seed", "why")
    db_session.commit()
    return rec["id"]


# --- core layer --------------------------------------------------------------


@pytest.mark.parametrize("sample", MARKUP_SAMPLES)
@pytest.mark.parametrize("field", ["decision", "rationale"])
def test_record_refuses_markup_and_stores_nothing(db_session, sample, field):
    text = {"decision": "ok", "rationale": "fine"}
    text[field] = sample
    with pytest.raises(decisions.DecisionMarkupError) as exc:
        decisions.record_decision(db_session, SCOPE, _sid(SCOPE), **text)
    msg = str(exc.value)
    assert f"`{field}`" in msg
    assert "separate plain-text arguments" in msg
    assert "allow_markup" in msg
    assert _count(db_session) == 0


@pytest.mark.parametrize("sample", MARKUP_SAMPLES)
@pytest.mark.parametrize("field", ["decision", "rationale"])
def test_supersede_refuses_markup_and_stores_nothing(db_session, sample, field):
    prior = _seed(db_session)
    text = {"decision": "ok", "rationale": "fine"}
    text[field] = sample
    with pytest.raises(decisions.DecisionMarkupError):
        decisions.supersede_decision(db_session, prior, **text)
    assert _count(db_session) == 1


def test_incident_shape_refused_on_both_writes(db_session):
    with pytest.raises(decisions.DecisionMarkupError) as exc:
        decisions.record_decision(db_session, SCOPE, _sid(SCOPE), INCIDENT, None)
    assert "`decision`" in str(exc.value)
    assert "/parameter>" in str(exc.value)  # the offending fragment is quoted
    prior = _seed(db_session)
    with pytest.raises(decisions.DecisionMarkupError):
        decisions.supersede_decision(db_session, prior, INCIDENT, None)
    assert _count(db_session) == 1


@pytest.mark.parametrize(
    "decision_text",
    [
        "Use postgres.\nrationale>it is solid",
        'Use postgres. "rationale": "it is solid"',
        'Use postgres. rationale">it is solid',
    ],
)
def test_pasted_rationale_header_refused_only_when_rationale_empty(
    db_session, decision_text
):
    for empty in (None, "", "   "):
        with pytest.raises(decisions.DecisionMarkupError) as exc:
            decisions.record_decision(
                db_session, SCOPE, _sid(SCOPE), decision_text, empty
            )
        assert "pasted rationale" in str(exc.value)
    assert _count(db_session) == 0
    # With a real rationale present, the header check does not apply.
    decisions.record_decision(
        db_session, SCOPE, _sid(SCOPE), 'Use postgres. "rationale": x', "solid"
    )
    assert _count(db_session) == 1


@pytest.mark.parametrize("text", LEGIT)
def test_legitimate_text_is_accepted(db_session, text):
    decisions.record_decision(db_session, SCOPE, _sid(SCOPE), text, None)
    decisions.record_decision(db_session, SCOPE, _sid(SCOPE), "ok", text)
    prior = _seed(db_session)
    decisions.supersede_decision(db_session, prior, text, None)
    assert _count(db_session) == 4


def test_allow_markup_lets_flagged_text_through(db_session):
    rec = decisions.record_decision(
        db_session, SCOPE, _sid(SCOPE), INCIDENT, None, allow_markup=True
    )
    assert rec["decision_full"] == INCIDENT
    sup = decisions.supersede_decision(
        db_session, rec["id"], "doc the </decision> tag", None, allow_markup=True
    )
    assert sup["decision_full"] == "doc the </decision> tag"
    assert _count(db_session) == 2


# --- the write echo ------------------------------------------------------------


def test_echo_with_and_without_rationale(db_session):
    text = "Use postgres.\nSecond line with detail."
    with_r = decisions.record_decision(
        db_session, SCOPE, _sid(SCOPE), text, "it is solid"
    )
    assert with_r["decision"] == "Use postgres."  # the summary keeps its meaning
    assert with_r["decision_full"] == text
    assert with_r["decision_full_truncated"] is False
    assert with_r["decision_chars"] == len(text)
    assert with_r["rationale_stored"] is True
    assert with_r["rationale_chars"] == len("it is solid")

    without = decisions.supersede_decision(db_session, with_r["id"], text, None)
    assert without["decision_full"] == text
    assert without["rationale_stored"] is False
    assert without["rationale_chars"] == 0
    assert without["supersedes"] == with_r["id"]


def test_echo_long_decision(db_session):
    mid = "x" * 5_000
    rec = decisions.record_decision(db_session, SCOPE, _sid(SCOPE), mid, None)
    assert rec["decision_full"] == mid
    assert rec["decision_full_truncated"] is False
    assert len(rec["decision"]) == 200  # summary still clamped

    huge = "y" * (decisions.DECISION_ECHO_MAX + 10)
    rec = decisions.supersede_decision(db_session, rec["id"], huge, "r")
    assert rec["decision_full_truncated"] is True
    assert rec["decision_full"] == huge[: decisions.DECISION_ECHO_MAX]
    assert rec["decision_chars"] == len(huge)  # the true stored length
    db_session.expire_all()
    stored = db_session.get(Decision, uuid.UUID(rec["id"]))
    assert stored.decision == huge  # only the echo is bounded, never the row


# --- surfaces ------------------------------------------------------------------


def test_main_surface_refuses_and_allow_markup_passes(db_session, stub_scope_client):
    surface = build_main_surface(scope_client=stub_scope_client(TREE))
    with pytest.raises(Exception) as exc:
        anyio.run(
            surface.call_tool,
            "record_decision",
            {"scope": SCOPE, "decision": INCIDENT},
        )
    assert "separate plain-text arguments" in str(exc.value)
    assert _count(db_session) == 0

    out = _payload(
        anyio.run(
            surface.call_tool,
            "record_decision",
            {"scope": SCOPE, "decision": INCIDENT, "allow_markup": True},
        )
    )
    assert out["decision_full"] == INCIDENT
    assert out["rationale_stored"] is False
    assert _count(db_session) == 1

    with pytest.raises(Exception):
        anyio.run(
            surface.call_tool,
            "supersede_decision",
            {"prior_decision_id": out["id"], "decision": "x</decision>"},
        )
    assert _count(db_session) == 1
    sup = _payload(
        anyio.run(
            surface.call_tool,
            "supersede_decision",
            {
                "prior_decision_id": out["id"],
                "decision": "x</decision>",
                "rationale": "documenting the tag",
                "allow_markup": True,
            },
        )
    )
    assert sup["rationale_stored"] is True
    assert sup["rationale_chars"] == len("documenting the tag")
    assert _count(db_session) == 2


def test_main_surface_schema_advertises_allow_markup(stub_scope_client):
    surface = build_main_surface(scope_client=stub_scope_client(TREE))
    schemas = {t.name: t.inputSchema for t in anyio.run(surface.list_tools)}
    for tool in ("record_decision", "supersede_decision"):
        assert "allow_markup" in schemas[tool]["properties"]
        assert "allow_markup" not in schemas[tool].get("required", [])


def test_remote_surface_refuses_and_has_no_escape_hatch(db_session, stub_scope_client):
    surface = build_remote_surface(scope_client=stub_scope_client(TREE))
    schema = {t.name: t.inputSchema for t in anyio.run(surface.list_tools)}
    assert "allow_markup" not in schema["record_decision"]["properties"]

    for args in (
        {"scope": SCOPE, "decision": INCIDENT},
        {"scope": SCOPE, "decision": "ok", "rationale": "why</rationale>"},
        # Rationale-header check runs on the caller's text, before the remote
        # marker would make the stored rationale non-empty.
        {"scope": SCOPE, "decision": "Use postgres.\nrationale>solid"},
    ):
        with pytest.raises(Exception) as exc:
            anyio.run(surface.call_tool, "record_decision", args)
        assert "allow_markup" not in str(exc.value)
    assert _count(db_session) == 0

    out = _payload(
        anyio.run(
            surface.call_tool,
            "record_decision",
            {"scope": SCOPE, "decision": "Use List<int> here", "rationale": "typed"},
        )
    )
    assert out["decision_full"] == "Use List<int> here"
    assert out["rationale_stored"] is True
    assert out["source"] == {"kind": "remote", "run_id": None}
    assert "unconfirmed_remote" not in out
    assert _count(db_session) == 1


# --- graduation paths (they record through `decisions.record_decision`) ------


def test_graduation_paths_refuse_markup(db_session):
    from snowline_governance import graduation, shadow

    shadow.create_branch(db_session, SCOPE, _sid(SCOPE), "line-a")
    node = shadow.add_node(db_session, SCOPE, "line-a", "draft", "why")
    db_session.commit()
    bad = "end decision</decision>"
    with pytest.raises(decisions.DecisionMarkupError):
        graduation.graduate_node(db_session, node["id"], decision=bad)
    with pytest.raises(decisions.DecisionMarkupError):
        graduation.graduate_branch(
            db_session, SCOPE, "line-a", SCOPE, _sid(SCOPE), bad, None, []
        )
    with pytest.raises(decisions.DecisionMarkupError):
        graduation.record_branch_rejection(
            db_session, SCOPE, _sid(SCOPE), "line-a", "no", "why</rationale>"
        )
    assert _count(db_session) == 0
