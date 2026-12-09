> Oracle backend: the "model" replays the gold hunks. This validates the harness, it is not a result.

# Agent loop: 5 tasks x 3 layouts

| layout | solved | turns (mean) | task time s (median) | TTFT s turn 0 (median) | TTFT s later turns (median) | cached share later turns |
|---|---|---|---|---|---|---|
| ranked | 5/5 | 2.80 | 2.59 | 0.00 | 0.00 | – |
| path_sorted | 5/5 | 2.80 | 2.61 | 0.00 | 0.00 | – |
| stable_sticky | 5/5 | 2.80 | 2.51 | 0.00 | 0.00 | – |

Paired against `ranked`:

| layout | solved only here / only base | McNemar p | task time Wilcoxon p |
|---|---|---|---|
| path_sorted | 0 / 0 | 1 | 1 |
| stable_sticky | 0 / 0 | 1 | 1 |
