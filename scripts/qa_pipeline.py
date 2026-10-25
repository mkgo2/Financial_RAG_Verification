# -*- coding: utf-8 -*-
"""QA_Pipeline.ipynb

SEC EDGAR hybrid QA - Capstone
Step 11: question -> router -> quantitative and/or qualitative path -> answer.

Reads  : data/capstone.db      (numbers, from load_sql.py)
         data/chroma/          (narrative chunks, from path_a_embed.py)
Writes : nothing - this is the query side. Evaluation writes to reports/.

    question
       |
    ROUTER (LLM, structured JSON)  -> route + parameters
       |
       +-- quantitative -> parameterised SQL over capstone.db  -> numbers + filing cites
       +-- qualitative  -> vector search over Chroma           -> passages + chunk IDs
       +-- hybrid       -> both
       +-- unsupported  -> abstain, with a reason
       |
    SYNTHESIS (LLM) -> answer that may only use what the paths returned

The LLM never does arithmetic and never recalls a figure: numbers come from SQL, quotes
come from retrieved chunks. That is what makes an answer checkable (D-10, and the
professor's answer -> evidence -> verifier idea).

Both LLM calls go through one `llm()` function, so the backend is a one-line switch:
a local open-weights model today, a paid API later, with no other code change.

Colab: runs top-to-bottom. GPU strongly recommended (Runtime -> Change runtime type -> T4).
"""

"""## 0. Imports"""

import json
import os
import re
import sqlite3
import textwrap
import time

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
DATA_DIR    = os.path.join(ROOT, "data")
REPORTS_DIR = os.path.join(ROOT, "reports")
print(f"ROOT = {ROOT}")

DB_PATH    = os.path.join(DATA_DIR, "capstone.db")
# CAPSTONE_CHROMA / CAPSTONE_COLLECTION override these for tests against a small store.
CHROMA_DIR = os.environ.get("CAPSTONE_CHROMA", os.path.join(DATA_DIR, "chroma"))
COLLECTION = os.environ.get("CAPSTONE_COLLECTION",
                            "filings_10k_local_bge-large-en-v1-5")   # path_a_embed.py

# "local"  - open weights, free, no key. Today's default so the pipeline can be built and
#            evaluated end to end without an API.
# "gemini" - swap in when a working key exists; only this constant changes.
LLM_BACKEND = "local"
LOCAL_LLM   = os.environ.get("CAPSTONE_LLM", "Qwen/Qwen3-4B-Instruct-2507")
# ~8GB fp16, fits a Colab T4. CAPSTONE_LLM overrides it - a 0.5B model is enough
# to test the plumbing on a CPU, far too weak to judge answer quality.
GEMINI_LLM  = "gemini-3.7-flash"
MAX_NEW_TOKENS = 700

TOP_K          = 6     # passages handed to synthesis
RETRIEVE_K     = 30    # fetched before the diversity cap below
MAX_PER_FILING = 2     # O-15: without this, one company's boilerplate fills every slot

# Reranking: a cross-encoder reads the question and the passage TOGETHER, so it judges
# relevance directly instead of comparing two independently-made vectors. Slower per
# candidate, which is why it reranks a shortlist the dense search produced rather than
# the corpus. Off by default so the baseline stays the plain dense retriever.
USE_RERANKER      = os.environ.get("CAPSTONE_RERANK", "0") == "1"
RERANK_MODEL      = "BAAI/bge-reranker-base"
RERANK_CANDIDATES = 50    # fetched from Chroma when reranking, instead of RETRIEVE_K
PASSAGE_CHARS  = 3700  # per-passage ceiling in the synthesis prompt. Above the longest
                       # chunk (3,626 chars), so it guards against a pathological chunk
                       # without trimming a normal one - D-26.

WINDOW = (2016, 2025)  # calendar years covered by the corpus (D-13)

# CAPSTONE_TRACE=1 prints every intermediate AT THE POINT IT IS PRODUCED, inside the
# function that produces it. `verbose` in answer() summarises afterwards; this shows the
# raw values in order, so the question -> route -> SQL/vector -> answer chain can be read
# off the terminal instead of inferred. Off by default: eval runs must stay quiet.
TRACE = os.environ.get("CAPSTONE_TRACE", "0") == "1"


def trace(where, label, value=None, limit=2000):
    """Print one intermediate value, tagged with the function that made it."""
    if not TRACE:
        return
    head = f"--- {where}() | {label} "
    print("\n" + head + "-" * max(3, 92 - len(head)))
    if value is None:
        return
    if isinstance(value, (dict, list)):
        body = json.dumps(value, indent=2, default=str)
    elif isinstance(value, pd.DataFrame):
        body = value.to_string(max_rows=15)
    else:
        body = str(value)
    if len(body) > limit:
        body = body[:limit] + f"\n... [{len(body) - limit:,} more chars]"
    print(textwrap.indent(body, "  "))

if IN_COLAB:
    import subprocess
    import sys
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "chromadb",
                    "sentence-transformers", "transformers", "accelerate"], check=True)

"""## 2. Open the two stores

The vector store records which embedding model built it, so the query encoder is taken
from there rather than configured twice - a mismatch would silently return nonsense.
"""

import chromadb
from sentence_transformers import SentenceTransformer

conn = sqlite3.connect(DB_PATH)
conn.row_factory = sqlite3.Row

collection = chromadb.PersistentClient(path=CHROMA_DIR).get_collection(COLLECTION)
EMBED_MODEL = collection.metadata["model"]
QUERY_PREFIX = ("Represent this sentence for searching relevant passages: "
                if "bge" in EMBED_MODEL else "")
encoder = SentenceTransformer(EMBED_MODEL)
reranker = None
if USE_RERANKER:
    from sentence_transformers import CrossEncoder
    reranker = CrossEncoder(RERANK_MODEL)
    print(f"reranker: {RERANK_MODEL} over {RERANK_CANDIDATES} candidates")

TICKERS = [r["ticker"] for r in conn.execute("SELECT ticker FROM companies ORDER BY ticker")]
METRICS = {r["metric"]: dict(r) for r in conn.execute("SELECT * FROM metrics")}
FACT_METRICS = [m for m, r in METRICS.items() if r["source"] == "fact"]
VIEW_METRICS = [m for m, r in METRICS.items() if r["source"] == "view"]
print(f"{len(TICKERS)} companies | {len(METRICS)} metrics | "
      f"{collection.count():,} chunks | embedder {EMBED_MODEL}")

"""## 3. The LLM, behind one function

Everything the pipeline asks of a model goes through `llm()`. Swapping backends is a
constant, not a refactor, which is what makes the free-vs-paid comparison cheap to run.
"""

if LLM_BACKEND == "local":
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    _tok = AutoTokenizer.from_pretrained(LOCAL_LLM)
    _model = AutoModelForCausalLM.from_pretrained(
        LOCAL_LLM, dtype="auto", device_map="auto" if torch.cuda.is_available() else None)
    print(f"LLM: {LOCAL_LLM} on {_model.device}")

    def llm(prompt, system="You are a precise financial analysis assistant.", max_tokens=None):
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": prompt}]
        text = _tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = _tok([text], return_tensors="pt").to(_model.device)
        out = _model.generate(**inputs, max_new_tokens=max_tokens or MAX_NEW_TOKENS,
                              do_sample=False, pad_token_id=_tok.eos_token_id)
        return _tok.decode(out[0][inputs.input_ids.shape[1]:], skip_special_tokens=True).strip()
else:
    from google import genai
    from google.genai import types

    _client = genai.Client(api_key=os.environ["GEMINI_API_KEY"].strip(),
                           http_options=types.HttpOptions(api_version="v1"))

    def llm(prompt, system="You are a precise financial analysis assistant.", max_tokens=None):
        r = _client.models.generate_content(
            model=GEMINI_LLM, contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=system, temperature=0,
                max_output_tokens=max_tokens or MAX_NEW_TOKENS))
        return (r.text or "").strip()


last_raw = {}            # the model's unparsed reply, kept for the trace


def llm_json(prompt, system, retries=2):
    """LLM output parsed as JSON. Small models wrap JSON in prose or code fences, so the
    first {...} block is extracted rather than trusting the whole reply."""
    for attempt in range(retries + 1):
        raw = llm(prompt if attempt == 0 else
                  prompt + "\n\nReturn ONLY the JSON object. No explanation, no code fence.",
                  system=system)
        last_raw["text"] = raw
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    return None

"""## 4. Router

Returns the route AND the query parameters (D-10): one call instead of two, and the SQL
layer gets a typed object rather than prose. `computation` is what separates questions
that look alike but need different work - the professor's near-identical pairs:
  "revenue in 2025"            -> value
  "how much did revenue grow"  -> change
  "by what percentage"         -> percent_change
  "why did revenue grow"       -> qualitative, no computation at all
"""

ROUTES = ["quantitative", "qualitative", "hybrid", "unsupported"]
COMPUTATIONS = ["value", "change", "percent_change", "average", "trend"]
SECTIONS = ["risk_factors", "mda", "any"]

ROUTER_SYSTEM = (
    "You route questions about SEC 10-K filings. You never answer the question itself. "
    "You reply with one JSON object and nothing else.")

ROUTER_PROMPT = """Route this question and extract its parameters.

QUESTION: {question}

What the system holds:
- companies (ticker): {tickers}
- stored metrics: {fact_metrics}
- computed metrics: {view_metrics}
- calendar years {y0}-{y1} (PLTR only from 2020)
- narrative sections: risk_factors (Item 1A), mda (Item 7)

Routes:
- "quantitative": a number, trend or comparison. Answerable from the metrics above.
- "qualitative": reasons, explanations, descriptions, risks - needs filing text.
- "hybrid": needs both, e.g. "did revenue grow and what did management say caused it".
- "unsupported": outside what the system holds - a company not listed, a year outside
  {y0}-{y1}, stock prices, forecasts, or a metric that is not in the lists above.

Reply with exactly this JSON:
{{"route": one of {routes},
 "tickers": [tickers mentioned, [] means all companies],
 "start_year": calendar year or null,
 "end_year": calendar year or null,
 "metric": one metric name from the lists or null,
 "computation": one of {computations},
 "section": one of {sections},
 "reasoning": "one short sentence",
 "confidence": 0.0 to 1.0}}

Rules:
- Years are CALENDAR years. A fiscal year mentioned in the question maps to the calendar
  year holding most of it.
- "unsupported" if the metric or company is not listed, even if it sounds financial.
- computation "value" for a plain lookup, "change" for an absolute increase or decrease,
  "percent_change" for a percentage, "average" for a mean, "trend" for a series over time.
"""


def route(question):
    trace("route", "QUESTION as received", question)
    prompt = ROUTER_PROMPT.format(
        question=question, tickers=", ".join(TICKERS),
        fact_metrics=", ".join(FACT_METRICS), view_metrics=", ".join(VIEW_METRICS),
        y0=WINDOW[0], y1=WINDOW[1], routes=ROUTES, computations=COMPUTATIONS,
        sections=SECTIONS)
    trace("route", "prompt built from the DB vocabulary, sent to llm()", prompt)
    out = llm_json(prompt, system=ROUTER_SYSTEM)
    trace("route", "raw reply from llm(), before any parsing", last_raw.get("text", ""))
    trace("route", "parsed JSON returned by llm_json()", out)

    # A schema keeps the parse honest; it says nothing about whether the route is RIGHT,
    # which is exactly what the router-accuracy evaluation has to measure.
    r = {"route": "hybrid", "tickers": [], "start_year": None, "end_year": None,
         "metric": None, "computation": "value", "section": "any",
         "reasoning": "router failed to parse - defaulted to hybrid", "confidence": 0.0,
         "raw": ""}
    if out:
        r.update({k: v for k, v in out.items() if k in r})
    r["route"] = r["route"] if r["route"] in ROUTES else "hybrid"
    r["computation"] = r["computation"] if r["computation"] in COMPUTATIONS else "value"
    r["section"] = r["section"] if r["section"] in SECTIONS else "any"
    r["tickers"] = [t for t in (r["tickers"] or []) if t in TICKERS]
    r["metric"] = r["metric"] if r["metric"] in METRICS else None
    r["raw"] = last_raw.get("text", "")
    for y in ("start_year", "end_year"):
        r[y] = int(r[y]) if isinstance(r[y], (int, float, str)) and str(r[y]).isdigit() else None
    trace("route", "params AFTER closed-set validation (what the paths actually get)",
          {k: v for k, v in r.items() if k != "raw"})
    return r

"""## 5. Quantitative path - parameterised SQL, never free-text SQL

The router chooses WHAT to ask for; these templates decide how to ask it. The LLM cannot
reach the database, so it cannot invent a column, a filter or an arithmetic step.
"""

last_query = {}          # the SQL actually executed, kept for the trace


def quant(params):
    metric = params["metric"]
    if not metric:
        return pd.DataFrame(), [], "no metric identified"

    tickers = params["tickers"] or TICKERS
    y0 = params["start_year"] or WINDOW[0]
    y1 = params["end_year"] or params["start_year"] or WINDOW[1]
    marks = ",".join("?" * len(tickers))
    trace("quant", "router nulls resolved into concrete filters",
          {"metric": metric, "source": METRICS[metric]["source"], "unit": METRICS[metric]["unit"],
           "tickers": tickers, "y0": y0, "y1": y1, "placeholders": marks})

    if METRICS[metric]["source"] == "view":
        sql = (f"SELECT ticker, calendar_year, fiscal_year, {metric} AS value, "
               f"accession_number FROM v_ratios WHERE ticker IN ({marks}) "
               f"AND calendar_year BETWEEN ? AND ? ORDER BY ticker, calendar_year")
        args = (*tickers, y0, y1)
    else:
        sql = (f"SELECT f.ticker, f.calendar_year, f.fiscal_year, f.value, f.unit, "
               f"f.restated, f.derived, f.note, f.accession_number, fl.doc_url "
               f"FROM financial_facts f JOIN filings fl USING (accession_number) "
               f"WHERE f.ticker IN ({marks}) AND f.metric = ? "
               f"AND f.calendar_year BETWEEN ? AND ? ORDER BY f.ticker, f.calendar_year")
        args = (*tickers, metric, y0, y1)

    last_query["sql"], last_query["args"] = sql, list(args)
    trace("quant", "SQL template chosen (" + METRICS[metric]["source"] + " branch)", sql)
    trace("quant", "values bound to the ? placeholders, in order", list(args))
    rows = pd.read_sql_query(sql, conn, params=args)
    trace("quant", f"rows returned by SQLite ({len(rows)})", rows)
    if rows.empty:
        trace("quant", "EMPTY result - returning an honest-failure string")
        return rows, [], f"no data for {metric}, {tickers}, {y0}-{y1}"

    # The computation the router asked for, done in pandas - auditable, and identical for
    # every question of that type (the professor's lookup / change / percentage split).
    unit = METRICS[metric]["unit"]

    def fmt(v):
        if unit == "ratio":
            return f"{v * 100:.1f}%"
        if unit == "USD/shares":
            return f"${v:,.2f}"
        if unit == "shares":
            return f"{v:,.0f} shares"
        return f"${v:,.0f}"

    def fmt_delta(v):                       # a change in a ratio is percentage POINTS
        return f"{v * 100:+.1f} pp" if unit == "ratio" else fmt(v)

    comp, out = params["computation"], []
    for tk, g in rows.groupby("ticker"):
        g = g.sort_values("calendar_year")
        first, last = g.iloc[0], g.iloc[-1]
        span = f"{int(first['calendar_year'])}->{int(last['calendar_year'])}"
        if comp == "change":
            out.append(f"{tk}: {fmt_delta(last['value'] - first['value'])} change ({span}, "
                       f"{fmt(first['value'])} -> {fmt(last['value'])})")
        elif comp == "percent_change" and first["value"]:
            pct = (last["value"] - first["value"]) / abs(first["value"]) * 100
            out.append(f"{tk}: {pct:+.1f}% ({span}, "
                       f"{fmt(first['value'])} -> {fmt(last['value'])})")
        elif comp == "average":
            out.append(f"{tk}: average {fmt(g['value'].mean())} over "
                       f"{int(g['calendar_year'].min())}-{int(g['calendar_year'].max())}")
        else:
            out.append(f"{tk}: " + ", ".join(
                f"{int(r.calendar_year)}={fmt(r.value)}" for r in g.itertuples()))
    flags = []
    if "restated" in rows and rows["restated"].any():
        flags.append("some values were restated after their original filing")
    if "derived" in rows and rows["derived"].any():
        flags.append("some values are derived, not reported as a line item")
    notes = [n for n in rows.get("note", pd.Series(dtype=str)).dropna().unique() if n]

    # Every figure gets a citation key and a traceable source, so a numeric claim in the
    # answer can be checked the same way a quoted sentence can: [N3] must exist, and the
    # value the answer states must be the value behind it.
    facts = [dict(key=f"N{i}", ticker=r.ticker, metric=metric,
                  calendar_year=int(r.calendar_year), fiscal_year=int(r.fiscal_year),
                  value=float(r.value), display=fmt(r.value), unit=unit,
                  accession_number=r.accession_number,
                  doc_url=getattr(r, "doc_url", ""))
             for i, r in enumerate(rows.itertuples(), start=1)]
    summary = "\n".join(out + [f"({f})" for f in flags] + [f"(note: {n})" for n in notes])
    trace("quant", f"citable figures, one key per row ({len(facts)}; first 6 shown)",
          facts[:6])
    trace("quant", 'computation "' + params["computation"] + '" applied in pandas', summary)
    return rows, facts, summary

"""## 6. Qualitative path - retrieval with a diversity cap

O-15: risk-factor language barely changes year to year, so the nearest neighbours of a
broad question are often the same paragraph from one company repeated across filings.
Fetching more than needed and capping per filing is what turns five copies into five
different sources.
"""

def retrieve(question, params, k=TOP_K):
    where = []
    if params["tickers"]:
        where.append({"ticker": {"$in": params["tickers"]}})
    if params["section"] != "any":
        where.append({"section": params["section"]})
    if params["start_year"]:
        where.append({"calendar_year": {"$gte": params["start_year"]}})
    if params["end_year"]:
        where.append({"calendar_year": {"$lte": params["end_year"]}})
    where = where[0] if len(where) == 1 else ({"$and": where} if where else None)
    trace("retrieve", "metadata filter built from the router params", where)

    trace("retrieve", "text actually embedded (BGE prefix + raw question)",
          QUERY_PREFIX + question)
    q = encoder.encode([QUERY_PREFIX + question], normalize_embeddings=True).tolist()
    trace("retrieve", f"query vector: {len(q[0])} dims, first 8",
          [round(x, 4) for x in q[0][:8]])
    n_fetch = RERANK_CANDIDATES if USE_RERANKER else RETRIEVE_K
    res = collection.query(query_embeddings=q, n_results=n_fetch, where=where,
                           include=["metadatas", "documents", "distances"])
    trace("retrieve",
          f"candidates returned by Chroma: {len(res['ids'][0])} (asked for {n_fetch})")

    order = list(range(len(res["ids"][0])))
    scores = [None] * len(order)
    if USE_RERANKER and order:
        # The cross-encoder sees question and passage together; dense order only got us a
        # shortlist. Scores are logits - higher is better, and not comparable to distance.
        scores = reranker.predict([[question, d] for d in res["documents"][0]]).tolist()
        order = sorted(order, key=lambda i: -scores[i])
        moved = sum(1 for new_i, old_i in enumerate(order) if new_i != old_i)
        trace("retrieve", f"reranked {len(order)} candidates with {RERANK_MODEL} - "
                          f"{moved} changed position; new top-3 were dense ranks "
                          f"{[o + 1 for o in order[:3]]}")

    hits, candidates, per_filing = [], [], {}
    for rank, i in enumerate(order, 1):
        cid, meta, doc, dist = (res["ids"][0][i], res["metadatas"][0][i],
                                res["documents"][0][i], res["distances"][0][i])
        acc = meta["accession_number"]
        hit = dict(chunk_id=cid, ticker=meta["ticker"], fiscal_year=meta["fiscal_year"],
                   calendar_year=meta["calendar_year"], section=meta["section"],
                   accession_number=acc, distance=round(dist, 3),
                   doc_url=meta["doc_url"], text=doc)
        kept = len(hits) < k and per_filing.get(acc, 0) < MAX_PER_FILING
        # Every candidate is recorded with the reason it did or did not survive, so a
        # retrieval failure can be read off the trace instead of guessed at.
        candidates.append(dict(rank=rank, dense_rank=i + 1, chunk_id=cid,
                               ticker=meta["ticker"],
                               fiscal_year=meta["fiscal_year"], section=meta["section"],
                               accession_number=acc, distance=round(dist, 3),
                               rerank_score=(round(scores[i], 3) if scores[i] is not None
                                             else None),
                               kept=kept,
                               dropped="" if kept else
                               ("per-filing cap" if per_filing.get(acc, 0) >= MAX_PER_FILING
                                else "below top_k")))
        if kept:
            per_filing[acc] = per_filing.get(acc, 0) + 1
            hits.append(hit)
    if TRACE:
        trace("retrieve",
              f"diversity cap walk - {len(candidates)} candidates in distance order, "
              f"max {MAX_PER_FILING} per filing, stop at {k}")
        print(f"  {'#':>3} {'dense':>6} {'dist':>6} {'score':>7} {'ticker':<7}{'FY':<6}"
              f"{'section':<14}{'accession':<22}{'kept':<6}why")
        for c in candidates:
            score = "" if c["rerank_score"] is None else f"{c['rerank_score']:>7}"
            print(f"  {c['rank']:>3} {c['dense_rank']:>6} {c['distance']:>6} {score:>7} "
                  f"{c['ticker']:<7}{c['fiscal_year']:<6}{c['section']:<14}"
                  f"{c['accession_number']:<22}{('YES' if c['kept'] else 'no'):<6}{c['dropped']}")
        trace("retrieve", f"kept {len(hits)} passages",
              [{k2: v for k2, v in h.items() if k2 != "text"} for h in hits])
    return hits, candidates

"""## 7. Synthesis

The answer may only use what the paths returned. Numbers carry their company and year,
text claims carry the chunk ID they came from - so every sentence can be traced back,
which is what the verifier will later check automatically.
"""

SYNTH_SYSTEM = ("You answer questions about SEC 10-K filings using ONLY the evidence "
                "provided. You never use outside knowledge and never estimate a number.")

SYNTH_PROMPT = """QUESTION: {question}

{numbers}

{passages}

Write the answer:
- Use only the evidence above. If it does not answer the question, say so plainly.
- Quote figures exactly as given; do not recompute, re-scale or re-round them.
- Cite every figure with its key in square brackets, e.g. [N1].
- Cite every claim taken from a passage with its chunk id, e.g. [{example}].
- Two to five sentences. No preamble, no bullet list, no repetition of the question.
"""


def numbers_block(facts, summary):
    """The figures as citable evidence: one key per figure, each with the filing it came
    from, plus the summary line for whatever computation was asked for."""
    if not facts and not summary:
        return ""
    lines = [f"[{f['key']}] {f['ticker']} {f['metric']}, calendar {f['calendar_year']} "
             f"(fiscal {f['fiscal_year']}): {f['display']}"
             f"  - source: accession {f['accession_number']}" for f in facts]
    out = "NUMBERS (from the filings database, each with its source filing):\n" + "\n".join(lines)
    return out + (f"\n\nCOMPUTED:\n{summary}" if summary else "")


def synthesise(question, numbers, hits):
    passages = ""
    if hits:
        passages = "PASSAGES (from the filings):\n" + "\n\n".join(
            f"[{h['chunk_id']}] {h['ticker']} fiscal {h['fiscal_year']} "
            f"({h['section']}):\n{' '.join(h['text'].split())[:PASSAGE_CHARS]}" for h in hits)
    prompt = SYNTH_PROMPT.format(question=question, numbers=numbers, passages=passages,
                                 example=hits[0]["chunk_id"] if hits else "chunk_id")
    trace("synthesise", "NUMBERS block (from quant, via numbers_block)", numbers or "(empty)")
    trace("synthesise", f"PASSAGES block ({len(hits)} passages, "
                        f"{len(passages):,} chars)", passages or "(empty)")
    trace("synthesise", "full prompt sent to llm()", prompt, limit=6000)
    out = llm(prompt, system=SYNTH_SYSTEM)
    trace("synthesise", "ANSWER returned by llm()", out)
    return out

"""## 8. End to end"""

def answer(question, verbose=True, trace_file=None):
    """Answer one question. Returns the answer AND every intermediate, so the evaluation
    harness never has to re-run anything to find out what happened."""
    t0 = time.time()
    params = route(question)
    t_route = time.time() - t0

    rows, facts, numbers_text, hits, candidates = pd.DataFrame(), [], "", [], []
    sql = {}
    t_quant = t_qual = t_synth = 0.0

    if params["route"] == "unsupported":
        text = ("I cannot answer this from the filings in scope. "
                f"{params['reasoning']} The system covers {len(TICKERS)} companies "
                f"({', '.join(TICKERS)}), calendar years {WINDOW[0]}-{WINDOW[1]}, and the "
                f"metrics listed in the database.")
    else:
        if params["route"] in ("quantitative", "hybrid"):
            t = time.time()
            last_query.clear()
            rows, facts, numbers_text = quant(params)
            sql, t_quant = dict(last_query), time.time() - t
        if params["route"] in ("qualitative", "hybrid"):
            t = time.time()
            hits, candidates = retrieve(question, params)
            t_qual = time.time() - t
        t = time.time()
        text = synthesise(question, numbers_block(facts, numbers_text), hits)
        t_synth = time.time() - t

    trace = dict(
        question=question, route=params["route"], params=params,
        router_raw=params.get("raw"), sql=sql,
        facts=facts, numbers_summary=numbers_text,
        candidates=candidates,
        hits=[{k: v for k, v in h.items() if k != "text"} for h in hits],
        answer=text,
        timings={"route": round(t_route, 2), "quant": round(t_quant, 2),
                 "retrieve": round(t_qual, 2), "synthesise": round(t_synth, 2),
                 "total": round(time.time() - t0, 2)},
        config=dict(llm=LOCAL_LLM if LLM_BACKEND == "local" else GEMINI_LLM,
                    embedder=EMBED_MODEL, collection=COLLECTION, top_k=TOP_K,
                    retrieve_k=RERANK_CANDIDATES if USE_RERANKER else RETRIEVE_K,
                    max_per_filing=MAX_PER_FILING,
                    reranker=RERANK_MODEL if USE_RERANKER else "none"))
    if trace_file:
        os.makedirs(os.path.dirname(trace_file) or ".", exist_ok=True)
        with open(trace_file, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(trace, default=str) + "\n")

    if verbose:
        print(f"\nQ: {question}")
        print(f"  ROUTE   {params['route']}  metric={params['metric']} "
              f"computation={params['computation']} tickers={params['tickers'] or 'all'} "
              f"years={params['start_year']}-{params['end_year']} "
              f"confidence={params['confidence']}")
        print(f"          why: {params['reasoning']}")
        if sql.get("sql"):
            print(f"  SQL     {' '.join(sql['sql'].split())[:150]}")
            print(f"          params={sql['args']} -> {len(rows)} rows")
        for f in facts[:8]:
            print(f"  [{f['key']}]{'':<4}{f['ticker']} {f['metric']} {f['calendar_year']} "
                  f"= {f['display']}  (accession {f['accession_number']})")
        if len(facts) > 8:
            print(f"          ... {len(facts) - 8} more figures")
        if numbers_text:
            print("  COMPUTED " + numbers_text.replace("\n", "\n           "))
        if candidates:
            print(f"  RETRIEVED {len(hits)} of {len(candidates)} candidates "
                  f"(cap {MAX_PER_FILING}/filing):")
            for c in candidates:
                mark = "  keep" if c["kept"] else f"  drop ({c['dropped']})"
                print(f"   {mark:<22} {c['distance']:<6} {c['ticker']} FY{c['fiscal_year']} "
                      f"{c['section']:<13} {c['chunk_id']}")
        print(f"\nA: {text}")
        print(f"   [{trace['timings']['total']}s total: route {trace['timings']['route']}s, "
              f"retrieve {trace['timings']['retrieve']}s]\n" + "-" * 90)
    return trace


DEMO = [
    "What was NVIDIA's revenue in 2024?",                              # quantitative, value
    "How much did AMD's revenue increase between 2020 and 2025?",      # quantitative, change
    "What percentage did Micron's revenue change from 2022 to 2024?",  # percent_change
    "Why did Micron's gross margin fall in 2023?",                     # qualitative
    "Did Oracle's capital expenditure grow, and what did management say was driving it?",
    "What is Tesla's revenue in 2024?",                                # unsupported: company
    "What will NVIDIA's revenue be in 2027?",                          # unsupported: forecast
]

if __name__ == "__main__":
    run = os.path.join(REPORTS_DIR, f"trace_{time.strftime('%Y%m%d_%H%M')}.jsonl")
    for q in DEMO:
        answer(q, trace_file=run)
    print(f"Trace written to {run}")
