"""The pure section parser (artifact-sections.md §3, §4, §5.2 budget). No
database: `sections` is a pure function of a body."""

from __future__ import annotations

import pytest

from snowline_governance import sections as S
from snowline_governance.artifacts import derive_title

COMPENDIUM = """\
# The Last Vigil Character Compendium

Intro to the cast.

## Lysara • the woman at the other end of the line
<!-- snowline: reveal=second-half status=canon -->

Who she is.

### Six months later

Where she ends up.

### Secrets
<!-- snowline: reveal=finale -->

The twist.

## Garrick — the knight at the gate

### Six months later

Garrick, later.
"""

FIXTURES = [
    "",
    "plain text, no headings\n",
    "# Only a title",
    "# Title\n\nbody\n",
    "preamble line\n\n# Title\nbody",
    "\n\n# Leading blank lines\nbody\n",
    "# A\r\nwindows\r\n## B\r\nline\r\n",
    "# A\n```\n# not a heading\n```\n## B\n",
    "~~~\n# shebang-ish\n~~~\n# Real\n",
    "#### deep first\n# then top\n",
    "# A\n## B\n#### skipped\n## C\n",
    "no trailing newline\n# H\ntext",
    COMPENDIUM,
]


def _ids(body):
    return [s.id for s in S.parse(body)]


# --- parsing / round trip -----------------------------------------------------


@pytest.mark.parametrize("body", FIXTURES)
def test_round_trip_and_count(body):
    secs = S.parse(body)
    if body.strip():
        assert "".join(s.text for s in secs) == body
    assert S.count(body) == len(secs)
    ids = [s.id for s in secs]
    assert len(set(ids)) == len(ids)
    for s in secs:
        assert S.resolve(secs, s.id) is s
        assert body[s.start:s.end] == s.text


def test_empty_and_blank_bodies_have_no_sections():
    assert S.parse(None) == []
    assert S.parse("") == []
    assert S.parse("  \n\n ") == []
    assert S.count("  \n") == 0


def test_text_without_headings_is_only_the_preamble():
    secs = S.parse("just words\nmore words\n")
    assert [(s.id, s.level, s.heading) for s in secs] == [("_preamble", 0, None)]


def test_preamble_is_never_a_parent():
    secs = S.parse("intro\n# Top\n## Child\n")
    assert [s.id for s in secs] == ["_preamble", "top", "top/child"]
    assert secs[1].parent_id is None
    assert S.subtree(secs, secs[0]) == [secs[0]]


def test_leading_blank_lines_fold_into_first_section():
    body = "\n\n# Title\n<!-- snowline: status=canon -->\nbody\n"
    secs = S.parse(body)
    assert [s.id for s in secs] == ["title"]
    assert secs[0].text == body
    assert secs[0].meta == {"status": "canon"}


def test_levels_parents_and_skipped_levels():
    secs = S.parse("# A\n## B\n#### D\n## C\n### E\n# F\n")
    got = [(s.id, s.level, s.parent_id) for s in secs]
    assert got == [
        ("a", 1, None),
        ("a/b", 2, "a"),
        ("a/b/d", 4, "a/b"),
        ("a/c", 2, "a"),
        ("a/c/e", 3, "a/c"),
        ("f", 1, None),
    ]
    assert secs[0].children == ["a/b", "a/c"]


def test_heading_needs_space_and_at_most_six_hashes():
    secs = S.parse("# T\n#hashtag\n####### seven\n###### six\n")
    assert [s.heading for s in secs] == ["T", "six"]


# --- fences agree with derive_title -------------------------------------------


def test_heading_inside_fence_is_not_a_section():
    body = "```python\n# comment\n```\n# Real Title\n~~~\n## also code\n~~~\n"
    secs = S.parse(body)
    assert [s.id for s in secs] == ["_preamble", "real-title"]
    assert "## also code" in secs[1].text


@pytest.mark.parametrize("body", [b for b in FIXTURES if b])
def test_first_heading_equals_derive_title(body):
    first = next((s.heading for s in S.parse(body) if s.level > 0), None)
    assert first == derive_title(body)


def test_derive_title_behaviour_unchanged():
    # derive_title keeps its looser historical heading rule (a known
    # difference from the section parser, which requires `# `).
    assert derive_title("#tag line") == "tag line"
    assert derive_title("```\n# x\n```\n## Real") == "Real"
    assert derive_title("no heading") is None


# --- ids ----------------------------------------------------------------------


def test_slug_rules():
    assert S.slugify("Lysara • the woman at the other end of the line") == (
        "lysara-the-woman-at-the-other-end-of-the-line"
    )
    assert S.slugify("Résumé — Ünïcode") == "resume-unicode"
    assert S.slugify("  --Hello__World!!  ") == "hello-world"
    assert S.slugify("!!!") == "section"
    assert S.slugify("ＦＵＬＬ　ｗｉｄｔｈ") == "full-width"


def test_repeated_headings_under_different_parents_are_distinct():
    ids = _ids(COMPENDIUM)
    assert (
        "the-last-vigil-character-compendium/"
        "lysara-the-woman-at-the-other-end-of-the-line/six-months-later"
    ) in ids
    assert (
        "the-last-vigil-character-compendium/"
        "garrick-the-knight-at-the-gate/six-months-later"
    ) in ids


def test_duplicate_siblings_get_numeric_suffix():
    assert _ids("# A\n## X\n## X\n## X\n## X-2\n") == [
        "a", "a/x", "a/x-2", "a/x-3", "a/x-2-2",
    ]


def test_explicit_id_replaces_slug_for_section_and_descendants():
    body = (
        "# Doc\n## Lysara the Bold\n<!-- snowline: id=lysara -->\n"
        "### Six months later\n"
    )
    assert _ids(body) == ["doc", "doc/lysara", "doc/lysara/six-months-later"]
    renamed = body.replace("Lysara the Bold", "Lysara, Renamed")
    assert _ids(renamed) == _ids(body)
    secs = S.parse(body)
    assert "id" not in secs[1].meta and secs[1].explicit_id == "lysara"


def test_invalid_explicit_id_is_reported_and_ignored():
    secs = S.parse("# Doc\n## Name\n<!-- snowline: id=a/b -->\n")
    assert secs[1].id == "doc/name"
    assert any("id=" in e for e in secs[1].meta_errors)


def test_duplicate_explicit_id_gets_suffix_and_is_reported():
    secs = S.parse(
        "# D\n## One\n<!-- snowline: id=x -->\n## Two\n<!-- snowline: id=x -->\n"
    )
    assert [s.id for s in secs] == ["d", "d/x", "d/x-2"]
    assert secs[2].meta_errors


def test_inserting_an_unrelated_earlier_section_changes_no_existing_id():
    before = _ids(COMPENDIUM)
    inserted = COMPENDIUM.replace(
        "## Lysara", "## Newcomer\n\nA new character.\n\n### Six months later\n\n## Lysara"
    )
    after = _ids(inserted)
    assert set(before) <= set(after)
    assert len(after) == len(before) + 2


# --- lookup -------------------------------------------------------------------


def test_resolve_full_id_and_unique_trailing_segments():
    secs = S.parse(COMPENDIUM)
    full = (
        "the-last-vigil-character-compendium/"
        "lysara-the-woman-at-the-other-end-of-the-line/secrets"
    )
    assert S.resolve(secs, full).id == full
    assert S.resolve(secs, "secrets").id == full
    assert S.resolve(secs, "/Lysara-The-Woman-At-The-Other-End-Of-The-Line/Secrets/").id == full
    assert S.resolve(secs, "garrick-the-knight-at-the-gate/six-months-later").parent_id.endswith(
        "garrick-the-knight-at-the-gate"
    )


def test_resolve_matches_whole_segments_only():
    secs = S.parse("# A\n## later\n")
    with pytest.raises(S.SectionResolutionError):
        S.resolve(secs, "ater")


def test_full_id_wins_over_trailing_match():
    secs = S.parse("# A\n# B\n## A\n")
    assert S.resolve(secs, "a").id == "a"
    assert S.resolve(secs, "b/a").id == "b/a"


def test_ambiguous_reference_raises_with_all_candidates():
    secs = S.parse(COMPENDIUM)
    with pytest.raises(S.SectionResolutionError) as exc:
        S.resolve(secs, "six-months-later")
    assert exc.value.ambiguous is True
    assert len(exc.value.candidates) == 2
    assert all(c.endswith("/six-months-later") for c in exc.value.candidates)
    assert "six-months-later" in str(exc.value)


def test_unknown_reference_raises_with_close_candidates():
    secs = S.parse(COMPENDIUM)
    with pytest.raises(S.SectionResolutionError) as exc:
        S.resolve(secs, "secret")
    assert exc.value.ambiguous is False
    assert any(c.endswith("/secrets") for c in exc.value.candidates)
    with pytest.raises(S.SectionResolutionError) as exc2:
        S.resolve(secs, "zzzzzz")
    assert exc2.value.candidates == []


def test_blank_or_non_string_reference_rejected():
    secs = S.parse(COMPENDIUM)
    with pytest.raises(ValueError):
        S.resolve(secs, " / ")
    with pytest.raises(ValueError):
        S.resolve(secs, 3)


# --- metadata -----------------------------------------------------------------


def test_metadata_only_from_first_non_blank_line_after_heading():
    body = (
        "# A\n\n<!-- snowline: k=first -->\n"
        "# B\nprose\n<!-- snowline: k=late -->\n"
        "# C\n<!-- other: k=v -->\n"
        "# D\n## E\n<!-- snowline: k=e -->\n"
    )
    secs = {s.id: s for s in S.parse(body)}
    assert secs["a"].meta == {"k": "first"}
    assert secs["b"].meta == {}
    assert secs["c"].meta == {}
    assert secs["d"].meta == {}  # the next line is a heading, not metadata
    assert secs["d/e"].meta == {"k": "e"}


def test_metadata_comment_stays_in_own_text():
    secs = S.parse("# A\n<!-- snowline: k=v -->\nbody\n")
    assert "<!-- snowline: k=v -->" in secs[0].text


def test_metadata_inherited_and_overridable():
    secs = {s.id: s for s in S.parse(COMPENDIUM)}
    lys = "the-last-vigil-character-compendium/lysara-the-woman-at-the-other-end-of-the-line"
    assert secs[lys].meta == {"reveal": "second-half", "status": "canon"}
    assert secs[lys + "/six-months-later"].meta == {
        "reveal": "second-half", "status": "canon",
    }
    assert secs[lys + "/secrets"].meta == {"reveal": "finale", "status": "canon"}
    assert secs[lys + "/secrets"].own_meta == {"reveal": "finale"}
    assert secs["the-last-vigil-character-compendium"].meta == {}


def test_preamble_inherits_nothing():
    secs = S.parse("<!-- snowline: k=v -->\nintro\n# A\n")
    assert secs[0].id == "_preamble" and secs[0].meta == {}


def test_malformed_pairs_reported_never_raised():
    secs = S.parse(
        "# A\n<!-- snowline: good=yes Bad=x novalue quoted=\"x y\" k=1 k=2 -->\n"
    )
    s = secs[0]
    assert s.meta == {"good": "yes", "k": "2"}
    assert len(s.meta_errors) == 5  # Bad=x, novalue, quoted="x, y", repeated k


# --- meta filter --------------------------------------------------------------


def test_filter_fails_closed_on_missing_key():
    flt = S.normalize_meta_filter({"reveal": "second-half"})
    assert S.matches_meta({"reveal": "second-half"}, flt)
    assert not S.matches_meta({}, flt)
    assert not S.matches_meta({"reveal": "finale"}, flt)


def test_filter_list_values_and_multiple_keys():
    flt = S.normalize_meta_filter({"reveal": ["a", "b"], "status": "canon"})
    assert S.matches_meta({"reveal": "b", "status": "canon"}, flt)
    assert not S.matches_meta({"reveal": "b"}, flt)
    assert not S.matches_meta({"reveal": "c", "status": "canon"}, flt)


def test_filter_normalization():
    assert S.normalize_meta_filter(None) is None
    assert S.normalize_meta_filter({}) is None
    assert S.normalize_meta_filter({"n": 2}) == {"n": frozenset({"2"})}
    for bad in ({"id": "x"}, {"k": []}, {"k": {"x": 1}}, {"k": True}, "k=v"):
        with pytest.raises(ValueError):
            S.normalize_meta_filter(bad)


# --- subtree + budget packing -------------------------------------------------


def test_subtree_in_document_order():
    secs = S.parse("# A\n## B\n### C\n## D\n# E\n")
    assert [s.id for s in S.subtree(secs, secs[1])] == ["a/b", "a/b/c"]
    assert [s.id for s in S.subtree(secs, secs[0])] == ["a", "a/b", "a/b/c", "a/d"]
    assert S.subtree_chars(secs, secs[0]) == sum(s.chars for s in secs[:4])


def _sized(*sizes):
    body = "".join(
        f"# S{i}\n" + "x" * (n - len(f"# S{i}\n") - 1) + "\n"
        for i, n in enumerate(sizes)
    )
    secs = S.parse(body)
    assert [s.chars for s in secs] == list(sizes)
    return secs


def test_pack_whole_rows_then_remaining_reads_back_the_rest():
    secs = _sized(30, 30, 30, 30, 30)
    got, rest, over = S.pack(secs, 70)
    assert [s.id for s in got] == ["s0", "s1"]
    assert [s.id for s in rest] == ["s2", "s3", "s4"]
    assert not over
    got2, rest2, _ = S.pack(rest, 70)
    got3, rest3, _ = S.pack(rest2, 70)
    assert got + got2 + got3 == secs and rest3 == []


def test_pack_never_skips_ahead_to_a_smaller_row():
    secs = _sized(30, 60, 10)
    got, rest, _ = S.pack(secs, 50)
    assert [s.id for s in got] == ["s0"]
    assert [s.id for s in rest] == ["s1", "s2"]


def test_pack_first_row_over_budget_returned_whole():
    secs = _sized(100, 10)
    got, rest, over = S.pack(secs, 50)
    assert [s.id for s in got] == ["s0"] and over is True
    assert [s.id for s in rest] == ["s1"]
