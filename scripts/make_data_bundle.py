"""Bundle exactly what a retrieval-only run needs, for upload to Drive.

Colab's drive.mount() is broken (colabtools #5944, #6137), but the Drive API still
authenticates and Drive itself is fine. So the data travels as ONE file that the API can
fetch by name, instead of a folder tree that would have to be walked.

Only what a `--retrieval-only --labelled` run reads:

  data/chroma/            both collections - the whole point
  data/capstone.db        qa_pipeline opens it at import for TICKERS and METRICS
  eval/evaluation_set.xlsx   the questions and the expected_* filters
  reports/label_spans.csv    the gold chunks every score is measured against

Deliberately NOT included: data/sections (16 MB) and data/chunks.csv (20 MB). Those are
only needed to REBUILD label_spans.csv with `label_helper check`, and the built file is in
here already. Add them if the labelling changes and the spans need regenerating on Colab.
"""
import os
import time
import zipfile

ROOT = os.environ.get("CAPSTONE_ROOT") or os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))
OUT = os.environ.get("CAPSTONE_BUNDLE") or os.path.join(ROOT, "capstone-data.zip")

WANT = ["data/chroma", "data/capstone.db", "eval/evaluation_set.xlsx",
        "reports/label_spans.csv"]

t0 = time.time()
raw = 0
with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
    for rel in WANT:
        src = os.path.join(ROOT, rel)
        if not os.path.exists(src):
            print(f"  MISSING {rel} - the run will fail without it")
            continue
        if os.path.isfile(src):
            raw += os.path.getsize(src)
            z.write(src, rel)
            print(f"  + {rel}")
        else:
            n = 0
            for dirpath, _, names in os.walk(src):
                for nm in names:
                    p = os.path.join(dirpath, nm)
                    arc = os.path.relpath(p, ROOT).replace("\\", "/")
                    raw += os.path.getsize(p)
                    z.write(p, arc)
                    n += 1
            print(f"  + {rel}  ({n} files)")

size = os.path.getsize(OUT)
print(f"\n{OUT}")
print(f"  {raw / 1e6:,.0f} MB in -> {size / 1e6:,.0f} MB zipped "
      f"({size / raw:.0%}) in {time.time() - t0:.0f}s")
