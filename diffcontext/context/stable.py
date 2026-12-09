"""
stable.py — Cache-aware ("stable-prefix") context layout.

Why this exists
---------------
Inference engines with automatic prefix caching (vLLM's APC, SGLang's
RadixAttention) reuse the KV cache for the longest token prefix a new
prompt shares with an earlier one. A coding agent that edits a function,
runs the tests, reads the failure and tries again rebuilds its prompt every
iteration. Most of the surrounding code (callers, types, tests) is
byte-identical between iterations. Only the edited function, the diff and
the logs change.

The default ("ranked") DiffContext output is laid out for a reader, not for
a cache. Its first bytes are the volatile ones: a meta header with token
counts and a dropped-symbol list, then the CHANGED section holding the code
being edited, and a score printed in every block. Any of these changing
between iterations breaks the shared prefix at, or near, token zero.

This module lays the same snippets out the other way round:

    [stable prefix]   unchanged, relevant symbols in a deterministic order,
                      rendered without scores or selection-dependent tags
    [volatile suffix] the changed symbols' current code, relationships of
                      the changed symbols, a compact meta block
    (the caller appends the latest diff, logs and task context after it)

It saves prefill work only. Decoding is untouched, and nothing here makes
the model better at fixing the bug. The point is to stop paying for the
same prefill on every patch iteration without changing what the model sees.

Two entry points:

  * render_stable_layout(): one-shot, re-orders an existing selection.
    Used by pipeline.compile(layout="stable").
  * StablePrefixSession: multi-turn. Pins the stable set across iterations
    so that new symbols are appended at the end of the prefix instead of
    being inserted in sorted position, which would break everything after
    the insertion point. After each edit every pinned symbol is checked:
      - current:  its rendered block hash is unchanged (code not edited),
                  and it still exists in the index;
      - relevant: it still ranks inside a relevance window of the fresh
                  ranking for the current change.
    A pinned symbol that fails either check is evicted. Budget pressure
    evicts from the END of the prefix first, because that is where an
    eviction costs the least cached prefix.

What this deliberately does not do: stitch cached KV segments of
individual functions together across different prompts. A function's
attention state depends on every token before it, so reusing it after a
different prefix is not exact (see CacheBlend, arXiv:2405.16444, for what
it takes to approximate that). Only true prefix reuse is exact.
"""

import hashlib
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from ..models import Symbol
from .compiler import _build_relationship_block, relationship_cap
from .selector import MAX_SINGLE_SYMBOL_FRACTION, select_context

STABLE_HEADER = "=== STABLE CONTEXT (unchanged code, deterministic order) ==="
CHANGED_HEADER = "=== CHANGED SYMBOLS (current code) ==="
RELATIONS_HEADER = "=== RELATIONSHIPS OF CHANGED SYMBOLS ==="
BLOCK_SEP = "\n\n---\n\n"

# How many dropped symbols the volatile meta lists by name.
DROP_LIST_CAP = 10


def _default_count(text: str) -> int:
    return max(1, len(text) // 4)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def render_stable_block(sym_id: str, symbols: Dict[str, Symbol]) -> str:
    """
    Render one symbol for a cache-friendly layout.

    Only things that change when the symbol's own code changes are in the
    block: file, qualified name, code. No score, no line number (an edit
    above the function shifts it without changing the function), and no
    caller/callee tags (they depend on the rest of the selection, and an
    edit elsewhere that adds a call would rewrite this block).
    """
    sym = symbols[sym_id]
    file_name, func_name = sym_id.split(":", 1)
    return f"FILE: {file_name}\nFUNCTION: {func_name}\n\n{sym.code}"


def block_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def path_order_key(sym_id: str, symbols: Dict[str, Symbol]) -> Tuple[str, int, str]:
    """Deterministic order: file path, then position in file, then id."""
    sym = symbols.get(sym_id)
    return (sym_id.split(":", 1)[0], sym.lineno if sym else 0, sym_id)


def render_stable_section(ids: Sequence[str], symbols: Dict[str, Symbol]) -> str:
    """
    The prefix. Appending an id to `ids` only appends text, so the rendering
    of a list is always a prefix of the rendering of any extension of it.
    """
    if not ids:
        return ""
    blocks = [render_stable_block(s, symbols) for s in ids]
    return STABLE_HEADER + "\n\n" + BLOCK_SEP.join(blocks) + "\n\n"


def render_volatile_section(
    symbols: Dict[str, Symbol],
    changed_ids: Sequence[str],
    context_ids: Sequence[str],
    dropped_ids: Sequence[str],
    graph: Optional[Dict[str, List[str]]],
    reverse: Dict[str, Set[str]],
    scores: Optional[Dict[str, float]] = None,
    changed_inline: bool = False,
    evicted: Optional[Sequence[Tuple[str, str]]] = None,
    rel_cap: int = 6,
    meta: bool = True,
) -> str:
    """
    Everything that may change between iterations, in one tail block:
    changed symbols' current code (unless `changed_inline`, i.e. the layout
    already placed them in the body), their relationships with in-context
    tags, and a compact meta block with counts, the dropped list and this
    turn's evictions.
    """
    scores = scores or {}
    context_set = set(context_ids)
    parts: List[str] = []

    if changed_ids and not changed_inline:
        parts.append(
            CHANGED_HEADER + "\n\n"
            + BLOCK_SEP.join(render_stable_block(s, symbols) for s in changed_ids)
        )

    rel_entries = []
    for sid in changed_ids:
        rel = _build_relationship_block(sid, graph, reverse, context_set, symbols, cap=rel_cap)
        if rel:
            rel_entries.append(f"{sid}\n{rel}".rstrip("\n"))
    if rel_entries:
        parts.append(RELATIONS_HEADER + "\n" + "\n\n".join(rel_entries))

    if meta:
        lines = [
            "=== DIFFCONTEXT META ===",
            f"Symbols IN context    : {len(context_ids)} "
            f"({len(context_ids) - len(changed_ids)} unchanged, {len(changed_ids)} changed)",
            f"Symbols DROPPED       : {len(dropped_ids)}  ← you cannot see these",
        ]
        for d in list(dropped_ids)[:DROP_LIST_CAP]:
            lines.append(f"  - {d}  (score: {scores.get(d, 0):.0f})")
        if len(dropped_ids) > DROP_LIST_CAP:
            lines.append(f"  ... and {len(dropped_ids) - DROP_LIST_CAP} more")
        if evicted:
            lines.append(f"Evicted from stable context this turn: {len(evicted)}")
            for sid, reason in list(evicted)[:DROP_LIST_CAP]:
                lines.append(f"  - {sid}  ({reason})")
        lines.append("=== END META ===")
        parts.append("\n".join(lines))

    return "\n\n".join(parts) + ("\n" if parts else "")


@dataclass
class StableContext:
    """One rendered cache-aware context: `prefix` is the cacheable part."""
    prefix: str
    suffix: str
    stable_ids: List[str]
    changed_ids: List[str]
    dropped_ids: List[str] = field(default_factory=list)
    added: List[str] = field(default_factory=list)
    evicted: List[Tuple[str, str]] = field(default_factory=list)
    token_estimate: int = 0

    @property
    def text(self) -> str:
        return self.prefix + self.suffix

    @property
    def context_ids(self) -> List[str]:
        return list(self.stable_ids) + list(self.changed_ids)


def render_stable_layout(
    symbols: Dict[str, Symbol],
    selected_ids: Sequence[str],
    changed_ids: Sequence[str],
    dropped_ids: Sequence[str],
    graph: Optional[Dict[str, List[str]]],
    reverse: Dict[str, Set[str]],
    scores: Optional[Dict[str, float]] = None,
    token_counter: Optional[Callable[[str], int]] = None,
    max_tokens: Optional[int] = None,
    meta: bool = True,
) -> StableContext:
    """
    One-shot stable layout over an existing selection: the same snippets,
    re-ordered. Unchanged symbols go in path order into the prefix; changed
    symbols and all volatile disclosure go into the suffix.
    """
    count = token_counter or _default_count
    changed_set = set(changed_ids)
    changed = [s for s in changed_ids if s in symbols]
    stable = sorted(
        (s for s in selected_ids if s in symbols and s not in changed_set),
        key=lambda s: path_order_key(s, symbols),
    )
    prefix = render_stable_section(stable, symbols)
    suffix = render_volatile_section(
        symbols, changed, stable + changed, dropped_ids, graph, reverse,
        scores=scores, rel_cap=relationship_cap(max_tokens), meta=meta,
    )
    return StableContext(
        prefix=prefix, suffix=suffix, stable_ids=stable, changed_ids=changed,
        dropped_ids=list(dropped_ids), token_estimate=count(prefix + suffix),
    )


# ---------------------------------------------------------------------------
# Multi-turn session
# ---------------------------------------------------------------------------

class StablePrefixSession:
    """
    Keep a stable prefix across the iterations of one agent task.

        session = StablePrefixSession(index, max_tokens=8000, top_k=20)
        for each iteration:
            index.update(edited_files)
            impact = analyze_impact(index, changed_symbols)
            ctx = session.step(impact)
            prompt = system + task + ctx.prefix + ctx.suffix + diff + logs

    `index` is read on every step, so pass the same RepositoryIndex the
    agent updates in place (or call set_index() after re-indexing).

    Args:
        max_tokens:  budget for the rendered context (prefix + suffix),
                     measured with `token_counter`. None = unlimited.
        top_k:       cap on unchanged symbols in context (as in compile()).
        relevance_k: a pinned symbol stays only while it ranks inside the
                     top `relevance_k` unchanged candidates of the fresh
                     ranking. Default: 2 * top_k (or 2 * the fresh
                     selection size when top_k is None, minimum 10).
                     Smaller = fresher context, fewer cache hits.
        cutoff:      passed to select_context for the fresh selection.
    """

    def __init__(
        self,
        index,
        max_tokens: Optional[int] = 8000,
        top_k: Optional[int] = 20,
        relevance_k: Optional[int] = None,
        token_counter: Optional[Callable[[str], int]] = None,
        cutoff: Optional[str] = None,
        meta: bool = True,
    ):
        self.index = index
        self.max_tokens = max_tokens
        self.top_k = top_k
        self.relevance_k = relevance_k
        self.count = token_counter or _default_count
        self.cutoff = cutoff
        self.meta = meta
        self._pinned: List[Tuple[str, str]] = []   # (sym_id, block hash), prefix order

    @property
    def pinned_ids(self) -> List[str]:
        return [s for s, _ in self._pinned]

    def set_index(self, index) -> None:
        self.index = index

    def reset(self) -> None:
        self._pinned = []

    def step(
        self,
        impact,
        render_budget: Optional[int] = None,
        selected: Optional[Sequence[str]] = None,
        dropped: Optional[Sequence[str]] = None,
    ) -> StableContext:
        """
        Build this iteration's context.

        render_budget: caps the rendered prefix + suffix for this call only
            (default: max_tokens). Benchmarks use it to hold the rendered
            size equal across layouts.
        selected / dropped: the fresh selection to stay close to. Pass a
            compile() result's item ids and dropped_symbols to reuse its
            exact selection; by default the session runs select_context()
            under max_tokens itself.
        """
        idx = self.index
        symbols: Dict[str, Symbol] = idx.symbols
        graph = idx.graph
        reverse = idx.reverse_graph
        scores = impact.scores
        count = self.count
        rel_cap = relationship_cap(self.max_tokens)

        changed = [c for c in impact.changed if c in symbols]
        changed_set = set(changed)

        # Fresh selection: what the retriever would pick right now.
        if selected is None:
            fresh_sel, fresh_drop = select_context(
                symbols, scores, impact.changed,
                max_tokens=self.max_tokens, token_counter=count, top_k=self.top_k,
                graph=graph, reverse=reverse, cutoff=self.cutoff,
            )
        else:
            fresh_sel = [s for s in selected if s in symbols]
            fresh_drop = [s for s in (dropped or []) if s in symbols]
        fresh = [s for s in fresh_sel if s not in changed_set]

        ranked = sorted(
            (s for s, sc in scores.items()
             if s in symbols and s not in changed_set and sc > 0),
            key=lambda s: (-scores[s], s),
        )
        window = self.relevance_k
        if window is None:
            window = 2 * self.top_k if self.top_k else max(2 * len(fresh), 10)
        # Anything the fresh selection picks is relevant by definition; the
        # window only decides how far down the ranking a pinned symbol may
        # slide before it is evicted.
        relevant = set(ranked[:window]) | set(fresh)

        # ── Validate pinned symbols: still current, still relevant ───────
        kept: List[Tuple[str, str]] = []
        evicted: List[Tuple[str, str]] = []
        for sid, h in self._pinned:
            if sid not in symbols:
                evicted.append((sid, "deleted"))
            elif sid in changed_set:
                evicted.append((sid, "edited"))
            elif block_hash(render_stable_block(sid, symbols)) != h:
                evicted.append((sid, "stale"))
            elif sid not in relevant:
                evicted.append((sid, "irrelevant"))
            else:
                kept.append((sid, h))

        def block_cost(sid: str) -> int:
            return count(render_stable_block(sid, symbols) + BLOCK_SEP)

        def dropped_for(stable_ids: List[str]) -> List[str]:
            ctx_set = set(stable_ids) | changed_set
            return sorted(
                (s for s in set(fresh) | set(fresh_drop) if s not in ctx_set),
                key=lambda s: (-scores.get(s, 0), s),
            )

        def render(stable_ids: List[str]) -> Tuple[str, str]:
            # Evictions are reported on the returned StableContext, not in
            # the text: anything evicted that is still relevant is already
            # in the dropped list, and extra lines would cost budget.
            prefix = render_stable_section(stable_ids, symbols)
            suffix = render_volatile_section(
                symbols, changed, stable_ids + changed, dropped_for(stable_ids),
                graph, reverse, scores=scores, rel_cap=rel_cap, meta=self.meta,
            )
            return prefix, suffix

        def total(stable_ids: List[str]) -> int:
            p, s = render(stable_ids)
            return count(p + s)

        budget = self.max_tokens if render_budget is None else render_budget
        stable_ids = [s for s, _ in kept]

        # ── Budget pressure on pinned symbols: evict from the END ────────
        if budget is not None:
            while stable_ids and total(stable_ids) > budget:
                evicted.append((stable_ids.pop(), "budget"))
            kept = kept[: len(stable_ids)]

        # ── Fill free room with fresh candidates, in score order ─────────
        # Exact size check per candidate: the meta block's dropped list
        # shrinks as candidates move into context, so a running estimate
        # started from the pre-fill render over-counts.
        added: List[str] = []
        per_sym_cap: Optional[int] = None
        if budget is not None:
            per_sym_cap = int((self.max_tokens or budget) * MAX_SINGLE_SYMBOL_FRACTION)
        pinned_set = set(stable_ids)
        for sid in fresh:
            if sid in pinned_set:
                continue
            if self.top_k is not None and len(stable_ids) + len(added) >= self.top_k:
                break
            if per_sym_cap is not None and block_cost(sid) > per_sym_cap:
                continue
            if budget is not None and total(stable_ids + added + [sid]) > budget:
                continue
            added.append(sid)

        added = _path_sorted(added, symbols)
        stable_ids = stable_ids + added
        self._pinned = kept + [
            (s, block_hash(render_stable_block(s, symbols))) for s in added
        ]

        prefix, suffix = render(stable_ids)
        return StableContext(
            prefix=prefix, suffix=suffix, stable_ids=stable_ids,
            changed_ids=changed, dropped_ids=dropped_for(stable_ids), added=added,
            evicted=evicted, token_estimate=count(prefix + suffix),
        )


def _path_sorted(ids: Sequence[str], symbols: Dict[str, Symbol]) -> List[str]:
    return sorted(ids, key=lambda s: path_order_key(s, symbols))
