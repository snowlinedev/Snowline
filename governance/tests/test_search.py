"""Real-graph corpus search (#170) — full-text over current artifact versions
+ current decision leaves, ranked and merged, scope-narrowable; superseded
artifacts/decisions and historical versions never match.

DB-backed (skips cleanly when Postgres is unavailable); no scope service needed
(the service takes a pre-resolved scope_id — the MCP surface resolves slugs).
"""

from __future__ import annotations

import uuid

import pytest

from snowline_governance import artifacts, decisions, search


def _sid(slug: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"scope:{slug}")


def _scope_row(slug: str) -> dict:
    return {"id": str(_sid(slug)), "slug": slug}


def test_search_finds_artifacts_and_decisions_ranked(db_session):
    art = artifacts.register_artifact(
        db_session, body="# Sync engine spec\nConflict resolution uses vector clocks."
    )
    dec = decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"),
        "resolve sync conflicts with vector clocks", "deterministic merge",
    )
    artifacts.register_artifact(db_session, body="# Unrelated doc\nnothing here")

    out = search.corpus_search(db_session, "vector clocks")
    kinds = {(r["kind"], r["id"]) for r in out["results"]}
    assert ("artifact", art["id"]) in kinds
    assert ("decision", dec["id"]) in kinds
    assert out["results_total"] == 2
    by_id = {r["id"]: r for r in out["results"]}
    assert by_id[art["id"]]["title"] == "Sync engine spec"
    assert by_id[dec["id"]]["scope"] == "acme/widget"
    assert all(r["snippet"] and r["rank"] > 0 for r in out["results"])


def test_search_matches_only_current_versions(db_session):
    """A revised-away body stops matching; the new body matches — search never
    resurrects historical prose."""
    art = artifacts.register_artifact(
        db_session, body="# Auth spec\nthe old oauth flow"
    )
    artifacts.revise_artifact(
        db_session, art["id"], "refines",
        body_snapshot="# Auth spec\nthe new passkey flow",
    )
    assert search.corpus_search(db_session, "oauth")["results"] == []
    hits = search.corpus_search(db_session, "passkey")["results"]
    assert [r["id"] for r in hits] == [art["id"]]


def test_search_excludes_superseded_artifacts_and_decisions(db_session):
    old = artifacts.register_artifact(
        db_session, body="# Early spec\nzanzibar authorization"
    )
    survivor = artifacts.register_artifact(
        db_session, body="# Consolidated spec\nzanzibar authorization, digested"
    )
    artifacts.supersede_artifact(db_session, old["id"], survivor["id"])

    d1 = decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"), "use zanzibar for authz"
    )
    decisions.supersede_decision(
        db_session, d1["id"], "use plain RBAC instead of zanzibar"
    )

    out = search.corpus_search(db_session, "zanzibar")
    ids = {r["id"] for r in out["results"]}
    assert old["id"] not in ids and d1["id"] not in ids
    assert survivor["id"] in ids
    assert out["results_total"] == 2  # the survivor + the superseding leaf


def test_search_scope_narrowing(db_session):
    widget = artifacts.register_artifact(
        db_session, body="# Widget telemetry\nmetrics pipeline",
        governs="acme/widget", resolved_scopes={"acme/widget": _scope_row("acme/widget")},
    )
    artifacts.register_artifact(
        db_session, body="# Other telemetry\nmetrics pipeline",
        governs="acme/other", resolved_scopes={"acme/other": _scope_row("acme/other")},
    )
    everywhere = artifacts.register_artifact(
        db_session, body="# Telemetry conventions\nmetrics pipeline", governs="*"
    )
    decisions.record_decision(
        db_session, "acme/other", _sid("acme/other"), "metrics pipeline is kafka"
    )

    out = search.corpus_search(
        db_session, "metrics pipeline",
        scope_id=_sid("acme/widget"), scope_slug="acme/widget",
    )
    assert out["scope"] == "acme/widget"
    ids = {r["id"] for r in out["results"]}
    # The widget artifact + the governs_all artifact; the other-scope artifact
    # and other-scope decision are excluded.
    assert ids == {widget["id"], everywhere["id"]}


def test_search_governs_labels_ride_the_rows(db_session):
    artifacts.register_artifact(
        db_session, body="# Labeled\nsearchable prose",
        governs="acme/widget", resolved_scopes={"acme/widget": _scope_row("acme/widget")},
    )
    row = search.corpus_search(db_session, "searchable prose")["results"][0]
    assert row["governs"] == ["acme/widget"]
    assert row["governs_all"] is False


def test_search_blank_query_raises(db_session):
    with pytest.raises(ValueError, match="non-empty"):
        search.corpus_search(db_session, "   ")


def test_search_limit_caps_results_not_total(db_session):
    for i in range(5):
        artifacts.register_artifact(
            db_session, body=f"# Doc {i}\ncommon needle phrase"
        )
    out = search.corpus_search(db_session, "needle phrase", limit=2)
    assert len(out["results"]) == 2
    assert out["results_total"] == 5


# --- section-level hits (artifact-sections spec §6) ---------------------------

_COMPENDIUM = """# Compendium

Opening notes about the cast.

## Lysara

<!-- snowline: status=canon pov=Lysara -->

She speaks in clipped harbor slang.

### Voice

Lysara never uses contractions when she is angry.

## Orren

<!-- snowline: status=draft -->

Orren is a lighthouse keeper who distrusts harbor officials.

## Unlabelled

The harbor floods every spring.
"""


def test_artifact_hit_names_the_best_matching_section(db_session):
    art = artifacts.register_artifact(db_session, body=_COMPENDIUM)
    out = search.corpus_search(db_session, "contractions")
    (hit,) = out["results"]
    assert hit["id"] == art["id"]
    sec = hit["section"]
    assert sec["id"] == "compendium/lysara/voice"
    assert sec["heading"] == "Voice" and sec["level"] == 3
    assert sec["meta"] == {"status": "canon", "pov": "Lysara"}  # inherited
    assert "contractions" in sec["snippet"] and sec["rank"] > 0
    assert sec["matched_on"] == "text"
    assert hit["sections_matched"] == 1
    # The id is directly usable as a section address.
    got = artifacts.get_artifact_section(db_session, art["id"], sec["id"])
    assert "never uses contractions" in got["sections"][0]["body"]


def test_section_rank_uses_own_text_not_subtree(db_session):
    """`harbor` is in Lysara's own text, Orren's and Unlabelled's, but not in
    the root's own text: the hit lands on a specific section, never the root
    merely because its subtree contains the word."""
    artifacts.register_artifact(db_session, body=_COMPENDIUM)
    (hit,) = search.corpus_search(db_session, "harbor")["results"]
    assert hit["sections_matched"] == 3
    assert hit["section"]["id"] in {
        "compendium/lysara", "compendium/orren", "compendium/unlabelled",
    }


def test_terms_spread_across_sections_give_no_section(db_session):
    art = artifacts.register_artifact(db_session, body=_COMPENDIUM)
    (hit,) = search.corpus_search(db_session, "contractions lighthouse")["results"]
    assert hit["id"] == art["id"]
    assert hit["section"] is None and hit["sections_matched"] == 0
    assert hit["snippet"]  # the artifact-level snippet stands


def test_meta_filter_keeps_only_artifacts_with_a_passing_matching_section(db_session):
    art = artifacts.register_artifact(db_session, body=_COMPENDIUM)
    other = artifacts.register_artifact(
        db_session, body="# Notes\n\nThe harbor is busy.\n"
    )
    plain = search.corpus_search(db_session, "harbor")
    assert {r["id"] for r in plain["results"]} == {art["id"], other["id"]}
    assert plain["results_total"] == 2 and "meta" not in plain

    out = search.corpus_search(db_session, "harbor", meta={"status": "canon"})
    (hit,) = out["results"]
    assert hit["id"] == art["id"] and out["results_total"] == 1
    assert hit["section"]["id"] == "compendium/lysara"
    assert hit["sections_matched"] == 1  # draft and unlabelled do not count
    assert out["meta"] == {"status": ["canon"]}

    # Fails closed: the only section matching `lighthouse` is a draft.
    none = search.corpus_search(db_session, "lighthouse", meta={"status": "canon"})
    assert none["results"] == [] and none["results_total"] == 0
    # A list of values, and a key nothing carries.
    both = search.corpus_search(
        db_session, "lighthouse", meta={"status": ["canon", "draft"]}
    )
    assert both["results"][0]["section"]["id"] == "compendium/orren"
    assert search.corpus_search(db_session, "harbor", meta={"arc": "1"})["results"] == []


def test_meta_filter_does_not_touch_decisions_and_limit_applies_after_it(db_session):
    dec = decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"),
        "the harbor gate stays closed", "safety",
    )
    kept = [
        artifacts.register_artifact(
            db_session,
            body=f"# Doc {i}\n\n<!-- snowline: status=canon -->\n\nharbor {i}\n",
        )["id"]
        for i in range(3)
    ]
    for i in range(3):
        artifacts.register_artifact(db_session, body=f"# Draft {i}\n\nharbor harbor harbor\n")
    out = search.corpus_search(db_session, "harbor", meta={"status": "canon"}, limit=2)
    assert out["results_total"] == 4  # 3 canon artifacts + the decision
    assert len(out["results"]) == 2
    everything = search.corpus_search(db_session, "harbor", meta={"status": "canon"})
    ids = {r["id"] for r in everything["results"]}
    assert ids == set(kept) | {dec["id"]}
    assert all("section" not in r for r in everything["results"] if r["kind"] == "decision")


def test_malformed_meta_is_refused(db_session):
    with pytest.raises(ValueError):
        search.corpus_search(db_session, "harbor", meta={"id": "x"})
    with pytest.raises(ValueError):
        search.corpus_search(db_session, "harbor", meta="status=canon")


def test_untrusted_metadata_never_passes_a_filter(db_session):
    """A section whose metadata comment is malformed is not served under a
    filter, even though it inherits a permissive value from its parent."""
    body = (
        "# Book\n\n<!-- snowline: status=canon -->\n\nintro\n\n"
        "## Secret\n\n<!-- snowline: status canon -->\n\nthe harbor password\n"
    )
    artifacts.register_artifact(db_session, body=body)
    assert search.corpus_search(db_session, "password")["results"][0]["section"]["id"] == "book/secret"
    assert search.corpus_search(db_session, "password", meta={"status": "canon"})["results"] == []


def test_artifact_order_and_total_are_unchanged_by_section_ranking(db_session):
    for i in range(5):
        artifacts.register_artifact(
            db_session, body=f"# Doc {i}\n\n" + "harbor " * (i + 1) + "\n\n## Tail\n\nfiller\n"
        )
    out = search.corpus_search(db_session, "harbor", limit=3)
    assert out["results_total"] == 5 and len(out["results"]) == 3
    ranks = [r["rank"] for r in out["results"]]
    assert ranks == sorted(ranks, reverse=True)
    assert all(r["section"] is not None for r in out["results"])


def test_heading_path_lets_a_parent_name_plus_child_topic_land(db_session):
    """`Orren` is only in the parent heading and `routine` only in the child:
    no section matches on its own text, so the headings above count."""
    body = (
        "# Cast\n\n## Orren\n\nKeeps the lighthouse.\n\n"
        "### Habits\n\nA strict morning routine.\n\n"
        "## Lysara\n\n### Habits\n\nNo routine at all.\n"
    )
    artifacts.register_artifact(db_session, body=body)
    (hit,) = search.corpus_search(db_session, "Orren routine")["results"]
    assert hit["section"]["id"] == "cast/orren/habits"
    assert hit["section"]["matched_on"] == "heading_path"
    assert hit["sections_matched"] == 1
    # A parent precedes the children that only inherit its name.
    (hit,) = search.corpus_search(db_session, "Orren")["results"]
    assert hit["section"]["id"] == "cast/orren"
    assert hit["section"]["matched_on"] == "text" and hit["sections_matched"] == 1


def test_section_named_by_its_headings_outranks_a_passing_mention(db_session):
    body = (
        "# Cast\n\n## Elira\n\nShe heard Vaelor raise his voice once.\n\n"
        "## Vaelor\n\n### Voice\n\nMeasured, formal, never hurried.\n"
    )
    artifacts.register_artifact(db_session, body=body)
    (hit,) = search.corpus_search(db_session, "Vaelor voice")["results"]
    assert hit["section"]["id"] == "cast/vaelor/voice"
    assert hit["section"]["matched_on"] == "heading_path"


# --- nothing from a non-passing section is served under a filter --------------

_MIXED = (
    "# Zebra dossier codename nightjar\n\n<!-- snowline: status=draft -->\n\n"
    "The zebra vault password is swordfish.\n\n"
    "## Public\n\n<!-- snowline: status=canon -->\n\n"
    + "Filler sentence about nothing. " * 40
    + "A zebra lives in the zoo.\n"
)


def test_filtered_hit_serves_no_text_from_non_passing_sections(db_session):
    art = artifacts.register_artifact(db_session, body=_MIXED)
    plain = search.corpus_search(db_session, "zebra")["results"][0]
    assert plain["title"].startswith("Zebra dossier")  # unfiltered: unchanged
    (hit,) = search.corpus_search(db_session, "zebra", meta={"status": "canon"})["results"]
    assert hit["id"] == art["id"] and hit["section"]["id"].endswith("/public")
    served = " ".join(str(v) for v in (hit["snippet"], hit["title"], hit["section"]["snippet"]))
    for hidden in ("nightjar", "swordfish", "vault", "dossier"):
        assert hidden not in served
    assert hit["title"] is None  # the first heading is a draft section
    assert hit["snippet"] == hit["section"]["snippet"] and "zoo" in hit["snippet"]


def test_title_is_served_when_its_section_passes(db_session):
    body = "# Open book\n\n<!-- snowline: status=canon -->\n\nA quokka.\n"
    artifacts.register_artifact(db_session, body=body)
    (hit,) = search.corpus_search(db_session, "quokka", meta={"status": "canon"})["results"]
    assert hit["title"] == "Open book"


def test_hidden_ancestor_heading_is_not_searchable_through_a_visible_child(db_session):
    body = (
        "# Roster\n\n<!-- snowline: status=draft -->\n\nhidden\n\n"
        "## Traitor is Maelis\n\nhidden too\n\n"
        "### Notes\n\n<!-- snowline: status=canon -->\n\nPublic quokka notes.\n"
    )
    artifacts.register_artifact(db_session, body=body)
    canon = {"status": "canon"}
    assert search.corpus_search(db_session, "quokka", meta=canon)["results"]
    assert search.corpus_search(db_session, "quokka maelis", meta=canon)["results"] == []
    # Without a filter the heading path does count.
    hit = search.corpus_search(db_session, "quokka maelis")["results"][0]
    assert hit["section"]["matched_on"] == "heading_path"


def test_filter_edge_bodies_fail_closed(db_session):
    canon = {"status": "canon"}
    for body in (
        "quokka with no headings at all\n",
        "quokka preamble\n\n# Later\n\n<!-- snowline: status=canon -->\n\nnothing\n",
        "# Parent\n\n<!-- snowline: status=canon -->\n\nx\n\n## Child\n\n"
        "<!-- snowline: status=draft -->\n\nquokka override\n",
        "# Fenced\n\n```\n<!-- snowline: status=canon -->\n```\n\nquokka\n",
    ):
        artifacts.register_artifact(db_session, body=body)
    assert len(search.corpus_search(db_session, "quokka")["results"]) == 4
    assert search.corpus_search(db_session, "quokka", meta=canon)["results"] == []


def test_empty_meta_is_no_filter_and_numbers_compare_as_text(db_session):
    artifacts.register_artifact(
        db_session, body="# Ch\n\n<!-- snowline: chapter=3 -->\n\nquokka\n"
    )
    assert search.corpus_search(db_session, "quokka", meta={}) == search.corpus_search(
        db_session, "quokka"
    )
    assert search.corpus_search(db_session, "quokka", meta={"chapter": 3})["results"]
    assert not search.corpus_search(db_session, "quokka", meta={"chapter": 4})["results"]


def test_filtered_scan_is_bounded(db_session, monkeypatch):
    monkeypatch.setattr(search, "SEARCH_META_SCAN_MAX", 2)
    for i in range(4):
        artifacts.register_artifact(
            db_session, body=f"# D{i}\n\n<!-- snowline: status=canon -->\n\nquokka\n"
        )
    out = search.corpus_search(db_session, "quokka", meta={"status": "canon"})
    assert out["meta_scan_truncated"] is True and out["results_total"] == 2
    monkeypatch.setattr(search, "SEARCH_META_SCAN_MAX", 500)
    out = search.corpus_search(db_session, "quokka", meta={"status": "canon"})
    assert "meta_scan_truncated" not in out and out["results_total"] == 4
