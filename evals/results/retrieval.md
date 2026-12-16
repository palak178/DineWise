## Retrieval

Measured over 121 knowledge-base rows at 2026-12-16 23:14 UTC.

Relevance is **derived from the attributes each query names**, not hand-curated; see
`evals/retrieval_eval.py` for why, and for what that does and does not buy. Recall is
a macro average so a broad query cannot drown out the narrow ones, and its denominator
is `min(relevant, 10)` — a top-10 cannot hold twelve rows, and scoring it against
twelve would make the target unreachable by arithmetic rather than by any defect.

| target | measured | registered | met |
|---|---|---|---|
| T-1 recall@10 (macro) | **0.817** | ≥ 0.85 | ❌ |
| T-2 constraint violations in top-10 | **0** | 0 | ✅ |

Micro recall over all 43 relevant rows: 37/43, Wilson 95% 72.7% to 93.4%.

| query | intent | relevant | achievable@10 | hits | recall | violations |
|---|---|---|---|---|---|---|
| `R-01` | Mexican in the Mission | 5 | 5 | 4 | 0.80 | 0 |
| `R-02` | Chinese in the Inner Richmond | 3 | 3 | 2 | 0.67 | 0 |
| `R-03` | Japanese in Chinatown | 5 | 5 | 4 | 0.80 | 0 |
| `R-04` | Italian in Hayes Valley | 6 | 6 | 5 | 0.83 | 0 |
| `R-05` | French in Hayes Valley | 3 | 3 | 3 | 1.00 | 0 |
| `R-06` | Vietnamese anywhere in the city | 4 | 4 | 3 | 0.75 | 0 |
| `R-07` | Cafes in the Mission | 12 | 10 | 10 | 1.00 | 0 |
| `R-08` | Indian in the Mission | 5 | 5 | 5 | 1.00 | 0 |
| `R-09` | Thai in the Inner Richmond | 2 | 2 | 1 | 0.50 | 0 |
| `R-10` | Seafood in the Mission | 0 | 0 | 0 | n/a | 0 |

1 quer(ies) have no relevant row in the knowledge base and are excluded from recall: `R-10`. That is a coverage fact about the corpus, not a ranking failure, and scoring them as 0.0 would report the former as the latter.
