# Capstone - Hybrid Question Answering over SEC 10-K Filings

Ten AI-exposed companies (NVDA, AMD, AVGO, MU, MSFT, GOOGL, META, PLTR, AMZN, ORCL),
calendar years 2016-2025, 96 10-K filings. A router sends each question to a
**quantitative path** (XBRL financials in SQL) or a **qualitative path** (10-K narrative
in a vector store), or both.

**[NOTES.md](NOTES.md) is the decision log and the source of truth** - numbered issues
(I-), decisions (D-), cost findings (C-) and open items (O-). Read it before changing
anything; add to it when you change something.

## Folder layout

| Folder | Holds | Notes |
|---|---|---|
| `scripts/` | the pipeline, run in order (below) | Colab-style `.py`; each resolves paths from the repo root |
| `data/` | pipeline inputs and outputs: CSVs, `capstone.db`, `sections/`, `chroma/`, `cache/` | everything here is **rebuildable**; large items are git-ignored |
| `ground_truth/` | `ground_truth_manual.csv` (hand-checked values, an INPUT) and `ground_truth_report.csv` (verification output) | the manual file is the only hand-maintained data file |
| `eval/` | evaluation question sets (`validation_questions_quant.*`) | expected answers come from the database, not from memory |
| `reports/` | run logs and evaluation output (`embed_log.csv`, ...) | |
| `analysis/` | cost model and cost analysis (xlsx, docx) | reviewed in NOTES Step 2 |
| `docs/` | proposal PDF, earlier session handoffs | historical context |
| `notebooks/` | `capstone_colab.ipynb` builds the pipeline, `capstone_qa.ipynb` asks it questions | open from GitHub; see below |

## Run order

```bash
python scripts/ingestion_pipeline.py   # SEC -> data/filings_10k_10yr.csv (96 10-Ks)
python scripts/path_b_financials.py    # XBRL -> data/financials_long.csv (1,680 figures)
python scripts/load_sql.py             # CSVs -> data/capstone.db (4 tables, 3 views)
python scripts/path_a_sections.py      # 10-K HTML -> data/sections/ (Item 1A + Item 7)
python scripts/path_a_chunks.py        # sections -> data/chunks.csv (6,986 chunks)
python scripts/path_a_embed.py         # chunks -> data/chroma/   (needs GEMINI_API_KEY)
```

Each script only needs the ones above it, and **each must finish before the next starts**.
There is no dependency check: a stage whose input is missing dies on a `pd.read_csv` with a
pandas traceback ending in a path, not with "run stage 1 first". If that happens, look at
which file it could not find and run whatever makes it:

| stage | makes | needs |
|---|---|---|
| `ingestion_pipeline.py` | `data/filings_10k_10yr.csv` | SEC; caches nothing |
| `path_b_financials.py` | `data/financials_long.csv`, `ground_truth/ground_truth_report.csv` | stage 1 |
| `load_sql.py` | `data/capstone.db` | stages 1 and 2 |
| `path_a_sections.py` | `data/sections/`, `data/sections_index.csv` | stage 1 |
| `path_a_chunks.py` | `data/chunks.csv`, `data/chunks_summary.csv` | stage 4 |
| `path_a_embed.py` | `data/chroma/`, `reports/embed_log.csv` | stage 5 |

Scripts can be run from anywhere; they locate the repo root themselves, and in Colab they
use `MyDrive/capstone` instead.

### The three caches, and what deleting them costs

`data/cache/` holds raw SEC downloads - never anything derived from this code - so stages
re-run offline once it is warm:

| cache | size | filled by | deleting it means |
|---|---|---|---|
| `cache/filings/` | 320 MB | `path_a_sections` | re-download 96 10-K HTML documents |
| `cache/instances/` | 199 MB | `path_b_financials` | re-download 51 XBRL instance files |
| `cache/companyfacts/` | 34 MB | `path_b_financials` | re-download 11 company fact sets |

Deleting them changes **no number**: the calendar window (2016 onward) and
`AS_OF_DATE = 2026-09-21` in `path_b_financials.py` are both pinned, so a rebuild today
produces the same figures as one a month ago. Demonstrated on 2026-10-29 - a rebuild with
the caches cleared, re-downloading everything from SEC, reproduced all 1,680 rows across
27 columns with **35 cells** different, every one of them `sec_frame` (NOTES I-35).

`sec_frame` is the one field that is not reproducible. It is SEC's own calendar-frame
label, assigned and revised on SEC's schedule rather than the filing's, so `AS_OF_DATE`
cannot pin it. Nothing reads the column - it is stored and never queried - so the drift
is cosmetic, but a rebuild will show it as a diff.

Clearing the caches otherwise only costs time, and costs `path_b_financials.py` its
offline re-run until they refill.

### Rebuilding everything from scratch

Delete the derived files, keep the caches, then run the six stages in order:

```python
import os, shutil
ROOT = "/content/drive/MyDrive/capstone"      # or the repo root, running locally

DERIVED = ["data/filings_10k_10yr.csv", "data/financials_long.csv",
           "data/sections_index.csv", "data/chunks.csv", "data/chunks_summary.csv",
           "data/capstone.db", "data/sections", "data/chroma",
           "ground_truth/ground_truth_report.csv", "reports/embed_log.csv"]

for rel in DERIVED:
    p = os.path.join(ROOT, rel)
    shutil.rmtree(p) if os.path.isdir(p) else (os.remove(p) if os.path.exists(p) else None)

for p in ("/content/chroma", "/content/capstone.db"):      # Colab's build copies
    shutil.rmtree(p, ignore_errors=True)
```

**`data/chroma` must go.** `path_a_embed.py` is resumable by design - the collection is its
own checkpoint - so if the directory survives, the stage adds to what is there instead of
rebuilding. That is exactly how a half-built index survived once before (NOTES I-34): the
row count said 6,986 while the vector index held about 840, and resuming trusted the same
count that was already wrong.

**Never delete** `ground_truth/ground_truth_manual.csv` (the hand-copied anchors, which no
script regenerates) or `eval/evaluation_set.xlsx` (the question set and its labels). Neither
appears in the list above, which is why the list exists rather than "clear `data/`".

## Running it on Colab

`notebooks/capstone_colab.ipynb` runs the whole pipeline on a Colab GPU. Open it without
downloading anything: **File -> Open notebook -> GitHub tab ->**
`mkgo2/Financial_RAG_Verification`.

The split it relies on is **code on `/content`, data on Drive**. The notebook's first cell
clones this repo to `/content/capstone-code` (400 KB, a few seconds) or pulls if it is
already there, and prints the commit so a result can be traced to a revision.

Because the repo is private, that clone needs a token: Colab Secrets (key icon) -> a
secret named `GH_TOKEN` holding a classic token with `repo` scope, with notebook access
switched on. Without it the clone fails as a bare `exit status 128`. The notebook uses
the token for the one call and then resets the remote to the plain URL, so it is not left
sitting in `.git/config`. The scripts
then put every output under `MyDrive/capstone`, because in Colab they set `ROOT` to that
path outright rather than deriving it from where the script sits - which is what lets the
code live on disposable local disk while the 320 MB SEC cache survives a runtime reset.

Do not clone the repo into Drive. SQLite and Chroma files built on a Drive mount come out
empty (NOTES I-15), which is why `load_sql.py` and `path_a_embed.py` build under
`/content` and copy afterwards.

Outputs land on Drive, which is not the repo, so the notebook has a cell that copies the
*tracked* CSVs back into the clone before committing. Pushing from Colab needs a token in
Colab Secrets as `GH_TOKEN`; never paste one into a cell, because it is then saved in the
notebook and committed with it.

That copy-back refuses any file that would drop a column or a row, and says which. It has
to: on 2026-10-29 it copied a three-week-old `financials_long.csv` off Drive over the
current one and the push committed it, reverting the file to a 24-column shape (NOTES
Step 19). Comparing modification times does not help - a fresh clone stamps every file with
the clone time - but a file narrower than the one it replaces is a reliable sign of an
older schema.

Traces are deliberately **not** copied back. `qa_pipeline.py` writes
`reports/trace_<timestamp>.jsonl`, which in Colab lands on Drive and never reaches git
unless you copy it yourself. They are large and regenerable; keep only a run worth citing.

### Asking it questions

`notebooks/capstone_qa.ipynb` is the sibling notebook. It **imports** `qa_pipeline` rather
than shelling out, so the embedder and the local LLM load once into the kernel and each
further question costs only the question - where `!python scripts/qa_pipeline.py` reloads
both models every time. Run the script when you want the seven built-in questions and a
trace; use the notebook when you are working on the questions themselves.

Most of what you would want to change is an environment variable, read **at import** and
never re-read, so a change needs a runtime restart:

| variable | default | |
|---|---|---|
| `CAPSTONE_TRACE` | `0` | print every intermediate as it is produced |
| `CAPSTONE_LLM_BACKEND` | `local` | Qwen on the GPU, or `gemini` |
| `CAPSTONE_LLM` | `Qwen/Qwen3-4B-Instruct-2507` | swap the local model |
| `CAPSTONE_GEMINI_LLM` | `gemini-3.5-flash-lite` | swap the API model |
| `CAPSTONE_RERANK` | `0` | the cross-encoder (D-41) |
| `CAPSTONE_CHROMA`, `CAPSTONE_COLLECTION` | derived | point at another index |
| `CAPSTONE_NO_CACHE` | `0` | bypass the stored LLM replies |

The retrieval knobs read from the environment too, so a sweep needs no edit:

| variable | default | |
|---|---|---|
| `CAPSTONE_TOP_K` | `6` | passages handed to synthesis |
| `CAPSTONE_RETRIEVE_K` | `30` | candidates fetched from Chroma |
| `CAPSTONE_MAX_PER_FILING` | `0` | **no cap**; set it to cap passages per filing (I-38) |
| `CAPSTONE_PASSAGE_CHARS` | `3700` | per-passage ceiling in the prompt |

`CAPSTONE_PASSAGE_CHARS` and `CAPSTONE_TOP_K` are also the levers on prompt length if the
GPU runs short - lowering either shortens the synthesis prompt directly.

## Conventions worth knowing

- **Do not open the pipeline CSVs in Excel.** Excel rewrites dates (`2016-12-31` ->
  `12/31/2016`) and silently changes the file. Browse `data/capstone.db` in DB Browser for
  SQLite, or copy a CSV elsewhere first.
- **Never build a database file on a Google Drive mount** (NOTES I-15): SQLite and Chroma
  end up empty. Build under `/content`, then copy.
- **`capstone.db`, `chroma/`, `sections/`, `chunks.csv` and `cache/` are git-ignored** -
  they are build outputs, rebuilt from the scripts and the CSVs.
- The Gemini API key is read from the `GEMINI_API_KEY` environment variable (a Colab
  secret in Colab). It is never written into a file. The same goes for `GH_TOKEN`.
- **`eval/evaluation_set.xlsx` is hand-maintained.** Close Excel before any script writes
  to it, and edit it with `openpyxl` rather than `pandas.to_excel`, which flattens the
  schema sheet and the formatting. Merely *opening* it in Excel rewrites the file, so it
  will show as modified in git with no content change.

## The repository

`github.com/mkgo2/Financial_RAG_Verification`, private, branch `master`. Commits use the
GitHub noreply address, because account-level email privacy blocks a push that would
publish a personal address in commit metadata.

Colab clones this repo to `/content/capstone-code` and keeps data on Drive - never the
other way round. The code is disposable and the data is not.

## Status (2026-10-29)

**Working:** filings index, XBRL financials (verified at three levels), SQLite, section
extraction, chunking, the router and both answer paths, synthesis, numeric citations with
full provenance (NOTES D-44 to D-49), a 150-question evaluation set with `expected_filings`
complete on the `quant` sheet, and `scripts/label_helper.py` for hand-labelling.

**Blocked:** the vector store. `data/chroma` is empty, so the qualitative and hybrid routes
- 110 of the 150 questions - cannot run until `path_a_embed.py` completes (NOTES O-17).

**Not started:** the gold quotes and answers (51 of them, NOTES D-43), the evaluation
harness that runs the question set end to end, and the UI.

**Known limitations for the write-up:** NOTES D-49 (what the corpus cannot answer, and why
the database is incomplete but never incorrect), O-24 (no automatic citation check yet),
O-16 (whether a 4B model abstains - the headline question), and O-1 (Palantir has six years
of filings, not ten).
