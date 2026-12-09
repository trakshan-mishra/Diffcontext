# Cache-aware DiffContext: how much prefill do patch iterations repeat?

A coding agent edits a function, runs the tests, reads the failure and tries
again. The patch and the logs change every iteration; most of the
surrounding code does not. If the agent rebuilds its prompt each iteration
(as a DiffContext loop does: `index.update()` → `analyze_impact()` →
`compile()`), an inference engine with automatic prefix caching (vLLM APC,
SGLang) can skip prefill for the longest token prefix the new prompt shares
with an earlier one.

This directory measures how much of that prefix the context layout makes
reusable, and ships the layout that does best.

**What this saves and what it doesn't.** Prefix reuse saves prefill compute
and time to first token. It does not touch decoding, and by itself it does
not make the model better at fixing bugs. The aim is to cut repeated work
without making the agent worse.

If your agent appends to one growing conversation instead of rebuilding the
prompt, the conversation prefix is already reused and this does not apply.
It is for loops that re-render a fresh, bounded context each iteration.

## Result (offline, 20 replayed sessions, 84 measured turns)

Share of each prompt's DiffContext part (everything after the shared
system + task header) that is a reusable cached prefix, pooled over all
turns after the first. Character-level proxy tokenizer (see
[Caveats](#caveats)); rendered size held equal for the last two rows.

| layout | reusable (beyond header) | recomputed per turn | fresh coverage |
|---|---|---|---|
| `ranked` (as shipped) | 20.5% | ≈ 6,400 tokens | 100% |
| `ranked_clean` (volatile fields moved to the tail) | 27.7% | ≈ 4,200 | 100% |
| `path_sorted` (simple sorting baseline) | 31.3% | ≈ 4,000 | 100% |
| `stable` (path order, changed code last) | 37.7% | ≈ 3,600 | 100% |
| `stable_sticky`, relevance window 0 | 43.3% | ≈ 3,300 | **100%** |
| `stable_sticky`, relevance window 2 × top_k (default) | **51.4%** | ≈ 2,800 | 96.1% |

Paired per session (sign test over 20 sessions):

| comparison | pooled gain | sessions better / tied / worse | p |
|---|---|---|---|
| `stable` vs `path_sorted` | +6.3 pts | 17 / 0 / 3 | 0.003 |
| `stable_sticky` (window 0) vs `path_sorted` | +11.9 pts | 19 / 0 / 1 | 4e-5 |
| `stable_sticky` (window 0) vs `stable` | +5.6 pts | 11 / 9 / 0 | 0.001 |
| `stable_sticky` (default) vs `path_sorted` | +20.1 pts | 19 / 0 / 1 | 4e-5 |
| `path_sorted` vs `ranked_clean` | +3.7 pts | 9 / 1 / 10 | 1.0 |

What the numbers say:

1. **The shipped layout is cache-hostile.** It puts the most volatile bytes
   first: a meta header with token counts and the dropped list, then the
   code being edited, with a score printed in every block. Moving those to
   the tail is the first win (`ranked_clean`, +7.2 pts).
2. **Sorting alone does little.** `path_sorted` vs `ranked_clean` is a coin
   flip (9 / 1 / 10). Sorting puts the edited function in the middle of the
   prefix, and everything after it is lost on every turn.
3. **Moving the changed code out of the prefix beats sorting** (`stable`,
   +6.3 pts, 17 of 20 sessions).
4. **Keeping the prefix stable across turns is the largest gain.** The
   fresh selection changed in 43 of 84 turns. A sorted layout inserts a new
   symbol in sorted position, which invalidates everything after the
   insertion. `StablePrefixSession` appends it instead. With the relevance
   window at 0 it shows *exactly* the fresh selection (100% coverage, same
   rendered size as `stable`), so its +11.9 pts over sorting is layout
   alone. Widening the window lets it keep recently relevant symbols the
   ranking just dropped below the cut: +20.1 pts, at 96.1% overlap with the
   fresh selection.

The pre-registered rule was "if the stable layout doesn't beat simple
sorting, ship sorting". It beats it: 19 of 20 sessions, at equal rendered
size, with no change to which snippets are shown (window 0).

Window sweep (`--relevance-mult`):

| window | reusable | fresh coverage | sticky evictions |
|---|---|---|---|
| 0 | 43.3% | 100.0% | 93 |
| 0.5 × top_k | 45.9% | 98.2% | 78 |
| 1 × top_k | 48.3% | 96.8% | 65 |
| 2 × top_k | 51.4% | 96.1% | 60 |

Full tables, per session: [results/chars/REPORT.md](results/chars/REPORT.md)
(and `results/chars_rel*/` for the sweep).

## Method

**Sessions.** Built from the validated downstream tasks
([`../downstream/tasks`](../downstream/tasks)): real commits whose tests fail
at the parent and pass at the commit. Selection rule, fixed before running:
the first 5 tasks per repo, in file order, with 2–10 code hunks, from click,
flask, rich and starlette (requests has no multi-hunk task). Each session
replays the gold patch one hunk per turn in a git worktree at the parent:

    turn 0   parent code, failing test output
    turn k   first k hunks applied (the agent's k-th edit)
    turn H   all hunks applied, tests pass (final review turn)

Each turn calls `index.update()` on the edited files, re-runs
`analyze_impact()` for the task's seed functions and `compile()` with an
8,000-token budget and top_k = 20 per changed symbol, then renders every
layout from that one selection.

**Prompt.** `system prompt + task statement` (fixed per session), then the
layout's context block, then the current diff, the latest test output and
the instruction. Test output is the task's recorded failing output plus a
run counter, not a fresh run per turn. It sits in the volatile tail of every
layout, so it only changes the denominator.

**Metric.** For prompt *t* ≥ 1: the longest common prefix with any earlier
prompt in the session (an engine's cache holds all of them), floored to the
KV block size (vLLM caches whole 16-token blocks; 64 characters for the
proxy). Pooled over turns, reported over the whole prompt and beyond the
shared header.

**Same snippets, same budget.** `ranked_clean`, `path_sorted` and `stable`
render exactly `compile()`'s post-budget selection. `stable_sticky` gets the
same fresh selection, and its rendered size is capped at the `stable`
layout's size each turn. That cap matters: without it, the leaner renderer
fit more code into the nominal budget and inflated the reuse fraction (an
earlier run showed 59%; it was mostly the larger prefix).

## Caveats

- **Proxy tokenizer.** This session could not run a model tokenizer: the
  sandbox's permission check refused to execute tokenizer packages, so the
  numbers above use characters as tokens. Reuse *fractions* track a BPE
  tokenizer closely, because two prompts share a token prefix up to roughly
  the pre-token holding their first differing character. Absolute counts
  are characters / 4. Rerun exactly with the serving model's tokenizer:

      pip install mistral-common            # Devstral / Codestral tokenizer
      python benchmarks/cache_layout/replay.py --repos-dir benchmark_repos --tokenizer tekken
      # or any Hugging Face tokenizer file:
      python benchmarks/cache_layout/replay.py --repos-dir benchmark_repos \
          --tokenizer hf:/path/to/Qwen2.5-Coder-7B-Instruct/tokenizer.json

- **Replayed, not live, trajectories.** Gold hunks in patch order are a
  tidy agent. Real agents make wrong edits, revert, and touch more files.
  That should mostly add volatile tail, but it can also move the selection
  more. The live loop in phase 2 measures that.
- **One new-code task.** `click-27b3ee26` adds a new class; its seed
  functions don't exist at the parent, so the context is nearly empty and
  every layout scores ~1%. It stays in by the selection rule.
- **Coverage is not solve rate.** 96% overlap with the fresh selection says
  the sticky context is close to what the retriever would pick, not that
  the model fixes as many bugs. Only phase 2 can show that.

## Phase 2: timing and solve rate on a real engine (not run here)

No GPU in this environment, so this part is a harness, validated on a mock
server and an oracle "model", with no measured results yet.

1. **Prefill only, identical prompts** — replay the dumped prompts against
   vLLM with `max_tokens=1`; reports TTFT (cold first turn and later turns),
   prefill time, the server's cached-token share, and `/metrics` deltas:

       python benchmarks/cache_layout/replay.py --repos-dir benchmark_repos \
           --tokenizer tekken --dump-prompts
       VLLM_SERVER_DEV_MODE=1 vllm serve mistralai/Devstral-Small-2507 \
           --tokenizer-mode mistral --enable-prefix-caching --enable-prompt-tokens-details
       python benchmarks/cache_layout/ttft_replay.py \
           benchmarks/cache_layout/results/tekken/prompts.jsonl \
           --model mistralai/Devstral-Small-2507

2. **Closed loop: TTFT, total task time, tests passed** — the model's diff is
   applied, the task's own tests run (test files restored first, so the agent
   can't edit them), and the next prompt is built from the real state. Paired
   against the first layout listed with exact McNemar on solved and Wilcoxon
   on task time. Install each repo's test dependencies first.

       python benchmarks/cache_layout/agent_loop.py --backend vllm \
           --base-url http://localhost:8000 --model mistralai/Devstral-Small-2507 \
           --repos-dir benchmark_repos --reset-cache \
           --layouts ranked path_sorted stable_sticky

Harness checks done here:

- `agent_loop.py --backend oracle --repos click`: the gold hunks as the
  "model" solve 5 / 5 tasks under all three layouts (diff extraction, apply,
  test-file restore, test runs, report).
- `mock_server.py` (stdlib stand-in for vLLM with block-level prefix caching):
  `ttft_replay.py` and `agent_loop.py --backend vllm` run end to end, and the
  server-reported cached share reproduces the offline whole-prompt numbers
  exactly (21.6 / 32.6 / 38.8 / 52.3%). The mock's latencies are simulated
  and mean nothing.

With 20 tasks, a solve-rate difference will only be detectable if it is
large. Use the same model, engine, sampling settings and GPU for every arm,
and repeat runs (or add tasks) before claiming a solve-rate effect either way.

## Files

| file | what |
|---|---|
| `replay.py` | session replay, layouts, prefix metrics, report |
| `tok.py` | tokenizer loader (`chars`, `tekken`, `hf:`, `tiktoken:`) |
| `backend.py` | vLLM OpenAI-compatible client: streaming TTFT, cached tokens, cache reset, metrics |
| `ttft_replay.py` | phase 2a: prefill timing on identical prompts |
| `agent_loop.py` | phase 2b: closed-loop task time and solve rate |
| `mock_server.py` | harness self-test server; not a measurement |
| `results/` | `chars/` (default window), `chars_rel*/` (window sweep), `agent_oracle/` (harness check) |

Library side: `diffcontext/context/stable.py` (`compile(layout="stable")`,
`StablePrefixSession`), tests in `tests/test_stable_layout.py`.

## Why not cache individual functions?

Tempting idea: cache each function's KV once and stitch the right ones into
every prompt. That isn't exact. A token's KV state depends on every token
before it, so a function's cache computed after one prefix is wrong after a
different one. Recovering most of the quality takes selective recomputation
([CacheBlend, arXiv:2405.16444](https://arxiv.org/abs/2405.16444)) and engine
changes. Prefix reuse is exact and works with stock vLLM, so the layout's job
is to make the shared prefix as long as possible.
