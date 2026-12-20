"""Assemble the manual-review workbook: one sheet per configuration.

The evaluation has three layers and only two of them can be scored automatically. The
router's route and parameters are checked against the sheet's labels, and retrieval is
checked against the gold chunks that `label_helper check` resolves from hand-picked
passages. Whether the ANSWER is right is a judgement, and the user makes it by hand
(decision, 2026-11-13) - no second model grades it, because an LLM judge would add a
layer of unverified opinion on top of the thing being measured and would need its own
validation before anything it said could be reported.

So each sheet is: the question, what the router did, what retrieval did, the answer the
system produced, and an empty `answer_correct` column for the user to fill with 1 or 0.
Everything to the left of that column is computed; the column itself is the only ground
truth about answers that this project will have, which is why nothing writes to it.

Output goes to a directory of its own, holding nothing but these workbooks - results that
are read and marked up by hand do not belong in `reports/`, which scripts overwrite.

    python scripts/make_review_workbook.py                    # every arm it can find
    python scripts/make_review_workbook.py --runs a b c d     # named runs, in this order
"""

import argparse
import os
import sys

import pandas as pd

# CAPSTONE_ROOT wins everywhere, so the flag does not mean one thing on Colab and another
# off it. drive.mount() is unreliable on Colab (colabtools #5944, #6137 - both open), and
# the Drive API can fetch the data to the VM's own disk instead.
ROOT = (os.environ.get("CAPSTONE_ROOT")
        or ("/content/drive/MyDrive/capstone" if os.path.isdir("/content/drive/MyDrive")
            else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

REPORTS = os.path.join(ROOT, "reports")
FINAL = os.path.join(ROOT, "final_results")
OUT = os.path.join(FINAL, "manual_review.xlsx")

# What each sheet carries, in reading order: identity, then router, then retrieval, then
# the answer, then the column the user fills. Renamed where the short name is ambiguous
# once four sheets sit side by side.
LAYOUT = [
    ("question_id", "question_id"),
    ("question", "question"),
    ("group", "group"),
    ("expected_route", "expected_route"),
    ("predicted_route", "predicted_route"),
    ("route_correct", "route_correct"),
    ("guard_fired", "route_guard_fired"),
    ("ticker_f1", "ticker_f1"),
    ("metric_exact", "metric_correct"),
    ("computation_exact", "computation_correct"),
    ("section_exact", "section_correct"),
    ("start_year_exact", "start_year_correct"),
    ("end_year_exact", "end_year_correct"),
    ("n_gold_chunks", "n_gold_chunks"),
    ("chunk_recall@6", "chunk_hit_in_top6"),
    ("first_gold_chunk_rank", "gold_chunk_rank"),
    ("recall@6", "filing_hit_in_top6"),
    ("retrieved", "retrieved_chunk_ids"),
    ("answer", "answer"),
]
MANUAL = "answer_correct"          # the user's column: 1 or 0, nothing else writes here


def arm_label(df):
    """A short, honest name for the configuration this run used, from the run itself.

    Taken from the recorded columns rather than from the file name, so a sheet cannot be
    mislabelled by a typo in a --label argument.
    """
    emb = str(df["embedder"].dropna().iloc[0]) if "embedder" in df and df["embedder"].notna().any() else "?"
    llm = str(df["llm"].dropna().iloc[0]) if "llm" in df and df["llm"].notna().any() else "?"
    rer = str(df["reranker"].dropna().iloc[0]) if "reranker" in df and df["reranker"].notna().any() else "?"
    emb = "bge" if "bge" in emb.lower() else ("gemini" if "gemini" in emb.lower() else emb)
    # One entry per vendor rather than a chain of ternaries, because the chain's fallback
    # was to keep the full model id - and a long id is what silently cost the Claude arm
    # its reranker flag: "gemini_emb+claude-haiku-5-5_llm+rroff" is 37 characters, Excel
    # cuts a sheet name at 31, and "+rroff" fell off the end of the very label that exists
    # to stop a sheet being mislabelled. An unlisted model is capped so the suffix always
    # survives: 11 characters of prefix + 10 + "_llm+rroff" is exactly 31.
    SHORT = {"qwen": "qwen", "gemini": "gemini", "claude": "claude",
             "haiku": "claude", "sonnet": "claude", "opus": "claude"}
    low = llm.lower()
    llm = next((short for key, short in SHORT.items() if key in low),
               llm.split("/")[-1][:10])
    return f"{emb}_emb+{llm}_llm+rr{'on' if rer not in ('none', '?') else 'off'}"


def existing_marks(path):
    """-> {sheet: {question_id: (answer_correct, reviewer_note)}} from a workbook already
    marked up, so re-running this script cannot destroy hand-entered judgements.

    This is the one irreplaceable thing in the file. Everything else is regenerated from a
    run CSV in seconds; a 1 or a 0 typed against 125 questions is not, and a script that
    silently overwrote it would be the I-31 mistake with nothing to restore from.
    """
    if not os.path.exists(path):
        return {}
    keep = {}
    try:
        book = pd.read_excel(path, sheet_name=None)
    except Exception as e:
        print(f"  could not read existing {os.path.basename(path)} ({type(e).__name__}) - "
              f"refusing to overwrite it; pass --out to write elsewhere")
        raise SystemExit(1)
    for name, df in book.items():
        if "question_id" not in df or MANUAL not in df:
            continue
        marks = {}
        for _, r in df.iterrows():
            v, note = r.get(MANUAL), r.get("reviewer_note")
            if pd.notna(v) or pd.notna(note):
                marks[str(r["question_id"]).strip()] = (v, note)
        if marks:
            keep[name] = marks
    return keep


def sheet_for(path, marks=None):
    df = pd.read_csv(path)
    out = pd.DataFrame()
    for src, dst in LAYOUT:
        out[dst] = df[src] if src in df else pd.NA
    out[MANUAL] = pd.NA                      # the user fills it; nothing here writes to it
    out["reviewer_note"] = pd.NA
    if marks:
        ids = out["question_id"].astype(str).str.strip()
        out[MANUAL] = ids.map(lambda q: marks.get(q, (pd.NA, pd.NA))[0])
        out["reviewer_note"] = ids.map(lambda q: marks.get(q, (pd.NA, pd.NA))[1])
    return out, arm_label(df)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--runs", nargs="*",
                    help="run labels (the eval_<label>.csv part), in sheet order")
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args(argv)

    if args.runs:
        paths = [os.path.join(REPORTS, f"eval_{r}.csv") for r in args.runs]
        missing = [p for p in paths if not os.path.exists(p)]
        if missing:
            raise SystemExit("no such run file(s):\n  " + "\n  ".join(missing))
    else:
        # Only runs that actually produced answers. A retrieval-only or router-only run has
        # no answer to review, and putting one in this workbook would give the user an
        # empty column to mark up.
        paths = []
        for f in sorted(os.listdir(REPORTS)):
            if not (f.startswith("eval_") and f.endswith(".csv")):
                continue
            p = os.path.join(REPORTS, f)
            head = pd.read_csv(p, nrows=1)
            if "answer" in head.columns:
                paths.append(p)
        if not paths:
            raise SystemExit(
                f"no run in {REPORTS} has an `answer` column.\n"
                "Run the arms with --answers first, e.g.\n"
                "  python scripts/evaluate.py --answers --label bge_qwen_rr")

    os.makedirs(FINAL, exist_ok=True)
    kept = existing_marks(args.out)
    if kept:
        print("carrying forward hand-entered marks: "
              + ", ".join(f"{s} ({len(m)})" for s, m in kept.items()) + "\n")
    sheets, summary, carried = {}, [], 0
    for p in paths:
        probe = pd.read_csv(p, nrows=1)
        label_probe = arm_label(probe)[:31]
        df, label = sheet_for(p, kept.get(label_probe))
        carried += int(df[MANUAL].notna().sum())
        name = label[:31]                     # Excel's sheet-name limit
        n = 2
        while name in sheets:                 # two arms must never collapse into one sheet
            name = f"{label[:29]}_{n}"
            n += 1
        sheets[name] = df
        scored = df["chunk_hit_in_top6"].notna().sum()
        summary.append({
            "sheet": name,
            "questions": len(df),
            "route_accuracy": round(float(df["route_correct"].mean()), 4)
            if df["route_correct"].notna().any() else None,
            "chunk_recall@6": round(float(df.loc[df["chunk_hit_in_top6"].notna(),
                                                 "chunk_hit_in_top6"].astype(bool).mean()), 4)
            if scored else None,
            "chunk_scored_on": scored,
            "answers_present": int(df["answer"].notna().sum()),
            MANUAL: "fill by hand",
            "source": os.path.basename(p)})

    with pd.ExcelWriter(args.out, engine="openpyxl") as xl:
        pd.DataFrame(summary).to_excel(xl, sheet_name="summary", index=False)
        for name, df in sheets.items():
            df.to_excel(xl, sheet_name=name, index=False)

    print(pd.DataFrame(summary).to_string(index=False))
    print(f"\n{len(sheets)} sheet(s) -> {args.out}")
    print(f"Fill `{MANUAL}` with 1 or 0 on each sheet.")
    if carried:
        print(f"{carried} existing mark(s) were carried forward, matched on question_id.")
    print("Re-running is safe: marks already in the file are read back in and restored. "
          "Close Excel first, or the save will fail.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
