#!/usr/bin/env python3
"""
agent_loop.py — Phase 2: do the layouts change speed or solve rate on a
real model and inference engine?

replay.py measures reusable prefix tokens offline. This harness runs a
closed agent loop against an OpenAI-compatible vLLM server, so model
outputs drive the next state:

    for each task x layout (layout order rotated per task):
        reset the server's prefix cache (optional, --reset-cache)
        worktree at the parent + the commit's tests; run tests
        repeat up to --max-turns:
            index.update(touched files); analyze_impact(seeds); compile()
            prompt = system + task + <layout context> + diff + test output
            model reply -> unified diff -> apply -> restore test files -> run tests
            stop when the task's tests pass

Recorded per task x layout: solved (the task's own tests pass, no LLM
judge), turns used, total task time (model + apply + tests), TTFT and
latency per turn, prompt and cached prompt tokens per turn.

Report: per-layout solve rate, turns, task time, TTFT on the first turn
and on later turns, cached-token share; paired against the first layout
listed with exact McNemar on solved and Wilcoxon on task time.

The model sees the same task, seeds, budget and instructions in every arm;
only the context block's layout differs (and, for stable_sticky, which
recently relevant symbols stay pinned).

Validate the harness without a GPU (gold hunks as the "model"; needs each
repo's test dependencies installed):

    python benchmarks/cache_layout/agent_loop.py --backend oracle \\
        --repos-dir benchmark_repos --repos click

Real run:

    VLLM_SERVER_DEV_MODE=1 vllm serve mistralai/Devstral-Small-2507 \\
        --tokenizer-mode mistral --enable-prefix-caching --enable-prompt-tokens-details
    python benchmarks/cache_layout/agent_loop.py --backend vllm \\
        --base-url http://localhost:8000 --model mistralai/Devstral-Small-2507 \\
        --repos-dir benchmark_repos --reset-cache
"""

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from typing import List, Sequence

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from backend import OracleBackend, VLLMBackend  # noqa: E402
from replay import (  # noqa: E402
    DEFAULT_REPOS,
    SYSTEM_PROMPT,
    Worktree,
    build_layouts,
    code_patches,
    prompt_header,
    prompt_tail,
    select_tasks,
)
from benchmarks.contextbench.stats import mcnemar_exact  # noqa: E402
from benchmarks.downstream.run_eval import APPLY_STRATEGIES, extract_diff  # noqa: E402
from benchmarks.downstream.tasks import _run_tests  # noqa: E402
from benchmarks.significance import wilcoxon_signed_rank  # noqa: E402
from diffcontext.context.stable import StablePrefixSession  # noqa: E402
from diffcontext.pipeline import analyze_impact, index_repository  # noqa: E402
from diffcontext.pipeline import compile as dc_compile  # noqa: E402

LOG_CHARS = 3000


def hunk_patches(task: dict) -> List[str]:
    """The gold patch's code hunks, each as a standalone patch (oracle)."""
    return ["".join(fp.header) + "".join(h)
            for fp in code_patches(task) for h in fp.hunks]


def patch_files(patch: str) -> List[str]:
    files = re.findall(r"^\+\+\+ b/(\S+)", patch, re.MULTILINE)
    files += re.findall(r"^--- a/(\S+)", patch, re.MULTILINE)
    return sorted(set(files))


def apply_patch(wt: Worktree, touched: Sequence[str], patch: str):
    """Apply on top of the current state; on failure, restore that state."""
    saved = wt.diff(touched)
    last = ""
    for name, cmd in APPLY_STRATEGIES:
        try:
            r = subprocess.run(cmd, cwd=wt.path, input=patch,
                               capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            last = f"{name}: timeout"
            r = None
        if r is not None and r.returncode == 0:
            return name, None
        if r is not None:
            last = f"{name}: {(r.stderr or r.stdout).strip()[-200:]}"
        wt.reset_code(touched)
        wt.apply(saved)
    return None, last


def run_tests(wt: Worktree, task: dict) -> tuple:
    wt.overlay(task["commit"], task["test_files"])   # the agent may not edit tests
    try:
        r = _run_tests(wt.path, task["test_files"])
        return r.returncode == 0, (r.stdout + r.stderr)[-LOG_CHARS:]
    except subprocess.TimeoutExpired:
        return False, "test run timed out"


def run_task(task: dict, layout: str, backend, repos_dir: str, scratch: str,
             budget: int, top_k_per: int, max_turns: int, max_out: int) -> dict:
    repo = os.path.join(repos_dir, task["repo"])
    key = f"{task['repo']}-{task['commit'][:8]}-{layout}"
    wt = Worktree(repo, os.path.join(scratch, "wt", key), task["parent"])
    t_task = time.perf_counter()
    try:
        wt.overlay(task["commit"], task["test_files"])
        if isinstance(backend, OracleBackend):
            backend.start_task(hunk_patches(task))
        idx = index_repository(wt.path, cache_dir=os.path.join(scratch, "cache", key))
        seeds = list(task["seed_symbols"]) + list(task.get("added_symbols", []))
        top_k = top_k_per * max(1, len([s for s in seeds if s in idx.symbols]))
        session = StablePrefixSession(idx, max_tokens=budget, top_k=top_k)
        touched = set(task["code_files"])
        header_user = prompt_header(task)[len(SYSTEM_PROMPT):].lstrip("\n")
        cmd = "$ python -m pytest -q " + " ".join(task["test_files"])

        passed, out = run_tests(wt, task)
        logs = f"{cmd}    # run 1\n{out}"
        turns: List[dict] = []
        for k in range(max_turns):
            if passed:
                break
            changed = [s for s in seeds if s in idx.symbols]
            impact = analyze_impact(idx, changed)
            pkg = dc_compile(idx, impact, max_tokens=budget, top_k=top_k)
            ctx = build_layouts(idx, impact, pkg, session, budget)[layout]["text"]
            user = header_user + ctx + prompt_tail(wt.diff(sorted(touched)), logs)

            gen = backend.generate(SYSTEM_PROMPT, user, max_tokens=max_out)
            patch = extract_diff(gen["text"])
            strategy, err = (None, "no diff in reply")
            if patch:
                new_files = patch_files(patch)
                touched |= set(new_files)
                strategy, err = apply_patch(wt, sorted(touched), patch)
                if strategy:
                    idx.update([os.path.join(wt.path, f) for f in new_files])
            passed, out = run_tests(wt, task)
            logs = f"{cmd}    # run {k + 2}\n{out}"
            turns.append({
                "turn": k, "ttft_s": gen["ttft_s"], "latency_s": gen["latency_s"],
                "prompt_tokens": gen["prompt_tokens"], "cached_tokens": gen["cached_tokens"],
                "prompt_chars": len(SYSTEM_PROMPT) + len(user),
                "applied": strategy, "apply_error": err if not strategy else None,
                "passed": passed,
            })
        return {"task": f"{task['repo']}-{task['commit'][:8]}", "layout": layout,
                "solved": passed, "turns": len(turns),
                "task_time_s": time.perf_counter() - t_task, "per_turn": turns}
    finally:
        wt.remove()


def summarize(rows: List[dict], layouts: Sequence[str]) -> str:
    by = {L: {r["task"]: r for r in rows if r["layout"] == L} for L in layouts}
    common = sorted(set.intersection(*(set(v) for v in by.values())))
    lines = [f"# Agent loop: {len(common)} tasks x {len(layouts)} layouts", "",
             "| layout | solved | turns (mean) | task time s (median) | TTFT s turn 0 "
             "(median) | TTFT s later turns (median) | cached share later turns |",
             "|---|---|---|---|---|---|---|"]
    for L in layouts:
        rs = [by[L][t] for t in common]
        first = [r["per_turn"][0]["ttft_s"] for r in rs if r["per_turn"]]
        later = [p for r in rs for p in r["per_turn"][1:]]
        cached = [p for p in later if p["cached_tokens"] is not None and p["prompt_tokens"]]
        share = (sum(p["cached_tokens"] for p in cached) / sum(p["prompt_tokens"] for p in cached)
                 if cached else None)

        def med(xs):
            return f"{statistics.median(xs):.2f}" if xs else "–"

        lines.append(
            f"| {L} | {sum(r['solved'] for r in rs)}/{len(rs)} | "
            f"{statistics.mean(r['turns'] for r in rs):.2f} | "
            f"{med([r['task_time_s'] for r in rs])} | {med(first)} | "
            f"{med([p['ttft_s'] for p in later])} | "
            f"{'–' if share is None else f'{share * 100:.1f}%'} |")
    base = layouts[0]
    lines += ["", f"Paired against `{base}`:", "",
              "| layout | solved only here / only base | McNemar p | task time Wilcoxon p |",
              "|---|---|---|---|"]
    for L in layouts[1:]:
        b = sum(1 for t in common if by[L][t]["solved"] and not by[base][t]["solved"])
        c = sum(1 for t in common if by[base][t]["solved"] and not by[L][t]["solved"])
        x = [by[L][t]["task_time_s"] for t in common]
        y = [by[base][t]["task_time_s"] for t in common]
        _, p_time, _ = wilcoxon_signed_rank(x, y) if len(common) > 1 else (0, 1.0, 0)
        lines.append(f"| {L} | {b} / {c} | {mcnemar_exact(b, c):.3g} | {p_time:.3g} |")
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--backend", choices=["vllm", "oracle"], required=True)
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--model", default="mistralai/Devstral-Small-2507")
    ap.add_argument("--api", choices=["chat", "completions"], default="chat")
    ap.add_argument("--repos-dir", required=True)
    ap.add_argument("--repos", nargs="*", default=DEFAULT_REPOS)
    ap.add_argument("--per-repo", type=int, default=5)
    ap.add_argument("--min-hunks", type=int, default=2)
    ap.add_argument("--max-hunks", type=int, default=10)
    ap.add_argument("--layouts", nargs="+", default=["ranked", "path_sorted", "stable_sticky"])
    ap.add_argument("--budget", type=int, default=8000)
    ap.add_argument("--top-k", type=int, default=20)
    ap.add_argument("--max-turns", type=int, default=6)
    ap.add_argument("--max-output-tokens", type=int, default=2048)
    ap.add_argument("--reset-cache", action="store_true",
                    help="POST /reset_prefix_cache before every task x layout run")
    ap.add_argument("--out", default=os.path.join(HERE, "results"))
    args = ap.parse_args()

    backend: object
    if args.backend == "oracle":
        backend = OracleBackend()
        max_turns = max(args.max_turns, args.max_hunks + 1)
    else:
        backend = VLLMBackend(args.base_url, args.model, api=args.api)
        max_turns = args.max_turns

    tasks = select_tasks(args.repos, args.per_repo, args.min_hunks, args.max_hunks)
    out_dir = os.path.join(args.out, f"agent_{args.backend}")
    os.makedirs(out_dir, exist_ok=True)
    runs_path = os.path.join(out_dir, "runs.jsonl")
    scratch = tempfile.mkdtemp(prefix="dc_agent_loop_")
    rows: List[dict] = []
    try:
        with open(runs_path, "w") as f:
            for i, task in enumerate(tasks):
                order = args.layouts[i % len(args.layouts):] + args.layouts[:i % len(args.layouts)]
                for layout in order:
                    if args.reset_cache and not backend.reset_prefix_cache():  # type: ignore[attr-defined]
                        print("warning: prefix cache reset failed (server needs "
                              "VLLM_SERVER_DEV_MODE=1)", file=sys.stderr)
                    row = run_task(task, layout, backend, args.repos_dir, scratch,
                                   args.budget, args.top_k, max_turns, args.max_output_tokens)
                    rows.append(row)
                    f.write(json.dumps(row) + "\n")
                    f.flush()
                    print(f"  {row['task']:<20} {layout:<14} solved={row['solved']} "
                          f"turns={row['turns']} time={row['task_time_s']:.1f}s",
                          file=sys.stderr)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    report = summarize(rows, args.layouts)
    if args.backend == "oracle":
        report = ("> Oracle backend: the \"model\" replays the gold hunks. This "
                  "validates the harness, it is not a result.\n\n" + report)
    with open(os.path.join(out_dir, "REPORT.md"), "w") as f:
        f.write(report)
    print(report)


if __name__ == "__main__":
    main()
