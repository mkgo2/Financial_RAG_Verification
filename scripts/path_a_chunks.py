# -*- coding: utf-8 -*-
"""Path_A_Chunks.ipynb

SEC EDGAR ingestion pipeline - Capstone
Step 8 / Path A: section text -> retrieval chunks with metadata.

Reads  : sections_index.csv + sections/*.txt   (path_a_sections.py - it carries every
                                                filing field a chunk needs, see D-32)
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
    import google.colab                   # importable in a Colab SUBPROCESS too
    IN_COLAB = True
except ImportError:                       # not in Colab: repo root is this script's parent
    ROOT = os.environ.get("CAPSTONE_ROOT") or (
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if "__file__" in globals() else os.getcwd())
if IN_COLAB:
    # `!python script.py` runs in a subprocess, which has no IPython kernel - and
    # drive.mount() needs one to ask the frontend for access, so there it dies with
    # "AttributeError: 'NoneType' object has no attribute 'kernel'". Mount once from the
    # notebook; a subprocess then simply uses the mount that is already there.
    if not os.environ.get("CAPSTONE_ROOT") \
            and not os.path.isdir("/content/drive/MyDrive"):
        from google.colab import drive    # only reachable with a kernel, i.e. in a cell
        drive.mount("/content/drive")
    # CAPSTONE_ROOT wins: drive.mount() is unreliable on Colab (colabtools #5944,
    # #6137), and the Drive API can fetch the data to local disk instead.
    ROOT = os.environ.get("CAPSTONE_ROOT") or "/content/drive/MyDrive/capstone"
    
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
    """-> [(line, char_start, char_end)] for the lines worth keeping.

    Lines are FILTERED, never rewritten, and each one keeps its position in the original
    section file. That is what lets evaluation gold be a pasted quote: the quote is found
    in the file, turned into a character span, and compared against these offsets (D-38).
    """
    counts, out, pos = {}, [], 0
    lines = text.split("\n")
    for ln in lines:
        s = ln.strip()
        if s and len(s) <= short_line:
            counts[s] = counts.get(s, 0) + 1
    for ln in lines:
        s = ln.strip()
        start = pos + (len(ln) - len(ln.lstrip()))
        pos += len(ln) + 1                              # +1 for the newline that split ate
        if not s or FURNITURE_RE.match(s):
            continue
        if len(s) <= short_line and counts[s] >= repeat_min:
            continue                                    # a running header, whatever it says
        out.append((s, start, start + len(s)))
    return out

"""## 3. Chunking

Lines are the unit, not blank-line blocks: a heading and its first paragraph are often
separated by a single newline, so splitting on blank lines alone buries every heading
inside a block and loses it as a label. Whole lines accumulate up to TARGET_WORDS and a
chunk is emitted before any piece would push it past MAX_WORDS, so a chunk never starts
mid-sentence and never runs far over budget.
"""

def split_paragraph(par, max_words, start=0):
    """Sentence-wise split of an over-long paragraph -> [(text, char_start, char_end)].

    Offsets are found by walking the original line, so they stay true even though the
    pieces are rebuilt by joining sentences with a single space.
    """
    out, buf, cursor = [], [], 0

    def flush():
        text = " ".join(buf)
        first = par.index(buf[0], cursor)
        last = par.index(buf[-1], first) + len(buf[-1])
        out.append((text, start + first, start + last))
        return last

    for s in re.split(r"(?<=[.!?])\s+", par):
        buf.append(s)
        if len(" ".join(buf).split()) >= max_words:
            cursor = flush()
            buf = []
    if buf:
        flush()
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


def chunk_section(lines):
    """-> list of (body, subheading, char_start, char_end) in document order.

    `lines` comes from clean_section(), so every piece carries its position in the section
    file. A chunk's span runs from its first piece to its last, INCLUDING the overlap it
    inherited - so consecutive chunks overlap in span exactly as they do in text, and a
    gold quote sitting in that overlap marks both chunks relevant, which is correct.
    """
    pieces = []
    for line, start, _ in lines:
        pieces.extend(split_paragraph(line, TARGET_WORDS, start)
                      if len(line.split()) > TARGET_WORDS else [(line, start, start + len(line))])

    chunks, buf, heading, buf_heading = [], [], "", ""

    def emit():
        body = "\n".join(p[0] for p in buf)
        chunks.append((body, buf_heading, buf[0][1], buf[-1][2]))
        tail = overlap_tail(body, OVERLAP_WORDS)
        # Locate the tail inside the span just emitted, so the next chunk's span starts
        # where its inherited text actually begins.
        # Where does the tail begin in the file? Counting WORDS is exact, where searching
        # for its text is not: the tail joins pieces with spaces, so a tail spanning a
        # piece boundary never matches the body verbatim.
        n_tail = len(tail.split())
        starts = [m.start() for m in re.finditer(r"\S+", body)]
        at_body = starts[-n_tail] if 0 < n_tail <= len(starts) else 0
        tail_start, cursor = buf[0][1], 0
        for piece_text, piece_start, _ in buf:          # body = "\n".join(pieces)
            if cursor + len(piece_text) >= at_body:
                tail_start = piece_start + (at_body - cursor)
                break
            cursor += len(piece_text) + 1               # +1 for the joining newline
        return [(tail, tail_start, buf[-1][2])]

    for piece in pieces:
        if is_subheading(piece[0]):
            heading = piece[0]                               # labels whatever follows
        words = len(" ".join(p[0] for p in buf).split()) if buf else 0
        if buf and words + len(piece[0].split()) > MAX_WORDS:   # emit BEFORE overflowing
            buf, buf_heading = emit(), heading
            words = len(" ".join(p[0] for p in buf).split())
        if not buf:
            buf_heading = heading
        buf.append(piece)
        if words + len(piece[0].split()) >= TARGET_WORDS:
            buf, buf_heading = emit(), heading
    if buf and len(" ".join(p[0] for p in buf).split()) > OVERLAP_WORDS:   # not pure overlap
        chunks.append(("\n".join(p[0] for p in buf), buf_heading, buf[0][1], buf[-1][2]))
    return chunks

"""## 4. Build every chunk"""

sections = pd.read_csv(SECTIONS_CSV, dtype={"accession_number": str})
print(f"{len(sections)} sections from {sections['accession_number'].nunique()} filings")

rows = []
for s in sections.itertuples():
    with open(os.path.join(SECTIONS_DIR, s.file), encoding="utf-8") as fh:
        lines = clean_section(fh.read())
    for i, (body, subheading, char_start, char_end) in enumerate(chunk_section(lines)):
        # The prefix is embedded WITH the body: it is what lets a chunk answer
        # "NVIDIA 2023 supply-chain risk" instead of matching any company's boilerplate.
        prefix = f"{s.ticker} fiscal {s.fiscal_year} 10-K | {SECTION_LABEL[s.section]}"
        if subheading:
            prefix += f" | {subheading}"
        rows.append(dict(
            chunk_id=f"{s.accession_number.replace('-', '')}_{s.section}_{i:04d}",
            ticker=s.ticker, company=s.company,
            fiscal_year=s.fiscal_year, calendar_year=s.calendar_year,
            section=s.section, subheading=subheading, chunk_index=i,
            accession_number=s.accession_number, report_date=s.report_date,
            doc_url=s.doc_url, words=len(body.split()),
            # Position in the section FILE (data/sections/<file>), not in the chunk text -
            # evaluation gold is a quote located in that file. See D-38.
            section_file=s.file, char_start=char_start, char_end=char_end,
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

print(f"\nChunks over the {MAX_WORDS}-word ceiling: {(chunks['words'] > MAX_WORDS).sum()}")
print(f"Chunks under 20 words: {(chunks['words'] < 20).sum()}")
print("Chunks still containing 'Table of Contents': "
      f"{chunks['text'].str.contains(r't\s?able of contents', case=False, regex=True).sum()}")
print(f"Chunks carrying a subheading: {(chunks['subheading'].fillna('') != '').mean():.0%}")

# Character spans must really locate the chunk inside its section file - this is what
# evaluation gold depends on (D-38). The span is checked from its END, because a chunk
# that inherited an overlap tail can begin either side of a removed furniture line, so its
# first characters are not always contiguous in the file.
bad_span, cache = [], {}
for r in chunks.itertuples():
    if r.section_file not in cache:
        with open(os.path.join(SECTIONS_DIR, r.section_file), encoding="utf-8") as fh:
            cache[r.section_file] = re.sub(r"\s+", " ", fh.read())
    span = re.sub(r"\s+", " ", open(os.path.join(SECTIONS_DIR, r.section_file),
                                    encoding="utf-8").read()[r.char_start:r.char_end])
    body = re.sub(r"\s+", " ", r.text.split("\n\n", 1)[1]).strip()
    if not span.strip().endswith(body[-40:]) or len(span) < len(body) * 0.8:
        bad_span.append(r.chunk_id)
print(f"Chunk spans that do not end on their own text: {len(bad_span)} "
      f"({len(bad_span) / len(chunks):.1%})")

print("\n--- sample chunk ---")
print(chunks.iloc[len(chunks) // 2]["text"][:700])

"""## 6. Write"""

summary = (chunks.groupby(["ticker", "fiscal_year", "section"])
           .agg(chunks=("chunk_id", "count"), words=("words", "sum")).reset_index())
chunks.to_csv(OUTPUT_CSV, index=False)
summary.to_csv(SUMMARY_CSV, index=False)
print(f"\nWrote {len(chunks):,} rows -> {OUTPUT_CSV}")
print(f"Wrote {len(summary)} rows -> {SUMMARY_CSV}")
