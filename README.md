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

## Run order

```bash
python scripts/ingestion_pipeline.py   # SEC -> data/filings_10k_10yr.csv (96 10-Ks)
python scripts/path_b_financials.py    # XBRL -> data/financials_long.csv (1,680 figures)
python scripts/load_sql.py             # CSVs -> data/capstone.db (4 tables, 3 views)
python scripts/path_a_sections.py      # 10-K HTML -> data/sections/ (Item 1A + Item 7)
python scripts/path_a_chunks.py        # sections -> data/chunks.csv (6,986 chunks)
python scripts/path_a_embed.py         # chunks -> data/chroma/   (needs GEMINI_API_KEY)
```

Each script only needs the ones above it. Steps 1 and 4 fetch from SEC and cache under
`data/cache/`, so re-runs are offline. Scripts can be run from anywhere; they locate the
repo root themselves, and in Colab they mount Drive and use `MyDrive/capstone` instead.

## Conventions worth knowing

- **Do not open the pipeline CSVs in Excel.** Excel rewrites dates (`2016-12-31` ->
  `12/31/2016`) and silently changes the file. Browse `data/capstone.db` in DB Browser for
  SQLite, or copy a CSV elsewhere first.
- **Never build a database file on a Google Drive mount** (NOTES I-15): SQLite and Chroma
  end up empty. Build under `/content`, then copy.
- **`capstone.db`, `chroma/`, `sections/`, `chunks.csv` and `cache/` are git-ignored** -
  they are build outputs, rebuilt from the scripts and the CSVs.
- The Gemini API key is read from the `GEMINI_API_KEY` environment variable (a Colab
  secret in Colab). It is never written into a file.

## Status (2026-10-05)

Done: filings index, XBRL financials (verified at three levels), SQLite, section
extraction, chunking. Code ready, not yet run: embeddings + Chroma (needs the key).
Not started: router, answer paths, synthesis, UI, evaluation harness.
