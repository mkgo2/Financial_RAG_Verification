# -*- coding: utf-8 -*-
"""Evaluate.ipynb

SEC EDGAR hybrid QA - Capstone
Step 20: score a backend against the labelled question set.

Reads  : eval/evaluation_set.xlsx   (150 questions and their labels)
         scripts/qa_pipeline.py     (imported, not re-implemented)
Writes : reports/eval_<run>.csv     one row per question, every prediction kept
         reports/eval_<run>.json    the summary, so two runs can be diffed

Two things are scored, and they need different amounts of labelling:

  ROUTER      route, and the parameters it extracted. Needs only the labels already in
              the workbook, and no vector store at all - so it runs anywhere, including
              on a machine with no GPU and no Chroma directory.
  RETRIEVAL   did the passages come from the right FILING. Needs `expected_filings`,
              which is filled for all 150. Chunk-level scoring waits on `gold_quote`.

Run:
  CAPSTONE_LLM_BACKEND=gemini CAPSTONE_NO_STORE=1 python scripts/evaluate.py --router-only
  CAPSTONE_LLM_BACKEND=local  python scripts/evaluate.py            # router + retrieval

The comparison that matters is one variable at a time: same questions, same retrieval
settings, different model. The run file records the config so a number can always be
traced back to what produced it.
"""

"""## 0. Imports"""

import argparse
import importlib.util
import json
import os
import re
import sys
import time

import pandas as pd

"""## 1. Load the pipeline as a module

Imported rather than copied, so the thing being measured is the thing that runs.
"""

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("qa_pipeline", os.path.join(HERE, "qa_pipeline.py"))
qa = importlib.util.module_from_spec(spec)
sys.modules["qa_pipeline"] = qa
spec.loader.exec_module(qa)

ROOT = qa.ROOT
EVAL_XLSX = os.path.join(ROOT, "eval", "evaluation_set.xlsx")
REPORTS = qa.REPORTS_DIR

"""## 2. The labelled set"""

def load_questions(limit=None, groups=None, ids=None, labelled=False):
    sheets = pd.read_excel(EVAL_XLSX, sheet_name=None)
    frames = [sheets[s] for s in ("quant", "qualitative", "hybrid") if s in sheets]
    df = pd.concat(frames, ignore_index=True)
    df["question_id"] = df["question_id"].astype(str).str.strip()
    if groups:
        df = df[df["group"].isin(groups)]
    if ids:
        df = df[df["question_id"].isin([i.strip() for i in ids])]
    if labelled:
        # Only the questions with gold chunks. Retrieval metrics on an unlabelled question
        # are not zero, they are absent - averaging over the whole set would divide real
        # hits by a denominator of questions that cannot be scored at all.
        have = set(chunk_gold())
        df = df[df["question_id"].isin(have)]
    return df.head(limit) if limit else df


def params_from_sheet(row):
    """The retrieval parameters the ROUTER should have produced, taken from the labels.

    Isolates the embedder. Driving retrieval from a live router means the LLM picks the
    metadata filter, and the router is not deterministic - so a difference between two runs
    cannot be attributed to the embedder rather than to the router having chosen a different
    year or section that time. For a controlled comparison the filter has to be fixed, and
    the sheet is where the correct filter is already written down.

    This measures the retriever given a correct filter, which is an upper bound on what the
    end-to-end system achieves, not a substitute for it: the router's own errors are scored
    separately by score_router, and a full run with --answers still uses the real router.
    """
    sec = str(row.get("expected_section", "any") or "any").strip().lower()
    return dict(tickers=as_list(row.get("expected_tickers")),
                section=sec if sec in ("mda", "risk_factors") else "any",
                start_year=as_year(row.get("expected_start_year")),
                end_year=as_year(row.get("expected_end_year")),
                computation=str(row.get("expected_computation", "") or "").strip().lower(),
                metric=str(row.get("expected_metric", "") or "").strip())


def as_list(cell):
    """'NVDA, AMD' or '0001045810-24-000029; 0001...' -> a clean list."""
    if pd.isna(cell) or not str(cell).strip():
        return []
    return [p.strip() for p in re.split(r"[;,]", str(cell)) if p.strip()]


def as_year(cell):
    return int(cell) if pd.notna(cell) and str(cell).strip() else None

"""## 3. Scoring one question

Each predicate is scored only where the label exists. A blank label is not a free point
and not a failure: it is excluded, and the denominator says so.
"""

def score_router(row, pred):
    exp_route = str(row["expected_route"]).strip()
    out = {
        "expected_route": exp_route,
        "predicted_route": pred["route"],
        "predicted_route_raw": pred.get("route_raw", pred["route"]),
        "route_correct": pred["route"] == exp_route,
        "route_correct_raw": pred.get("route_raw", pred["route"]) == exp_route,
        "guard_fired": pred.get("route_raw", pred["route"]) != pred["route"],
        "confidence": pred.get("confidence"),
    }

    # Parameters are only meaningful where the question is answerable: an abstention is
    # not wrong for having left them empty.
    if exp_route != "unsupported":
        exp_t, got_t = set(as_list(row["expected_tickers"])), set(pred["tickers"] or [])
        if exp_t or got_t:
            hit = len(exp_t & got_t)
            out["ticker_f1"] = (2 * hit / (len(exp_t) + len(got_t))) if (exp_t or got_t) else None
            out["ticker_exact"] = exp_t == got_t
        for field, want in (("metric", row.get("expected_metric")),
                            ("computation", row.get("expected_computation")),
                            ("section", row.get("expected_section"))):
            if pd.notna(want) and str(want).strip():
                out[f"{field}_exact"] = str(want).strip() == (pred.get(field) or "")
        # Years are scored only when the QUESTION names one. Several qualitative labels
        # carry a year range as a scoping hint - where the answer is likely to live -
        # rather than as something the question asks for ("What does Broadcom say about
        # integrating VMware?" is labelled 2023-2025). A router that returns no year
        # there is right, and scoring it against the hint measures the label, not the
        # model. The hint stays in the sheet: retrieval gold still uses it.
        if re.search(r"\b(19|20)\d{2}\b", str(row["question"])):
            for field in ("start_year", "end_year"):
                want = as_year(row.get(f"expected_{field}"))
                if want is not None:
                    out[f"{field}_exact"] = pred.get(field) == want
    return out


SPANS_CSV = os.path.join(REPORTS, "label_spans.csv")
chunk_gold_by_qid = {}        # question_id -> set of gold chunk ids


def chunk_gold():
    """question_id -> the chunk ids a correct retrieval must surface.

    Written by `label_helper check`, which locates each gold_quote in its section file
    and keeps the chunks whose character range overlaps the span. Only rows it actually
    found count: a NOT FOUND quote has no span, and scoring against an empty set would
    silently mark every run perfect on that question.

    Filing-level recall is nearly saturated - the metadata filter pins ticker, year and
    section before ranking, so most questions have one candidate filing and every
    configuration scores alike. Chunk level is where the embedders separate.
    """
    if not os.path.exists(SPANS_CSV):
        print(f"no {os.path.basename(SPANS_CSV)} - chunk scoring off "
              f"(run: python scripts/label_helper.py check)")
        return {}
    s = pd.read_csv(SPANS_CSV)
    found = s[s["status"] == "found"]
    gold = {}
    for qid, g in found.groupby("question_id"):
        ids = {c.strip() for cell in g["gold_chunk_ids"].dropna()
               for c in str(cell).split(";") if c.strip()}
        if ids:
            gold[qid] = ids
    unfound = sorted(set(s[s["status"].astype(str).str.startswith(("NOT FOUND", "TOO SHORT"))]
                         ["question_id"]))
    print(f"chunk gold for {len(gold)} question(s)"
          + (f"; {len(unfound)} unresolved and excluded: {', '.join(unfound[:6])}"
             if unfound else ""))
    return gold


JUDGE_PROMPT = """Judge whether the ANSWER is correct, using the REFERENCE as the truth.

QUESTION: {question}

REFERENCE (correct):
{gold}

ANSWER (to judge):
{got}

Rules:
- Judge the substance, not the wording. Different phrasing of the same facts is correct.
- A figure that differs from the reference is incorrect, however small the difference.
- Omitting something the reference states is partial, not incorrect.
- Adding a claim the reference does not support is incorrect.
- If the reference says the question cannot be answered, then declining is correct and
  attempting an answer is incorrect.

Reply with exactly this JSON and nothing else:
{{"verdict": one of ["correct", "partial", "incorrect"],
  "why": "one short sentence"}}"""

JUDGE_SYSTEM = ("You grade answers against a reference. You never answer the question "
                "yourself. You reply with one JSON object and nothing else.")


def judge_answers(df, limit=None):
    """Score the generated answers against gold_answer with an LLM.

    Run as its own pass over a saved run, so the judge can be a DIFFERENT model from the
    one under test - set CAPSTONE_LLM_BACKEND for this invocation. A model grading its
    own output is not evidence, and the run file records which model judged.
    """
    gold = {r["question_id"]: r["gold_answer"]
            for _, r in load_questions().iterrows()
            if isinstance(r.get("gold_answer"), str) and r["gold_answer"].strip()}
    todo = df[df["answer"].notna() & df["question_id"].isin(gold)]
    if limit:
        todo = todo.head(limit)
    print(f"judging {len(todo)} answer(s) with {qa.LLM_BACKEND} "
          f"({qa.LOCAL_LLM if qa.LLM_BACKEND == 'local' else qa.GEMINI_LLM})")
    if not len(todo):
        print("  nothing to judge: needs both a gold_answer and a generated answer")
        return df

    verdicts, whys = {}, {}
    for n, (_, r) in enumerate(todo.iterrows(), 1):
        out = qa.llm_json(JUDGE_PROMPT.format(question=r["question"],
                                              gold=gold[r["question_id"]],
                                              got=r["answer"]),
                          system=JUDGE_SYSTEM) or {}
        v = str(out.get("verdict", "")).lower()
        verdicts[r["question_id"]] = v if v in ("correct", "partial", "incorrect") else "unparsed"
        whys[r["question_id"]] = str(out.get("why", ""))[:200]
        if n % 10 == 0 or n == len(todo):
            print(f"  {n}/{len(todo)}")

    df["answer_verdict"] = df["question_id"].map(verdicts)
    df["answer_why"] = df["question_id"].map(whys)
    df["judged_by"] = qa.LOCAL_LLM if qa.LLM_BACKEND == "local" else qa.GEMINI_LLM
    return df


def score_retrieval(row, hits, candidates=None, ks=(1, 3, 6)):
    """Filing-level: did any passage come from a filing that can answer the question.

    This measures the metadata path - ticker, year and section filtering - rather than
    the embedder, because a correct filing with the wrong paragraph still scores. The
    chunk-level block below is the embedder's own score, and is the one to compare runs on.
    """
    gold = set(as_list(row.get("expected_filings")))
    if not gold or not hits:
        return {}
    got = [h["accession_number"] for h in hits]
    out = {"n_hits": len(got), "n_gold_filings": len(gold)}
    for k in ks:
        out[f"recall@{k}"] = any(a in gold for a in got[:k])
        out[f"precision@{k}"] = sum(a in gold for a in got[:k]) / max(1, len(got[:k]))
    rank = next((i + 1 for i, a in enumerate(got) if a in gold), None)
    out["mrr"] = 1 / rank if rank else 0.0
    out["first_gold_rank"] = rank
    out["top6_filings"] = "; ".join(dict.fromkeys(got[:6]))

    # Chunk level, where the embedders actually differ. Scored only where a gold_quote
    # resolved: a question with no chunk gold is left blank rather than counted as a
    # miss, so the denominator is the labelled set and not the whole sheet.
    cg = (chunk_gold_by_qid or {}).get(row["question_id"])
    if cg:
        ids = [h["chunk_id"] for h in hits]
        out["n_gold_chunks"] = len(cg)
        for k in ks:
            out[f"chunk_recall@{k}"] = any(c in cg for c in ids[:k])
            out[f"chunk_precision@{k}"] = sum(c in cg for c in ids[:k]) / max(1, len(ids[:k]))
        crank = next((i + 1 for i, c in enumerate(ids) if c in cg), None)
        out["chunk_mrr"] = 1 / crank if crank else 0.0
        out["first_gold_chunk_rank"] = crank

    # gold_rank is read off the WHOLE shortlist, before the top_k cut and the per-filing
    # cap, which is what makes a miss explainable: rank 9 with top_k 6 means retrieval
    # found it and truncation lost it, while a blank means it was never surfaced at all.
    if candidates:
        shortlist = [c["accession_number"] for c in candidates]
        g = next((i + 1 for i, a in enumerate(shortlist) if a in gold), None)
        out["gold_rank"] = g
        out["shortlist_size"] = len(shortlist)
    # A retrieval miss has two very different causes, and the fix differs: the filter sent
    # it to the wrong document, or the filter was right and the ranking was wrong.
    tickers = {a.split("-")[0] for a in gold}
    out["wrong_company"] = bool(got) and not any(a.split("-")[0] in tickers for a in got)
    return out

"""## 4. The run"""

def run(limit=None, groups=None, router_only=False, label=None, answers=False,
        ids=None, labelled=False, retrieval_only=False):
    global chunk_gold_by_qid
    chunk_gold_by_qid = {} if router_only else chunk_gold()
    questions = load_questions(limit, groups, ids=ids, labelled=labelled)
    backend = qa.LLM_BACKEND
    model = qa.LOCAL_LLM if backend == "local" else qa.GEMINI_LLM
    embedder = qa.EMBED_MODEL or "none"
    if retrieval_only:
        # No LLM is touched, so no router variance and no token spend. The run is named
        # after the EMBEDDER, because that is the only thing varying between runs.
        model = "none (retrieval only)"
        run_id = label or f"retrieval_{embedder.split('/')[-1]}_{time.strftime('%Y%m%d_%H%M')}"
    else:
        run_id = label or f"{backend}_{model.split('/')[-1]}_{time.strftime('%Y%m%d_%H%M')}"
    print(f"{len(questions)} questions | embedder={embedder} | llm={model} | "
          f"router_only={router_only} retrieval_only={retrieval_only} "
          f"reranker={qa.USE_RERANKER}")

    rerank_name = qa.RERANK_MODEL if qa.USE_RERANKER else "none"
    rows, t0 = [], time.time()
    for i, (_, row) in enumerate(questions.iterrows(), 1):
        t = time.time()
        if retrieval_only:
            pred = params_from_sheet(row)
            rec = dict(question_id=row["question_id"], group=row["group"],
                       question=row["question"])
        else:
            pred = qa.route(row["question"])
            rec = dict(question_id=row["question_id"], group=row["group"],
                       question=row["question"], **score_router(row, pred))
            rec["router_seconds"] = round(time.time() - t, 2)

        if retrieval_only or (not router_only and pred["route"] in ("qualitative", "hybrid")):
            t = time.time()
            hits, candidates = qa.retrieve(row["question"], pred)
            rec.update(score_retrieval(row, hits, candidates))
            rec["retrieved"] = "; ".join(h["chunk_id"] for h in hits)
            rec["retrieve_seconds"] = round(time.time() - t, 2)

        if answers:
            # The whole pipeline, synthesis included. Much slower - this is the run that
            # takes an hour - so it is opt-in, and the answer is stored for a later
            # --judge pass rather than graded here, where the model under test would be
            # grading itself.
            t = time.time()
            tr = qa.answer(row["question"], verbose=False)
            rec["answer"] = tr["answer"]
            rec["answer_seconds"] = round(time.time() - t, 2)

        rec.update(run=run_id, llm=model, embedder=embedder, reranker=rerank_name)
        rows.append(rec)
        if i % 10 == 0 or i == len(questions):
            if retrieval_only:
                # Read the k off the record rather than naming one: score_retrieval's ks
                # are (1, 3, 6), and asking for a hardcoded chunk_recall@5 returned None
                # on every row, which printed as 0% while the metrics underneath were
                # correct. A missing key must not look like a failing metric.
                kk = [c for c in rows[0] if c.startswith("chunk_recall@")]
                key = max(kk, key=lambda c: int(c.split("@")[1])) if kk else None
                if key:
                    hit = sum(bool(r.get(key)) for r in rows)
                    print(f"  {i:>3}/{len(questions)}  {key} {hit}/{i} = "
                          f"{hit / i:.0%}  ({time.time() - t0:.0f}s)")
                else:
                    print(f"  {i:>3}/{len(questions)}  no chunk gold "
                          f"({time.time() - t0:.0f}s)")
            else:
                ok = sum(r["route_correct"] for r in rows)
                print(f"  {i:>3}/{len(questions)}  route {ok}/{i} = {ok / i:.0%}  "
                      f"({time.time() - t0:.0f}s)")

    return pd.DataFrame(rows), run_id, dict(
        backend=backend, model=model, router_only=router_only,
        retrieval_only=retrieval_only,
        # The embedder and the collection are what a comparison varies, so they belong in
        # the config of every run, not only in the per-question rows.
        embedder=embedder, collection=qa.COLLECTION, embed_dims=qa.EMBED_DIMS,
        reranker=qa.RERANK_MODEL if qa.USE_RERANKER else "none",
        top_k=qa.TOP_K, retrieve_k=qa.RETRIEVE_K, max_per_filing=qa.MAX_PER_FILING,
        route_guard=qa.ROUTE_GUARD, questions=len(questions))

"""## 5. Summary

Reported per group as well as overall: a system can route lookups perfectly and still
fail every hybrid, and one number hides that.
"""

def _retrieval_summary(df, s):
    """Fill s["retrieval"] - filing level, then chunk level.

    Both are reported because they answer different questions and can disagree. Filing
    recall measures the metadata filter and is close to saturated by design: the filter
    pins ticker, year and section before anything is ranked. Chunk recall measures the
    embedder, is scored only where a gold_quote resolved, and is the number to compare
    two collections on.
    """
    def m(col, frame):
        return (round(float(frame[col].mean()), 4)
                if col in frame and frame[col].notna().any() else None)

    if "recall@6" in df:
        r = df[df["recall@6"].notna()]
        s["retrieval"] = {"n_scored": len(r),
                          **{k: m(k, r) for k in ("recall@1", "recall@3", "recall@6",
                                                  "precision@6", "mrr", "gold_rank")},
                          "gold_in_shortlist": (round(float(r["gold_rank"].notna().mean()), 4)
                                                if "gold_rank" in r else None),
                          "wrong_company": int(r["wrong_company"].sum())
                          if "wrong_company" in r else None}
    if "chunk_recall@6" in df:
        c = df[df["chunk_recall@6"].notna()]
        s["chunks"] = {"n_scored": len(c),
                       "n_gold_chunks": int(c["n_gold_chunks"].sum())
                       if "n_gold_chunks" in c else None,
                       **{k: m(k, c) for k in ("chunk_recall@1", "chunk_recall@3",
                                               "chunk_recall@6", "chunk_precision@6",
                                               "chunk_mrr", "first_gold_chunk_rank")},
                       "missed": c.loc[~c["chunk_recall@6"].astype(bool),
                                       "question_id"].tolist()}
    return s


def summarise(df, config):
    def mean(col, frame=None):
        f = df if frame is None else frame
        return round(float(f[col].mean()), 4) if col in f and f[col].notna().any() else None

    s = {"config": config,
         "router": {"route_accuracy": mean("route_correct"),
                    "route_accuracy_before_guard": mean("route_correct_raw"),
                    "guard_fired": int(df["guard_fired"].sum()) if "guard_fired" in df else 0},
         "by_group": {}, "parameters": {}, "abstention": {}, "retrieval": {}}

    for g, sub in df.groupby("group"):
        s["by_group"][g] = {"n": len(sub), "route_accuracy": mean("route_correct", sub)}

    for field in ("ticker_f1", "ticker_exact", "metric_exact", "computation_exact",
                  "section_exact", "start_year_exact", "end_year_exact"):
        if field in df and df[field].notna().any():
            s["parameters"][field] = {"mean": mean(field),
                                      "n": int(df[field].notna().sum())}

    # Abstention is scored as its own classification, because the cost is asymmetric: a
    # false "unsupported" on an answerable question is the damaging error (I-39, I-41).
    # A retrieval-only run calls no router, so there is no prediction to classify - the
    # section is omitted rather than filled with zeros that would read as perfect
    # abstention on a run that never attempted it.
    if "predicted_route" not in df:
        s.pop("abstention")
        s.pop("router")
        return _retrieval_summary(df, s)
    exp_u = df["expected_route"] == "unsupported"
    got_u = df["predicted_route"] == "unsupported"
    tp, fp, fn = int((exp_u & got_u).sum()), int((~exp_u & got_u).sum()), int((exp_u & ~got_u).sum())
    s["abstention"] = {
        "n_unsupported": int(exp_u.sum()), "correct_abstentions": tp,
        "false_abstentions": fp, "missed_abstentions": fn,
        "precision": round(tp / (tp + fp), 4) if tp + fp else None,
        "recall": round(tp / (tp + fn), 4) if tp + fn else None,
        "false_abstention_ids": df.loc[~exp_u & got_u, "question_id"].tolist()}

    _retrieval_summary(df, s)

    # The 4x4 the report needs: which route gets confused with which.
    s["confusion"] = (df.groupby(["expected_route", "predicted_route"]).size()
                      .unstack(fill_value=0).to_dict())
    return s


def report_chunks(s):
    """The embedder's own scoreboard. Printed by every run that had chunk gold."""
    c = s.get("chunks")
    if not c:
        return
    cfg = s["config"]
    print(f"\n{'=' * 70}\nCHUNK RETRIEVAL  -  embedder {cfg.get('embedder')}, "
          f"reranker {cfg.get('reranker')}")
    print(f"  questions scored        {c['n_scored']}  "
          f"({c['n_gold_chunks']} gold chunks between them)")
    for k in ("chunk_recall@1", "chunk_recall@3", "chunk_recall@6"):
        if c.get(k) is not None:
            print(f"  {k:<23} {c[k]:.1%}")
    if c.get("chunk_precision@6") is not None:
        print(f"  {'chunk_precision@6':<23} {c['chunk_precision@6']:.1%}")
    if c.get("chunk_mrr") is not None:
        print(f"  {'chunk_mrr':<23} {c['chunk_mrr']:.3f}")
    if c.get("first_gold_chunk_rank") is not None:
        print(f"  {'mean rank of first hit':<23} {c['first_gold_chunk_rank']:.2f}")
    if c["missed"]:
        print(f"  missed entirely         {', '.join(c['missed'])}")


def report(s):
    if "router" not in s:
        # Retrieval-only: no router ran, so there is nothing to report above the chunks.
        report_chunks(s)
        r = s.get("retrieval") or {}
        if r.get("recall@6") is not None:
            print(f"\nFILING RETRIEVAL (metadata filter, near-saturated by design)")
            print(f"  recall@6                {r['recall@6']:.1%}  (n={r['n_scored']})")
        return
    print(f"\n{'=' * 70}\nROUTER")
    print(f"  route accuracy          {s['router']['route_accuracy']:.1%}"
          f"   (before guard {s['router']['route_accuracy_before_guard']:.1%}, "
          f"guard fired {s['router']['guard_fired']}x)")
    for g, v in s["by_group"].items():
        print(f"    {g:<12} {v['route_accuracy']:.1%}  (n={v['n']})")
    if s["parameters"]:
        print("\nPARAMETER EXTRACTION (where a label exists)")
        for k, v in s["parameters"].items():
            print(f"  {k:<22} {v['mean']:.1%}  (n={v['n']})")
    a = s["abstention"]
    print(f"\nABSTENTION  ({a['n_unsupported']} unsupported questions)")
    print(f"  correct {a['correct_abstentions']}   "
          f"false {a['false_abstentions']}   missed {a['missed_abstentions']}")
    if a["precision"] is not None:
        print(f"  precision {a['precision']:.1%}   recall {a['recall']:.1%}")
    if a["false_abstentions"]:
        print(f"  false abstentions: {', '.join(a['false_abstention_ids'])}")
    if s["retrieval"]:
        r = s["retrieval"]
        print(f"\nRETRIEVAL, filing level  (n={r['n_scored']})")
        print(f"  recall@1 {r['recall@1']:.1%}   recall@3 {r['recall@3']:.1%}   "
              f"recall@6 {r['recall@6']:.1%}")
        print(f"  precision@6 {r['precision@6']:.1%}   MRR {r['mrr']:.3f}   "
              f"wrong company {r['wrong_company']}")
    report_chunks(s)
    print("=" * 70)

"""## 6. Entry point"""

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--router-only", action="store_true",
                    help="skip retrieval; needs no vector store")
    ap.add_argument("--limit", type=int, help="first N questions, for a smoke run")
    ap.add_argument("--groups", nargs="*", help="quant | qualitative | hybrid")
    ap.add_argument("--label", help="name for the output files")
    ap.add_argument("--answers", action="store_true",
                    help="also generate an answer per question (slow); store it for --judge")
    ap.add_argument("--judge", metavar="CSV",
                    help="grade the answers in a saved run against gold_answer, using the "
                         "CURRENT backend - set CAPSTONE_LLM_BACKEND to a model other "
                         "than the one that produced them")
    ap.add_argument("--ids", nargs="*", help="only these question_ids")
    ap.add_argument("--labelled", action="store_true",
                    help="only the questions that have gold chunks")
    ap.add_argument("--retrieval-only", action="store_true",
                    help="skip the router and the LLM entirely: retrieve with the "
                         "parameters the sheet says are correct, and score chunk recall. "
                         "This is the controlled embedder comparison - no LLM is called, "
                         "so nothing varies between runs except the collection")
    args = ap.parse_args()

    if args.judge:
        path = args.judge if os.path.isabs(args.judge) else os.path.join(ROOT, args.judge)
        df = judge_answers(pd.read_csv(path), args.limit)
        df.to_csv(path, index=False)
        if "answer_verdict" in df:
            v = df["answer_verdict"].value_counts()
            n = int(v.sum())
            print("answer verdicts: " + ", ".join(f"{k} {c} ({c / n:.0%})"
                                                  for k, c in v.items()))
        print(f"-> {path}")
        raise SystemExit(0)

    df, run_id, config = run(args.limit, args.groups, args.router_only, args.label,
                             args.answers, ids=args.ids, labelled=args.labelled,
                             retrieval_only=args.retrieval_only)
    s = summarise(df, config)
    report(s)

    os.makedirs(REPORTS, exist_ok=True)
    csv_path = os.path.join(REPORTS, f"eval_{run_id}.csv")
    json_path = os.path.join(REPORTS, f"eval_{run_id}.json")
    df.to_csv(csv_path, index=False)
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(s, fh, indent=2, default=str)
    print(f"\nper question -> {csv_path}\nsummary      -> {json_path}")
