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

def load_questions(limit=None, groups=None):
    sheets = pd.read_excel(EVAL_XLSX, sheet_name=None)
    frames = [sheets[s] for s in ("quant", "qualitative", "hybrid") if s in sheets]
    df = pd.concat(frames, ignore_index=True)
    if groups:
        df = df[df["group"].isin(groups)]
    return df.head(limit) if limit else df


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


def score_retrieval(row, hits, candidates=None, ks=(1, 3, 6)):
    """Filing-level: did any passage come from a filing that can answer the question.

    This measures the metadata path - ticker, year and section filtering - rather than
    the embedder, because a correct filing with the wrong paragraph still scores. Chunk
    level, which is the embedder's own score, needs `gold_quote` and is not computed yet.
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

def run(limit=None, groups=None, router_only=False, label=None):
    questions = load_questions(limit, groups)
    backend = qa.LLM_BACKEND
    model = qa.LOCAL_LLM if backend == "local" else qa.GEMINI_LLM
    run_id = label or f"{backend}_{model.split('/')[-1]}_{time.strftime('%Y%m%d_%H%M')}"
    print(f"{len(questions)} questions | backend={backend} model={model} | "
          f"router_only={router_only} reranker={qa.USE_RERANKER}")

    embedder = qa.EMBED_MODEL or "none"
    rerank_name = qa.RERANK_MODEL if qa.USE_RERANKER else "none"
    rows, t0 = [], time.time()
    for i, (_, row) in enumerate(questions.iterrows(), 1):
        t = time.time()
        pred = qa.route(row["question"])
        rec = dict(question_id=row["question_id"], group=row["group"],
                   question=row["question"], **score_router(row, pred))
        rec["router_seconds"] = round(time.time() - t, 2)

        if not router_only and pred["route"] in ("qualitative", "hybrid"):
            t = time.time()
            hits, candidates = qa.retrieve(row["question"], pred)
            rec.update(score_retrieval(row, hits, candidates))
            rec["retrieved"] = "; ".join(h["chunk_id"] for h in hits)
            rec["retrieve_seconds"] = round(time.time() - t, 2)

        rec.update(run=run_id, llm=model, embedder=embedder, reranker=rerank_name)
        rows.append(rec)
        if i % 10 == 0 or i == len(questions):
            ok = sum(r["route_correct"] for r in rows)
            print(f"  {i:>3}/{len(questions)}  route {ok}/{i} = {ok / i:.0%}  "
                  f"({time.time() - t0:.0f}s)")

    return pd.DataFrame(rows), run_id, dict(
        backend=backend, model=model, router_only=router_only,
        reranker=qa.RERANK_MODEL if qa.USE_RERANKER else "none",
        top_k=qa.TOP_K, retrieve_k=qa.RETRIEVE_K, max_per_filing=qa.MAX_PER_FILING,
        route_guard=qa.ROUTE_GUARD, questions=len(questions))

"""## 5. Summary

Reported per group as well as overall: a system can route lookups perfectly and still
fail every hybrid, and one number hides that.
"""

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
    exp_u = df["expected_route"] == "unsupported"
    got_u = df["predicted_route"] == "unsupported"
    tp, fp, fn = int((exp_u & got_u).sum()), int((~exp_u & got_u).sum()), int((exp_u & ~got_u).sum())
    s["abstention"] = {
        "n_unsupported": int(exp_u.sum()), "correct_abstentions": tp,
        "false_abstentions": fp, "missed_abstentions": fn,
        "precision": round(tp / (tp + fp), 4) if tp + fp else None,
        "recall": round(tp / (tp + fn), 4) if tp + fn else None,
        "false_abstention_ids": df.loc[~exp_u & got_u, "question_id"].tolist()}

    if "recall@6" in df:
        r = df[df["recall@6"].notna()]
        s["retrieval"] = {"n_scored": len(r),
                          **{k: mean(k, r) for k in ("recall@1", "recall@3", "recall@6",
                                                     "precision@6", "mrr", "gold_rank")},
                          "gold_in_shortlist": (round(float(r["gold_rank"].notna().mean()), 4)
                                                if "gold_rank" in r else None),
                          "wrong_company": int(r["wrong_company"].sum())
                          if "wrong_company" in r else None}

    # The 4x4 the report needs: which route gets confused with which.
    s["confusion"] = (df.groupby(["expected_route", "predicted_route"]).size()
                      .unstack(fill_value=0).to_dict())
    return s


def report(s):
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
    print("=" * 70)

"""## 6. Entry point"""

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--router-only", action="store_true",
                    help="skip retrieval; needs no vector store")
    ap.add_argument("--limit", type=int, help="first N questions, for a smoke run")
    ap.add_argument("--groups", nargs="*", help="quant | qualitative | hybrid")
    ap.add_argument("--label", help="name for the output files")
    args = ap.parse_args()

    df, run_id, config = run(args.limit, args.groups, args.router_only, args.label)
    s = summarise(df, config)
    report(s)

    os.makedirs(REPORTS, exist_ok=True)
    csv_path = os.path.join(REPORTS, f"eval_{run_id}.csv")
    json_path = os.path.join(REPORTS, f"eval_{run_id}.json")
    df.to_csv(csv_path, index=False)
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(s, fh, indent=2, default=str)
    print(f"\nper question -> {csv_path}\nsummary      -> {json_path}")
