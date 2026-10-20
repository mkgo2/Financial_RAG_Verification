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

## Phase 1 - The question set (an Excel workbook, not a markdown table)

`eval/evaluation_set.xlsx`, one sheet per group plus a schema sheet. Excel because you
fill the ground truth by hand and a spreadsheet is the right tool for that; the harness
reads it with pandas.

| Sheet | n | of which unsupported | Labelling |
|---|---|---|---|
| `quant` | 40 | 10 | expected value auto-filled from the database, you confirm |
| `qualitative` | 40 | 10 | you: filings + gold quotes + a model answer |
| `hybrid` | 70 | 20 | you: both of the above. **The research contribution** |
| **Total** | **150** | **40** | 110 answerable questions to label |

Unsupported questions sit **inside each group** rather than in a sheet of their own, so
abstention is measured per question type - a more useful result than one global number,
because a system may abstain correctly on an unknown company yet fail on an unknown metric.

Unsupported questions split two ways, scored separately:
- **not in the corpus**: company outside the ten, year outside 2016-2025, share price,
  forecast -> must abstain;
- **in the text but not in the table**: AWS segment margin, "management's strategy" ->
  must route to retrieval, NOT abstain.

### Columns

Shared: `question_id, question, group, expected_route, expected_tickers,
expected_start_year, expected_end_year, expected_section, note`
Quantitative: `expected_metric, expected_computation, expected_value, expected_unit`
Qualitative: `expected_filings` (accession numbers), `gold_quote` (pasted passage text,
up to 3 separated by ||), `gold_answer` (your own one-paragraph answer, used to judge the
generated one)
Hybrid: all of the above.

### Two levels of retrieval ground truth, measuring different things

Your framing, and it is the right one:

| Level | Label | What it tests | Coverage |
|---|---|---|---|
| **Filing** | accession numbers that can answer the question | metadata stamping: did ticker / calendar_year / section filtering put us in the right document | **all 150** |
| **Chunk** | spans that contain the answer, from `gold_quote` | the embedding model: within the right document, does the vector search find the right passage | **all 110 answerable** |

### Labelling: paste the sentence, not the chunk id

No candidate pooling. Labels are made by **reading the section text**, which keeps them
independent of any retriever - pooled labels inherit the blind spots of whatever built the
pool, so a passage none of them surfaced is never judged and recall flatters itself.

Workflow per question: open the section file in `data/sections/`, find the passage that
answers it, paste that text into `gold_quote`. A script locates it in the section
(whitespace-normalised exact search) and converts it to a character span. If a quote
cannot be found, that row is flagged, never silently skipped.

From one span, both metrics follow automatically:
- **filing-level gold**: the accession the section belongs to;
- **chunk-level gold, for any chunking**: every chunk whose character range overlaps the
  span by at least 50% of the span or 20% of the chunk.

### Why spans and not chunk ids: labels that survive re-chunking

A chunk id (`<accession>_<section>_<index>`) belongs to one chunking run. Change the chunk
size and `..._0042` is different text, so chunk-id labels are void for every other
configuration - 110 questions would need labelling three times for a three-point chunk-size
sweep. Character spans are chunking-independent: label once, derive chunk-level gold for
every configuration.

This needs `char_start` / `char_end` on each chunk, which `path_a_chunks.py` does not yet
record. Adding them is a few lines and a chunking re-run; **no re-embedding**, since the
text of each chunk is unchanged.

### Scope of the recall measurement, stated honestly

Gold covers the passages identified by the labeller in the filings listed in
`expected_filings`. A question may be answerable from a company-year that was never read,
and a retrieval hit there scores as a miss. Reported as **recall over labelled relevant
passages**, not as absolute recall - the same property every TREC-style benchmark has.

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

**Grounding - a different question from retrieval accuracy**
Retrieval accuracy asks *did we fetch the right evidence*. Grounding asks *did the model
stick to the evidence it was handed*, right or wrong. Both checks are string operations on
data we already have: no API key, no judge model, no labels from you.
- citation validity: every `[chunk_id]` in the answer exists and was in fact retrieved
- numeric containment: every number in the answer appears in the evidence. This is what
  catches "Tesla's revenue is around $100 billion" - that figure was in no passage and no
  SQL row - automatically, on every question.
- claim-level support by an LLM judge: stretch, needs a working key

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

**Cheap - no re-embedding, no LLM.** Retrieval-only metrics on the labelled questions.
Because no model is called, the **full grid** is affordable: every permutation, scored on
exactly the same questions, in minutes.

| Parameter | Values | Count |
|---|---|---|
| `top_k` | 3, 6, 10, 20 | 4 |
| `max_per_filing` | 1, 2, 3, unlimited | 4 |
| query prefix | on, off | 2 |
| distance cut-off | none, 0.35, 0.45 | 3 |
| metadata filter | router params, ticker only, none | 3 |

288 permutations x 150 questions. One embedding pass per question is reused across the
whole grid, so this is seconds of compute, not hours. Output: a ranked table, plus the
marginal effect of each parameter on recall@k with the others held fixed - which is the
part that goes in the report, because "we tried 288 and picked the best" invites
overfitting to 150 questions. Report the top configurations within noise of each other
rather than a single winner.

**Expensive - requires re-embedding the corpus (~10 min each on a T4).** Budget three:
- chunk 250 words / overlap 40
- chunk 380 / overlap 60 (current)
- chunk 600 / overlap 100

Note the interaction: chunk size changes what "a relevant chunk" even is, so **chunk-level**
labels are not comparable across re-embeds, while **filing-level** labels are. Chunk size
is therefore judged on filing-level recall, and chunk-level metrics are reported only
within a fixed chunking.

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

## Scalability - what survives 10x more filings, and what does not

The verification story only holds if checks run **without a human per item**. That is the
line to draw in the write-up, because the manual work in this project is all *evaluation*,
not *operation*.

**Scales as built** (deterministic, O(n), no human):
- provenance and metadata stamping: calendar-year binning from period dates, fiscal-year
  label verified against XBRL `fy`, source filing recorded per figure
- ground truth levels 1-2: every value re-checked against SEC's own data and, sampled,
  against the filing's XBRL instance
- accounting identities, tag-switch classification, restatement detection
- answer-time checks: numbers recomputed from SQL, citations string-matched, narrative
  cross-checked against the computed figure

**Does not scale, and the honest fix for each:**
| Manual today | Why | Scalable version |
|---|---|---|
| Extension tags hand-mapped for ORCL / NVDA | an extension tag's meaning needs a human to read the statement | the discovery report already written, plus a review queue - a human sees only the unmapped tags, not every company |
| Level-3 ground truth (hand-copied figures) | reading printed statements | sample with a confidence interval instead of exhaustive checking |
| These evaluation labels | the benchmark itself | one-off cost; it does not grow with the corpus |
| Section extraction patterns | filings drift in format | already pattern-based with length and boundary checks that fail loudly; new failures surface as flags, not silent errors |

Stated plainly: **adding the eleventh company costs one review of its unmapped tags and
nothing else.** Adding the hundredth costs the same per company, and every other check
runs automatically.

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
