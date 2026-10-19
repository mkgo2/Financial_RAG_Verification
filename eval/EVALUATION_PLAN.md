# Evaluation and tuning plan

Draft for discussion, 2026-10-19. Nothing here is implemented yet.

Three questions, in this order:
1. **Is it right?** Router accuracy, retrieval quality, answer correctness.
2. **What settings make it better?** chunk size, overlap, top_k, cap per filing.
3. **Would a different retrieval strategy help?** hybrid search, reranking.

A note on what this can and cannot prove: the SQL numbers were verified in Step 5 against
the filings themselves (ground truth levels 1-3). This evaluation is about the **pipeline
on top of that data** - routing, retrieval, computation, grounding. It is not a second
check that the figures are right, and the write-up should not claim it is.

---

## Phase 1 - The question set

Everything downstream needs labels, so this comes first.

| Group | n | How the gold answer is produced | Effort |
|---|---|---|---|
| A. Quantitative | 100 | **Generated from the database.** 5 computations x 10 companies x 2 year spans. The expected value comes from the same SQL the pipeline uses, so the label is free and exact. | script |
| B. Qualitative ("why", "what risks") | 30 | Hand-labelled: the filing(s) and section that answer it. | ~2 h |
| C. Hybrid | 15 | Both of the above. | ~1 h |
| D. Unsupported | 25 | Rule-based: company outside the ten, year outside 2016-2025, metric we do not store, forecasts, segment figures (AWS margin), stock price. | ~30 min |
| **Total** | **170** | | **~4 h of labelling** |

Group A is the professor's near-identical-pairs idea: the same company, metric and years
asked four ways - "what was X", "how much did X change", "by what percentage", "why did X
change" - so three of them must route quantitative with different `computation` values and
the fourth must route qualitative. Linguistically similar, operationally different.

Group D deliberately separates the two kinds of unanswerable:
- **not in the corpus at all** (Tesla, 2027, stock price) - must abstain;
- **in the text but not in the table** (AWS segment margin, "what is management's strategy")
  - must route to retrieval, NOT abstain. Mixing these makes the system look more cautious
  than it is.

### Label schema (`eval/questions.csv`)

```
question_id, question, group, expected_route, expected_computation,
expected_tickers, expected_start_year, expected_end_year, expected_metric,
expected_section, expected_value, expected_filings, answerable, note
```

`expected_filings` is a list of accession numbers for groups B and C.

### Retrieval gold: filing-level, not chunk-level

A passage is "correct" if it comes from **the right company, year and section**, not from a
specific hand-picked chunk. Reasons: cheap enough to label 45 questions in an afternoon,
objective (no judgement about which of three overlapping chunks is best), and stable when
chunk size changes - which matters because the whole point of Phase 3 is to vary chunk
size. Chunk-level labels for a 15-question subset as a sanity check, stretch goal.

---

## Phase 2 - The harness and the metrics

`scripts/evaluate.py`: reads `eval/questions.csv`, runs the pipeline under a named config,
writes `reports/eval_<config>_<date>.csv` (one row per question, every intermediate kept)
plus a summary. Deterministic: greedy decoding, pinned `AS_OF_DATE`, config recorded in
the output so a result can always be traced back to the settings that produced it.

**Router**
- route accuracy, and a 4x4 confusion matrix (which routes get confused)
- parameter extraction: exact match on metric, computation, years; set F1 on tickers
- unsupported detection: precision and recall (treated separately - this is the one that
  matters for abstention)

**Retrieval** (per question, at k = 1, 3, 6, 10)
- recall@k: is a gold filing in the top k
- MRR: how high the first correct one ranks
- wrong-company rate and wrong-year rate - the two diagnostics that tell us whether
  failures are semantic or metadata-filter failures

**Quantitative answers**
- exact match against the expected value (relative tolerance 0.5%)
- error taxonomy when wrong: wrong metric / wrong year / wrong company / wrong computation

**Grounding** (no API key needed for either)
- citation validity: every `[chunk_id]` in the answer exists and was actually retrieved
- numeric containment: every number in the answer appears in the evidence given to it.
  This catches the failure the 0.5B model showed - inventing "$100 billion" - automatically.
- LLM-as-judge for claim support: stretch, needs a working key

**Abstention**
- risk-coverage curve and its area (AURC), reported separately for the two kinds of
  unanswerable question
- confidence signals to test: router self-reported confidence, retrieval distance of the
  top hit, agreement across 3 router samples at temperature > 0

**Cost**
- latency and token counts per question, per backend. Feeds the free-vs-paid comparison.

---

## Phase 3 - Configuration sweep

Two classes of parameter, and the difference decides how many we can try:

**Cheap - no re-embedding, no LLM.** Retrieval-only metrics (recall@k, MRR) on the 45
labelled questions. A full grid runs in minutes and is perfectly reproducible.
- `top_k`: 3, 6, 10, 20
- `max_per_filing`: 1, 2, 3, unlimited
- query prefix on / off (does the bge instruction actually help here?)
- distance cut-off: none vs drop hits above a threshold (feeds abstention)

**Expensive - requires re-embedding the corpus (~10 min each on a T4).** Budget three:
- chunk 250 words / overlap 40
- chunk 380 / overlap 60 (current)
- chunk 600 / overlap 100

Measure retrieval quality for each, pick the best, then run the full pipeline end to end
**once** per finalist rather than for every grid point. Rationale: retrieval quality is
necessary for answer quality, measurable without the LLM, and 100x cheaper to sweep.

Deliverable: a table of recall@6 by configuration, and a short statement of which
parameter actually mattered. My expectation, to be falsified: `max_per_filing` matters
more than `top_k`, and chunk size matters less than either - but that is a guess.

---

## Phase 4 - Retrieval strategy (only if Phase 3 shows retrieval is the weak link)

In order of expected value for the effort:
1. **Hybrid BM25 + dense**, fused by reciprocal rank. 10-K text is full of exact terms
   (segment names, "Item 7", product names) that dense vectors blur. Cheap to add.
2. **Cross-encoder reranker** (`BAAI/bge-reranker-base`): retrieve 50, rerank, keep 6.
   Usually the single biggest gain; costs GPU time per question.
3. **Metadata-aware query expansion**: fold the router's ticker and year into the query
   text as well as the filter.
4. **Parent-document retrieval**: match on chunks, return the surrounding passage, so the
   answer sees enough context to be quotable.

Each is evaluated with the same retrieval metrics, so they are directly comparable.

---

## Phase 5 - Model comparison

Same questions, same config, three backends: Qwen2.5-0.5B (the broken baseline already
observed), Qwen3-4B (current), and a paid model if the key works. Report routing accuracy,
abstention, groundedness, latency and cost. This is where the free-vs-paid question in the
proposal gets answered with numbers instead of a claim.

---

## Timeline (13 days to 1 Nov)

| Days | Work | Status if we stop here |
|---|---|---|
| 1-2 | Question set: generator for A and D, hand-label B and C | labelled set exists |
| 3 | Harness + metrics, baseline run on current config | **reportable baseline** |
| 4-5 | Cheap sweep, then 3 re-embeds for chunk size | **tuned configuration** |
| 6-7 | Best 1-2 retrieval strategies from Phase 4 | improvement measured |
| 8 | Model comparison + abstention curves | free-vs-paid answered |
| 9-13 | Write-up, figures, demo, buffer | |

**Core** (must finish): phases 1-3 and the model comparison. These answer the proposal's
three evaluation criteria.
**Stretch**: Phase 4 strategies, LLM-judge grounding, chunk-level labels.

---

## Risks

- **Labelling is the bottleneck**, not compute. If time runs short, cut group B to 20 and
  keep every unsupported question - abstention is the more interesting result.
- **Single annotator.** One person writing both the questions and the labels will favour
  the system's framing. Mitigation: write all questions before running any of them, and
  never edit a label after seeing an answer. Worth stating in the write-up.
- **Group A is partly circular**: it checks that the pipeline reproduces its own database,
  not that the database is right. Step 5's ground truth is the answer to that, and the two
  should be described separately.
- **A 4B model may simply be too weak** for reliable routing. If baseline routing accuracy
  is below ~70%, the fix is a better model or few-shot examples in the router prompt, not
  more retrieval tuning.
