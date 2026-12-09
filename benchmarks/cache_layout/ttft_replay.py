#!/usr/bin/env python3
"""
ttft_replay.py — Replay the exact prompts from replay.py --dump-prompts
against a vLLM server and time prefill per layout.

Unlike agent_loop.py, every layout sees the same trajectories (the gold
hunks), so differences are prefill only: max_tokens=1 makes each request
almost pure prefill, and time to first token is the measured quantity.

For each repeat, for each layout (order rotated per repeat): reset the
prefix cache, then send every session's turns in order. Reported per
layout: median TTFT on turn 0 (cold) and on later turns, total prefill
time on later turns, the server's cached-token share, and prefix-cache
counter deltas from /metrics.

    python benchmarks/cache_layout/replay.py --repos-dir benchmark_repos \\
        --tokenizer tekken --dump-prompts
    VLLM_SERVER_DEV_MODE=1 vllm serve mistralai/Devstral-Small-2507 \\
        --tokenizer-mode mistral --enable-prefix-caching --enable-prompt-tokens-details
    python benchmarks/cache_layout/ttft_replay.py \\
        benchmarks/cache_layout/results/tekken/prompts.jsonl \\
        --model mistralai/Devstral-Small-2507
"""

import argparse
import json
import os
import statistics
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from backend import VLLMBackend  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("prompts", help="prompts.jsonl from replay.py --dump-prompts")
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--model", required=True)
    ap.add_argument("--api", choices=["completions", "chat"], default="completions",
                    help="completions (default) sends the measured prompt verbatim; "
                         "chat splits it into system (header) and user messages")
    ap.add_argument("--layouts", nargs="+",
                    default=["ranked", "path_sorted", "stable", "stable_sticky"])
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    by_layout: dict = defaultdict(lambda: defaultdict(dict))
    for line in open(args.prompts):
        r = json.loads(line)
        by_layout[r["layout"]][r["session"]][r["turn"]] = r

    be = VLLMBackend(args.base_url, args.model, api=args.api)
    results = []
    for rep in range(args.repeats):
        k = rep % len(args.layouts)
        for layout in args.layouts[k:] + args.layouts[:k]:
            if not be.reset_prefix_cache():
                print("warning: prefix cache reset failed; this layout may hit an "
                      "earlier layout's cache (start vLLM with VLLM_SERVER_DEV_MODE=1)",
                      file=sys.stderr)
            before = be.prefix_cache_counters()
            for sess, turns in sorted(by_layout[layout].items()):
                for t in sorted(turns):
                    r = turns[t]
                    if args.api == "chat":
                        h = r["header_chars"]
                        res = be.generate(r["prompt"][:h], r["prompt"][h:], max_tokens=1)
                    else:
                        res = be.generate_raw(r["prompt"], max_tokens=1)
                    res.pop("text", None)
                    results.append({"repeat": rep, "layout": layout,
                                    "session": sess, "turn": t, **res})
            after = be.prefix_cache_counters()
            delta = {m: after[m] - before.get(m, 0.0) for m in after}
            print(f"repeat {rep} {layout}: prefix-cache counter deltas {delta}",
                  file=sys.stderr)

    lines = ["| layout | TTFT turn 0 (median s) | TTFT later turns (median s) | "
             "prefill time later turns (s per repeat) | cached share later turns |",
             "|---|---|---|---|---|"]
    for layout in args.layouts:
        rs = [r for r in results if r["layout"] == layout]
        first = [r["ttft_s"] for r in rs if r["turn"] == 0]
        later = [r for r in rs if r["turn"] > 0]
        cached = [r for r in later if r["cached_tokens"] is not None and r["prompt_tokens"]]
        share = (sum(r["cached_tokens"] for r in cached)
                 / sum(r["prompt_tokens"] for r in cached)) if cached else None
        lines.append(
            f"| {layout} | {statistics.median(first):.3f} | "
            f"{statistics.median(r['ttft_s'] for r in later):.3f} | "
            f"{sum(r['ttft_s'] for r in later) / args.repeats:.1f} | "
            f"{'–' if share is None else f'{share * 100:.1f}%'} |")
    report = "\n".join(lines) + "\n"
    print(report)
    out = args.out or os.path.join(os.path.dirname(os.path.abspath(args.prompts)), "TTFT.md")
    with open(out, "w") as f:
        f.write(report)
    with open(os.path.splitext(out)[0] + ".jsonl", "w") as f:
        for r in results:
            f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    main()
