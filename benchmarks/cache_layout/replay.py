#!/usr/bin/env python3
"""
replay.py — How much prefill do coding-agent patch iterations repeat, and
how much of it can the context layout make reusable?

A coding agent edits a function, runs the tests, reads the failure and
tries again. If it rebuilds its prompt every iteration (as a DiffContext
loop does: index.update() -> analyze_impact() -> compile()), an inference
engine with automatic prefix caching (vLLM APC) can skip prefill for the
longest token prefix the new prompt shares with any earlier one. This
script measures that reusable prefix for several context layouts over
replayed multi-turn sessions.

Sessions
--------
Built from the validated downstream tasks (benchmarks/downstream/tasks):
real commits whose tests fail at the parent and pass at the commit. For
each task the gold patch's code hunks are applied one per turn, in patch
order, in a git worktree at the parent:

    turn 0       parent code, failing test output
    turn k       first k hunks applied (agent's k-th edit), tests rerun
    turn H       all hunks applied, tests pass (final review turn)

Each turn re-indexes the edited files (RepositoryIndex.update), recomputes
impact for the task's seed functions, and builds one prompt per layout:

    system prompt + task statement            (fixed per session)
    DiffContext context block                 (the layout under test)
    current diff, latest test output, instruction  (volatile tail)

Test output is the task's recorded failing output plus a run counter, not
a fresh run per turn; it sits in the volatile tail of every layout, so it
only affects the denominator.

Layouts (same snippets and budget unless stated)
-------------------------------------------------
  ranked         compile() text as shipped: meta header first, then
                 CHANGED / IMPACTED / DEPENDENCIES by score, scores and
                 [NOT IN CONTEXT] tags in every block.
  ranked_clean   score order, blocks rendered without scores or tags, meta
                 and relationships moved to the tail.
  path_sorted    as ranked_clean, all symbols (changed included) sorted by
                 file path and position. The "simple sorting" baseline.
  stable         as path_sorted, but changed symbols moved to the tail
                 (compile(layout="stable")).
  stable_sticky  StablePrefixSession: pins the stable set across turns,
                 appends new symbols at the end, evicts pinned symbols that
                 went stale or out of the relevance window. The snippet set
                 can differ from the others (same budget); its coverage of
                 the fresh selection is reported.

Metric
------
For prompt t >= 1 of a session: reused_t = max over j < t of the longest
common token prefix with prompt j, floored to the KV block size (vLLM
caches whole blocks; default 16 tokens). Reported pooled over all turns
t >= 1 of all sessions, both over the whole prompt and "beyond header"
(excluding the fixed system+task header that every layout shares).

Usage
-----
  python benchmarks/cache_layout/replay.py --repos-dir benchmark_repos
  python benchmarks/cache_layout/replay.py --repos-dir benchmark_repos \\
      --tokenizer tekken --dump-prompts
"""

import argparse
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from diffcontext.context.compiler import relationship_cap  # noqa: E402
from diffcontext.context.stable import (  # noqa: E402
    BLOCK_SEP,
    StablePrefixSession,
    path_order_key,
    render_stable_block,
    render_stable_layout,
    render_volatile_section,
)
from diffcontext.pipeline import analyze_impact, index_repository  # noqa: E402
from diffcontext.pipeline import compile as dc_compile  # noqa: E402
from tok import CHARS_PER_TOKEN_EST, load_tokenizer  # noqa: E402

TASK_DIR = os.path.join(ROOT, "benchmarks", "downstream", "tasks")
DEFAULT_REPOS = ["click", "flask", "rich", "starlette"]
LAYOUTS = ["ranked", "ranked_clean", "path_sorted", "stable", "stable_sticky"]
CONTEXT_HEADER = "=== CONTEXT (selected code) ==="

SYSTEM_PROMPT = (
    "You are a coding agent working in a Python repository. You are given a "
    "task, the code relevant to it, your edits so far as a unified diff, and "
    "the output of the latest test run. Reply with a unified diff against "
    "the current state of the repository that makes the failing tests pass "
    "without breaking other behavior. Change only what the task requires."
)
INSTRUCTION = (
    "## Next step\nIf tests are still failing, reply with the next unified "
    "diff. If they pass, reply DONE and summarize the change in one line.\n"
)


# ---------------------------------------------------------------------------
# Patch handling
# ---------------------------------------------------------------------------

@dataclass
class FilePatch:
    path: str
    header: List[str]
    hunks: List[List[str]]


def parse_patch(patch: str) -> List[FilePatch]:
    files: List[FilePatch] = []
    cur: Optional[FilePatch] = None
    hunk: Optional[List[str]] = None
    for line in patch.splitlines(keepends=True):
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(\S+) b/(\S+)", line)
            cur = FilePatch(m.group(2) if m else "", [line], [])
            files.append(cur)
            hunk = None
        elif cur is None:
            continue
        elif line.startswith("@@"):
            hunk = [line]
            cur.hunks.append(hunk)
        elif hunk is not None:
            hunk.append(line)
        else:
            cur.header.append(line)
    return files


def partial_patch(files: Sequence[FilePatch], k: int) -> str:
    """The first k hunks in patch order, as an applicable patch."""
    out: List[str] = []
    left = k
    for fp in files:
        if left <= 0:
            break
        take = fp.hunks[:left]
        left -= len(take)
        if take:
            out.extend(fp.header)
            for h in take:
                out.extend(h)
    text = "".join(out)
    return text if text.endswith("\n") or not text else text + "\n"


def code_patches(task: dict) -> List[FilePatch]:
    code = set(task["code_files"])
    return [fp for fp in parse_patch(task["gold_patch"]) if fp.path in code]


def select_tasks(repos: Sequence[str], per_repo: int,
                 min_hunks: int, max_hunks: int) -> List[dict]:
    """First `per_repo` tasks per repo (file order) with min..max code hunks."""
    chosen = []
    for repo in repos:
        with open(os.path.join(TASK_DIR, f"{repo}.json")) as f:
            tasks = json.load(f)["tasks"]
        n = 0
        for t in tasks:
            h = sum(len(fp.hunks) for fp in code_patches(t))
            if min_hunks <= h <= max_hunks:
                chosen.append(t)
                n += 1
                if n == per_repo:
                    break
    return chosen


# ---------------------------------------------------------------------------
# Git worktree
# ---------------------------------------------------------------------------

def _git(cwd: str, *args: str, input_text: Optional[str] = None,
         check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", *args], cwd=cwd, input=input_text,
                       capture_output=True, text=True, timeout=300)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r


class Worktree:
    def __init__(self, repo: str, path: str, sha: str):
        self.repo, self.path, self.sha = repo, path, sha
        _git(repo, "worktree", "add", "--detach", "-f", path, sha)

    def overlay(self, sha: str, files: Sequence[str]) -> None:
        if files:
            _git(self.path, "checkout", sha, "--", *files, check=False)

    def reset_code(self, files: Sequence[str]) -> None:
        for f in files:
            exists = _git(self.path, "cat-file", "-e", f"{self.sha}:{f}",
                          check=False).returncode == 0
            if exists:
                _git(self.path, "checkout", self.sha, "--", f)
            elif os.path.exists(os.path.join(self.path, f)):
                os.remove(os.path.join(self.path, f))

    def apply(self, patch: str) -> None:
        if patch:
            _git(self.path, "apply", "--whitespace=nowarn", "-", input_text=patch)

    def diff(self, files: Sequence[str]) -> str:
        present = [f for f in files if os.path.exists(os.path.join(self.path, f))]
        if present:
            _git(self.path, "add", "-N", "--", *present, check=False)
        return _git(self.path, "diff", "HEAD", "--", *files, check=False).stdout

    def remove(self) -> None:
        _git(self.repo, "worktree", "remove", "--force", self.path, check=False)
        _git(self.repo, "worktree", "prune", check=False)


# ---------------------------------------------------------------------------
# Layouts and prompts
# ---------------------------------------------------------------------------

def build_layouts(idx, impact, pkg, session: StablePrefixSession,
                  budget: Optional[int]) -> Dict[str, dict]:
    symbols, graph, rev = idx.symbols, idx.graph, idx.reverse_graph
    changed = [c for c in impact.changed if c in symbols]
    sel = [i.symbol_id for i in pkg.items]
    dropped = pkg.dropped_symbols
    rel_cap = relationship_cap(budget)

    tail_inline = render_volatile_section(
        symbols, changed, sel, dropped, graph, rev,
        scores=impact.scores, changed_inline=True, rel_cap=rel_cap,
    )

    def body(ids: Sequence[str]) -> str:
        return (CONTEXT_HEADER + "\n\n"
                + BLOCK_SEP.join(render_stable_block(s, symbols) for s in ids)
                + "\n\n")

    out: Dict[str, dict] = {}
    out["ranked"] = {"text": pkg.text, "ids": sel}
    out["ranked_clean"] = {"text": body(sel) + tail_inline, "ids": sel}
    path_ids = sorted(sel, key=lambda s: path_order_key(s, symbols))
    out["path_sorted"] = {"text": body(path_ids) + tail_inline, "ids": sel}
    st = render_stable_layout(symbols, sel, changed, dropped, graph, rev,
                              scores=impact.scores, max_tokens=budget)
    out["stable"] = {"text": st.text, "ids": sel, "prefix_chars": len(st.prefix)}

    # Same fresh selection as every other layout, and the same rendered
    # size as the stable layout, so a larger stable section can't inflate
    # the reuse fraction. With relevance_k=0 the sticky set equals the fresh
    # set and only the ORDER differs; larger windows let it keep recently
    # pinned symbols the fresh selection no longer picks.
    sk = session.step(impact, render_budget=session.count(st.text),
                      selected=sel, dropped=dropped)
    for sid in sk.stable_ids:  # the session must never show stale code
        assert render_stable_block(sid, symbols) in sk.prefix, sid
    out["stable_sticky"] = {
        "text": sk.text, "ids": sk.context_ids, "prefix_chars": len(sk.prefix),
        "evicted": sk.evicted, "added": sk.added,
    }
    return out


def prompt_header(task: dict) -> str:
    return (SYSTEM_PROMPT + "\n\n## Task\n" + task["commit_msg"].strip()
            + "\n\n## Repository context (from DiffContext)\n\n")


def prompt_tail(diff: str, logs: str) -> str:
    return ("\n## Your edits so far\n```diff\n" + (diff or "(no edits yet)\n")
            + "```\n\n## Latest test run\n```\n" + logs.rstrip("\n")
            + "\n```\n\n" + INSTRUCTION)


def test_log(task: dict, k: int, n_hunks: int) -> str:
    cmd = "$ python -m pytest -q " + " ".join(task["test_files"])
    if k < n_hunks:
        return f"{cmd}    # run {k + 1}\n{task['fail_output']}"
    return f"{cmd}    # run {k + 1}\nall selected tests passed"


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def lcp_len(a: Sequence[int], b: Sequence[int]) -> int:
    """Longest common prefix length (binary search on C-speed slice compares)."""
    lo, hi = 0, min(len(a), len(b))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if a[:mid] == b[:mid]:
            lo = mid
        else:
            hi = mid - 1
    return lo


def reuse_series(prompts: Sequence[Sequence[int]], block: int) -> List[int]:
    """Block-aligned reusable prefix for prompts[1:], vs any earlier prompt."""
    out = []
    for t in range(1, len(prompts)):
        best = max(lcp_len(prompts[t], prompts[j]) for j in range(t))
        out.append(best // block * block)
    return out


def sign_test(diffs: Sequence[float]) -> Tuple[int, int, int, float]:
    """(wins, ties, losses, exact two-sided p) for paired differences."""
    wins = sum(1 for d in diffs if d > 1e-12)
    losses = sum(1 for d in diffs if d < -1e-12)
    ties = len(diffs) - wins - losses
    n = wins + losses
    if n == 0:
        return wins, ties, losses, 1.0
    k = min(wins, losses)
    p = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return wins, ties, losses, min(1.0, 2 * p)


# ---------------------------------------------------------------------------
# Session replay
# ---------------------------------------------------------------------------

def run_session(task: dict, repos_dir: str, scratch: str, tok, budget: Optional[int],
                top_k_per: int, dump: Optional[list],
                relevance_mult: float = 2.0) -> dict:
    repo = os.path.join(repos_dir, task["repo"])
    key = f"{task['repo']}-{task['commit'][:8]}"
    wt = Worktree(repo, os.path.join(scratch, "wt", key), task["parent"])
    try:
        wt.overlay(task["commit"], task["test_files"])
        patches = code_patches(task)
        n_hunks = sum(len(fp.hunks) for fp in patches)
        code_abs = [os.path.join(wt.path, f) for f in task["code_files"]]

        idx = index_repository(wt.path, cache_dir=os.path.join(scratch, "cache", key))
        seeds = list(task["seed_symbols"]) + list(task.get("added_symbols", []))
        n_changed = max(1, len([s for s in seeds if s in idx.symbols]))
        top_k = top_k_per * n_changed
        session = StablePrefixSession(idx, max_tokens=budget, top_k=top_k,
                                      relevance_k=int(relevance_mult * top_k))
        header = prompt_header(task)
        header_len = len(tok.encode(header))

        enc: Dict[str, List[List[int]]] = {L: [] for L in LAYOUTS}
        ids: Dict[str, List[List[str]]] = {L: [] for L in LAYOUTS}
        prefix_share: List[float] = []
        evictions: List[int] = []
        for k in range(n_hunks + 1):
            if k > 0:
                wt.reset_code(task["code_files"])
                wt.apply(partial_patch(patches, k))
                idx.update(code_abs)
            changed = [s for s in seeds if s in idx.symbols]
            impact = analyze_impact(idx, changed)
            pkg = dc_compile(idx, impact, max_tokens=budget, top_k=top_k)
            tail = prompt_tail(wt.diff(task["code_files"]), test_log(task, k, n_hunks))
            layouts = build_layouts(idx, impact, pkg, session, budget)
            for L in LAYOUTS:
                prompt = header + layouts[L]["text"] + tail
                enc[L].append(tok.encode(prompt))
                ids[L].append(layouts[L]["ids"])
                if dump is not None:
                    dump.append({"session": key, "turn": k, "layout": L,
                                 "header_chars": len(header), "prompt": prompt})
            st_len = len(header) + layouts["stable"]["prefix_chars"]
            prefix_share.append(st_len / len(header + layouts["stable"]["text"] + tail))
            evictions.append(len(layouts["stable_sticky"]["evicted"]))

        res: dict = {
            "session": key, "repo": task["repo"], "commit": task["commit"],
            "turns": n_hunks + 1, "header_tokens": header_len,
            "stable_prefix_share_mean": statistics.mean(prefix_share),
            "sticky_evictions": sum(evictions[1:]),
            "layouts": {},
        }
        fresh = ids["ranked"]
        res["fresh_selection_changed_turns"] = sum(
            1 for t in range(1, len(fresh)) if set(fresh[t]) != set(fresh[t - 1]))
        for L in LAYOUTS:
            reused = reuse_series(enc[L], tok.block_size)
            totals = [len(p) for p in enc[L][1:]]
            beyond = [max(0, r - header_len) for r in reused]
            ctx_tot = [t - header_len for t in totals]
            cover = [len(set(ids[L][t]) & set(fresh[t])) / len(set(fresh[t]))
                     if fresh[t] else 1.0 for t in range(len(fresh))]
            res["layouts"][L] = {
                "prompt_tokens": [len(p) for p in enc[L]],
                "reused": reused,
                "reuse_frac": sum(reused) / sum(totals),
                "reuse_beyond_header_frac": sum(beyond) / sum(ctx_tot),
                "reused_sum": sum(reused), "total_sum": sum(totals),
                "beyond_sum": sum(beyond), "ctx_total_sum": sum(ctx_tot),
                "symbols_mean": statistics.mean(len(x) for x in ids[L]),
                "fresh_coverage_mean": statistics.mean(cover),
            }
        return res
    finally:
        wt.remove()


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

COMPARISONS = [
    ("ranked_clean", "ranked"),
    ("path_sorted", "ranked_clean"),
    ("stable", "path_sorted"),
    ("stable_sticky", "path_sorted"),
    ("stable_sticky", "stable"),
]


def summarize(results: List[dict], tok, budget, top_k_per,
              relevance_mult: float = 2.0) -> dict:
    s: dict = {"tokenizer": tok.name, "exact_tokens": tok.exact,
               "relevance_mult": relevance_mult,
               "block_size": tok.block_size, "budget": budget,
               "top_k_per_changed": top_k_per, "sessions": len(results),
               "turns_measured": sum(r["turns"] - 1 for r in results),
               "layouts": {}, "comparisons": []}
    for L in LAYOUTS:
        rs = [r["layouts"][L] for r in results]
        s["layouts"][L] = {
            "reuse_frac_pooled": sum(x["reused_sum"] for x in rs) / sum(x["total_sum"] for x in rs),
            "reuse_beyond_header_pooled":
                sum(x["beyond_sum"] for x in rs) / sum(x["ctx_total_sum"] for x in rs),
            "recomputed_per_turn": (sum(x["total_sum"] - x["reused_sum"] for x in rs)
                                    / s["turns_measured"]),
            "prompt_tokens_mean": statistics.mean(
                t for x in rs for t in x["prompt_tokens"]),
            "symbols_mean": statistics.mean(x["symbols_mean"] for x in rs),
            "fresh_coverage_mean": statistics.mean(x["fresh_coverage_mean"] for x in rs),
            "per_session_beyond_header": [x["reuse_beyond_header_frac"] for x in rs],
        }
    for a, b in COMPARISONS:
        da = s["layouts"][a]["per_session_beyond_header"]
        db = s["layouts"][b]["per_session_beyond_header"]
        diffs = [x - y for x, y in zip(da, db)]
        w, t, l_, p = sign_test(diffs)
        s["comparisons"].append({
            "a": a, "b": b, "median_diff": statistics.median(diffs),
            "mean_diff": statistics.mean(diffs),
            "pooled_diff": (s["layouts"][a]["reuse_beyond_header_pooled"]
                            - s["layouts"][b]["reuse_beyond_header_pooled"]),
            "wins": w, "ties": t, "losses": l_, "sign_p": p,
        })
    s["stable_prefix_share_mean"] = statistics.mean(
        r["stable_prefix_share_mean"] for r in results)
    s["turns_fresh_selection_changed"] = sum(
        r["fresh_selection_changed_turns"] for r in results)
    s["sticky_evictions"] = sum(r["sticky_evictions"] for r in results)
    return s


def verdict(s: dict) -> str:
    """The pre-registered decision rule: does the stable layout beat sorting?"""
    best = max(("stable", "stable_sticky"),
               key=lambda L: s["layouts"][L]["reuse_beyond_header_pooled"])
    cmp = next(c for c in s["comparisons"] if c["a"] == best and c["b"] == "path_sorted")
    gain = cmp["pooled_diff"]
    if cmp["sign_p"] < 0.05 and gain >= 0.05:
        return (f"{best} beats path_sorted by {gain * 100:.1f} points of reusable "
                f"context (sign test p={cmp['sign_p']:.2g}). Worth a timing run.")
    return (f"{best} does not clearly beat path_sorted ({gain * 100:+.1f} points, "
            f"sign test p={cmp['sign_p']:.2g}). Ship the simpler sorted layout.")


def write_report(s: dict, results: List[dict], path: str) -> None:
    est = "" if s["exact_tokens"] else f" (chars; ≈ /{CHARS_PER_TOKEN_EST} for tokens)"
    lines = [
        "# Prefix reuse across replayed patch iterations",
        "",
        f"- Tokenizer: **{s['tokenizer']}**; KV block: {s['block_size']} units{est}",
        f"- Sessions: {s['sessions']}, turns measured (t ≥ 1): {s['turns_measured']}",
        f"- Budget: {s['budget']} tokens, top_k: {s['top_k_per_changed']} per changed symbol",
        f"- stable_sticky relevance window: {s['relevance_mult']:g} × top_k; rendered size"
        " held equal to the stable layout each turn",
        "",
        "| layout | reused (whole prompt) | reused beyond header | recomputed / turn"
        " | prompt size | symbols | fresh coverage |",
        "|---|---|---|---|---|---|---|",
    ]
    for L in LAYOUTS:
        x = s["layouts"][L]
        lines.append(
            f"| {L} | {x['reuse_frac_pooled'] * 100:.1f}% | "
            f"{x['reuse_beyond_header_pooled'] * 100:.1f}% | "
            f"{x['recomputed_per_turn']:,.0f} | {x['prompt_tokens_mean']:,.0f} | "
            f"{x['symbols_mean']:.1f} | {x['fresh_coverage_mean'] * 100:.1f}% |")
    lines += ["", "Paired per-session comparisons (reuse beyond header):", "",
              "| a vs b | pooled diff | median diff | W / T / L | sign test p |",
              "|---|---|---|---|---|"]
    for c in s["comparisons"]:
        lines.append(
            f"| {c['a']} vs {c['b']} | {c['pooled_diff'] * 100:+.1f} pts | "
            f"{c['median_diff'] * 100:+.1f} pts | {c['wins']} / {c['ties']} / "
            f"{c['losses']} | {c['sign_p']:.3g} |")
    lines += [
        "",
        f"Stable-layout prefix share (upper bound for these snippets): "
        f"{s['stable_prefix_share_mean'] * 100:.1f}% of each prompt.",
        f"Turns where the fresh selection changed: "
        f"{s['turns_fresh_selection_changed']} of {s['turns_measured']}. "
        f"Sticky evictions: {s['sticky_evictions']}.",
        "",
        f"**Verdict:** {verdict(s)}",
        "",
        "Per session (reuse beyond header):",
        "",
        "| session | turns | " + " | ".join(LAYOUTS) + " |",
        "|---|---|" + "---|" * len(LAYOUTS),
    ]
    for r in results:
        lines.append(f"| {r['session']} | {r['turns']} | " + " | ".join(
            f"{r['layouts'][L]['reuse_beyond_header_frac'] * 100:.0f}%" for L in LAYOUTS) + " |")
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repos-dir", required=True,
                    help="directory holding clones named click/, flask/, rich/, starlette/")
    ap.add_argument("--repos", nargs="*", default=DEFAULT_REPOS)
    ap.add_argument("--per-repo", type=int, default=5)
    ap.add_argument("--min-hunks", type=int, default=2)
    ap.add_argument("--max-hunks", type=int, default=10)
    ap.add_argument("--budget", type=int, default=8000)
    ap.add_argument("--top-k", type=int, default=20, help="per changed symbol")
    ap.add_argument("--tokenizer", default="chars",
                    help="chars | tekken | hf:<tokenizer.json> | tiktoken:<encoding>")
    ap.add_argument("--relevance-mult", type=float, default=2.0,
                    help="sticky relevance window = mult * top_k (0 = keep a "
                         "pinned symbol only while the fresh selection has it)")
    ap.add_argument("--out", default=os.path.join(HERE, "results"))
    ap.add_argument("--dump-prompts", action="store_true",
                    help="also write prompts.jsonl for vllm_ttft.py")
    args = ap.parse_args()

    tok = load_tokenizer(args.tokenizer)
    tasks = select_tasks(args.repos, args.per_repo, args.min_hunks, args.max_hunks)
    print(f"{len(tasks)} sessions, tokenizer={tok.name}", file=sys.stderr)

    tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", args.tokenizer.split("/")[-1])
    if args.relevance_mult != 2.0:
        tag += f"_rel{args.relevance_mult:g}"
    out_dir = os.path.join(args.out, tag)
    os.makedirs(out_dir, exist_ok=True)
    scratch = tempfile.mkdtemp(prefix="dc_cache_layout_")
    dump: Optional[list] = [] if args.dump_prompts else None
    results = []
    try:
        for t in tasks:
            r = run_session(t, args.repos_dir, scratch, tok, args.budget, args.top_k, dump,
                            relevance_mult=args.relevance_mult)
            results.append(r)
            print(f"  {r['session']:<22} turns={r['turns']:<3} " + "  ".join(
                f"{L}={r['layouts'][L]['reuse_beyond_header_frac'] * 100:5.1f}%"
                for L in LAYOUTS), file=sys.stderr)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    s = summarize(results, tok, args.budget, args.top_k, args.relevance_mult)
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump(s, f, indent=2)
    with open(os.path.join(out_dir, "sessions.jsonl"), "w") as f:
        for r in results:
            f.write(json.dumps(r) + "\n")
    if dump is not None:
        with open(os.path.join(out_dir, "prompts.jsonl"), "w") as f:
            for row in dump:
                f.write(json.dumps(row) + "\n")
    write_report(s, results, os.path.join(out_dir, "REPORT.md"))
    print(open(os.path.join(out_dir, "REPORT.md")).read())


if __name__ == "__main__":
    main()
