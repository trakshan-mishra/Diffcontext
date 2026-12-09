"""
tests/test_stable_layout.py — cache-aware ("stable-prefix") layout.

Invariants asserted:
  * compile(layout="stable") shows exactly the same symbols as the ranked
    layout, and text[:prefix_chars] holds no changed code and no scores.
  * Editing a changed symbol leaves the stable prefix byte-identical.
  * StablePrefixSession never shows stale code: every block matches the
    index as it is now, and an edited pinned symbol is evicted.
  * New symbols are appended to the prefix, never inserted, so the earlier
    prefix survives a selection change.
  * Budget pressure evicts from the end of the prefix.
"""

import os
import shutil
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from diffcontext.context.stable import (
    STABLE_HEADER,
    StablePrefixSession,
    render_stable_block,
    render_stable_section,
)
from diffcontext.pipeline import analyze_impact, compile, index_repository

BASE = os.path.dirname(os.path.dirname(__file__))
MEDIUM = os.path.join(BASE, "tests", "fixtures", "medium_repo")

CHANGED = "./service.py:create_order"


@pytest.fixture
def repo(tmp_path):
    dst = tmp_path / "repo"
    shutil.copytree(MEDIUM, dst)
    return str(dst)


def _index(repo, tmp_path):
    return index_repository(repo, cache_dir=str(tmp_path / "cache"))


def _edit(repo, rel, old, new):
    path = os.path.join(repo, rel)
    with open(path) as f:
        src = f.read()
    assert old in src
    with open(path, "w") as f:
        f.write(src.replace(old, new, 1))
    return path


def test_stable_layout_same_symbols_as_ranked(repo, tmp_path):
    idx = _index(repo, tmp_path)
    impact = analyze_impact(idx, [CHANGED])
    ranked = compile(idx, impact, max_tokens=8000)
    stable = compile(idx, impact, max_tokens=8000, layout="stable")

    assert [i.symbol_id for i in ranked.items] == [i.symbol_id for i in stable.items]
    assert ranked.prefix_chars is None
    assert stable.prefix_chars is not None and stable.prefix_chars > 0

    prefix = stable.text[: stable.prefix_chars]
    assert prefix.startswith(STABLE_HEADER)
    assert idx.symbols[CHANGED].code not in prefix
    assert "score:" not in prefix
    assert "NOT IN CONTEXT" not in prefix
    assert idx.symbols[CHANGED].code in stable.text[stable.prefix_chars:]
    # Every unchanged selected symbol is in the prefix.
    for item in stable.items:
        if item.symbol_id != CHANGED:
            assert render_stable_block(item.symbol_id, idx.symbols) in prefix


def test_unknown_layout_rejected(repo, tmp_path):
    idx = _index(repo, tmp_path)
    impact = analyze_impact(idx, [CHANGED])
    with pytest.raises(ValueError):
        compile(idx, impact, layout="sideways")


def test_prefix_survives_edit_of_changed_symbol(repo, tmp_path):
    idx = _index(repo, tmp_path)
    before = compile(idx, analyze_impact(idx, [CHANGED]), max_tokens=8000, layout="stable")

    path = _edit(repo, "service.py", "def create_order(user, total):",
                 "def create_order(user, total):\n    # retry: validate first")
    idx.update([path])
    after = compile(idx, analyze_impact(idx, [CHANGED]), max_tokens=8000, layout="stable")

    p0 = before.text[: before.prefix_chars]
    p1 = after.text[: after.prefix_chars]
    assert p0 == p1
    assert before.text != after.text  # the edit is visible, in the suffix
    assert "# retry: validate first" in after.text[after.prefix_chars:]


def test_ranked_layout_breaks_prefix_early(repo, tmp_path):
    """The motivating measurement, in miniature: the shipped layout's
    first difference after an edit is near the start of the text."""
    idx = _index(repo, tmp_path)
    before = compile(idx, analyze_impact(idx, [CHANGED]), max_tokens=8000)
    path = _edit(repo, "service.py", "def create_order(user, total):",
                 "def create_order(user, total):\n    # retry: validate first")
    idx.update([path])
    after = compile(idx, analyze_impact(idx, [CHANGED]), max_tokens=8000)
    stable_after = compile(idx, analyze_impact(idx, [CHANGED]), max_tokens=8000,
                           layout="stable")

    lcp = os.path.commonprefix([before.text, after.text])
    assert len(lcp) < stable_after.prefix_chars


def test_session_never_shows_stale_code(repo, tmp_path):
    idx = _index(repo, tmp_path)
    session = StablePrefixSession(idx, max_tokens=8000, top_k=20)
    ctx0 = session.step(analyze_impact(idx, [CHANGED]))
    victim = "./service.py:create_user"
    assert victim in ctx0.stable_ids, "fixture should pin create_user"

    # Edit a PINNED (unchanged) symbol, not the changed one.
    path = _edit(repo, "service.py", "def create_user(name, email):",
                 "def create_user(name, email):\n    _touched = 1")
    idx.update([path])

    ctx1 = session.step(analyze_impact(idx, [CHANGED]))
    assert (victim, "stale") in ctx1.evicted
    # Nothing in the prefix is out of date.
    for sid in ctx1.stable_ids:
        assert render_stable_block(sid, idx.symbols) in ctx1.prefix
    # Still relevant, so it comes back with its CURRENT code, appended.
    assert victim in ctx1.added
    assert ctx1.stable_ids[-len(ctx1.added):] == ctx1.added
    assert "_touched = 1" in ctx1.prefix
    # Everything pinned before the victim is still a byte-identical prefix.
    i = ctx0.stable_ids.index(victim)
    head = render_stable_section(ctx0.stable_ids[:i], idx.symbols).rstrip("\n")
    assert ctx1.prefix.startswith(head)


def test_session_prefix_stable_across_changed_edits(repo, tmp_path):
    idx = _index(repo, tmp_path)
    session = StablePrefixSession(idx, max_tokens=8000, top_k=20)
    ctx0 = session.step(analyze_impact(idx, [CHANGED]))
    path = _edit(repo, "service.py", "def create_order(user, total):",
                 "def create_order(user, total):\n    # attempt 2")
    idx.update([path])
    ctx1 = session.step(analyze_impact(idx, [CHANGED]))
    assert ctx1.prefix.startswith(ctx0.prefix.rstrip("\n"))
    assert not ctx1.evicted
    assert "# attempt 2" in ctx1.suffix


def test_session_appends_new_symbols(repo, tmp_path):
    idx = _index(repo, tmp_path)
    session = StablePrefixSession(idx, max_tokens=8000, top_k=2)
    ctx0 = session.step(analyze_impact(idx, [CHANGED]))
    assert len(ctx0.stable_ids) == 2

    # Widen the cap: new symbols must be appended after the pinned ones.
    session.top_k = 20
    ctx1 = session.step(analyze_impact(idx, [CHANGED]))
    assert ctx1.stable_ids[:2] == ctx0.stable_ids
    assert ctx1.added
    assert ctx1.prefix.startswith(ctx0.prefix.rstrip("\n"))


def test_session_budget_evicts_from_end(repo, tmp_path):
    idx = _index(repo, tmp_path)
    session = StablePrefixSession(idx, max_tokens=8000, top_k=20)
    ctx0 = session.step(analyze_impact(idx, [CHANGED]))
    assert len(ctx0.stable_ids) >= 2

    # Squeeze by more than the tail can shrink on its own (a sub-2000
    # budget also tightens the relationship cap by a few tokens).
    session.max_tokens = ctx0.token_estimate - 40
    ctx1 = session.step(analyze_impact(idx, [CHANGED]))
    assert any(reason == "budget" for _, reason in ctx1.evicted)
    assert ctx1.token_estimate <= session.max_tokens
    # Symbols that survived (were not re-added into freed room) keep their
    # place: they are a prefix of the earlier order.
    survivors = ctx1.stable_ids[: len(ctx1.stable_ids) - len(ctx1.added)]
    assert survivors == ctx0.stable_ids[: len(survivors)]
    assert len(survivors) < len(ctx0.stable_ids)


def test_session_evicts_irrelevant(repo, tmp_path):
    idx = _index(repo, tmp_path)
    session = StablePrefixSession(idx, max_tokens=8000, top_k=3, relevance_k=3)
    session.step(analyze_impact(idx, [CHANGED]))
    pinned = list(session.pinned_ids)

    # The agent moves on to a different function.
    other = "./validators.py:is_positive"
    impact = analyze_impact(idx, [other])
    ranked = sorted(
        (s for s, sc in impact.scores.items() if s != other and sc > 0),
        key=lambda s: (-impact.scores[s], s),
    )
    window = set(ranked[:3])
    ctx = session.step(impact)
    evicted = dict(ctx.evicted)
    for sid in pinned:
        if sid == other:
            assert evicted[sid] == "edited"
        elif sid not in window:
            assert evicted.get(sid) == "irrelevant"
    assert set(ctx.stable_ids) <= window


def test_render_stable_section_prefix_property(repo, tmp_path):
    idx = _index(repo, tmp_path)
    ids = sorted(idx.symbols)[:4]
    for n in range(1, len(ids)):
        shorter = render_stable_section(ids[:n], idx.symbols).rstrip("\n")
        longer = render_stable_section(ids[: n + 1], idx.symbols)
        assert longer.startswith(shorter)
