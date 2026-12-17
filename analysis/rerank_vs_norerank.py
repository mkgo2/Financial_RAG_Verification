"""Which questions the reranker rescues, and which it breaks - per embedder.

The summary table says the reranker helps bge and hurts Gemini. A mean cannot say
whether that is a few questions moving a long way or every question moving a little,
and it cannot say whether the two embedders are helped and hurt on the SAME questions.
This prints the per-question movement behind both numbers.

Reads the retrieval-only runs written by evaluate.py --retrieval-only:

    reports/eval_retrieval_{bge,gemini}_{norerank,rerank}.csv

Run it where those live - on Colab that is Drive, so CAPSTONE_ROOT is already set:

    python analysis/rerank_vs_norerank.py
"""
import os
import pandas as pd

ROOT = os.environ.get("CAPSTONE_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORTS = os.path.join(ROOT, "reports")
PAIRS = (("bge", "BAAI/bge-large-en-v1.5"), ("gemini", "gemini-embedding-001"))
# first_gold_chunk_rank is NaN when no gold chunk made the top 6. Sorting and differencing
# NaN silently drops exactly the questions this script exists to find, so absence is a
# number: one past the cut-off, which is what "worse than every rank there is" means here.
MISS = 7


def load(tag, rr):
    path = os.path.join(REPORTS, f"eval_retrieval_{tag}_{'rerank' if rr else 'norerank'}.csv")
    if not os.path.exists(path):
        return None, path
    df = pd.read_csv(path)
    keep = ["question_id", "group", "question", "n_gold_chunks",
            "first_gold_chunk_rank", "chunk_recall@6", "retrieve_seconds"]
    return df[[c for c in keep if c in df.columns]], path


def compare(tag):
    off, p_off = load(tag, False)
    on, p_on = load(tag, True)
    for df, p in ((off, p_off), (on, p_on)):
        if df is None:
            print(f"  missing: {p}")
            return None
    m = off.merge(on, on=["question_id", "group", "question", "n_gold_chunks"],
                  suffixes=("_off", "_on"), how="outer", indicator=True)
    if (m["_merge"] != "both").any():
        print("  rows not in both runs:",
              m.loc[m["_merge"] != "both", "question_id"].tolist())
    m["rank_off"] = m["first_gold_chunk_rank_off"].fillna(MISS).astype(int)
    m["rank_on"] = m["first_gold_chunk_rank_on"].fillna(MISS).astype(int)
    m["delta"] = m["rank_on"] - m["rank_off"]          # positive = the reranker made it worse

    def verdict(r):
        if r["rank_off"] == MISS and r["rank_on"] < MISS:
            return "RESCUED"
        if r["rank_off"] < MISS and r["rank_on"] == MISS:
            return "BROKEN"
        if r["rank_off"] == MISS and r["rank_on"] == MISS:
            return "missed by both"
        return {0: "unchanged"}.get(r["delta"], "promoted" if r["delta"] < 0 else "demoted")

    m["verdict"] = m.apply(verdict, axis=1)
    return m


def show(tag, model, m):
    n = len(m)
    counts = m["verdict"].value_counts()
    print(f"\n{'=' * 78}\n{tag}  ({model})   {n} questions\n{'=' * 78}")
    hit_off = int((m["rank_off"] < MISS).sum())
    hit_on = int((m["rank_on"] < MISS).sum())
    print(f"gold in top 6:   off {hit_off}/{n} ({hit_off / n:.1%})   "
          f"on {hit_on}/{n} ({hit_on / n:.1%})")
    print(f"retrieve seconds: off {m['retrieve_seconds_off'].mean():.2f} mean   "
          f"on {m['retrieve_seconds_on'].mean():.2f} mean   "
          f"({m['retrieve_seconds_on'].sum() / max(m['retrieve_seconds_off'].sum(), 1e-9):.0f}x total)")
    print("\n" + "  ".join(f"{k}={v}" for k, v in counts.items()))

    for label in ("BROKEN", "RESCUED", "demoted", "promoted"):
        rows = m[m["verdict"] == label].sort_values(["delta", "question_id"],
                                                   ascending=(label != "promoted", True))
        if not len(rows):
            continue
        print(f"\n-- {label} ({len(rows)}) " + "-" * (60 - len(label)))
        for _, r in rows.iterrows():
            off = "miss" if r["rank_off"] == MISS else f"#{r['rank_off']}"
            on = "miss" if r["rank_on"] == MISS else f"#{r['rank_on']}"
            print(f"   {r['question_id']:<5} {r['group']:<11} {off:>5} -> {on:<5} "
                  f"{str(r['question'])[:62]}")
    return m[["question_id", "group", "verdict", "rank_off", "rank_on", "delta"]]


frames = {}
for tag, model in PAIRS:
    m = compare(tag)
    if m is not None:
        frames[tag] = show(tag, model, m)

# The question the per-embedder tables cannot answer: is the reranker inconsistent, or is
# it consistent and the first stages differ? Same question moving opposite ways in the two
# embedders means the reranker's own ordering is what differs, not the questions.
if len(frames) == 2:
    a, b = frames["bge"], frames["gemini"]
    j = a.merge(b, on=["question_id", "group"], suffixes=("_bge", "_gem"))
    both = j[(j["verdict_bge"] == "RESCUED") & (j["verdict_gem"] == "BROKEN")]
    print(f"\n{'=' * 78}\nrescued in bge AND broken in gemini: {len(both)}\n{'=' * 78}")
    for _, r in both.iterrows():
        print(f"   {r['question_id']:<5} {r['group']:<11} "
              f"bge {r['rank_off_bge']}->{r['rank_on_bge']}   "
              f"gemini {r['rank_off_gem']}->{r['rank_on_gem']}")
    agree = (j["verdict_bge"] == j["verdict_gem"]).mean()
    print(f"\nsame verdict in both embedders: {agree:.0%} of questions")
    out = os.path.join(REPORTS, "rerank_vs_norerank.csv")
    j.to_csv(out, index=False)
    print("\n->", out)
