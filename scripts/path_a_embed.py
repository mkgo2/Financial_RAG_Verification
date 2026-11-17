# -*- coding: utf-8 -*-
"""Path_A_Embed.ipynb

SEC EDGAR ingestion pipeline - Capstone
Step 9 / Path A: chunks -> embeddings -> Chroma vector store (the qualitative retriever).

Reads  : chunks.csv        (path_a_chunks.py)
Writes : chroma/           persistent Chroma collection "filings_10k"
         embed_log.csv     one row per batch: tokens, timing, failures

Needs a Gemini API key. It is read from the environment, never typed into this file:
  local : setx GEMINI_API_KEY "..."   (new shell afterwards), or $env:GEMINI_API_KEY="..."
  Colab : the key icon in the left sidebar -> add GEMINI_API_KEY -> enable for this notebook

Resumable by design: the collection IS the checkpoint. Chunks already stored are skipped,
so hitting a free-tier daily limit means "run it again tomorrow", not "start over".

Install: pip install chromadb google-genai
"""

"""## 0. Imports"""

import os
import re
import shutil
import time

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
# Folder layout (see README.md): data/ holds pipeline inputs and outputs, ground_truth/ the
# hand-checked values and verification report, reports/ run logs and evaluation output.
DATA_DIR    = os.path.join(ROOT, "data")
GT_DIR      = os.path.join(ROOT, "ground_truth")
REPORTS_DIR = os.path.join(ROOT, "reports")
for d in (DATA_DIR, GT_DIR, REPORTS_DIR):
    os.makedirs(d, exist_ok=True)
print(f"ROOT = {ROOT}")

# Which embedder builds the store. The two are NOT interchangeable: vectors from
# different models cannot be compared, so each backend gets its own collection and
# switching means re-embedding everything (keep one choice for the whole evaluation).
#   "local"  - sentence-transformers on the GPU. No key, no quota, free, ~minutes.
#   "gemini" - Gemini embeddings. Needs a working API key (see NOTES I-21).
# Switchable from the environment, like the LLM backend, so one script builds either
# store without an edit: CAPSTONE_EMBED_BACKEND=gemini python scripts/path_a_embed.py
EMBED_BACKEND = os.environ.get("CAPSTONE_EMBED_BACKEND", "local").lower()
if EMBED_BACKEND not in ("local", "gemini"):
    raise SystemExit(f"CAPSTONE_EMBED_BACKEND={EMBED_BACKEND!r}: use local or gemini")

# Colab starts clean every session, and none of these are preinstalled.
if IN_COLAB:
    import subprocess
    import sys
    packages = (["chromadb", "sentence-transformers"] if EMBED_BACKEND == "local"
                else ["chromadb", "google-genai"])
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", *packages], check=True)

CHUNKS_CSV = os.path.join(DATA_DIR, "chunks.csv")
LOG_CSV    = os.path.join(REPORTS_DIR, "embed_log.csv")
CHROMA_DIR = os.path.join(DATA_DIR, "chroma")
# I-15: a database on a Drive mount silently ends up empty - build on local disk, copy after.
CHROMA_BUILD = "/content/chroma" if IN_COLAB else CHROMA_DIR


# Check the model name and your limits in AI Studio before a long run - the embedding
# models and their free-tier quotas change (NOTES D-9, C-2).
EMBED_MODEL = os.environ.get("CAPSTONE_EMBED_MODEL", "gemini-embedding-001")
# gemini-embedding-2 is NOT a drop-in: given a list it returns ONE aggregated vector for
# the whole list rather than one per text, and it rejects task_type (the task goes in the
# prompt instead). Batching it here would silently store 140 vectors for 6,986 chunks.
if EMBED_BACKEND == "gemini" and "embedding-2" in EMBED_MODEL:
    raise SystemExit(
        "gemini-embedding-2 aggregates a batch into a single vector and takes no "
        "task_type. Use gemini-embedding-001, or rewrite embed() to send one text per "
        "call with the task as a prompt prefix.")
# Keys created from 28 May 2026 are "auth keys" (AQ.Ab8..., bound to a service account).
# The legacy v1beta surface rejects them with 401 ACCESS_TOKEN_TYPE_UNSUPPORTED, so pin v1.
API_VERSION = "v1"
DIMENSIONS  = 1536       # 3072 is the default; 1536 halves the store at ~no quality cost
TASK_DOC    = "RETRIEVAL_DOCUMENT"   # documents and queries are embedded DIFFERENTLY
TASK_QUERY  = "RETRIEVAL_QUERY"      # - using the wrong one quietly degrades every search

# Local backend. 384 dimensions, 512-token input limit - our ~380-word chunks fit, the
# 46 longest lose a sentence or two off the end. bge wants an instruction on the QUERY
# only; documents are embedded bare, the asymmetry Gemini gets from its task types.
LOCAL_MODEL  = os.environ.get("CAPSTONE_LOCAL_EMBED_MODEL", "BAAI/bge-large-en-v1.5")
LOCAL_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

# The model is part of the collection name, so a model change cannot silently land in a
# store built by a different one - it creates a new collection instead (D-33).
_model_tag = (LOCAL_MODEL if EMBED_BACKEND == "local" else EMBED_MODEL).split("/")[-1].replace(".", "-")
COLLECTION = f"filings_10k_{EMBED_BACKEND}_{_model_tag}"

BATCH_SIZE  = 256 if EMBED_BACKEND == "local" else 50   # texts per batch
PAUSE       = 0.0 if EMBED_BACKEND == "local" else 1.0  # API free tier is rate-limited
MAX_RETRIES = 5          # on 429 / transient errors
MAX_SERVER_WAIT = float(os.environ.get("CAPSTONE_MAX_SERVER_WAIT", 90))  # see embed()

# Quick retrieval check at the end. Each costs one query embedding, nothing else.
SMOKE_TESTS = [
    ("What supply chain risks does NVIDIA describe?", {"ticker": "NVDA"}),
    ("Why did gross margin decline?", {"section": "mda"}),
    ("competition from cloud providers building their own chips", None),
    ("regulation of artificial intelligence", {"calendar_year": 2025}),
]

"""## 2. Key, client, and the chunks"""

API_KEY = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
if not API_KEY and IN_COLAB:
    try:
        from google.colab import userdata
        API_KEY = (userdata.get("GEMINI_API_KEY") or "").strip()
    except Exception as e:                # not set, or access not granted to this notebook
        print(f"Colab secret not available: {e}")

# Vertex AI mode ignores API keys and expects OAuth, which surfaces as a confusing
# "401 UNAUTHENTICATED: Expected OAuth 2 access token". Force the API-key path.
for v in ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION"):
    os.environ.pop(v, None)

chunks = pd.read_csv(CHUNKS_CSV, dtype={"accession_number": str})
chunks["subheading"] = chunks["subheading"].fillna("")
words = chunks["words"].sum()
print(f"{len(chunks):,} chunks | ~{words * 1.3 / 1e6:.1f}M tokens | "
      f"{-(-len(chunks) // BATCH_SIZE)} batches of {BATCH_SIZE}")

import chromadb

if EMBED_BACKEND == "local":
    import torch
    from sentence_transformers import SentenceTransformer
    device = "cuda" if torch.cuda.is_available() else "cpu"
    encoder = SentenceTransformer(LOCAL_MODEL, device=device)
    MODEL_NAME, DIMENSIONS = LOCAL_MODEL, encoder.get_sentence_embedding_dimension()
    print(f"local encoder: {LOCAL_MODEL} on {device}, {DIMENSIONS} dimensions")
else:
    if not API_KEY:
        raise SystemExit(
            "\nNo API key found. Set GEMINI_API_KEY and re-run:\n"
            '  PowerShell:  $env:GEMINI_API_KEY = "your-key"\n'
            '  permanent :  setx GEMINI_API_KEY "your-key"   (then open a new shell)\n'
            "  Colab     :  key icon in the sidebar -> GEMINI_API_KEY -> notebook access on\n"
            "Or set EMBED_BACKEND = 'local' above, which needs no key at all.")
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=API_KEY,
                          http_options=types.HttpOptions(api_version=API_VERSION))
    MODEL_NAME = EMBED_MODEL

"""## 3. Embedding helper

One request per batch. 429 (quota) is retryable: it usually means "too fast this
minute", and if it is the daily cap the run stops cleanly with everything so far
already stored.

A 429 carries the wait the server wants - "Please retry in 58.9s", or a retryDelay in
the error details - and that number is authoritative. Backing off on our own ladder
instead was what killed the first Gemini run: it gave up after 16s on an error asking
for 59s, so the job died at 1% with four of its five attempts spent waiting too little
to matter (I-45).
"""

_RETRY_AFTER = re.compile(r"retry in ([0-9.]+)s|retryDelay['\"]?[:= ]+['\"]?([0-9.]+)s")


def _server_wait(err):
    """-> the pause the server asked for, or None. Capped: a multi-hour daily-cap
    delay should surface as a failed run, not a process that looks alive all night."""
    m = _RETRY_AFTER.search(str(err))
    if not m:
        return None
    secs = float(m.group(1) or m.group(2))
    return min(secs + 2, MAX_SERVER_WAIT) if secs <= MAX_SERVER_WAIT else None

def embed(texts, task_type):
    """-> list of vectors, one per text. Raises only after MAX_RETRIES failures."""
    if EMBED_BACKEND == "local":
        if task_type == TASK_QUERY:
            texts = [LOCAL_QUERY_PREFIX + t for t in texts]
        return encoder.encode(texts, batch_size=32, normalize_embeddings=True,
                              show_progress_bar=False).tolist()
    for attempt in range(MAX_RETRIES):
        try:
            r = client.models.embed_content(
                model=EMBED_MODEL, contents=texts,
                config=types.EmbedContentConfig(task_type=task_type,
                                                output_dimensionality=DIMENSIONS),
            )
            # Below the model's native 3072 dimensions the vectors are NOT normalised,
            # and cosine distance assumes unit length.
            out = []
            for e in r.embeddings:
                v = list(e.values)
                if DIMENSIONS < 3072:
                    n = sum(x * x for x in v) ** 0.5
                    v = [x / n for x in v] if n else v
                out.append(v)
            return out
        except Exception as e:
            asked = _server_wait(e)
            wait = asked if asked is not None else 2 ** attempt * PAUSE
            print(f"    [retry {attempt + 1}/{MAX_RETRIES}] {type(e).__name__}: "
                  f"{str(e)[:160]} - waiting {wait:.0f}s"
                  + (" (server's figure)" if asked is not None else ""))
            time.sleep(wait)
    raise RuntimeError("embedding failed after retries - re-run to resume")

"""## 4. Build the collection

Chroma stores the vector, the text and the metadata together, and the metadata keys are
the SAME ones SQL uses, so a question scoped to "NVDA, 2024, MD&A" filters before the
vector search instead of hoping the embedding noticed.
"""

os.makedirs(CHROMA_BUILD, exist_ok=True)
chroma = chromadb.PersistentClient(path=CHROMA_BUILD)
collection = chroma.get_or_create_collection(
    name=COLLECTION,
    metadata={"hnsw:space": "cosine", "model": MODEL_NAME, "dimensions": DIMENSIONS},
)

done = set(collection.get(include=[])["ids"])
todo = chunks[~chunks["chunk_id"].isin(done)]
print(f"Already embedded: {len(done):,} | to do now: {len(todo):,}")

META_COLS = ["ticker", "company", "fiscal_year", "calendar_year", "section",
             "subheading", "chunk_index", "accession_number", "report_date",
             "doc_url", "words"]

log, started = [], time.time()
for start in range(0, len(todo), BATCH_SIZE):
    batch = todo.iloc[start:start + BATCH_SIZE]
    t0 = time.time()
    vectors = embed(batch["text"].tolist(), TASK_DOC)
    collection.add(
        ids=batch["chunk_id"].tolist(),
        embeddings=vectors,
        documents=batch["text"].tolist(),
        metadatas=[{k: (int(v) if isinstance(v, (bool, int)) else v)
                    for k, v in row.items()}
                   for row in batch[META_COLS].to_dict("records")],
    )
    log.append(dict(batch=start // BATCH_SIZE, chunks=len(batch),
                    words=int(batch["words"].sum()), seconds=round(time.time() - t0, 2)))
    n_done = len(done) + start + len(batch)
    print(f"  {n_done:>5,}/{len(chunks):,} chunks "
          f"({n_done / len(chunks):4.0%}) | {time.time() - started:6.0f}s elapsed")
    time.sleep(PAUSE)

if log:
    pd.DataFrame(log).to_csv(LOG_CSV, index=False)
print(f"\nCollection holds {collection.count():,} of {len(chunks):,} chunks")

"""## 5. Retrieval check

Metadata filters are applied BY Chroma, so "NVDA 2024 MD&A" is a hard filter, not a hope.
Read the hits: the right company and year with sensible text is the bar before building
the answer path on top of this.
"""

def search(question, where=None, k=5):
    q = embed([question], TASK_QUERY)[0]
    res = collection.query(query_embeddings=[q], n_results=k, where=where,
                           include=["metadatas", "documents", "distances"])
    return pd.DataFrame({
        "chunk_id": res["ids"][0],
        "ticker": [m["ticker"] for m in res["metadatas"][0]],
        "fy": [m["fiscal_year"] for m in res["metadatas"][0]],
        "section": [m["section"] for m in res["metadatas"][0]],
        "distance": [round(d, 3) for d in res["distances"][0]],
        "text": [" ".join(d.split())[:160] for d in res["documents"][0]],
    })


SELF_RETRIEVAL_K = 20      # deep enough that near-duplicates cannot crowd a chunk out


def verify_index(collection, sample=40):
    """Prove the VECTOR index is complete, not just the metadata segment.

    I-34: `collection.count()` reads the metadata segment. On 2026-10-12 that said
    6,986 while the HNSW index held ~840, so the build reported success and retrieval
    silently searched 12% of the corpus for two weeks. count() cannot detect this.
    Two things only a real index can do: return a chunk as its own nearest neighbour,
    and answer a metadata-filtered query at all.

    I-36: this test asks whether a chunk is PRESENT, so it must query with the chunk's
    own vector and look deep enough to find it. The first version did neither. It
    embedded `doc[:1200]` - a prefix of a chunk that targets 380 words, about 2,200
    characters - so the query vector was never the one that was indexed; and it looked
    only at `n_results=3`, which O-15's near-duplicate risk factors fill with the same
    paragraph from adjacent years. Together those failed a healthy index at 10/12. A
    12%-complete index still fails this at around 1/12, so the check keeps its teeth.
    """
    problems = []
    docs = collection.get(limit=sample, include=["documents"])
    hits, ranks = 0, []
    for cid, doc in zip(docs["ids"], docs["documents"]):
        qv = embed([doc], TASK_DOC)[0]          # the WHOLE chunk, as it was indexed
        res = collection.query(query_embeddings=[qv], n_results=SELF_RETRIEVAL_K)
        got = res["ids"][0]
        if cid in got:
            hits += 1
            ranks.append(got.index(cid) + 1)
    worst = f", worst rank {max(ranks)}" if ranks else ""
    print(f"  self-retrieval : {hits}/{len(docs['ids'])} chunks found themselves "
          f"within top {SELF_RETRIEVAL_K}{worst}")
    if hits < len(docs["ids"]) * 0.9:
        problems.append(f"only {hits}/{len(docs['ids'])} chunks are in the vector index")

    try:
        got = collection.query(query_embeddings=[embed(["revenue growth"], TASK_QUERY)[0]],
                               n_results=5, where={"ticker": chunks["ticker"].iloc[0]})
        print(f"  filtered query : OK ({len(got['ids'][0])} hits)")
    except Exception as e:
        print(f"  filtered query : FAILED - {type(e).__name__}: {str(e)[:80]}")
        problems.append("metadata-filtered queries fail (D-10 routes depend on them)")
    return problems


if collection.count() == len(chunks):
    print(f"\nVerifying the vector index (not just the row count):")
    problems = verify_index(collection)
    if problems:
        print("\n*** THE STORE IS NOT USABLE ***")
        for p in problems:
            print(f"  - {p}")
        raise SystemExit(
            "Delete the collection and rebuild; do NOT resume, because resume trusts "
            "the same row count that is already wrong. See NOTES I-34.")
    print("  index verified\n")
    for question, where in SMOKE_TESTS:
        print(f"\nQ: {question}   filter={where}")
        print(search(question, where).to_string(index=False))
else:
    print("Collection incomplete - re-run to resume before testing retrieval.")

"""## 6. Copy to Drive (Colab only)

Chroma is a database on disk: the same trap as capstone.db (NOTES I-15). Build locally,
copy the finished folder afterwards.
"""

if IN_COLAB and collection.count() == len(chunks):
    # I-34: close() BEFORE copying. Chroma holds the HNSW index in memory and writes it
    # on a sync threshold or a clean shutdown; the sqlite file is written as it goes.
    # Copying a live store therefore captures complete metadata beside a near-empty
    # vector index - which is exactly what happened on 2026-10-12, and `count()` reads
    # the metadata, so the copy looked complete. close() flushes, then we re-open the
    # COPY and verify that, because the copy is what the pipeline will actually use.
    chroma.close()
    if os.path.exists(CHROMA_DIR):
        shutil.rmtree(CHROMA_DIR)
    shutil.copytree(CHROMA_BUILD, CHROMA_DIR)
    size = sum(os.path.getsize(os.path.join(dp, f))
               for dp, _, fs in os.walk(CHROMA_DIR) for f in fs)
    print(f"Copied to {CHROMA_DIR} ({size / 1e6:.0f} MB)")

    print("Verifying the COPY (the source passing proves nothing about the copy):")
    copied = chromadb.PersistentClient(path=CHROMA_DIR).get_collection(COLLECTION)
    problems = verify_index(copied)
    if copied.count() != len(chunks):
        problems.append(f"copy holds {copied.count():,} of {len(chunks):,} rows")
    if problems:
        print("\n*** THE COPY ON DRIVE IS NOT USABLE ***")
        for p in problems:
            print(f"  - {p}")
        raise SystemExit("Do not use this store. Re-run; see NOTES I-34.")
    print(f"  copy verified - {copied.count():,} chunks, index complete")
