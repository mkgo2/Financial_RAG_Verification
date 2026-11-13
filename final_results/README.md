# final_results

**Only finished, hand-reviewed results go in here. Nothing else.**

`reports/` is working space - scripts overwrite files there every run, and a re-run of an
arm replaces its CSV without asking. This folder is the opposite: it holds the one artefact
that cannot be regenerated, because part of it was typed by a human.

## manual_review.xlsx

Written by `scripts/make_review_workbook.py`. One sheet per configuration, plus a `summary`
sheet. Each row is one question, and the columns run left to right in the order they were
decided:

| columns | scored by | meaning |
|---|---|---|
| `expected_route` … `end_year_correct` | script | the router, against the labels in `eval/evaluation_set.xlsx` |
| `n_gold_chunks`, `chunk_hit_in_top6`, `gold_chunk_rank` | script | retrieval, against the gold chunks `label_helper check` resolves from hand-picked passages |
| `filing_hit_in_top6`, `retrieved_chunk_ids` | script | which filing and which chunks came back |
| `answer` | the system | what the pipeline actually said |
| **`answer_correct`** | **you, by hand** | **1 or 0. Nothing in the codebase writes to this column.** |
| `reviewer_note` | you, by hand | why, where it is worth recording |

### Two things to know when reading it

**A blank retrieval cell means not scoreable, not failed.** `chunk_hit_in_top6` is empty
wherever a question has no gold passage yet. Averaging those as zeros would divide real hits
by a denominator of questions that cannot be scored at all; the `chunk_scored_on` column on
the `summary` sheet says how many each figure actually rests on.

**Answer correctness is deliberately not automated.** An LLM judge would layer unverified
opinion on top of the thing being measured, and would need its own validation before any
number it produced could be reported. A hand-marked column of 1s and 0s needs none.

### Re-running is safe

`make_review_workbook.py` reads the marks already in this file and restores them, matched on
`question_id`, before writing. So an arm can be re-run and the workbook regenerated without
losing judgements. Close Excel first, or the save fails.
