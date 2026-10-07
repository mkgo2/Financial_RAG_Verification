# -*- coding: utf-8 -*-
"""Trace the cleaning of ONE filing, regex by regex.

A teaching script, not part of the pipeline. It reproduces the two cleaning stages and
prints what each step searched for, how many matches it found, and exactly what it
removed, so the before/after of every regex is visible.

  Stage A  path_a_sections.py :146  html_to_text()   raw HTML -> structured text
  Stage B  path_a_chunks.py   :83   clean_section()  section text -> embeddable text

Reads only cached/derived files, writes nothing.

    python analysis/trace_cleaning.py
    python analysis/trace_cleaning.py --ticker AAPL --year 2024 --section mda
    python analysis/trace_cleaning.py --samples 12      # more removed lines per step
    python analysis/trace_cleaning.py --skip-html       # Stage B only

The patterns below are COPIES of the ones in scripts/ (those modules run a whole
pipeline on import, so they cannot be imported). check_no_drift() re-reads the source
files and warns if a pattern here no longer appears there.
"""

import argparse
import os
import re
import sys
from collections import Counter
from html import unescape

import pandas as pd

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT         = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR     = os.path.join(ROOT, "data")
SECTIONS_DIR = os.path.join(DATA_DIR, "sections")
SECTIONS_CSV = os.path.join(DATA_DIR, "sections_index.csv")
CACHE_DIR    = os.path.join(DATA_DIR, "cache", "filings")

NL = "\n"
W  = 92

# ---------------------------------------------------------------- printing helpers

def rule(title, ch="="):
    print(NL + ch * W)
    print(title)
    print(ch * W)


def step(label, pattern, why):
    print(NL + f"--- {label}")
    print(f"    regex : {pattern}")
    print(f"    why   : {why}")


def show(label, items, limit, indent="      "):
    items = list(items)
    if not items:
        print(f"{indent}({label}: none)")
        return
    print(f"{indent}{label}:")
    for it in items[:limit]:
        one = it if len(it) <= 110 else it[:107] + "..."
        print(f"{indent}  | {one!r}")
    if len(items) > limit:
        print(f"{indent}  | ... and {len(items) - limit:,} more")


def delta(before, after, unit="chars"):
    gone = len(before) - len(after)
    pct = (gone / len(before) * 100) if before else 0
    print(f"      size  : {len(before):,} -> {len(after):,} {unit}  "
          f"(-{gone:,} {unit}, {pct:.2f}% of the input)")

# ---------------------------------------------------------------- Stage A patterns
# Copied from scripts/path_a_sections.py :152-158

A_SCRIPT_STYLE = r"(?is)<(script|style)[^>]*>.*?</\1>"
A_IX_HEADER    = r"(?is)<ix:header.*?</ix:header>"
A_COMMENTS     = r"(?s)<!--.*?-->"
A_BLOCK_TAGS   = r"(?i)<(br|/p|/div|/tr|/h[1-6]|/li|/table)[^>]*>"
A_ANY_TAG      = r"(?s)<[^>]+>"

# ---------------------------------------------------------------- Stage B patterns
# Copied from scripts/path_a_chunks.py :72-80, each with a plain-English note.

FURNITURE = [
    (r"^t\s?able\s+of\s+contents$",
     "the TOC back-link printed on every page. 't able' is not a typo: filings style the "
     "first letter separately, which strips to 'T able of Contents' (NOTES I-18)"),
    (r"^\d{1,4}$",
     "a line that is nothing but 1-4 digits = a page number"),
    (r"^page\s+\d+(\s+of\s+\d+)?$",
     "the spelled-out page footer, 'Page 12' or 'Page 12 of 140'"),
    (r"^part\s+[ivx]+$",
     "a bare 'PART I' / 'PART II' divider line (roman numerals only)"),
    (r"^item\s+\d+[a-c]?\.?$",
     "a bare 'Item 1A.' marker with no title after it; the real heading has text after "
     "it and survives"),
    (r"^[-–—\s]*$",
     "a rule line of hyphens / en-dashes / em-dashes - and, because * allows zero "
     "characters, the EMPTY line too"),
]
REPEAT_MIN = 4     # clean_section(repeat_min=4)
SHORT_LINE = 80    # clean_section(short_line=80)


def check_no_drift():
    """Warn if a pattern copied above no longer appears in the real scripts."""
    pairs = [("scripts/path_a_sections.py",
              [A_SCRIPT_STYLE, A_IX_HEADER, A_COMMENTS, A_BLOCK_TAGS, A_ANY_TAG]),
             ("scripts/path_a_chunks.py", [p for p, _ in FURNITURE])]
    stale = []
    for rel, pats in pairs:
        with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
            src = fh.read()
        stale += [(rel, p) for p in pats if p not in src]
    if stale:
        print("WARNING - these patterns no longer match the pipeline source:")
        for rel, p in stale:
            print(f"  {rel}: {p}")
        print("  (the trace below explains code that has since changed)")
    else:
        print("drift check: every pattern below is verbatim from scripts/  [ok]")

# ---------------------------------------------------------------- pick the filing

def pick_worst(idx):
    """The section where the REPEAT rule removes most lines that FURNITURE did not catch.

    Worth having, because on a tidy risk-factors section the repeat rule fires zero times
    (everything repeated is already a fixed pattern) and you cannot see it work.
    """
    furn_re = re.compile("|".join(p for p, _ in FURNITURE), re.I)
    best = None
    for s in idx.itertuples():
        with open(os.path.join(SECTIONS_DIR, s.file), encoding="utf-8") as fh:
            lines = fh.read().split(NL)
        counts = {}
        for ln in lines:
            t = ln.strip()
            if t and len(t) <= SHORT_LINE:
                counts[t] = counts.get(t, 0) + 1
        hit = sum(1 for ln in lines for t in [ln.strip()]
                  if t and not furn_re.match(t) and len(t) <= SHORT_LINE
                  and counts[t] >= REPEAT_MIN)
        if best is None or hit > best[0]:
            best = (hit, s)
    print(f"--worst: {best[1].ticker} {best[1].fiscal_year} {best[1].section} - "
          f"{best[0]:,} lines dropped by the repeat rule alone")
    return best[1]


def pick(args):
    idx = pd.read_csv(SECTIONS_CSV, dtype={"accession_number": str})
    if args.worst:
        return pick_worst(idx)
    q = idx[idx["section"] == args.section]
    if args.ticker:
        q = q[q["ticker"] == args.ticker.upper()]
    if args.year:
        q = q[q["fiscal_year"] == args.year]
    if q.empty:
        print(f"No section matched ticker={args.ticker} year={args.year} "
              f"section={args.section}. Available:")
        print(idx.groupby(["ticker", "section"])["fiscal_year"]
                 .agg(lambda s: ", ".join(map(str, sorted(s)))).to_string())
        sys.exit(1)
    return q.sort_values("fiscal_year").iloc[-1]

# ---------------------------------------------------------------- Stage A

def stage_a(html, n):
    rule("STAGE A - path_a_sections.py  html_to_text():  raw HTML -> structured text")
    print(NL + f"raw HTML: {len(html):,} chars, {html.count(NL):,} newlines")
    print("first 300 chars of the file as it arrived from EDGAR:")
    print("      | " + repr(html[:300]))

    cur = html

    step("A1  drop <script> and <style> blocks", A_SCRIPT_STYLE,
         "code and CSS, not prose. (?is) = dotall + ignore case; the \\1 backreference "
         "ties the closing tag to the opening one, so <script> cannot be closed by </style>")
    hits = [m.group(0) for m in re.finditer(A_SCRIPT_STYLE, cur)]
    print(f"      found : {len(hits):,} block(s), {sum(map(len, hits)):,} chars")
    show("removed", (h.replace(NL, " ")[:100] for h in hits), n)
    nxt = re.sub(A_SCRIPT_STYLE, " ", cur); delta(cur, nxt); cur = nxt

    step("A2  drop the inline-XBRL header", A_IX_HEADER,
         "modern filings open with a large hidden <ix:header> block of tagged facts. It "
         "is machine data, not prose, and would otherwise land inside Item 1A")
    hits = [m.group(0) for m in re.finditer(A_IX_HEADER, cur)]
    print(f"      found : {len(hits)} block(s), {sum(map(len, hits)):,} chars")
    for h in hits[:1]:
        print(f"      starts: {h[:150]!r}")
        print(f"      ends  : {h[-80:]!r}")
    nxt = re.sub(A_IX_HEADER, " ", cur); delta(cur, nxt); cur = nxt

    step("A3  drop HTML comments", A_COMMENTS,
         "editing notes and tool markers. Invisible in a browser, but plain text to a "
         "regex, so they would survive tag-stripping")
    hits = [m.group(0) for m in re.finditer(A_COMMENTS, cur)]
    print(f"      found : {len(hits):,} comment(s), {sum(map(len, hits)):,} chars")
    show("removed", (h.replace(NL, " ")[:100] for h in hits), n)
    nxt = re.sub(A_COMMENTS, " ", cur); delta(cur, nxt); cur = nxt

    step("A4  turn BLOCK-ending tags into newlines", A_BLOCK_TAGS,
         "the only step that CREATES structure. </p> </div> </tr> </table> </li> </h1-6> "
         "<br> are where a visual line break happens, so each becomes a newline. "
         "Everything else becomes a space in A5. Skip this and the filing is one long line")
    hits = [m.group(0) for m in re.finditer(A_BLOCK_TAGS, cur)]
    kinds = Counter(re.sub(r"[^a-z/0-9]", "", h.lower())[:6] for h in hits)
    print(f"      found : {len(hits):,} tag(s) -> {len(hits):,} new line breaks")
    print(f"      by tag: {dict(sorted(kinds.items(), key=lambda kv: -kv[1]))}")
    nxt = re.sub(A_BLOCK_TAGS, NL, cur)
    print(f"      lines : {cur.count(NL):,} -> {nxt.count(NL):,}")
    delta(cur, nxt); cur = nxt

    step("A5  delete every remaining tag, then decode entities", A_ANY_TAG,
         "replaced with a SPACE, never '': <b>Risk</b><b>Factors</b> must not become "
         "'RiskFactors'. Then unescape() turns &amp; &#8217; &nbsp; into real characters, "
         "and \\xa0 (non-breaking space) is forced to a plain space so .split() sees it")
    hits = [m.group(0) for m in re.finditer(A_ANY_TAG, cur)]
    print(f"      found : {len(hits):,} tag(s), {sum(map(len, hits)):,} chars")
    show("removed (sample)", (h.replace(NL, " ")[:90] for h in hits), n)
    tagless = re.sub(A_ANY_TAG, " ", cur)
    ents = re.findall(r"&[a-zA-Z#0-9]{2,8};", tagless)
    print(f"      entities decoded: {len(ents):,}   distinct: {sorted(set(ents))[:10]}")
    unesc = unescape(tagless)
    print(f"      \\xa0 non-breaking spaces replaced: {unesc.count(chr(160)):,}")
    nxt = unesc.replace("\xa0", " ")
    delta(cur, nxt); cur = nxt

    step("A6  squeeze spaces per line, strip each line, collapse blank runs",
         r"[ \t]+ -> ' '   per line .strip()   then  \n{3,} -> \n\n",
         "A5 left long runs of spaces where the tags used to be. The per-line .strip() is "
         "why section files are left-aligned - which is what later lets clean_section "
         "compare lines literally and count repeats")
    lines = cur.split(NL)
    squeezed = [re.sub(r"[ \t]+", " ", ln).strip() for ln in lines]
    changed = sum(1 for a, b in zip(lines, squeezed) if a != b)
    worst = max(lines, key=lambda ln: len(ln) - len(re.sub(r"[ \t]+", " ", ln).strip()))
    print(f"      lines touched: {changed:,} of {len(lines):,}")
    print(f"      worst line before: {worst[:100]!r}")
    print(f"             -> after  : {re.sub(r'[ \t]+', ' ', worst).strip()[:100]!r}")
    joined = NL.join(squeezed)
    runs = len(re.findall(r"\n{3,}", joined))
    print(f"      runs of 3+ newlines collapsed to one blank line: {runs:,}")
    nxt = re.sub(r"\n{3,}", NL + NL, joined)
    delta(cur, nxt); cur = nxt

    rule("Stage A result", "-")
    body = [ln for ln in cur.split(NL) if ln.strip()]
    print(f"{len(html):,} chars of HTML -> {len(cur):,} chars of text "
          f"({len(cur)/len(html):.1%} kept)")
    print(f"{len(cur.split(NL)):,} lines, of which {len(body):,} are non-empty")
    print(NL + "first 12 non-empty lines:")
    for ln in body[:12]:
        print(f"      | {ln[:100]}")
    return cur

# ---------------------------------------------------------------- Stage B

def stage_b(text, n):
    rule("STAGE B - path_a_chunks.py  clean_section():  section text -> embeddable text")
    lines = text.split(NL)
    blank = sum(1 for ln in lines if not ln.strip())
    short = sum(1 for ln in lines if ln.strip() and len(ln.strip()) <= SHORT_LINE)
    print(NL + f"input : {len(lines):,} lines  ({blank:,} blank, {short:,} short <= "
          f"{SHORT_LINE} chars, {len(lines)-blank-short:,} long)")
    print(f"        {len(text.split()):,} words, {len(text):,} chars")

    # ---- pass 1: the census. The real code builds this BEFORE deciding anything.
    rule("PASS 1  census: count every short non-empty line (nothing removed yet)", "-")
    print("      code  : if s and len(s) <= 80: counts[s] = counts.get(s, 0) + 1")
    print("      why   : real prose is long and unique. A line that is both SHORT and")
    print("              REPEATED is structure, not content - and this catches a")
    print("              company-specific running header without ever naming the company.")
    counts = {}
    for ln in lines:
        s = ln.strip()
        if s and len(s) <= SHORT_LINE:
            counts[s] = counts.get(s, 0) + 1
    repeaters = sorted(((c, s) for s, c in counts.items() if c >= REPEAT_MIN), reverse=True)
    top = max(n, 15)
    print(NL + f"      {len(counts):,} distinct short lines; {len(repeaters):,} repeat "
          f">= {REPEAT_MIN} times")
    print("      PASS 3 will delete every instance of these, most frequent first:")
    for c, s in repeaters[:top]:
        print(f"        {c:>4} x  {s[:84]!r}")
    if len(repeaters) > top:
        print(f"        ... and {len(repeaters)-top:,} more distinct lines")
    near = sorted(((c, s) for s, c in counts.items() if c == REPEAT_MIN - 1), reverse=True)
    print(NL + f"      just UNDER the threshold (appear {REPEAT_MIN-1}x, so KEPT) - this is")
    print("      where the repeat_min cutoff actually bites:")
    for c, s in near[:5]:
        print(f"        {c:>4} x  {s[:84]!r}")
    if not near:
        print("        (none)")

    # ---- pass 2: the fixed patterns, one at a time so each one's share is visible
    rule("PASS 2  the six FURNITURE regexes, applied one at a time", "-")
    print("      in the real code these are joined with | into ONE compiled regex")
    print("      (FURNITURE_RE) and tested with .match(s) - anchored at the start.")
    seen = set()
    for pat, why in FURNITURE:
        rx = re.compile(pat, re.I)
        hit = [ln.strip() for ln in lines if rx.match(ln.strip())]
        step(f"F  {pat}", pat, why)
        print(f"      matches: {len(hit):,} line(s)")
        uniq = sorted(set(h for h in hit if h), key=lambda s: -hit.count(s))
        show("distinct text removed", uniq, n)
        already = [u for u in uniq if u in seen]
        if already:
            print(f"      overlap: {len(already)} of these were already matched by an "
                  f"earlier pattern")
        if "" in hit:
            print(f"      note  : {hit.count(''):,} of these matches are EMPTY lines. '*'")
            print("              matches zero characters, so this pattern is also what")
            print("              deletes every blank line. Blank-line paragraph structure")
            print("              does NOT survive cleaning - which is exactly why")
            print("              chunk_section() splits on LINES, not blank blocks (I-19).")
        seen.update(uniq)

    # ---- pass 3: the real keep loop
    rule("PASS 3  the keep loop: both tests together, in document order", "-")
    print("      for each line:  s = ln.strip()")
    print("                      if FURNITURE_RE.match(s):              drop")
    print("                      if s and len(s) <= 80 and counts[s] >= 4: drop")
    print("                      else:                                  keep s")
    furn_re = re.compile("|".join(p for p, _ in FURNITURE), re.I)
    kept, d_furn, d_rep, trace = [], [], [], []
    for ln in lines:
        s = ln.strip()
        if furn_re.match(s):
            d_furn.append(s)
            trace.append(("DROP furniture", s))
            continue
        if s and len(s) <= SHORT_LINE and counts[s] >= REPEAT_MIN:
            d_rep.append(s)
            trace.append((f"DROP repeat x{counts[s]}", s))
            continue
        kept.append(s)
        trace.append(("keep", s))
    print(NL + f"      dropped by FURNITURE   : {len(d_furn):,} lines "
          f"({sum(1 for s in d_furn if not s):,} of them blank)")
    print(f"      dropped by REPEAT rule : {len(d_rep):,} lines")
    print(f"      kept                   : {len(kept):,} lines")
    print("      the two rules are tested in order, so furniture wins any tie.")

    print(NL + "      a real stretch of this filing, decision by decision:")
    start = next((i for i, (v, _) in enumerate(trace)
                  if v.startswith("DROP") and not v.endswith("furniture") and i > 20), None)
    if start is None:
        start = next((i for i, (v, _) in enumerate(trace) if v.startswith("DROP") and i > 20), 30)
    for verdict, s in trace[max(0, start - 5): start + 15]:
        mark = "  " if verdict == "keep" else "->"
        print(f"      {mark} [{verdict:<16}] {s[:76]!r}")

    # ---- the return expression
    rule(r"RETURN  re.sub(r'\n{3,}', '\n\n', '\n'.join(kept)).strip()", "-")
    joined = NL.join(kept)
    runs = len(re.findall(r"\n{3,}", joined))
    print(f"      join  : {len(kept):,} kept lines -> {len(joined):,} chars")
    print(f"      runs of 3+ newlines found: {runs:,}")
    if runs == 0:
        print("              zero - because PASS 2 already deleted every blank line. This")
        print("              sub is belt-and-braces: it would only matter if FURNITURE were")
        print("              ever loosened to stop eating blanks.")
    out = re.sub(r"\n{3,}", NL + NL, joined).strip()

    rule("Stage B result - this is what chunk_section() receives", "-")
    print(f"      lines : {len(lines):,} -> {len(out.split(NL)):,}")
    print(f"      words : {len(text.split()):,} -> {len(out.split()):,} "
          f"({len(out.split()) - len(text.split()):+,})")
    print(f"      chars : {len(text):,} -> {len(out):,} "
          f"({(len(text)-len(out))/len(text):.1%} removed)")
    saved = len(text.split()) - len(out.split())
    print(NL + f"      ~{saved:,} words of furniture removed from this one section. At")
    print(f"      ~1.3 tokens/word that is ~{saved*1.3:,.0f} tokens that would otherwise")
    print("      have been embedded as if it were content - and some of it would have")
    print("      sat at the top of a chunk as its first line.")
    print(NL + "      first 10 lines handed to chunk_section():")
    for ln in out.split(NL)[:10]:
        print(f"      | {ln[:100]}")
    return out

# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Trace the cleaning of one filing.")
    ap.add_argument("--ticker", default="NVDA")
    ap.add_argument("--year", type=int, default=None, help="default: the latest available")
    ap.add_argument("--section", default="risk_factors", choices=["risk_factors", "mda"])
    ap.add_argument("--samples", type=int, default=6,
                    help="how many removed items to print per step (default 6)")
    ap.add_argument("--skip-html", action="store_true", help="Stage B only")
    ap.add_argument("--worst", action="store_true",
                    help="ignore --ticker/--year/--section and trace the section where the "
                         "repeat-frequency rule removes the most lines")
    args = ap.parse_args()

    print(f"ROOT = {ROOT}")
    check_no_drift()

    s = pick(args)
    rule(f"{s.ticker} ({s.company})   fiscal {s.fiscal_year}   {s.section}")
    print(f"accession : {s.accession_number}")
    print(f"section   : {s.file}   ({s.chars:,} chars, {s.words:,} words)")
    print(f"extracted : from char {s.start_pos:,} of a {s.doc_chars:,}-char document"
          f"   flag={s.flag if isinstance(s.flag, str) and s.flag else '(none)'}")
    print(f"source    : {s.doc_url}")

    html_path = os.path.join(CACHE_DIR, f"{s.accession_number.replace('-', '')}.html")
    if args.skip_html:
        pass
    elif os.path.exists(html_path):
        with open(html_path, encoding="utf-8", errors="replace") as fh:
            stage_a(fh.read(), args.samples)
        rule("BETWEEN THE TWO STAGES", "-")
        print("Stage A produced text for the WHOLE 10-K. path_a_sections.py then used")
        print("headings() + extract_section() to slice out this one section and wrote it to")
        print(f"  data/sections/{s.file}")
        print(f"That slice starts at char {s.start_pos:,} of {s.doc_chars:,} and is exactly")
        print("what Stage B reads below. (The slicing itself is Step 7's story, not cleaning.)")
    else:
        print(NL + f"(no cached HTML at {html_path} - skipping Stage A)")

    with open(os.path.join(SECTIONS_DIR, s.file), encoding="utf-8") as fh:
        stage_b(fh.read(), args.samples)


if __name__ == "__main__":
    main()
