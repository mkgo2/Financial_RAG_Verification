"""Path_A_Sections.ipynb

SEC EDGAR ingestion pipeline - Capstone
Step 7 / Path A: 10-K HTML -> Item 1A (Risk Factors) and Item 7 (MD&A) as clean text.

Reads  : filings_10k_10yr.csv   (the index built by ingestion_pipeline.py)
Writes : sections/<accession>_<section>.txt
         sections_index.csv     (one row per filing x section, with length checks)

This is the qualitative half of the corpus. Numbers come from SQL (Path B); this text is
what gets chunked, embedded and quoted, so every chunk must carry the same keys the SQL
side uses (ticker, fiscal_year, calendar_year, accession_number).

The hard part is not downloading - it is knowing where a section starts and ends:
  - the table of contents repeats every heading, so the FIRST match is usually the TOC
  - cross-references ("see Item 1A") look like headings
  - the end marker moved: Item 1A ran to Item 1B, but recent filings insert Item 1C
    (Cybersecurity, mandatory from Dec 2023)
  - some filings incorporate MD&A by reference to an exhibit, so there is nothing to extract
Defence: take the LONGEST plausible span, then check lengths and flag anything odd.

Colab: runs top-to-bottom.
"""

"""## 0. Imports"""

import os
import re
import time
from html import unescape

import pandas as pd
import requests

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

HEADERS       = {"User-Agent": "Student mokshgoelwork@gmail.com"}
REQUEST_PAUSE = 0.2

INDEX_CSV    = os.path.join(DATA_DIR, "filings_10k_10yr.csv")
SECTIONS_DIR = os.path.join(DATA_DIR, "sections")
OUTPUT_CSV   = os.path.join(DATA_DIR, "sections_index.csv")
CACHE_DIR    = os.path.join(DATA_DIR, "cache", "filings")   # raw HTML, re-fetchable

# Set to a list of (ticker, fiscal_year) to try the extraction on a few filings first;
# None runs all 96. The sample below is deliberately the awkward ones: oldest format,
# newest (Item 1C), Meta's fb -> meta rename, AVGO's predecessor entity, ORCL's May year end.
SAMPLE = [("AMD", 2016), ("NVDA", 2026), ("META", 2022), ("AVGO", 2016), ("ORCL", 2020)]
LIMIT_TO = None          # SAMPLE while iterating on the patterns, None for all 96

# A real section is thousands of characters. Anything shorter means the match landed on a
# table-of-contents row or a cross-reference, or the section is incorporated by reference.
MIN_CHARS = 5_000

# Heading patterns. Two quirks of real filings are handled here:
#  - \s matches newlines, so a heading split across table cells ("Item 1A." | "Risk
#    Factors") still matches once the tags are stripped;
#  - filings style the first letter of a heading separately (a drop cap), which strips to
#    "R ISK F ACTORS" / "ITEM 1. B USINESS" / "T able of Contents". phrase() therefore
#    allows one optional space after each word's first letter.
SEP = r"\s*[.:\-–—]?\s*"

def phrase(words):
    """A heading phrase, tolerant of styling splits inside words.

    Filings wrap parts of a heading in their own styled elements, which strips to
    "ITEM 1. B USINESS", "RIS K FACTORS" or "T able of Contents" - the break can fall
    anywhere in the word. So allow an optional SPACE (never a newline, which would let
    two headings run together) between any two letters, and any whitespace between words.
    """
    return r"\s+".join(r"[ ]?".join(word) for word in words.split())

SECTIONS = {
    "risk_factors": {
        # MSFT and ORCL print the heading without the "Item 1A" label (it sits in its own
        # table cell), hence the bare second pattern in each list.
        "start": [rf"item{SEP}1a{SEP}" + phrase("risk factors"),
                  r"^" + phrase("risk factors") + r"$"],
        "end":   [rf"item{SEP}1b{SEP}" + phrase("unresolved"),
                  rf"item{SEP}1c{SEP}" + phrase("cybersecurity"),   # mandatory from Dec 2023
                  rf"item{SEP}2{SEP}" + phrase("propert"),
                  r"^" + phrase("unresolved staff comments") + r"$",
                  r"^" + phrase("cybersecurity") + r"$",
                  r"^" + phrase("properties") + r"$"],
    },
    "mda": {
        # (?!a) keeps "Item 7" from matching "Item 7A"
        "start": [rf"item{SEP}7(?!a){SEP}" + phrase("management") + r".{0,3}s\s+" + phrase("discussion"),
                  r"^" + phrase("management") + r".{0,3}s\s+" + phrase("discussion and analysis")],
        "end":   [rf"item{SEP}7a{SEP}" + phrase("quantitative"),
                  rf"item{SEP}8{SEP}" + phrase("financial statements"),
                  r"^" + phrase("quantitative and qualitative disclosures"),
                  r"^" + phrase("financial statements and supplementary data") + r"$"],
    },
}

"""## 2. Fetch and clean"""

def decode(raw):
    """Filings before ~2019 are Windows-1252, later ones UTF-8, and none of them say so
    reliably. Guessing wrong turns every apostrophe and dash into a replacement char."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def get_filing_html(doc_url, accession):
    """The 10-K as filed, cached on disk. One fetch per filing, ever."""
    path = os.path.join(CACHE_DIR, f"{accession.replace('-', '')}.html")
    if os.path.exists(path):
        with open(path, "rb") as f:
            return decode(f.read())
    for attempt in range(3):
        try:
            r = requests.get(doc_url, headers=HEADERS, timeout=120)
            r.raise_for_status()
            time.sleep(REQUEST_PAUSE)
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(path, "wb") as f:
                f.write(r.content)
            return decode(r.content)
        except requests.exceptions.RequestException as e:
            print(f"    [retry {attempt + 1}/3] {e}")
            time.sleep(2 ** attempt)
    return None


def html_to_text(html):
    """Readable text with paragraph structure kept.

    Inline XBRL puts a large hidden <ix:header> block at the top of modern filings - it
    holds tagged facts, not prose, and would otherwise land inside Item 1A.
    """
    html = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?is)<ix:header.*?</ix:header>", " ", html)
    html = re.sub(r"(?s)<!--.*?-->", " ", html)
    html = re.sub(r"(?i)<(br|/p|/div|/tr|/h[1-6]|/li|/table)[^>]*>", "\n", html)
    text = unescape(re.sub(r"(?s)<[^>]+>", " ", html)).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


def headings(text, pattern, start_at=0):
    """Matches that are real headings, not cross-references.

    A heading OWNS its line: nothing before it on that line, and nothing after it except
    perhaps a page number. A cross-reference ("...described in Part I, Item 1A Risk
    Factors in this Annual Report...") always sits inside a sentence, which is what the
    two length tests below reject. This is what stops the extract starting inside the
    forward-looking-statements paragraph.
    """
    for m in re.finditer(pattern, text[start_at:], re.I | re.M):
        s, e = start_at + m.start(), start_at + m.end()
        line_start = text.rfind("\n", 0, s) + 1
        line_end = text.find("\n", e)
        line_end = len(text) if line_end == -1 else line_end
        before = text[line_start:s].strip(" \"'*“‘’")
        after = text[e:line_end].strip()
        if before or len(after) > 120:          # mid-sentence -> a reference, not a heading
            continue
        yield s, e


def extract_section(text, start_pats, end_pats):
    """Text from a section's heading to the next section's heading.

    Candidates are tried in document order and the first PLAUSIBLE one wins: the table of
    contents fails because its next heading is the very next TOC row, giving a span of a
    few characters. Falls back to the longest raw match only if nothing qualifies, and the
    caller flags that case.
    """
    fallback = None
    starts = sorted({h for pat in start_pats for h in headings(text, pat)})
    for s, e in starts:
        ends = [x[0] for pat in end_pats for x in headings(text, pat, start_at=e)]
        stop = min(ends) if ends else len(text)
        body = text[s:stop].strip()
        if len(body) >= MIN_CHARS:
            return body, s, stop, ""
        if fallback is None or len(body) > len(fallback[0]):
            fallback = (body, s, stop)
    if fallback:
        return (*fallback, "fallback: no span reached the minimum length")
    return "", None, None, "not found"

"""## 3. Extract every section"""

index = pd.read_csv(INDEX_CSV, dtype={"cik_padded": str, "accession_number": str},
                    parse_dates=["report_date", "filing_date"])
todo = index
if LIMIT_TO:
    keys = set(LIMIT_TO)
    todo = index[[(t, fy) in keys for t, fy in zip(index["ticker"], index["fiscal_year"])]]
print(f"Extracting from {len(todo)} filings\n")

os.makedirs(SECTIONS_DIR, exist_ok=True)
rows = []

for f in todo.itertuples(index=False):
    html = get_filing_html(f.doc_url, f.accession_number)
    if html is None:
        print(f"{f.ticker} FY{f.fiscal_year}: DOWNLOAD FAILED")
        continue
    text = html_to_text(html)

    got = []
    for name, pats in SECTIONS.items():
        body, start, stop, flag = extract_section(text, pats["start"], pats["end"])
        if body and not flag and len(body) < MIN_CHARS:
            flag = "too short"
        path = ""
        if body:
            path = os.path.join(SECTIONS_DIR, f"{f.accession_number.replace('-', '')}_{name}.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(body)
        rows.append(dict(
            ticker=f.ticker, company=f.company,
            fiscal_year=f.fiscal_year, calendar_year=f.calendar_year,
            accession_number=f.accession_number, report_date=f.report_date, section=name,
            chars=len(body), words=len(body.split()),
            doc_chars=len(text), start_pos=start, flag=flag,
            file=os.path.basename(path), doc_url=f.doc_url,
        ))
        got.append(f"{name}:{len(body):,}{'!' if flag else ''}")
    print(f"{f.ticker} FY{f.fiscal_year} ({len(text):,} chars) | {' | '.join(got)}")

sections = pd.DataFrame(rows)

"""## 4. Checks"""

print("\nFlags:")
bad = sections[sections["flag"] != ""]
print(bad[["ticker", "fiscal_year", "section", "chars", "flag"]].to_string(index=False)
      if len(bad) else "  none")

print("\nSection length by section (chars):")
print(sections.groupby("section")["chars"].describe()[["count", "min", "50%", "max"]].to_string())

print("\nShortest 5 - the ones most likely to be wrong:")
print(sections.nsmallest(5, "chars")[["ticker", "fiscal_year", "section", "chars"]]
      .to_string(index=False))

sections.to_csv(OUTPUT_CSV, index=False)
print(f"\nWrote {len(sections)} rows -> {OUTPUT_CSV}")
print(f"Section text -> {SECTIONS_DIR}")
