# -*- coding: utf-8 -*-
"""label_helper.py

SEC EDGAR ingestion pipeline - Capstone
Labelling aid for eval/evaluation_set.xlsx (closes the mechanical half of NOTES O-18).

Reads  : eval/evaluation_set.xlsx     the question set (build_eval_set.py)
         data/sections_index.csv      one row per filing x section, with accession + file
         data/sections/*.txt          the section text that labels are read from
         data/chunks.csv              only for check, to derive chunk-level gold
Writes : reports/label_filings.csv    resolved accession numbers per question (paste-ready)
         reports/label_audit.csv      one row per question: does the topic appear at all
         reports/label_packs/<id>.md  a reading pack per question (pack)
         reports/label_spans.csv      check: pasted gold_quote -> character span + chunks

It does NOT write answers. gold_quote and gold_answer stay yours: this only decides which
filings a question can be answered from and puts the candidate paragraphs in front of you.

Labelling independence (EVALUATION_PLAN Phase 1): candidates here are found by LEXICAL
term matching over the section text, never by the dense retriever under test, so the
labels do not inherit the embedding model's blind spots. The caveat to state in the
write-up: a lexical aid shares a blind spot with a BM25 retriever, so Phase 4's hybrid
comparison is the one result this tooling could flatter. Paragraphs are shown with their
neighbours and the whole section is one command away, so a quote can always be found by
reading rather than by matching.

Usage (from anywhere):
    python scripts/label_helper.py audit                 # which questions have textual support
    python scripts/label_helper.py filings               # accession numbers for every question
    python scripts/label_helper.py show L6               # candidate paragraphs for one question
    python scripts/label_helper.py show L6 --terms openai,partnership --top 15
    python scripts/label_helper.py pack                  # reading packs for all 80 answerable
    python scripts/label_helper.py pack L1 L5 H14         # ... or just these
    python scripts/label_helper.py dump L6               # the full section text, to read
    python scripts/label_helper.py check                 # verify pasted quotes -> spans
"""

"""## 0. Imports"""

import os
import re
import sys
import time
import argparse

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

DATA_DIR     = os.path.join(ROOT, "data")
EVAL_DIR     = os.path.join(ROOT, "eval")
REPORTS_DIR  = os.path.join(ROOT, "reports")
SECTIONS_DIR = os.path.join(DATA_DIR, "sections")
SECTIONS_CSV = os.path.join(DATA_DIR, "sections_index.csv")
CHUNKS_CSV   = os.path.join(DATA_DIR, "chunks.csv")
EVAL_XLSX    = os.path.join(EVAL_DIR, "evaluation_set.xlsx")
PACK_DIR     = os.path.join(REPORTS_DIR, "label_packs")

SHEETS = ("quant", "qualitative", "hybrid")

# A gold quote is a passage someone can read, so candidates are scored at paragraph level
# and anything outside this band is a heading or a page of boilerplate, not a quote.
MIN_WORDS, MAX_WORDS = 15, 260
WINDOW_WORDS = 110      # a long risk factor is cut into windows of about this many words
TOP_DEFAULT = 8
MIN_QUOTE_CHARS = 25   # below this a gold_quote is a marker or a slip, not a passage

"""## 2. Query terms

The question text is the query. Stopwords and the company's own name go out (the whole
file is that company, so the name separates nothing), and a small map adds the vocabulary
a filing uses for a topic the question names in plainer words - "foundry" for TSMC,
"export" for the licence language. Override with --terms whenever the map is wrong: it is
a convenience, not a claim about the corpus.
"""

STOP = set("""a an and are as at be by did do does for from had has have how in into is it its
of on or that the their there these this those to was were what when where which who why will
with about say says said describe describes description give gave given tell us our we
company companies filing filings annual report reports item items year years percentage
much many more most consistent reported value change changed compare compared each both"""
           .split())

COMPANY_WORDS = set("""nvidia nvda amd advanced micro devices broadcom avgo micron mu microsoft
msft alphabet google googl meta facebook palantir pltr amazon amzn oracle orcl""".split())

SYNONYMS = {
    "supply":        ["supply chain", "foundry", "capacity", "wafer", "substrate", "lead time"],
    "foundries":     ["foundry", "TSMC", "third-party", "wafer", "subcontract"],
    "foundry":       ["foundry", "TSMC", "wafer", "subcontract"],
    "export":        ["export control", "license", "licence", "China", "Bureau of Industry"],
    "china":         ["China", "export", "license", "Hong Kong"],
    "competition":   ["compete", "competitors", "competitive"],
    "competitors":   ["compete", "competition", "competitive"],
    "cloud":         ["cloud", "OCI", "Azure", "AWS", "infrastructure"],
    "cybersecurity": ["cyber", "security incident", "breach", "intrusion", "ransomware"],
    "pricing":       ["price", "pricing", "average selling price", "oversupply", "cyclical"],
    "cycles":        ["cyclical", "cycle", "oversupply", "downturn", "demand"],
    "regulatory":    ["regulation", "regulatory", "legislation", "law", "authorities"],
    "european":      ["European Union", "Europe", "EU", "Digital Markets", "GDPR"],
    "subsidies":     ["CHIPS Act", "grant", "subsidy", "incentive", "investment tax credit"],
    "government":    ["government", "federal", "agencies", "public sector", "contract"],
    "concentration": ["concentration", "largest customers", "significant portion", "five customers"],
    "customer":      ["customer", "customers", "concentration"],
    "capital":       ["capital expenditure", "capital expenditures", "purchases of property"],
    "expenditure":   ["capital expenditure", "property and equipment", "data center"],
    "capex":         ["capital expenditure", "property and equipment"],
    "margin":        ["gross margin", "operating margin", "margin"],
    "gross":         ["gross margin", "cost of revenue", "cost of sales"],
    "operating":     ["operating income", "operating expenses", "operating margin"],
    "revenue":       ["revenue", "net revenue", "net sales"],
    "profitable":    ["profitability", "net income", "profitable"],
    "stock-based":   ["stock-based compensation", "share-based"],
    "compensation":  ["stock-based compensation", "share-based compensation"],
    "acquisition":   ["acquisition", "acquire", "integration", "integrate"],
    "integrating":   ["integration", "integrate", "acquisition"],
    "vmware":        ["VMware"],
    "openai":        ["OpenAI", "artificial intelligence", "partnership"],
    "artificial":    ["artificial intelligence", "machine learning", "generative"],
    "infrastructure": ["infrastructure", "data center", "data centre", "capacity"],
    "data":          ["data center", "data centre"],
    "centre":        ["data center", "data centre"],
    "demand":        ["demand", "forecast", "order", "backlog"],
    "inventory":     ["inventory", "inventories", "purchase commitment"],
    "advertising":   ["advertising", "advertisers", "ad revenue"],
    "employees":     ["employees", "headcount", "personnel"],
    "restructuring": ["restructuring", "severance", "workforce reduction"],
    "tax":           ["income tax", "effective tax rate", "provision for income taxes"],
    "rnd":           ["research and development"],
    "research":      ["research and development"],
}


def query_terms(question, metric=None):
    """Content words of the question, plus the filing's vocabulary for the topics it names."""
    words = re.findall(r"[a-z0-9\-]+", question.lower())
    terms, seen = [], set()

    def add(t):
        if t.lower() not in seen:
            seen.add(t.lower())
            terms.append(t)

    for w in words:
        if w in STOP or w in COMPANY_WORDS or len(w) < 3 or w.isdigit():
            continue
        add(w)
        for syn in SYNONYMS.get(w, []):
            add(syn)
    if isinstance(metric, str) and metric.strip():
        for syn in SYNONYMS.get(metric.split("_")[0], [metric.replace("_", " ")]):
            add(syn)
    return terms


"""## 3. Loading"""

def load_questions():
    # `fill` refuses to run while Excel holds the workbook, because writing would fail
    # anyway (O-25). Reading succeeds - but it reads the last SAVED version, so labelling
    # in Excel and running `check` without saving reports the previous state and looks
    # like the new quotes were rejected. Warn rather than refuse: reading a saved file
    # with Excel open is legitimate, it just has to say which version it got.
    lock = os.path.join(os.path.dirname(EVAL_XLSX), "~$" + os.path.basename(EVAL_XLSX))
    if os.path.exists(lock):
        saved = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(EVAL_XLSX)))
        print(f"NOTE {os.path.basename(EVAL_XLSX)} is open in Excel. Reading the version "
              f"saved at {saved} - anything edited since is not in it. Save in Excel "
              f"(Ctrl+S) and re-run to pick it up.\n")
    out = []
    for sheet in SHEETS:
        d = pd.read_excel(EVAL_XLSX, sheet)
        d["sheet"] = sheet
        out.append(d)
    q = pd.concat(out, ignore_index=True)
    q["question_id"] = q["question_id"].astype(str).str.strip()
    return q


def load_sections():
    s = pd.read_csv(SECTIONS_CSV)
    s["calendar_year"] = s["calendar_year"].astype(int)
    return s


def section_text(row):
    with open(os.path.join(SECTIONS_DIR, row["file"]), encoding="utf-8") as fh:
        return fh.read()


def resolve_filings(q_row, sections):
    """Which filing x section can answer this question. Deterministic: ticker, calendar-year
    range, section. An empty result is a finding, not an error - that is what an
    out-of-corpus question looks like, and it confirms the unsupported label."""
    tick = str(q_row.get("expected_tickers", "") or "").strip()
    if not tick or tick.lower() == "nan":
        return sections.iloc[0:0]
    hits = sections[sections["ticker"].isin([t.strip().upper() for t in re.split(r"[;,]", tick)])]

    y0, y1 = q_row.get("expected_start_year"), q_row.get("expected_end_year")
    if pd.notna(y0) and pd.notna(y1):
        hits = hits[(hits["calendar_year"] >= int(y0)) & (hits["calendar_year"] <= int(y1))]

    sec = str(q_row.get("expected_section", "") or "").strip().lower()
    if sec in ("risk_factors", "mda"):
        hits = hits[hits["section"] == sec]
    return hits.sort_values(["ticker", "calendar_year", "section"])


"""## 4. Candidate paragraphs

Paragraph offsets are tracked while splitting, so every candidate already carries the
character span the span converter would compute - a quote pasted straight from a candidate
needs no searching at all.
"""

def paragraphs(text):
    # A single newline separates paragraphs in these files; blank lines are rare. I-19 hit
    # the same thing from the other side.
    out, pos = [], 0
    for m in re.finditer(r"\n[ \t ]*", text):
        out.append((pos, text[pos:m.start()]))
        pos = m.end()
    out.append((pos, text[pos:]))
    return [(start, p) for start, p in out if p.strip()]


def quotable_units(text):
    """Paragraphs, except that the recent filings put a whole risk factor - 500 to 1,000
    words - in one paragraph, and nobody pastes that as a gold quote. Long paragraphs are
    therefore cut into sentence windows, which keeps every unit something a person would
    actually quote while the character offsets stay exact."""
    units = []
    for start, para in paragraphs(text):
        if len(para.split()) <= MAX_WORDS:
            units.append((start, para))
            continue
        sents = [(start + m.start(), m.group()) for m in
                 re.finditer(r"[^.!?]+(?:[.!?]+|$)", para) if m.group().strip()]
        i = 0
        while i < len(sents):
            win_start, buf, words = sents[i][0], [], 0
            while i < len(sents) and words < WINDOW_WORDS:
                buf.append(sents[i][1])
                words += len(sents[i][1].split())
                i += 1
            units.append((win_start, "".join(buf)))
    return units


# Typographic characters a 10-K is full of, folded to the ASCII a paste or an autocorrect
# is liable to produce. Filings carry these in quantity - 820 right single quotes and 1,573
# bullets in forty sections - and every one of them broke an otherwise correct quote: the
# search is an exact find, so a curly apostrophe turned straight was a NOT FOUND with no
# hint as to why. Folding BOTH sides makes the source of a paste irrelevant.
#
# Every entry is deliberately one character for one character. The span is recovered through
# `index`, which maps each kept character back to its position in the raw text, so a fold
# that changed length would silently shift char_start/char_end. A multi-character expansion
# (an ellipsis to three dots, say) does NOT belong here.
FOLD = {
    "‘": "'", "’": "'", "‚": "'", "′": "'",     # single quotes
    "“": '"', "”": '"', "„": '"', "″": '"',     # double quotes
    "–": "-", "—": "-", "―": "-", "−": "-",     # dashes, minus
    "•": "*", "◦": "*", "·": "*",                    # bullets
}

# Punctuation that strip_tags can leave a space in front of, because the mark sat in its
# own HTML element: the section text holds "Cash flows from operating activities : " where
# the filing renders "activities:". Whitespace collapsing alone does not reconcile those -
# one space is not no space - so a correctly copied heading was NOT FOUND.
#
# Dropping the space is a DELETION, not a substitution, which is why it is safe here: `out`
# and `index` are appended in lockstep, so removing from both keeps every remaining
# character paired with its true position in the raw text. The collapsing branch above
# already relies on this. A length-changing *substitution* would not be safe (see FOLD).
TIGHTEN = set(":;,.!?%)]}")

# A list bullet is markup, not content. Item 1A is written almost entirely in bulleted
# lists, and the filing text carries the marker while a quote copied out of it usually does
# not: the section reads "* changes in fiscal policies" and the pasted passage reads
# "changes in fiscal policies". Six of eight NOT FOUND quotes on 2026-11-17 were only this.
#
# Dropped from BOTH sides, and only at a token boundary - a bullet follows whitespace or
# starts the text, so "5*3" keeps its asterisk and cannot be mistaken for a list. Like
# TIGHTEN this is a deletion, so `out` and `index` stay in lockstep and spans stay exact.
BULLETS = set("*")

# Page furniture. The HTML carries a running header on every page, and strip_tags lands it
# in the middle of a sentence: "...our products.22 table of contents we are selling...".
# 2,398 occurrences across 136 of the 192 section files, so any quote long enough to cross
# a page break hits one, and a reader copying the passage skips it without noticing.
#
# Removed as a POST-PASS rather than inside the loop, because it spans many characters:
# `out` and `index` are parallel, so deleting the same slice from both keeps every
# surviving character paired with its true position. A single space is left behind when
# the furniture interrupts mid-sentence, and nothing when it follows punctuation - which is
# where page breaks actually fall, and where the whitespace rule above has already removed
# the space on the quote's side.
#
# The real fix belongs upstream in path_a_sections.py, so the text never contains this at
# all. That is not available now: changing the section text moves every chunk boundary,
# which invalidates both embeddings and every gold span already resolved.
TOC = re.compile(r"\s*\d*\s*table of contents\s*")


def normalise(text):
    """Lowercase, runs of whitespace collapsed to one space, typographic characters folded
    to ASCII, list bullets dropped, plus the position in the ORIGINAL text of every
    character kept - which is what turns a found quote into an exact span."""
    out, index, prev_space = [], [], False
    for i, ch in enumerate(text):
        if ch.isspace():
            # Whitespace on EITHER side of punctuation is insignificant. Before the mark
            # it is a strip_tags artefact ("activities : "); after it, the paste is what
            # loses it - a bulleted risk factor copied out of Item 1A arrives as
            # "limited to:changes" where the filing reads "limited to: * changes", because
            # the line break before the bullet did not survive. Dropping it on both sides
            # reconciles them whichever side lost it.
            if prev_space or (out and out[-1] in TIGHTEN):
                prev_space = True
                continue
            out.append(" ")
            prev_space = True
        else:
            c = FOLD.get(ch) or ch.lower()
            # A bullet at a token boundary is list markup: drop it and let the whitespace
            # rule collapse what is left, so "* changes" and "changes" both become
            # " changes". prev_space stays True so the following space is swallowed too.
            # A bullet is markup wherever a token could start: at the beginning, after a
            # space, or straight after punctuation - that last case because the rule above
            # has just swallowed the space that used to separate them.
            if c in BULLETS and (not out or out[-1] == " " or out[-1] in TIGHTEN):
                prev_space = True          # swallow the space that follows the bullet too
                continue
            if c in TIGHTEN and out and out[-1] == " ":
                out.pop()
                index.pop()
            out.append(c)
            prev_space = False
        index.append(i)

    flat = "".join(out)
    hits = list(TOC.finditer(flat))
    if hits:
        kept_text, kept_index, prev = [], [], 0
        for m in hits:
            s, e = m.span()
            # Mid-sentence the furniture separates two words, so one space has to survive
            # or they weld together. After punctuation nothing survives, which is what the
            # quote's own text looks like once the whitespace rule has run on it.
            gap = " " if s and flat[s - 1] not in TIGHTEN else ""
            kept_text.append(flat[prev:s] + gap)
            kept_index.extend(index[prev:s] + ([index[s]] if gap else []))
            prev = e
        kept_text.append(flat[prev:])
        kept_index.extend(index[prev:])
        flat, index = "".join(kept_text), kept_index
        return flat, index
    return flat, index


def score_paragraph(para, terms):
    low = para.lower()
    distinct = sum(1 for t in terms if t.lower() in low)
    total = sum(low.count(t.lower()) for t in terms)
    return distinct, total


def candidates(q_row, sections, terms, top=TOP_DEFAULT, min_distinct=None):
    """Two distinct terms in one passage by default; if nothing clears that bar the search
    is retried at one, because an empty candidate list should mean "go and read the
    section", not "the aid gave up quietly"."""
    if min_distinct is None:
        c = candidates(q_row, sections, terms, top, min_distinct=min(2, len(terms)))
        return c if len(c) else candidates(q_row, sections, terms, top, min_distinct=1)
    rows = []
    for _, f in resolve_filings(q_row, sections).iterrows():
        text = section_text(f)
        for start, para in quotable_units(text):
            n = len(para.split())
            if n < MIN_WORDS or n > MAX_WORDS:
                continue
            distinct, total = score_paragraph(para, terms)
            if distinct < min_distinct:
                continue
            rows.append(dict(ticker=f["ticker"], calendar_year=f["calendar_year"],
                             fiscal_year=f["fiscal_year"], section=f["section"],
                             accession_number=f["accession_number"], file=f["file"],
                             doc_url=f["doc_url"], char_start=start,
                             char_end=start + len(para), words=n,
                             distinct=distinct, hits=total, text=para.strip()))
    if not rows:
        return pd.DataFrame(columns=["distinct", "hits", "text"])
    c = pd.DataFrame(rows).sort_values(["distinct", "hits"], ascending=False)
    # A question with no year resolves to ten filings, and the eight best-scoring passages
    # can all come from one of them - which is O-19's problem showing up in the labelling
    # aid. Two per filing keeps every year in view, so gold covers the filings the question
    # actually spans.
    if len(set(c["file"])) > 3:
        c = c.groupby("file", sort=False).head(2).sort_values(["distinct", "hits"],
                                                              ascending=False)
    return c.head(top).reset_index(drop=True)


"""## 5. Commands"""

def answerable(q):
    return q[q["expected_route"].astype(str).str.lower() != "unsupported"]


def needs_quote(r):
    """A hybrid row whose expected_section is "any" is a lookup or an arithmetic question:
    its evidence is a SQL row, citable since D-39, and the only narrative it could quote is
    the income statement - Item 8, which is not in the index at all. Those rows need no
    gold_quote; the "why" rows (section mda / risk_factors) are the ones to label."""
    return (str(r["expected_route"]).lower() == "qualitative"
            or str(r.get("expected_section", "")).lower() in ("mda", "risk_factors"))


def cmd_filings(q, sections, args):
    """Accession numbers per question, paste-ready for expected_filings."""
    rows = []
    for _, r in q.iterrows():
        f = resolve_filings(r, sections)
        accs = sorted(set(f["accession_number"]))
        rows.append(dict(question_id=r["question_id"], sheet=r["sheet"],
                         expected_route=r["expected_route"],
                         question=r["question"],
                         n_filings=len(accs),
                         expected_filings="; ".join(accs),
                         section_files="; ".join(sorted(f["file"]))))
    out = pd.DataFrame(rows)
    path = os.path.join(REPORTS_DIR, "label_filings.csv")
    out.to_csv(path, index=False, encoding="utf-8")
    print(out[["question_id", "expected_route", "n_filings"]].to_string(index=False))
    print("\n-> " + path)
    needs_text = out.expected_route.isin(["qualitative", "hybrid"])
    empty = out[(out.n_filings == 0) & needs_text]
    if len(empty):
        print("\nANSWERABLE QUESTIONS WITH NO FILING - check the question, not the data:")
        print(empty[["question_id", "question"]].to_string(index=False))


def cmd_audit(q, sections, args):
    """Does the topic appear in the filings at all? A question whose terms never co-occur
    was drafted on an assumption about the text (O-18) and should be fixed before labelling."""
    rows = []
    for _, r in answerable(q).iterrows():
        if str(r["expected_route"]).lower() not in ("qualitative", "hybrid"):
            continue   # a quantitative answer is a number from SQL: no quote to find
        terms = query_terms(r["question"], r.get("expected_metric"))
        f = resolve_filings(r, sections)
        c = candidates(r, sections, terms, top=200)
        best = int(c["distinct"].max()) if len(c) else 0
        rows.append(dict(question_id=r["question_id"], sheet=r["sheet"],
                         needs_quote=needs_quote(r),
                         n_filings=len(f), n_candidates=len(c),
                         best_distinct=best, n_terms=len(terms),
                         verdict=("NO TEXTUAL SUPPORT" if len(c) == 0 else
                                  "thin" if len(c) < 3 else "ok"),
                         question=r["question"], terms="; ".join(terms)))
    out = pd.DataFrame(rows).sort_values(["needs_quote", "n_candidates", "question_id"])
    path = os.path.join(REPORTS_DIR, "label_audit.csv")
    out.to_csv(path, index=False, encoding="utf-8")
    quote = out[out.needs_quote]
    print(quote[["question_id", "sheet", "n_filings", "n_candidates",
                 "best_distinct", "verdict", "question"]].to_string(index=False))
    print("\n-> " + path)
    print("\nquestions needing a gold_quote: %d of %d answerable; SQL-only: %d"
          % (len(quote), len(out), (~out.needs_quote).sum()))
    print(quote["verdict"].value_counts().to_string())


def _print_candidates(r, c, terms):
    print("=" * 100)
    print(r["question_id"] + "  [" + r["sheet"] + "/" + str(r["expected_route"]) + "]  "
          + r["question"])
    print("test   : " + str(r.get("test")))
    print("terms  : " + ", ".join(terms))
    print("=" * 100)
    if not len(c):
        print("no candidate paragraph - read the whole section: "
              "python scripts/label_helper.py dump " + r["question_id"])
        return
    for i, row in c.iterrows():
        print("\n--- [%d] %s CY%s (FY%s) %s chars %d-%d terms=%d hits=%d"
              % (i + 1, row["ticker"], row["calendar_year"], row["fiscal_year"],
                 row["section"], row["char_start"], row["char_end"],
                 row["distinct"], row["hits"]))
        print("    accession " + row["accession_number"] + "   file " + row["file"])
        print(row["text"])


def cmd_show(q, sections, args):
    for qid in args.ids:
        r = q[q["question_id"] == qid]
        if not len(r):
            print("unknown question_id " + qid)
            continue
        r = r.iloc[0]
        terms = ([t.strip() for t in args.terms.split(",") if t.strip()] if args.terms
                 else query_terms(r["question"], r.get("expected_metric")))
        _print_candidates(r, candidates(r, sections, terms, args.top), terms)


def cmd_pack(q, sections, args):
    """One markdown reading pack per question: the question, the filings it resolves to,
    and the candidate paragraphs with their spans. Read the pack, paste a quote."""
    os.makedirs(PACK_DIR, exist_ok=True)
    sel = answerable(q)
    sel = sel[sel.apply(needs_quote, axis=1)]   # the rows a quote even exists for
    if args.ids:
        sel = q[q["question_id"].isin(args.ids)]
    written = []
    for _, r in sel.iterrows():
        terms = query_terms(r["question"], r.get("expected_metric"))
        f = resolve_filings(r, sections)
        c = candidates(r, sections, terms, args.top)
        lines = ["# " + r["question_id"] + " - " + r["question"], "",
                 "- sheet: `%s`  route: `%s`  section: `%s`"
                 % (r["sheet"], r["expected_route"], r.get("expected_section")),
                 "- tests: " + str(r.get("test")),
                 "- metric: `%s`  computation: `%s`  expected_value: `%s`"
                 % (r.get("expected_metric"), r.get("expected_computation"),
                    r.get("expected_value")),
                 "- terms searched: " + ", ".join(terms), "",
                 "## expected_filings (paste this)", "",
                 "```", "; ".join(sorted(set(f["accession_number"]))), "```", "",
                 "| filing | section | chars | url |", "|---|---|---|---|"]
        for _, ff in f.iterrows():
            lines.append("| %s CY%s (FY%s) %s | %s | %s | [filing](%s) |"
                         % (ff["ticker"], ff["calendar_year"], ff["fiscal_year"],
                            ff["accession_number"], ff["section"], ff["chars"],
                            ff["doc_url"]))
        lines += ["", "## candidate passages (%d)" % len(c), ""]
        if not len(c):
            lines.append("**None.** The question's terms never co-occur in these filings - "
                         "re-read the question before labelling it.")
        for i, row in c.iterrows():
            lines += ["### [%d] %s CY%s %s  chars %d-%d  (terms %d, hits %d)"
                      % (i + 1, row["ticker"], row["calendar_year"], row["section"],
                         row["char_start"], row["char_end"], row["distinct"], row["hits"]),
                      "", "`" + row["accession_number"] + "`", "",
                      "> " + row["text"].replace("\n", "\n> "), ""]
        lines += ["## gold_quote", "", "<!-- paste the passage here -->", "",
                  "## gold_answer", "", "<!-- your one paragraph here -->", ""]
        path = os.path.join(PACK_DIR, r["question_id"] + ".md")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
        written.append(path)
    print("%d packs -> %s" % (len(written), PACK_DIR))


def cmd_dump(q, sections, args):
    """The whole section text for a question's filings, for reading rather than matching."""
    os.makedirs(PACK_DIR, exist_ok=True)
    for qid in args.ids:
        r = q[q["question_id"] == qid]
        if not len(r):
            print("unknown question_id " + qid)
            continue
        r = r.iloc[0]
        f = resolve_filings(r, sections)
        parts = ["# " + qid + " - " + r["question"], ""]
        for _, ff in f.iterrows():
            parts += ["\n\n" + "=" * 90 + "\n## %s CY%s (FY%s) %s %s\n%s\n"
                      % (ff["ticker"], ff["calendar_year"], ff["fiscal_year"],
                         ff["section"], ff["accession_number"], ff["doc_url"])
                      + "=" * 90 + "\n", section_text(ff)]
        path = os.path.join(PACK_DIR, qid + "_full.md")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(parts))
        print("%s: %d sections -> %s" % (qid, len(f), path))


def cmd_check(q, sections, args):
    """Pasted gold_quote -> character span -> chunk-level gold (EVALUATION_PLAN Phase 1).
    Whitespace-normalised exact search; a quote that cannot be found is FLAGGED, never
    silently dropped."""
    chunks = pd.read_csv(CHUNKS_CSV) if os.path.exists(CHUNKS_CSV) else None
    rows = []
    for _, r in q.iterrows():
        raw = str(r.get("gold_quote", "") or "").strip()
        if not raw or raw.lower() == "nan":
            continue
        # "-" is the sheet's marker for "deliberately no quote", the same convention
        # expected_filings uses, and it must never be searched for. Searching it found a
        # literal hyphen in the filing text and recorded a ONE-CHARACTER span as gold on
        # 14 of 20 unsupported rows - a placeholder silently becoming a retrieval target.
        # Blank means not yet labelled; "-" means labelled as needing none (I-44).
        if raw in ("-", "--", "n/a", "N/A", "none"):
            rows.append(dict(question_id=r["question_id"], quote_index=0,
                             status="no quote needed", quote=raw))
            continue
        # An unsupported question has no passage to quote, by definition - the company,
        # year or metric is outside the corpus, so a correct system declines to answer.
        # The cell on these rows holds the REASON ("company out of scope"), which is more
        # use in the write-up than the bare "-" it replaces. Searching it would report
        # TOO SHORT or NOT FOUND on a row that was labelled correctly, and `expected_route`
        # is the authority on this, not the length of the cell (I-44 again: a marker read
        # as data). The reason is recorded, never searched.
        if str(r.get("expected_route", "")).strip().lower() == "unsupported":
            rows.append(dict(question_id=r["question_id"], quote_index=0,
                             status="no quote needed", quote=raw[:80]))
            continue
        f = resolve_filings(r, sections)
        for qi, quote in enumerate(p.strip() for p in raw.split("||") if p.strip()):
            # A real passage is a sentence or more. Anything this short is a marker or a
            # slip, and matching it would land on an arbitrary character (I-44).
            if len(quote) < MIN_QUOTE_CHARS:
                rows.append(dict(question_id=r["question_id"], quote_index=qi,
                                 status=f"TOO SHORT (<{MIN_QUOTE_CHARS} chars)",
                                 quote=quote[:80]))
                continue
            # EVERY filing the quote appears in, not the first.
            #
            # Risk-factor language is boilerplate that repeats verbatim year after year:
            # L9's passage on Palantir's government dependence is identical in all six of
            # its 10-Ks, and the question ("how does Palantir describe...") names no year,
            # so all six are legitimate answers. Stopping at the first match recorded one
            # arbitrary copy as gold - whichever filing resolve_filings happened to return
            # first - and retrieval surfacing any of the other five would have scored as a
            # miss while being exactly right.
            #
            # The arbitrariness was invisible until a normalisation change made an earlier
            # filing match too and the gold chunk silently moved from CY2021 to CY2020.
            # A year-specific question is unaffected: resolve_filings has already narrowed
            # it, so there is only one filing to find.
            needle = normalise(quote)[0]
            matches = []
            for _, ff in f.iterrows():
                flat, index = normalise(section_text(ff))
                i = flat.find(needle)
                if i < 0:
                    continue
                # index maps every normalised position back to its raw one, so the span is
                # exact: a quote pasted from Excel, where the line breaks are gone, still
                # lands on the right characters of the section file.
                start, end = index[i], index[i + len(needle) - 1] + 1
                matches.append(dict(accession_number=ff["accession_number"],
                                    section=ff["section"], file=ff["file"],
                                    char_start=start, char_end=end))
            if not matches:
                rows.append(dict(question_id=r["question_id"], quote_index=qi,
                                 status="NOT FOUND", quote=quote[:80]))
                continue
            for found in matches:
                rec = dict(question_id=r["question_id"], quote_index=qi,
                           status="found", quote=quote[:80], **found)
                if chunks is not None:
                    start, end = found["char_start"], found["char_end"]
                    span = end - start
                    cc = chunks[(chunks["accession_number"] == found["accession_number"]) &
                                (chunks["section"] == found["section"])]
                    gold = []
                    for _, ch in cc.iterrows():
                        ov = min(end, ch["char_end"]) - max(start, ch["char_start"])
                        if ov <= 0:
                            continue
                        if ov >= 0.5 * span or ov >= 0.2 * (ch["char_end"] - ch["char_start"]):
                            gold.append(ch["chunk_id"])
                    rec["gold_chunk_ids"] = "; ".join(gold)
                    rec["n_gold_chunks"] = len(gold)
                rec["n_filings_matched"] = len(matches)
                rows.append(rec)
    if not rows:
        print("no gold_quote values in the workbook yet - nothing to check.")
        return
    out = pd.DataFrame(rows)
    path = os.path.join(REPORTS_DIR, "label_spans.csv")
    out.to_csv(path, index=False, encoding="utf-8")
    print(out.drop(columns=["quote"]).to_string(index=False))
    print("\n-> " + path)
    # "no quote needed" is a finished label, not a failure. Reporting it as NOT FOUND sent
    # me looking for a bug in five rows that were correct.
    done = out["status"].isin(["found", "no quote needed"])
    bad = out[~done]
    if len(bad):
        print("\n%d quote(s) to fix before the harness runs:" % len(bad))
        print(bad[["question_id", "quote_index", "status", "quote"]].to_string(index=False))
    found = out[out["status"] == "found"]
    gold = {c.strip() for cell in found.get("gold_chunk_ids", pd.Series(dtype=str)).dropna()
            for c in str(cell).split(";") if c.strip()}
    print("\n%d question(s) labelled: %d with gold passages (%d spans, %d distinct chunks), "
          "%d needing none."
          % (out["question_id"].nunique(), found["question_id"].nunique(), len(found),
             len(gold), (out["status"] == "no quote needed").sum()))


"""## 6. Entry point"""

def cmd_fill(q, sections, args):
    """Write expected_filings into the workbook, and filing_url where there is ONE filing.

    Edits in place with openpyxl rather than rewriting with pandas, so the schema sheet,
    the column widths and everything already typed by hand survive (I-20). Nothing that
    already has a value is touched.

    `filing_url` links the FIRST filing chronologically, for every row that resolves to at
    least one (user's decision, 2026-11-02). Where a question spans several 10-Ks that link
    is a starting point, not an answer to "which document is this?" - `expected_filings`
    holds the full list and the reading pack holds the candidates. The schema row says so,
    because a cell holding one URL out of six looks authoritative and is not.
    """
    import sqlite3
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill

    # Excel holds an exclusive lock and leaves a ~$ file beside the workbook. Saying so
    # beats a PermissionError traceback from inside openpyxl's zip writer (O-25).
    lock = os.path.join(os.path.dirname(EVAL_XLSX), "~$" + os.path.basename(EVAL_XLSX))
    if os.path.exists(lock):
        raise SystemExit(f"{os.path.basename(EVAL_XLSX)} is open in Excel - close it "
                         f"first. The lock file is {lock}")

    con = sqlite3.connect(os.path.join(DATA_DIR, "capstone.db"))
    url = dict(con.execute("SELECT accession_number, doc_url FROM filings").fetchall())
    filed = dict(con.execute("SELECT accession_number, filing_date FROM filings").fetchall())

    wb = load_workbook(EVAL_XLSX)
    link = Font(color="0563C1", underline="single")
    totals = {}

    for sheet in SHEETS:
        ws = wb[sheet]
        head = {c.value: c.column for c in ws[1]}
        if "filing_url" not in head:                    # append, never insert - inserting
            ws.cell(row=1, column=ws.max_column + 1).value = "filing_url"   # shifts the
            head["filing_url"] = ws.max_column                              # other columns
        col_id, col_f = head["question_id"], head["expected_filings"]
        col_u, col_r = head["filing_url"], head["expected_route"]
        wrote_f = wrote_u = skipped = multi = 0

        for row in range(2, ws.max_row + 1):
            qid = ws.cell(row=row, column=col_id).value
            if qid is None:
                continue
            hit = q[q["question_id"] == qid]
            if hit.empty:
                continue
            r = hit.iloc[0]

            cell_f = ws.cell(row=row, column=col_f)
            if cell_f.value in (None, ""):
                if str(r["expected_route"]).lower() == "unsupported":
                    cell_f.value = "-"
                else:
                    accns = list(resolve_filings(r, sections)["accession_number"].unique())
                    accns.sort(key=lambda a: filed.get(a, ""))
                    cell_f.value = "; ".join(accns) if accns else "-"
                wrote_f += 1

            cell_u = ws.cell(row=row, column=col_u)
            if cell_u.value not in (None, ""):
                continue
            accns = [a.strip() for a in str(cell_f.value or "").split(";") if a.strip()]
            usable = [a for a in accns if a != "-" and a in url]
            if usable:
                cell_u.value = url[usable[0]]           # chronologically first
                cell_u.hyperlink = url[usable[0]]       # clickable in Excel
                cell_u.font = link
                wrote_u += 1
                multi += len(usable) > 1
            else:
                skipped += 1

        totals[sheet] = (wrote_f, wrote_u, skipped, multi)

    # Mark the rows a gold_quote is wanted on, so the labelling job is visible in the
    # sheet rather than only in NOTES. needs_quote() is the same rule the pack generator
    # uses: the qualitative route, or a narrative section. A hybrid row sectioned "any" is
    # graded on SQL rows and has no passage to quote (D-43).
    READY = PatternFill("solid", fgColor="FFF2CC")   # pack written, go and read it
    WAITING = PatternFill("solid", fgColor="FCE4D6")  # wanted, but no pack yet
    packs = set()
    if os.path.isdir(PACK_DIR):
        packs = {f[:-3] for f in os.listdir(PACK_DIR) if f.endswith(".md")}

    marked = {}
    for sheet in SHEETS:
        ws = wb[sheet]
        head = {c.value: c.column for c in ws[1]}
        if "pack" not in head:
            ws.cell(row=1, column=ws.max_column + 1).value = "pack"
            head["pack"] = ws.max_column
        col_id, col_p, col_g = head["question_id"], head["pack"], head["gold_quote"]
        ready = waiting = 0

        for row in range(2, ws.max_row + 1):
            qid = ws.cell(row=row, column=col_id).value
            hit = q[q["question_id"] == qid] if qid else q.iloc[0:0]
            if hit.empty or not needs_quote(hit.iloc[0]):
                continue
            cell_g = ws.cell(row=row, column=col_g)
            if qid in packs:
                ws.cell(row=row, column=col_p).value = f"label_packs/{qid}.md"
                cell_g.fill = READY
                ready += 1
            else:
                ws.cell(row=row, column=col_p).value = "NEEDED - no pack yet"
                cell_g.fill = WAITING
                waiting += 1
        marked[sheet] = (ready, waiting)

    # the schema sheet documents every column, so a new one belongs there too
    sc = wb["schema"]
    documented = {sc.cell(row=i, column=1).value for i in range(2, sc.max_row + 1)}
    for name, meaning in (
            ("filing_url",
             "clickable link to the FIRST filing chronologically. Where expected_filings "
             "lists several, this is a starting point and not the only source - check the "
             "full list there. Blank only where no filing resolves."),
            ("pack",
             "the reading pack under reports/ holding candidate passages with their "
             "character spans. Filled only on rows that need a gold_quote, which are also "
             "shaded in the gold_quote column. Blank means the row is graded on numbers.")):
        if name not in documented:
            n = sc.max_row + 1
            sc.cell(row=n, column=1).value = name
            sc.cell(row=n, column=2).value = meaning

    wb.save(EVAL_XLSX)
    for s, (f, u, k, m) in totals.items():
        r, w = marked[s]
        print(f"{s:12s} expected_filings +{f:3d} | filing_url +{u:3d} "
              f"({m} the first of several) | {k:3d} blank | "
              f"gold_quote wanted on {r + w:2d} ({r} with a pack, {w} without)")
    print(f"\n-> {EVAL_XLSX}")


COMMANDS = dict(filings=cmd_filings, audit=cmd_audit, show=cmd_show,
                pack=cmd_pack, dump=cmd_dump, check=cmd_check,
                fill=cmd_fill)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Labelling aid for eval/evaluation_set.xlsx")
    ap.add_argument("command", choices=sorted(COMMANDS))
    ap.add_argument("ids", nargs="*", help="question ids, e.g. L6 H14")
    ap.add_argument("--terms", help="comma-separated search terms, overriding the derived ones")
    ap.add_argument("--top", type=int, default=TOP_DEFAULT, help="candidates per question")
    args = ap.parse_args(argv)

    print("ROOT = " + ROOT)
    q, sections = load_questions(), load_sections()
    print("%d questions, %d filing x section rows\n" % (len(q), len(sections)))
    COMMANDS[args.command](q, sections, args)


if __name__ == "__main__":
    main(None if len(sys.argv) > 1 else ["audit"])
