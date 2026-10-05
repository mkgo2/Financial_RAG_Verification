# -*- coding: utf-8 -*-
"""Path_A_Chunks.ipynb

SEC EDGAR ingestion pipeline - Capstone
Step 8 / Path A: section text -> retrieval chunks with metadata.

Reads  : sections_index.csv + sections/*.txt   (path_a_sections.py)
         filings_10k_10yr.csv                  (filing metadata each chunk carries)
Writes : chunks.csv          one row per chunk: text + metadata + stable chunk_id
         chunks_summary.csv  per filing x section counts, for checking

A chunk is what retrieval returns and what an answer quotes, so it has to be:
  - self-contained enough to read on its own (hence the heading prefix),
  - small enough that top_k of them fit the answer prompt (the cost model's budget),
  - traceable: the same keys SQL uses (ticker, fiscal_year, calendar_year,
    accession_number) plus a stable chunk_id, because the verifier cites chunk IDs.

Colab: runs top-to-bottom. No API key needed - embedding is the next step.
"""

"""## 0. Imports"""

import os
import re

import pandas as pd

"""## 1. Config"""

IN_COLAB = False
try:
    from google.colab import drive
    drive.mount("/content/drive")
    ROOT, IN_COLAB = "/content/drive/MyDrive/capstone", True
except ImportError:                       # not in Colab: repo root is this script's parent
    ROOT = (os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if "__file__" in globals() else os.getcwd())
# Folder layout (see README.md): data/ holds pipeline inputs and outputs, ground_truth/ the
# hand-checked values and verification report, reports/ run logs and evaluation output.
DATA_DIR    = os.path.join(ROOT, "data")
GT_DIR      = os.path.join(ROOT, "ground_truth")
REPORTS_DIR = os.path.join(ROOT, "reports")
for d in (DATA_DIR, GT_DIR, REPORTS_DIR):
    os.makedirs(d, exist_ok=True)
print(f"ROOT = {ROOT}")

SECTIONS_DIR = os.path.join(DATA_DIR, "sections")
SECTIONS_CSV = os.path.join(DATA_DIR, "sections_index.csv")
INDEX_CSV    = os.path.join(DATA_DIR, "filings_10k_10yr.csv")
OUTPUT_CSV   = os.path.join(DATA_DIR, "chunks.csv")
SUMMARY_CSV  = os.path.join(DATA_DIR, "chunks_summary.csv")

# Sizes are in WORDS, not tokens: Gemini's tokenizer is not available offline and every
# model counts differently. English prose runs ~1.3 tokens per word, so ~380 words is the
# ~500-token chunk the cost model assumes, and top_k=5 stays inside the answer budget.
TARGET_WORDS  = 380
MAX_WORDS     = 450      # hard ceiling: a chunk is emitted before a piece would exceed it
OVERLAP_WORDS = 60       # carried from the end of the previous chunk, so a statement
                         # split across a boundary survives whole in one of them

SECTION_LABEL = {"risk_factors": "Risk Factors (Item 1A)",
                 "mda": "Management's Discussion and Analysis (Item 7)"}

"""## 2. Cleaning - remove the page furniture

Every filing repeats running headers, "Table of Contents" links and bare page numbers on
every page. Left in, they get embedded as if they were content and pollute retrieval.
Two passes: fixed patterns, then anything short that repeats across the section - the
generic case, which catches a company-specific header without naming the company.
"""

FURNITURE = [
    r"^t\s?able\s+of\s+contents$",         # styling splits words - see NOTES I-18
    r"^\d{1,4}$",                          # bare page number
    r"^page\s+\d+(\s+of\s+\d+)?$",
    r"^part\s+[ivx]+$",
    r"^item\s+\d+[a-c]?\.?$",
    r"^[-–—\s]*$",
]
FURNITURE_RE = re.compile("|".join(FURNITURE), re.I)


def clean_section(text, repeat_min=4, short_line=80):
    lines = text.split("\n")
    counts = {}
    for ln in lines:
        s = ln.strip()
        if s and len(s) <= short_line:
            counts[s] = counts.get(s, 0) + 1
    kept = []
    for ln in lines:
        s = ln.strip()
        if FURNITURE_RE.match(s):
            continue
        if s and len(s) <= short_line and counts[s] >= repeat_min:
            continue                       # a running header, whatever it says
        kept.append(s)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()

"""## 3. Chunking

Lines are the unit, not blank-line blocks: a heading and its first paragraph are often
separated by a single newline, so splitting on blank lines alone buries every heading
inside a block and loses it as a label. Whole lines accumulate up to TARGET_WORDS and a
chunk is emitted before any piece would push it past MAX_WORDS, so a chunk never starts
mid-sentence and never runs far over budget.
"""

def split_paragraph(par, max_words):
    """Sentence-wise split of an over-long paragraph."""
    out, buf = [], []
    for s in re.split(r"(?<=[.!?])\s+", par):
        buf.append(s)
        if len(" ".join(buf).split()) >= max_words:
            out.append(" ".join(buf))
            buf = []
    if buf:
        out.append(" ".join(buf))
    return out


def is_subheading(line):
    """Risk factors and MD&A are organised under short bold headings. Bold is lost with
    the tags, so shape is the test: short, and not a clause that runs on. Many risk
    headings ARE sentences ("We face intense competition."), so this is only used as a
    LABEL - never to cut the text."""
    return 2 <= len(line.split()) <= 20 and not line.endswith((",", ";", ":"))


def overlap_tail(body, words):
    """The last `words` words of a chunk, trimmed forward to the next sentence start so
    the following chunk does not open mid-sentence."""
    tail = " ".join(body.split()[-words:])
    m = re.search(r"(?<=[.!?])\s+", tail)
    return tail[m.end():] if m else tail


def chunk_section(text):
    """-> list of (body, subheading) in document order."""
    pieces = []
    for line in (ln.strip() for ln in text.split("\n")):
        if line:
            pieces.extend(split_paragraph(line, TARGET_WORDS)
                          if len(line.split()) > TARGET_WORDS else [line])

    chunks, buf, heading, buf_heading = [], [], "", ""

    def emit():
        body = "\n".join(buf)
        chunks.append((body, buf_heading))
        return [overlap_tail(body, OVERLAP_WORDS)]

    for piece in pieces:
        if is_subheading(piece):
            heading = piece                                  # labels whatever follows
        words = len(" ".join(buf).split()) if buf else 0
        if buf and words + len(piece.split()) > MAX_WORDS:   # emit BEFORE overflowing
            buf, buf_heading = emit(), heading
            words = len(" ".join(buf).split())
        if not buf:
            buf_heading = heading
        buf.append(piece)
        if words + len(piece.split()) >= TARGET_WORDS:
            buf, buf_heading = emit(), heading
    if buf and len(" ".join(buf).split()) > OVERLAP_WORDS:   # drop a pure-overlap remainder
        chunks.append(("\n".join(buf), buf_heading))
    return chunks

"""## 4. Build every chunk"""

sections = pd.read_csv(SECTIONS_CSV, dtype={"accession_number": str})
index = pd.read_csv(INDEX_CSV, dtype={"cik_padded": str, "accession_number": str})
meta = index.set_index("accession_number")[["company", "report_date", "doc_url"]]
print(f"{len(sections)} sections from {sections['accession_number'].nunique()} filings")

rows = []
for s in sections.itertuples():
    with open(os.path.join(SECTIONS_DIR, s.file), encoding="utf-8") as fh:
        text = clean_section(fh.read())
    m = meta.loc[s.accession_number]
    for i, (body, subheading) in enumerate(chunk_section(text)):
        # The prefix is embedded WITH the body: it is what lets a chunk answer
        # "NVIDIA 2023 supply-chain risk" instead of matching any company's boilerplate.
        prefix = f"{s.ticker} fiscal {s.fiscal_year} 10-K | {SECTION_LABEL[s.section]}"
        if subheading:
            prefix += f" | {subheading}"
        rows.append(dict(
            chunk_id=f"{s.accession_number.replace('-', '')}_{s.section}_{i:04d}",
            ticker=s.ticker, company=m.company,
            fiscal_year=s.fiscal_year, calendar_year=s.calendar_year,
            section=s.section, subheading=subheading, chunk_index=i,
            accession_number=s.accession_number, report_date=m.report_date,
            doc_url=m.doc_url, words=len(body.split()),
            text=f"{prefix}\n\n{body}",
        ))

chunks = pd.DataFrame(rows)
print(f"Chunks: {len(chunks):,}")

"""## 5. Checks"""

print("\nWords per chunk:")
print(chunks["words"].describe()[["count", "mean", "min", "50%", "max"]].to_string())

print("\nChunks per section type:")
print(chunks.groupby("section")["chunk_id"].count().to_string())

print("\nChunks per company:")
print(chunks.groupby("ticker")["chunk_id"].count().to_string())

assert chunks["chunk_id"].is_unique, "chunk_id must be unique - it is the citation key"
missing = set(chunks["accession_number"]) - set(index["accession_number"])
assert not missing, f"chunks point at filings that are not in the index: {missing}"

print(f"\nChunks over the {MAX_WORDS}-word ceiling: {(chunks['words'] > MAX_WORDS).sum()}")
print(f"Chunks under 20 words: {(chunks['words'] < 20).sum()}")
print("Chunks still containing 'Table of Contents': "
      f"{chunks['text'].str.contains(r't\s?able of contents', case=False, regex=True).sum()}")
print(f"Chunks carrying a subheading: {(chunks['subheading'].fillna('') != '').mean():.0%}")

print("\n--- sample chunk ---")
print(chunks.iloc[len(chunks) // 2]["text"][:700])

"""## 6. Write"""

summary = (chunks.groupby(["ticker", "fiscal_year", "section"])
           .agg(chunks=("chunk_id", "count"), words=("words", "sum")).reset_index())
chunks.to_csv(OUTPUT_CSV, index=False)
summary.to_csv(SUMMARY_CSV, index=False)
print(f"\nWrote {len(chunks):,} rows -> {OUTPUT_CSV}")
print(f"Wrote {len(summary)} rows -> {SUMMARY_CSV}")
