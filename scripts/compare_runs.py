# -*- coding: utf-8 -*-
"""Compare_Runs.ipynb

SEC EDGAR hybrid QA - Capstone
Step 21: fold several evaluation runs into one reviewable sheet.

Reads  : reports/eval_<label>.csv  (one per configuration, from evaluate.py)
Writes : reports/comparison.xlsx         one row per question, one block per run
         reports/comparison_summary.csv  one row per run

The matrix is 2 embedders x 2 LLMs x reranker on/off = 8 runs, but the two variables
are reported separately because they are not comparable in the same column:

  ROUTER      depends on the LLM alone. It runs before retrieval and never sees the
              embedder or the reranker, so there are TWO distinct results, not eight -
              reporting eight would present one measurement four times.
  RETRIEVAL   depends on all three, so it gets eight columns.

Filing-level recall is the metric available today, and its limit should be read with
it: the metadata filter pins ticker, year and section before ranking, so for most
questions every candidate already comes from the right filing and all eight runs score
alike. Only the questions whose filter leaves several filings in play can separate
them - 14 of 57 in this set. Chunk-level gold is what will separate the embedders.
"""

"""## 0. Imports"""

import argparse
import glob
import os

import pandas as pd

"""## 1. Config"""

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
try:
    from google.colab import drive          # noqa: F401  (already mounted by the notebook)
    ROOT = "/content/drive/MyDrive/capstone"
except ImportError:
    pass
# Checked last so it wins in both environments, rather than meaning one thing on Colab and
# another off it. drive.mount() is unreliable on Colab (colabtools #5944, #6137 - both
# open, no maintainer reply), and the Drive API can fetch the data to local disk instead.
ROOT = os.environ.get("CAPSTONE_ROOT") or ROOT
REPORTS = os.path.join(ROOT, "reports")

# Columns copied once, from the first run loaded: they are properties of the question.
QUESTION_COLS = ["question_id", "group", "question", "expected_route"]

"""## 2. Load the runs"""

def load_runs(labels=None):
    paths = ([os.path.join(REPORTS, f"eval_{l}.csv") for l in labels] if labels
             else sorted(glob.glob(os.path.join(REPORTS, "eval_*.csv"))))
    runs = {}
    for p in paths:
        if not os.path.exists(p):
            print(f"  missing, skipped: {os.path.basename(p)}")
            continue
        df = pd.read_csv(p)
        label = os.path.basename(p)[len("eval_"):-len(".csv")]
        runs[label] = df
        print(f"  {label:<28} {len(df):>3} questions | llm={df.get('llm', pd.Series(['?'])).iloc[0]}"
              f" | embedder={df.get('embedder', pd.Series(['?'])).iloc[0]}"
              f" | reranker={df.get('reranker', pd.Series(['?'])).iloc[0]}")
    return runs

"""## 3. The router sheet - two columns, one per LLM

Runs that share an LLM are checked against each other rather than averaged: at
temperature 0 they must agree, and a disagreement is nondeterminism worth seeing, not a
result worth reporting.
"""

def router_sheet(runs):
    by_llm = {}
    for label, df in runs.items():
        llm = str(df.get("llm", pd.Series(["?"])).iloc[0]).split("/")[-1]
        by_llm.setdefault(llm, []).append((label, df))

    out = None
    for llm, entries in by_llm.items():
        label, df = entries[0]
        cols = df.set_index("question_id")
        block = pd.DataFrame({
            f"route_{llm}": cols["predicted_route"],
            f"route_{llm}_raw": cols.get("predicted_route_raw"),
            f"correct_{llm}": cols["route_correct"],
        })
        base = df[QUESTION_COLS].set_index("question_id")
        out = base.join(block) if out is None else out.join(block)

        for other_label, other in entries[1:]:
            same = (other.set_index("question_id")["predicted_route"]
                    .reindex(cols.index).eq(cols["predicted_route"]))
            if not same.all():
                print(f"  WARNING {llm}: {label} and {other_label} disagree on "
                      f"{(~same).sum()} routes - the router should be deterministic")
    return out.reset_index()

"""## 4. The retrieval sheet - one block per run"""

def retrieval_sheet(runs, questions):
    out = questions.set_index("question_id")
    for label, df in runs.items():
        d = df.set_index("question_id")
        if "recall@6" not in d:
            continue                                   # a router-only run has no retrieval
        short = label.replace("_full", "")
        out[f"{short}|hit"] = d.get("recall@6")
        out[f"{short}|gold_rank"] = d.get("gold_rank")
        out[f"{short}|top6"] = d.get("top6_filings")
    return out.reset_index()

"""## 5. Summary - one row per run"""

def summarise(runs):
    rows = []
    for label, df in runs.items():
        r = df[df["recall@6"].notna()] if "recall@6" in df else df.iloc[0:0]
        rows.append({
            "run": label,
            "llm": str(df.get("llm", pd.Series(["?"])).iloc[0]).split("/")[-1],
            "embedder": str(df.get("embedder", pd.Series(["?"])).iloc[0]).split("/")[-1],
            "reranker": str(df.get("reranker", pd.Series(["none"])).iloc[0]).split("/")[-1],
            "n": len(df),
            "route_accuracy": round(df["route_correct"].mean(), 4),
            "route_accuracy_raw": round(df["route_correct_raw"].mean(), 4)
            if "route_correct_raw" in df else None,
            "guard_fired": int(df["guard_fired"].sum()) if "guard_fired" in df else 0,
            "n_retrieval_scored": len(r),
            **{k: (round(r[k].mean(), 4) if len(r) and k in r else None)
               for k in ("recall@1", "recall@3", "recall@6", "precision@6", "mrr")},
            "mean_gold_rank": round(r["gold_rank"].mean(), 2)
            if len(r) and "gold_rank" in r and r["gold_rank"].notna().any() else None,
            "gold_in_shortlist": round(r["gold_rank"].notna().mean(), 4)
            if len(r) and "gold_rank" in r else None,
        })
    return pd.DataFrame(rows)

"""## 6. Entry point"""

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", nargs="*", help="labels to include; default every eval_*.csv")
    args = ap.parse_args()

    print("Loading runs:")
    runs = load_runs(args.runs)
    if not runs:
        raise SystemExit("no runs found in reports/")

    questions = next(iter(runs.values()))[QUESTION_COLS].drop_duplicates("question_id")
    router = router_sheet(runs)
    retrieval = retrieval_sheet(runs, questions)
    summary = summarise(runs)

    print("\n" + summary.to_string(index=False))

    out_xlsx = os.path.join(REPORTS, "comparison.xlsx")
    with pd.ExcelWriter(out_xlsx, engine="openpyxl") as w:
        summary.to_excel(w, sheet_name="summary", index=False)
        router.to_excel(w, sheet_name="router", index=False)
        retrieval.to_excel(w, sheet_name="retrieval", index=False)
        for ws in w.sheets.values():
            ws.column_dimensions["A"].width = 14
            ws.column_dimensions["C"].width = 70
    summary.to_csv(os.path.join(REPORTS, "comparison_summary.csv"), index=False)
    print(f"\nsheet   -> {out_xlsx}")
    print(f"summary -> {os.path.join(REPORTS, 'comparison_summary.csv')}")
