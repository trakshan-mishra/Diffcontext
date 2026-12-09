"""
cli/main.py — DiffContext command-line interface.

Usage:
    diffcontext index .
    diffcontext impact auth.py:validate_jwt
    diffcontext diff HEAD~1
    diffcontext compile --changed ./api.py:get_user
    diffcontext blast --ref HEAD~1          # visual blast radius
    diffcontext blast --ref HEAD~1 --verify # with proof chains
    diffcontext verify --ref HEAD~1                    # sufficiency report
    diffcontext verify --cases cases.json              # user test cases
    diffcontext verify --from-history 30 --calibrate   # score vs measured recall
"""

import argparse
import json
import logging
import os
import sys
import time

from ..pipeline import index_repository, analyze_impact, compile, warn_unknown_symbols
from ..diff.git_diff import find_changed_symbols
from ..impact.visualizer import render_blast_radius, render_verification
from .. import __version__ as DC_VERSION


def main():
    # Make sure warnings from anywhere in the pipeline (broken files,
    # invalid encoding, unknown --changed symbols) are actually visible.
    # Without this, they depend on logging's lastResort fallback, which is
    # unreliable -- some warnings showed up by accident, others silently
    # didn't, depending on subtle propagation/level details.
    logging.basicConfig(level=logging.WARNING, format="%(message)s", stream=sys.stderr)

    parser = argparse.ArgumentParser(
        prog="diffcontext",
        description="Static-analysis-powered repository context compiler for LLMs",
    )
    parser.add_argument("--version", action="version", version=f"diffcontext {DC_VERSION}")
    sub = parser.add_subparsers(dest="command", help="Available commands")

    # --- index ---
    p_index = sub.add_parser("index", help="Index a repository")
    p_index.add_argument("repo", default=".", nargs="?", help="Path to repository")
    p_index.add_argument(
        "--include", nargs="*", default=[], metavar="DIR",
        help="Directory names to index despite the default exclusions "
             "(tests/, benchmarks/, docs/, ...). Useful when a change "
             "spans an excluded dir; .gitignore still applies.",
    )
    p_index.add_argument(
        "--cache-dir", default=None, metavar="DIR",
        help="Cache database location (default: repo/.diffcontext_cache.db, "
             "falls back to XDG cache or :memory: on read-only repos). "
             "Also settable via DIFFCONTEXT_CACHE_DIR env var.",
    )

    # --- impact ---
    p_impact = sub.add_parser("impact", help="Analyze impact of a symbol change")
    p_impact.add_argument("symbols", nargs="+", help="Changed symbol IDs (e.g. ./auth.py:validate_jwt)")
    p_impact.add_argument("--repo", default=".", help="Repository path")
    p_impact.add_argument(
        "--include", nargs="*", default=[], metavar="DIR",
        help="Directory names to index despite default exclusions (tests/, "
             "benchmarks/, docs/, ...). .gitignore still applies.",
    )
    p_impact.add_argument("--depth", type=int, default=2, help="Max dependency depth")
    p_impact.add_argument("--tree", action="store_true", help="Show visual blast radius tree")
    p_impact.add_argument("--verify", action="store_true", help="Show proof chains for each edge")

    # --- diff ---
    p_diff = sub.add_parser("diff", help="Find changed symbols from git diff")
    p_diff.add_argument("ref", default="HEAD~1", nargs="?", help="Git ref to compare against")
    p_diff.add_argument("--repo", default=".", help="Repository path")
    p_diff.add_argument(
        "--include", nargs="*", default=[], metavar="DIR",
        help="Directory names to index despite default exclusions (tests/, "
             "benchmarks/, docs/, ...). .gitignore still applies.",
    )
    p_diff.add_argument(
        "--committed-only", action="store_true",
        help="Compare two commits only (ref vs HEAD); ignores uncommitted working-tree changes",
    )

    # --- compile ---
    p_compile = sub.add_parser("compile", help="Build LLM context for changes")
    p_compile.add_argument("--changed", nargs="+", help="Changed symbol IDs")
    p_compile.add_argument("--ref", default=None, help="Git ref (auto-detect changes)")
    p_compile.add_argument("--repo", default=".", help="Repository path")
    p_compile.add_argument(
        "--cache-dir", default=None, metavar="DIR",
        help="Cache database location (default: repo/.diffcontext_cache.db, "
             "falls back to XDG cache or :memory: on read-only repos). "
             "Also settable via DIFFCONTEXT_CACHE_DIR env var.",
    )
    p_compile.add_argument(
        "--include", nargs="*", default=[], metavar="DIR",
        help="Directory names to index despite default exclusions (tests/, "
             "benchmarks/, docs/, ...). When a --ref change spans an excluded "
             "dir, re-run with --include <dir> so its symbols are resolved. "
             ".gitignore still applies.",
    )
    p_compile.add_argument("--depth", type=int, default=2, help="Max dependency depth")
    p_compile.add_argument("--max-tokens", type=int, default=10000, help="Token budget")
    p_compile.add_argument(
        "--top-k", type=int, default=20,
        help="Max context symbols per changed symbol (benchmarked sweet spot: 20; 0 = unlimited)",
    )
    p_compile.add_argument(
        "--graph-only", action="store_true",
        help="Disable the hybrid (graph+BM25+same-file) blend and rank by call graph alone",
    )
    p_compile.add_argument(
        "--cutoff", choices=["topk", "gap"], default="topk",
        help=(
            "Selection policy. 'gap' cuts at the largest relative score drop "
            "— measured ~4x the precision of top-20 at 6-9 symbols, costing "
            "~30%% relative recall (benchmarks/RIGOR_REPORT_2026-07.md #7). "
            "Use for token-priced callers; default 'topk' stays recall-first."
        ),
    )
    p_compile.add_argument(
        "--with-history", action="store_true",
        help="Blend git co-change history as a fourth signal (mines git log once; "
             "reaches related files with no call or lexical connection)",
    )
    p_compile.add_argument("--notes", type=str, default=None, help="Developer notes to prepend to the context output")
    p_compile.add_argument(
        "--query-text", type=str, default=None,
        help="Bug report or issue text. Biases retrieval toward symbols "
             "semantically related to the described problem — the one "
             "signal the graph alone can't provide.",
    )
    p_compile.add_argument(
        "--meta", choices=["full", "compact", "off"], default="full",
        help=(
            "Disclosure-header level. 'full' (default): counts, architecture "
            "snapshot, dropped manifest, graph confidence, warnings. 'compact': "
            "counts + dropped top-3 + warnings only (~60%% smaller). 'off': no "
            "meta-header, just code sections. The pass@1 effect of meta level "
            "is UNMEASURED."
        ),
    )
    p_compile.add_argument(
        "--layout", choices=["ranked", "stable"], default="ranked",
        help=(
            "'ranked' (default): meta header, then symbols by score. 'stable': "
            "the same symbols laid out for inference-engine prefix caching — "
            "unchanged code first in path order, changed code and meta last. "
            "Saves prefill when an agent rebuilds the prompt each iteration; "
            "does not change what is selected."
        ),
    )
    p_compile.add_argument("--json", action="store_true", help="Output as JSON")

    # --- blast (NEW: visual blast radius) ---
    p_blast = sub.add_parser("blast", help="Visual blast radius analysis")
    p_blast.add_argument("--changed", nargs="+", help="Changed symbol IDs (manual)")
    p_blast.add_argument("--ref", default=None, help="Git ref (auto-detect changes)")
    p_blast.add_argument("--repo", default=".", help="Repository path")
    p_blast.add_argument(
        "--include", nargs="*", default=[], metavar="DIR",
        help="Directory names to index despite default exclusions (tests/, "
             "benchmarks/, docs/, ...). .gitignore still applies.",
    )
    p_blast.add_argument("--depth", type=int, default=3, help="Max traversal depth for tree")
    p_blast.add_argument("--verify", action="store_true", help="Show proof chains for each edge")
    p_blast.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    p_blast.add_argument(
        "--committed-only", action="store_true",
        help="Compare two commits only (ref vs HEAD); ignores uncommitted working-tree changes",
    )

    # --- verify (sufficiency + test cases + calibration) ---
    p_verify = sub.add_parser(
        "verify",
        help="Score context sufficiency; run user test cases; calibrate the score",
    )
    p_verify.add_argument("--changed", nargs="+", help="Changed symbol IDs")
    p_verify.add_argument("--ref", default=None, help="Git ref (auto-detect changes)")
    p_verify.add_argument("--repo", default=".", help="Repository path")
    p_verify.add_argument(
        "--include", nargs="*", default=[], metavar="DIR",
        help="Directory names to index despite default exclusions (tests/, "
             "benchmarks/, docs/, ...). .gitignore still applies.",
    )
    p_verify.add_argument("--depth", type=int, default=2, help="Max dependency depth")
    p_verify.add_argument("--max-tokens", type=int, default=10000, help="Token budget (0 = unlimited)")
    p_verify.add_argument(
        "--top-k", type=int, default=20,
        help="Max context symbols per changed symbol (0 = unlimited)",
    )
    p_verify.add_argument(
        "--cutoff", choices=["topk", "gap"], default="topk",
        help=(
            "Selection policy to verify under (see `compile --cutoff`). Run "
            "--from-history once with each to measure the recall/precision "
            "tradeoff on YOUR repo before adopting 'gap'."
        ),
    )
    p_verify.add_argument(
        "--cases", default=None, metavar="FILE",
        help="Run test cases from a JSON/YAML file (see docs/VERIFY.md for format)",
    )
    p_verify.add_argument(
        "--from-history", type=int, default=None, metavar="N",
        help="Auto-generate up to N test cases from git co-change history",
    )
    p_verify.add_argument(
        "--out", default=None, metavar="FILE",
        help="With --from-history: write generated cases to FILE instead of running them",
    )
    p_verify.add_argument(
        "--save-calibration", action="store_true",
        help=(
            "With --calibrate: persist the score buckets and fitted recall "
            "predictor to .diffcontext-calibration.json so later `verify` "
            "runs report calibrated confidence instead of a bare score"
        ),
    )
    p_verify.add_argument(
        "--calibrate", action="store_true",
        help="With --cases/--from-history: report how the structural score tracks measured recall",
    )
    p_verify.add_argument("--json", action="store_true", help="Output as JSON")

    args = parser.parse_args()

    if args.command is None:
        parser.print_help()
        sys.exit(1)

    if args.command == "index":
        _cmd_index(args)
    elif args.command == "impact":
        _cmd_impact(args)
    elif args.command == "diff":
        _cmd_diff(args)
    elif args.command == "compile":
        _cmd_compile(args)
    elif args.command == "blast":
        _cmd_blast(args)
    elif args.command == "verify":
        _cmd_verify(args)


def _print_index_scope(repo, indexed_files, include):
    """One-line index-scope summary: which top-level dirs were indexed and
    which were skipped by default (EXCLUDED_DIRS, minus any --include).

    Printed after `diffcontext index` so the scoping that drives later
    "was not found in the index" warnings is visible up front, not buried
    in 14 warnings on the next command. Only source-like exclusions are
    reported — tests/, benchmarks/, docs/ are where a real commit spans an
    excluded dir and produces the warning; .git/, venv/, .pytest_cache/
    never contain changed source and would be noise here. Stays quiet when
    nothing source-like was skipped (a flat repo, or all --include'd)."""
    # The subset of EXCLUDED_DIRS that commonly hold the user's own source
    # and are the ones a commit can span — the rest are caches/venvs where
    # "not found in the index" never fires for a real change.
    SOURCE_LIKE_EXCLUDED = {
        "tests", "test", "benchmarks", "docs", "examples",
        "experimental", "datasets",
    }
    repo_abs = os.path.abspath(repo)
    if not os.path.isdir(repo_abs):
        return
    indexed_dirs = set()
    for f in indexed_files:
        try:
            rel = os.path.relpath(f, repo_abs)
        except ValueError:
            continue
        parts = rel.replace(os.sep, "/").split("/")
        if len(parts) > 1 and parts[0] not in (".", ".."):
            indexed_dirs.add(parts[0])
    skipped = sorted(
        name for name in os.listdir(repo_abs)
        if os.path.isdir(os.path.join(repo_abs, name))
        and name in SOURCE_LIKE_EXCLUDED and name not in include
    )
    if skipped:
        print(f"Scope   : {len(indexed_files)} files in "
              f"{', '.join(sorted(indexed_dirs)) or '(root)'}; "
              f"skipped by default: {', '.join(skipped)} "
              f"(re-run with --include <dir> to index them)")


def _cmd_index(args):
    """Index repository: show stats."""
    t0 = time.perf_counter()
    include = set(args.include or [])
    idx = index_repository(args.repo, include=include, cache_dir=args.cache_dir)
    elapsed = (time.perf_counter() - t0) * 1000

    print(f"Symbols : {len(idx.symbols)}")
    print(f"Edges   : {idx.total_edges}")
    print(f"Time    : {elapsed:.0f}ms")

    # Show top-level breakdown
    files = set()
    for sym in idx.symbols.values():
        files.add(sym.file)
    print(f"Files   : {len(files)}")

    if idx.broken_files:
        print(f"Broken  : {len(idx.broken_files)} file(s) failed to parse (see warnings above)")

    # Index-scope summary: which top-level dirs were indexed and which were
    # skipped by default. The scoping is the single biggest practical gotcha
    # (a commit spanning benchmarks/ produces 14 "not found in the index"
    # warnings and omits the changed file) — surfacing it here, right after
    # indexing, tells the user *why* a later --ref compile may miss symbols
    # before they see the wall of warnings.
    _print_index_scope(args.repo, files, include)


def _cmd_impact(args):
    """Analyze impact of specific symbol changes."""
    idx = index_repository(args.repo, include=set(args.include or []))
    impact = analyze_impact(idx, args.symbols, max_depth=args.depth)

    if getattr(args, 'tree', False) or getattr(args, 'verify', False):
        # Visual tree mode
        output = render_blast_radius(
            idx.graph, args.symbols, idx.symbols,
            max_depth=args.depth,
            show_proof=getattr(args, 'verify', False),
            repo_path=os.path.abspath(args.repo),
        )
        print(output)

        if getattr(args, 'verify', False):
            verification = render_verification(
                idx.graph, args.symbols, idx.symbols,
            )
            print(verification)
    else:
        # Original text mode
        print(f"\nChanged: {impact.changed}")
        print(f"\nBlast radius ({len(impact.blast_radius)}):")
        for sym in impact.blast_radius[:20]:
            score = impact.scores.get(sym, 0)
            print(f"  {sym} (score: {score:.0f})")

        print(f"\nTotal impacted: {len(impact.all_relevant)}")


def _print_broken_files(idx, broken_patches):
    """Shared helper: print patch text for any files that failed to parse."""
    if not idx.broken_files:
        return

    print(f"\n⚠ {len(idx.broken_files)} file(s) failed to parse and could not be fully analyzed:")
    for f in idx.broken_files:
        print(f"\n--- {f} ---")
        patch = broken_patches.get(f)
        if patch:
            print(patch.rstrip("\n"))
        else:
            print("  (no patch text available -- file may be new/untracked)")


def _cmd_diff(args):
    """Find changed symbols from git diff."""
    idx = index_repository(args.repo, include=set(args.include or []))

    against = "HEAD" if args.committed_only else None
    broken_patches = {}
    changed = find_changed_symbols(
        args.repo, idx.symbols, ref=args.ref, against=against,
        broken_files=idx.broken_files,
        broken_file_patches=broken_patches,
        known_broken_files=idx.broken_files,
    )

    if not changed:
        print("No changed symbols found.")
        _print_broken_files(idx, broken_patches)
        return

    print(f"Changed symbols ({len(changed)}):")
    for sym_id in changed:
        print(f"  {sym_id}")

    _print_broken_files(idx, broken_patches)


def _cmd_compile(args):
    """Build full context package."""
    idx = index_repository(
        args.repo, include=set(args.include or []),
        cache_dir=getattr(args, "cache_dir", None),
    )

    # Determine changed symbols
    if args.changed:
        changed = args.changed
    elif args.ref:
        changed = find_changed_symbols(
            args.repo, idx.symbols, ref=args.ref,
            broken_files=idx.broken_files,
            known_broken_files=idx.broken_files,
        )
    else:
        print("Error: provide --changed or --ref", file=sys.stderr)
        sys.exit(1)

    if not changed:
        print("No changes detected.")
        return

    history = None
    if getattr(args, "with_history", False):
        from ..history import CoChangeIndex
        history = CoChangeIndex(args.repo)

    # Untuned default; not derived from any sweep. The query_weight controls
    # how much the problem-description signal moves candidates relative to
    # the graph + BM25 + same-file blend. 0.3 is a guess that "matters but
    # doesn't dominate" — it has NOT been benchmarked or optimized. Do not
    # cite this as a measured value; tune it with evidence when data exists.
    query_weight = 0.3 if args.query_text else 0.0
    impact = analyze_impact(
        idx, changed, max_depth=args.depth, hybrid=not args.graph_only,
        history=history,
        query_text=args.query_text, query_weight=query_weight,
    )
    max_tokens = args.max_tokens if args.max_tokens > 0 else None
    top_k = args.top_k * len(changed) if args.top_k > 0 else None
    cutoff = args.cutoff if args.cutoff != "topk" else None
    ctx = compile(idx, impact, max_tokens=max_tokens, notes=args.notes,
                  top_k=top_k, cutoff=cutoff, meta=args.meta,
                  layout=getattr(args, "layout", "ranked"))

    if args.json:
        # Existing keys are kept for backwards compatibility. Added for
        # agent integration (USAGE.md advertises --json as "machine-readable,
        # for scripts and agents"): `included_symbols` and `dropped_symbols`
        # expose WHICH symbols were selected / cut, with scores and tokens,
        # so a calling agent can inspect or filter the selection instead of
        # having to parse the rendered `context` text.
        included_symbols = [
            {
                "id": item.symbol_id,
                "role": item.role,
                "score": round(item.score, 2),
                "tokens": item.token_estimate,
            }
            for item in ctx.items
        ]
        dropped_symbols = [
            {
                "id": sid,
                "score": round(impact.scores.get(sid, 0.0), 2),
            }
            for sid in ctx.dropped_symbols
        ]
        result = {
            "symbol_count": ctx.symbol_count,
            "token_estimate": ctx.token_estimate,
            "total_repo_tokens": ctx.total_repo_tokens,
            "reduction_pct": round(ctx.reduction_pct, 2),
            "context": ctx.text,
            "included_symbols": included_symbols,
            "dropped_symbols": dropped_symbols,
        }
        if ctx.prefix_chars is not None:
            result["prefix_chars"] = ctx.prefix_chars
        print(json.dumps(result, indent=2))
    else:
        print(ctx.text)
        print("\n--- Stats ---")
        print(f"Symbols  : {ctx.symbol_count}")
        print(f"Tokens   : {ctx.token_estimate:,} / {ctx.total_repo_tokens:,}")
        print(f"Reduction: {ctx.reduction_pct:.1f}%")


def _cmd_blast(args):
    """Visual blast radius analysis."""
    t0 = time.perf_counter()
    idx = index_repository(args.repo, include=set(args.include or []))
    index_ms = (time.perf_counter() - t0) * 1000

    against = "HEAD" if getattr(args, "committed_only", False) else None
    broken_patches = {}

    # Determine changed symbols
    if args.changed:
        changed = args.changed
    elif args.ref:
        changed = find_changed_symbols(
            args.repo, idx.symbols, ref=args.ref, against=against,
            broken_files=idx.broken_files, broken_file_patches=broken_patches,
            known_broken_files=idx.broken_files,
        )
    else:
        # Default: compare against HEAD~1
        changed = find_changed_symbols(
            args.repo, idx.symbols, ref="HEAD~1", against=against,
            broken_files=idx.broken_files, broken_file_patches=broken_patches,
            known_broken_files=idx.broken_files,
        )

    if not changed:
        print("No changed symbols detected.")
        print("  Tip: make a Python change and commit it, or use --changed <symbol_id>")
        print(f"  Available symbols: {len(idx.symbols)} (use 'diffcontext index' to see stats)")
        _print_broken_files(idx, broken_patches)
        return

    # blast renders directly from idx.graph and never calls analyze_impact,
    # so it needs its own unknown-symbol check (typo'd --changed, renamed/
    # deleted symbol) -- otherwise a typo silently renders as "0 impact"
    # indistinguishable from a real, genuinely-isolated symbol.
    warn_unknown_symbols(idx, changed)

    # Strip ANSI if --no-color
    if args.no_color:
        from ..impact import visualizer
        visualizer._C.RED = ""
        visualizer._C.YELLOW = ""
        visualizer._C.GREEN = ""
        visualizer._C.CYAN = ""
        visualizer._C.MAGENTA = ""
        visualizer._C.BLUE = ""
        visualizer._C.DIM = ""
        visualizer._C.BOLD = ""
        visualizer._C.RESET = ""
        visualizer._C.WHITE = ""

    # Render visual blast radius
    output = render_blast_radius(
        idx.graph, changed, idx.symbols,
        max_depth=args.depth,
        show_proof=args.verify,
        repo_path=os.path.abspath(args.repo),
    )
    print(output)

    # If --verify, also show detailed proof chains
    if args.verify:
        verification = render_verification(
            idx.graph, changed, idx.symbols,
        )
        print(verification)

    _print_broken_files(idx, broken_patches)

    # Timing footer
    total_ms = (time.perf_counter() - t0) * 1000
    print(f"  Indexed {len(idx.symbols)} symbols in {index_ms:.0f}ms")
    print(f"  Total analysis time: {total_ms:.0f}ms")
    print()


def _cmd_verify(args):
    """Sufficiency report, user test cases, and calibration."""
    from ..verify import (
        analyze_sufficiency, load_cases, save_cases, run_cases,
        cases_from_history, calibrate, render_results, render_calibration,
        CaseFormatError, CALIBRATION_FILENAME,
        predict_recall, save_calibration, load_calibration,
    )

    # ── Mode 1/2: test cases (from file or from git history) ─────────────
    if args.cases or args.from_history is not None:
        if args.cases:
            try:
                cases = load_cases(args.cases)
            except (CaseFormatError, OSError) as e:
                print(f"Error: {e}", file=sys.stderr)
                sys.exit(1)
        else:
            skipped = []
            cases = cases_from_history(
                args.repo, max_cases=args.from_history, skipped_out=skipped,
            )
            if skipped:
                print(
                    f"Skipped {len(skipped)} mechanical-refactor commit(s) "
                    f"(e.g. {skipped[0].commit_hash}: {skipped[0].reason}). "
                    "The published benchmark excludes these too — see "
                    "docs/BENCHMARKS.md."
                )
            if not cases:
                print(
                    "No co-change cases found in git history. Need commits that "
                    "modify 2+ functions (non-test .py files).",
                    file=sys.stderr,
                )
                sys.exit(1)
            if args.out:
                save_cases(cases, args.out)
                print(f"Wrote {len(cases)} case(s) to {args.out}")
                print("Edit them (they're noisy — commits touch unrelated code too),")
                print(f"then run: diffcontext verify --cases {args.out} --calibrate")
                return

        cutoff = args.cutoff if args.cutoff != "topk" else None
        results = run_cases(args.repo, cases, cutoff=cutoff)

        cal = calibrate(results) if args.calibrate else None
        if cal is not None and args.save_calibration:
            cal_path = os.path.join(os.path.abspath(args.repo), CALIBRATION_FILENAME)
            save_calibration(cal, cal_path)

        if args.json:
            payload = {"results": [r.to_dict() for r in results]}
            if cal is not None:
                payload["calibration"] = cal.to_dict()
            print(json.dumps(payload, indent=2))
        else:
            print(render_results(results))
            if cal is not None:
                print()
                print(render_calibration(cal))
                if args.save_calibration and cal.model is not None:
                    print(f"\nSaved calibration to {CALIBRATION_FILENAME} — "
                          f"`diffcontext verify` now reports calibrated confidence.")
                elif args.save_calibration:
                    print(f"\nSaved score buckets to {CALIBRATION_FILENAME} "
                          f"(no recall predictor: not enough cases or a "
                          f"degenerate fit).")

        sys.exit(0 if all(r.passed for r in results) else 1)

    # ── Mode 3: single sufficiency report for a change ────────────────────
    idx = index_repository(args.repo, include=set(args.include or []))

    if args.changed:
        changed = args.changed
    elif args.ref:
        changed = find_changed_symbols(
            args.repo, idx.symbols, ref=args.ref,
            broken_files=idx.broken_files,
            known_broken_files=idx.broken_files,
        )
    else:
        print("Error: provide --changed, --ref, --cases, or --from-history", file=sys.stderr)
        sys.exit(1)

    if not changed:
        print("No changes detected.")
        return

    warn_unknown_symbols(idx, changed)
    impact = analyze_impact(idx, changed, max_depth=args.depth)
    max_tokens = args.max_tokens if args.max_tokens > 0 else None
    top_k = args.top_k * len(changed) if args.top_k > 0 else None
    cutoff = args.cutoff if args.cutoff != "topk" else None
    ctx = compile(idx, impact, max_tokens=max_tokens, top_k=top_k, cutoff=cutoff)

    report = analyze_sufficiency(idx, impact, ctx)

    # Apply a saved per-repo calibration, if one exists: the structural
    # score alone is a ranking signal, not a probability (measured in
    # benchmarks/calibration_at_scale.py); the fitted mapping is what turns
    # it into disclosed confidence.
    cal_data = load_calibration(
        os.path.join(os.path.abspath(args.repo), CALIBRATION_FILENAME))
    predicted = None
    if cal_data and cal_data.get("model"):
        predicted = predict_recall(cal_data["model"], report,
                                   len(ctx.items), ctx.token_estimate)
        report.calibrated = True

    if args.json:
        payload = report.to_dict()
        if predicted is not None:
            payload["calibrated_recall_estimate"] = round(predicted, 3)
            payload["calibration_n_cases"] = cal_data["model"]["n_cases"]
        print(json.dumps(payload, indent=2))
    else:
        print(report.render())
        if predicted is not None:
            print(f"\nCalibrated recall estimate: {predicted * 100:.0f}% "
                  f"(fit on {cal_data['model']['n_cases']} of this repo's own "
                  f"history cases — see {CALIBRATION_FILENAME})")

    # Exit code mirrors the verdict so CI can gate on it.
    sys.exit(0 if report.verdict == "SUFFICIENT" else 1)


if __name__ == "__main__":
    main()


def cli_main():
    """
    Entry point for the `diffcontext` console script.

    Wraps main() to handle BrokenPipeError gracefully -- this happens
    whenever stdout is piped into something that closes early (a missing
    command, `head`, a reader that exits before reading everything). Without
    this, piping `diffcontext compile | some-missing-tool` prints a full
    Python traceback even though nothing is actually wrong.
    """
    try:
        sys.exit(main())
    except BrokenPipeError:
        # Redirect remaining stdout to devnull so the interpreter's own
        # shutdown-time flush doesn't also raise BrokenPipeError.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        sys.exit(1)