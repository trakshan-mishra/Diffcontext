# Prefix reuse across replayed patch iterations

- Tokenizer: **chars (proxy)**; KV block: 64 units (chars; ≈ /4 for tokens)
- Sessions: 20, turns measured (t ≥ 1): 84
- Budget: 8000 tokens, top_k: 20 per changed symbol
- stable_sticky relevance window: 0.5 × top_k; rendered size held equal to the stable layout each turn

| layout | reused (whole prompt) | reused beyond header | recomputed / turn | prompt size | symbols | fresh coverage |
|---|---|---|---|---|---|---|
| ranked | 21.6% | 20.5% | 25,725 | 32,228 | 15.5 | 100.0% |
| ranked_clean | 29.0% | 27.7% | 16,724 | 22,961 | 15.5 | 100.0% |
| path_sorted | 32.6% | 31.3% | 15,879 | 22,961 | 15.5 | 100.0% |
| stable | 38.8% | 37.7% | 14,450 | 23,023 | 15.5 | 100.0% |
| stable_sticky | 46.9% | 45.9% | 12,473 | 22,927 | 15.6 | 98.2% |

Paired per-session comparisons (reuse beyond header):

| a vs b | pooled diff | median diff | W / T / L | sign test p |
|---|---|---|---|---|
| ranked_clean vs ranked | +7.2 pts | +5.5 pts | 15 / 0 / 5 | 0.0414 |
| path_sorted vs ranked_clean | +3.7 pts | -0.3 pts | 9 / 1 / 10 | 1 |
| stable vs path_sorted | +6.3 pts | +4.1 pts | 17 / 0 / 3 | 0.00258 |
| stable_sticky vs path_sorted | +14.6 pts | +13.0 pts | 19 / 0 / 1 | 4.01e-05 |
| stable_sticky vs stable | +8.3 pts | +3.2 pts | 13 / 7 / 0 | 0.000244 |

Stable-layout prefix share (upper bound for these snippets): 57.2% of each prompt.
Turns where the fresh selection changed: 43 of 84. Sticky evictions: 78.

**Verdict:** stable_sticky beats path_sorted by 14.6 points of reusable context (sign test p=4e-05). Worth a timing run.

Per session (reuse beyond header):

| session | turns | ranked | ranked_clean | path_sorted | stable | stable_sticky |
|---|---|---|---|---|---|---|
| click-3495fba1 | 5 | 23% | 28% | 31% | 40% | 47% |
| click-07c909f2 | 4 | 1% | 11% | 34% | 42% | 53% |
| click-9f9b149e | 4 | 29% | 37% | 28% | 28% | 35% |
| click-93ba0075 | 3 | 46% | 43% | 43% | 43% | 43% |
| click-27b3ee26 | 3 | 5% | 1% | 1% | 1% | 1% |
| flask-c17f3793 | 10 | 13% | 23% | 52% | 55% | 56% |
| flask-daf1510a | 11 | 1% | 15% | 9% | 12% | 34% |
| flask-9822a035 | 4 | 29% | 30% | 31% | 42% | 42% |
| flask-4f7156f2 | 4 | 63% | 63% | 61% | 62% | 69% |
| flask-e13373f8 | 3 | 47% | 43% | 42% | 42% | 42% |
| rich-b736b97a | 5 | 48% | 53% | 69% | 69% | 69% |
| rich-c4db67aa | 3 | 1% | 6% | 13% | 18% | 32% |
| rich-1c5e03eb | 6 | 17% | 14% | 23% | 31% | 31% |
| rich-b08e00fc | 4 | 32% | 35% | 39% | 54% | 54% |
| rich-f924a21a | 10 | 30% | 38% | 34% | 45% | 51% |
| starlette-764dab0d | 4 | 32% | 58% | 34% | 31% | 55% |
| starlette-4647e532 | 7 | 31% | 37% | 32% | 32% | 43% |
| starlette-02b6ed7b | 3 | 2% | 16% | 11% | 32% | 32% |
| starlette-49d4de92 | 7 | 4% | 10% | 7% | 19% | 43% |
| starlette-a59397db | 4 | 1% | 3% | 12% | 57% | 57% |
