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

import hashlib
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
# "anthropic" - the second arm of the model comparison. Anthropic publishes no embedding
#            API, and D-33 already forces the query encoder to come from the collection's
#            own metadata, so this swaps the ROUTER and the SYNTHESISER and leaves
#            retrieval byte-identical to the Gemini arm. That is the point: one variable.
LLM_BACKEND = os.environ.get("CAPSTONE_LLM_BACKEND", "local")
LOCAL_LLM   = os.environ.get("CAPSTONE_LLM", "Qwen/Qwen3-4B-Instruct-2507")
# ~8GB fp16, fits a Colab T4. CAPSTONE_LLM overrides it - a 0.5B model is enough
# to test the plumbing on a CPU, far too weak to judge answer quality.
# Flash-Lite, not 3.8 Flash: 500 vs 20 requests/day on the free tier, and measured at
# 1.2s vs 96s on a trivial prompt (I-24). Quality on real questions is for the labelled
# set to judge, not this comment. CAPSTONE_GEMINI_LLM overrides it for a head-to-head.
GEMINI_LLM  = os.environ.get("CAPSTONE_GEMINI_LLM", "gemini-3.5-flash-lite")
# Both v1 and v1beta authenticate an AQ auth key (NOTES I-24, which supersedes I-21).
# v1beta is the SDK's own default and the surface the 3.x docs are written against.
GEMINI_API_VERSION = "v1beta"
# Free-tier caps are PER MODEL and small (AI Studio dashboard, 2026-10-25): 3.5 Flash-Lite
# 15 RPM / 500 RPD, 3.8 Flash 5 RPM / 20 RPD. At 2 calls per question, 150 questions is
# ~300 calls - which 3.8 Flash cannot do in a day and Flash-Lite can do once. See I-24.
GEMINI_RETRIES = 4     # on 429/503 only; a 400 is a bug, not a wait
GEMINI_BACKOFF = 8.0   # seconds, doubling: 8, 16, 32, 64 - covers an RPM window

# Haiku, not Sonnet. Flash-Lite's opposite number is the small/fast tier; pairing
# Flash-Lite against Sonnet would confound the vendor with the model size, and this
# comparison is meant to vary one thing. CAPSTONE_ANTHROPIC_LLM overrides it for a
# deliberate tier-up run.
ANTHROPIC_LLM = os.environ.get("CAPSTONE_ANTHROPIC_LLM", "claude-haiku-5-5")
ANTHROPIC_RETRIES = 4    # 429 rate limit, 529 overloaded. A 400 is a bug, not a wait.
ANTHROPIC_BACKOFF = 8.0
# Per arm, because 700 tokens is not the same amount of PROSE on every model: Haiku 5.5
# uses the 4.7-era tokenizer, which Anthropic documents as ~30% more tokens for the same
# text than earlier Claude models. Against Gemini the ratio is unpublished, so the
# direction is known and the size is not (I-53). Settable rather than edited, so the
# number that ran is recorded in the trace config instead of living in a diff.
MAX_NEW_TOKENS = int(os.environ.get("CAPSTONE_MAX_NEW_TOKENS", "700"))

# Resolved once, here, because three callers used to re-derive it with a two-way ternary
# that silently reported GEMINI_LLM for any backend that was not "local" - true while
# there were two backends, a wrong label the moment there were three.
MODEL_NAME = {"local": LOCAL_LLM, "gemini": GEMINI_LLM,
              "anthropic": ANTHROPIC_LLM}.get(LLM_BACKEND, LLM_BACKEND)

# Tunable from the environment so a sweep needs no edit (and so TOP_K is no longer a
# frozen default argument - see retrieve()).
TOP_K      = int(os.environ.get("CAPSTONE_TOP_K", "6"))        # passages into synthesis
RETRIEVE_K = int(os.environ.get("CAPSTONE_RETRIEVE_K", "30"))  # fetched before the cap

# O-15 was that one company's boilerplate can fill every slot, and the cap was the answer.
# It costs more than it saves once the router has already narrowed to a single filing:
# there every candidate is from that filing, so the cap drops them and leaves most of
# TOP_K unused - 2 passages where 6 were available. 0 means no cap (I-38).
MAX_PER_FILING = int(os.environ.get("CAPSTONE_MAX_PER_FILING", "0"))

# Reranking: a cross-encoder reads the question and the passage TOGETHER, so it judges
# relevance directly instead of comparing two independently-made vectors. Slower per
# candidate, which is why it reranks a shortlist the dense search produced rather than
# the corpus. Off by default so the baseline stays the plain dense retriever.
USE_RERANKER      = os.environ.get("CAPSTONE_RERANK", "0") == "1"
# bge-reranker-base caps at 512 tokens (`model_max_length`, and the architecture's
# max_position_embeddings is 514, so it cannot be raised). Our chunks are 569 tokens at the
# median and 72% exceed 512, measured with the model's own tokenizer - so the cross-encoder
# silently scored a truncated passage, and reranking made retrieval WORSE: it levelled both
# embedders to its own quality, lifting bge and dragging gemini down from 48.5% to 36.4%
# recall@1 (O-31).
#
# v2-m3 is the same library and the same call. Its architecture allows 8,192 tokens, but
# BAAI fine-tuned it at 1,024 and recommend that, so 1,024 is the number to use - not 8,192.
RERANK_MODEL      = os.environ.get("CAPSTONE_RERANK_MODEL", "BAAI/bge-reranker-v2-m3")
# MUST be passed explicitly. sentence-transformers defaults CrossEncoder to 512 whatever the
# model allows, so swapping the model name alone would keep truncating and the bigger model
# would look like no improvement at all.
RERANK_MAX_LEN    = int(os.environ.get("CAPSTONE_RERANK_MAX_LEN", "1024"))
RERANK_CANDIDATES = 50    # fetched from Chroma when reranking, instead of RETRIEVE_K
PASSAGE_CHARS  = int(os.environ.get("CAPSTONE_PASSAGE_CHARS", "3700"))
                       # per-passage ceiling in the synthesis prompt. Above the longest
                       # chunk (3,626 chars), so it guards against a pathological chunk
                       # without trimming a normal one - D-26.

WINDOW = (2016, 2025)  # calendar years covered by the corpus (D-13)

# CAPSTONE_TRACE=1 prints every intermediate AT THE POINT IT IS PRODUCED, inside the
# function that produces it. `verbose` in answer() summarises afterwards; this shows the
# raw values in order, so the question -> route -> SQL/vector -> answer chain can be read
# off the terminal instead of inferred. Off by default: eval runs must stay quiet.
TRACE = os.environ.get("CAPSTONE_TRACE", "0") == "1"
# I-41: override an "unsupported" whose stated grounds are false. Off measures the
# router's own accuracy; on measures the system's.
ROUTE_GUARD = os.environ.get("CAPSTONE_ROUTE_GUARD", "1") == "1"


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
# sentence_transformers pulls in torch at import, which costs seconds on a GPU box and
# fails outright where torch cannot load at all - this machine blocks its DLLs under an
# Application Control policy. Neither the Gemini embedder nor the Gemini LLM needs it, so
# importing it eagerly made a torch-free configuration impossible to run. Imported inside
# the branch that actually builds a SentenceTransformer instead.

# check_same_thread=False for the same reason the LLM cache below passes it: a long-lived
# host can call into this module from more than one thread. Streamlit runs each script
# re-run on a fresh script-runner thread while holding the imported module in a
# process-wide cache, so the second interaction would otherwise die on "SQLite objects
# created in a thread can only be used in that same thread". Every statement here is
# read-only and serialised by sqlite3's own lock; nothing in the pipeline writes to it.
conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.row_factory = sqlite3.Row

# The router needs only the database vocabulary, so a router-only evaluation should not
# have to own a vector store or a GPU. CAPSTONE_NO_STORE=1 skips both; anything that then
# calls retrieve() fails loudly rather than silently returning nothing.
NO_STORE = os.environ.get("CAPSTONE_NO_STORE", "0") == "1"

collection = encoder = None
EMBED_MODEL = QUERY_PREFIX = ""
EMBED_DIMS = 0
# Which embedder the QUERY must use is not a choice - it is whatever built the collection,
# read from the collection's own metadata. A query embedded by a different model than the
# documents produces a vector in an unrelated space, and cosine distance over it returns
# confident nonsense rather than an error, so this is never configured by hand (D-33).
QUERY_BACKEND = "none"
if NO_STORE:
    print("CAPSTONE_NO_STORE=1: no vector store, retrieval disabled (router only)")
else:
    collection = chromadb.PersistentClient(path=CHROMA_DIR).get_collection(COLLECTION)
    EMBED_MODEL = collection.metadata["model"]
    EMBED_DIMS = int(collection.metadata.get("dimensions") or 0)
    QUERY_BACKEND = "gemini" if EMBED_MODEL.startswith("gemini-") else "local"
    QUERY_PREFIX = ("Represent this sentence for searching relevant passages: "
                    if "bge" in EMBED_MODEL else "")
    if QUERY_BACKEND == "local":
# The encoder embeds ONE short query per question and is then idle, but on CUDA it holds
# ~1.3 GB for the rest of the run - memory the local LLM needs for attention. On CPU that
# single call costs tens of milliseconds and the vectors are the same, so it goes to the
# CPU by default whenever a local LLM will share the card (I-40).
        EMBED_DEVICE = os.environ.get("CAPSTONE_EMBED_DEVICE") or (
            "cpu" if LLM_BACKEND == "local" else None)
        from sentence_transformers import SentenceTransformer
        encoder = SentenceTransformer(EMBED_MODEL, device=EMBED_DEVICE)
        print(f"query encoder {EMBED_MODEL} on {EMBED_DEVICE or 'auto'}")
    else:
        print(f"query encoder {EMBED_MODEL} via API ({EMBED_DIMS} dims)")
reranker = None


def embed_query(question):
    """-> one query vector in the SAME space as the collection's documents.

    The two backends are asymmetric in opposite ways, and both asymmetries are required.
    bge wants an instruction on the query and none on the document, which is why
    QUERY_PREFIX is prepended here and not in path_a_embed. Gemini takes no prefix and
    expects the asymmetry as a task_type instead: RETRIEVAL_QUERY here against the
    RETRIEVAL_DOCUMENT the store was built with. Using the document task type for a query
    silently costs recall - it is not an error, just a worse vector.
    """
    if QUERY_BACKEND == "local":
        return encoder.encode([QUERY_PREFIX + question],
                              normalize_embeddings=True).tolist()
    from google import genai
    from google.genai import types
    key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    client = genai.Client(api_key=key)
    r = client.models.embed_content(
        model=EMBED_MODEL, contents=[question],
        config=types.EmbedContentConfig(task_type="RETRIEVAL_QUERY",
                                        output_dimensionality=EMBED_DIMS))
    # Below the model's native 3072 dimensions Gemini does NOT return unit vectors, and
    # cosine distance assumes unit length. path_a_embed normalises the documents for the
    # same reason; a query left un-normalised would be scored against them inconsistently.
    v = list(r.embeddings[0].values)
    n = sum(x * x for x in v) ** 0.5
    return [[x / n for x in v] if n else v]


def get_reranker():
    """Load the cross-encoder on first use, not at import.

    I-42: the flag and the object used to be set together at import, so turning the flag
    on afterwards - which is what you do in a notebook holding this code as cells - left
    `reranker` at None and retrieval died on `None.predict`. Loading here means the flag
    alone is enough, whenever it is set, and the weights are never fetched for a run that
    does not use them.
    """
    global reranker
    if reranker is None:
        from sentence_transformers import CrossEncoder
        reranker = CrossEncoder(RERANK_MODEL, max_length=RERANK_MAX_LEN)
        # The length is printed because it is the setting that decides whether the model
        # sees the passage, and it is the one that fails silently when wrong.
        print(f"reranker: {RERANK_MODEL} at max_length={RERANK_MAX_LEN} "
              f"over {RERANK_CANDIDATES} candidates")
    return reranker


if USE_RERANKER:
    get_reranker()

TICKERS = [r["ticker"] for r in conn.execute("SELECT ticker FROM companies ORDER BY ticker")]
METRICS = {r["metric"]: dict(r) for r in conn.execute("SELECT * FROM metrics")}
FACT_METRICS = [m for m, r in METRICS.items() if r["source"] == "fact"]
VIEW_METRICS = [m for m, r in METRICS.items() if r["source"] == "view"]

# A view metric is arithmetic over fact metrics, and the `metrics` table already spells the
# arithmetic out ("gross_profit / revenue"). Reading the components back from there means a
# ratio can cite the filings its inputs came from instead of one accession standing in for
# two (D-44). Fact metrics that are themselves derived name their operands the same way, in
# `concept_used` ("derived: revenue - cost_of_revenue"), which is set whether or not the
# filing reported the total itself.
VIEW_PARTS = {m: [tok for tok in re.findall(r"[a-z_]+", r["description"])
                  if tok in FACT_METRICS]
              for m, r in METRICS.items() if r["source"] == "view"}

# Peer groups are MEMBERSHIP, not a label: Microsoft sells Azure and Office, so it
# belongs to both groups (D-57). Loaded so the router prompt can STATE who is in each
# group rather than leave the model to guess - "the cloud companies" otherwise becomes
# whatever it believes, and an answer about four companies gets built from two.
try:
    PEER_GROUPS = {g: members.split(",") for g, members in conn.execute(
        """SELECT peer_group, GROUP_CONCAT(ticker, ',')
           FROM (SELECT ticker, peer_group FROM company_peer_groups ORDER BY ticker)
           GROUP BY peer_group ORDER BY peer_group""")}
except sqlite3.OperationalError:
    # Built before the membership table existed: fall back to the one-label column, so
    # an older capstone.db still runs. scripts/migrate_peer_groups.py adds the table.
    PEER_GROUPS = {g: members.split(",") for g, members in conn.execute(
        """SELECT peer_group, GROUP_CONCAT(ticker, ',')
           FROM (SELECT ticker, peer_group FROM companies ORDER BY ticker)
           GROUP BY peer_group ORDER BY peer_group""")}
    print("company_peer_groups is missing - using the single-label column "
          "(run scripts/migrate_peer_groups.py)")

print(f"{len(TICKERS)} companies | {len(METRICS)} metrics | "
      + (f"{collection.count():,} chunks | embedder {EMBED_MODEL}"
         if collection is not None else "no vector store"))

"""## 3. The LLM, behind one function

Everything the pipeline asks of a model goes through `llm()`. Swapping backends is a
constant, not a refactor, which is what makes the free-vs-paid comparison cheap to run.
"""

# A reply is a pure function of (model, system, prompt) at temperature 0, so it can be
# cached on disk. Three reasons this matters here, all of them quota: the ROUTER call
# depends only on the question, so D-41's three retrieval variants ask it the same 150
# times; a run killed by a daily cap resumes instead of restarting; and re-running the
# eval after a scoring change costs nothing. CAPSTONE_NO_CACHE=1 bypasses it.
CACHE_PATH = os.path.join(DATA_DIR, "llm_cache.sqlite")
USE_CACHE  = os.environ.get("CAPSTONE_NO_CACHE", "0") != "1"

_cache = sqlite3.connect(CACHE_PATH, check_same_thread=False)
_cache.execute("CREATE TABLE IF NOT EXISTS replies ("
               "key TEXT PRIMARY KEY, model TEXT, reply TEXT, created TEXT)")
_cache.commit()


def _cache_key(model, system, prompt):
    blob = "\x00".join((model, system, prompt)).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _cache_get(model, system, prompt):
    if not USE_CACHE:
        return None
    row = _cache.execute("SELECT reply FROM replies WHERE key = ?",
                         (_cache_key(model, system, prompt),)).fetchone()
    if row:
        trace("llm", f"cache HIT ({model})", row[0])
    return row[0] if row else None


def _cache_put(model, system, prompt, reply):
    if not USE_CACHE:
        return
    _cache.execute(
        "INSERT OR REPLACE INTO replies (key, model, reply, created) "
        "VALUES (?, ?, ?, datetime('now'))",
        (_cache_key(model, system, prompt), model, reply))
    _cache.commit()


if LLM_BACKEND == "local":
    # Must be set before the first CUDA allocation. Lets the allocator grow a segment
    # instead of hunting for one contiguous block, which is what fails when a single
    # attention tensor wants 3 GB beside 8 GB of weights. The OOM message suggests it.
    os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    # "auto" takes the dtype from the model config, and Qwen3 asks for bfloat16 - which a
    # T4 (compute 7.5, the free Colab GPU) has no hardware support for.
    #
    # I-37: `torch.cuda.is_bf16_supported()` answers **True** on a T4, because it counts
    # EMULATED bfloat16. Emulation costs far more than it saves: sm_75 then loses the
    # memory-efficient attention kernels and SDPA falls back to materialising the whole
    # attention matrix, which asked for 3.11 GiB inside one layer and exhausted a 14.56 GiB
    # card on the first hybrid question. Ask for the compute capability instead - bfloat16
    # is native from sm_80 (A100, L4) onward and emulated below it.
    # I-39: float16 is NOT a safe default for this model. Qwen3 is released in bfloat16,
    # and in float16 - 5 exponent bits, max 65504 - attention logits saturate, so the
    # model reasons measurably worse while nothing crashes. On sm_75 bfloat16 costs the
    # memory-efficient attention kernel instead, so the two are a real trade and the
    # choice belongs to whoever is running it.
    _want = os.environ.get("CAPSTONE_DTYPE", "").lower()
    if _want in ("bfloat16", "bf16"):
        _dtype = torch.bfloat16
    elif _want in ("float16", "fp16", "half"):
        _dtype = torch.float16
    elif _want in ("auto", ""):
        _dtype = "auto"
        if torch.cuda.is_available() and torch.cuda.get_device_capability()[0] < 8:
            _dtype = torch.float16
    else:
        raise SystemExit(f"CAPSTONE_DTYPE={_want!r}: use auto, bfloat16 or float16")
    _tok = AutoTokenizer.from_pretrained(LOCAL_LLM)
    _model = AutoModelForCausalLM.from_pretrained(
        LOCAL_LLM, dtype=_dtype, device_map="auto" if torch.cuda.is_available() else None)
    print(f"LLM: {LOCAL_LLM} on {_model.device} ({_dtype})")

    def llm(prompt, system="You are a precise financial analysis assistant.", max_tokens=None):
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": prompt}]
        text = _tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = _tok([text], return_tensors="pt").to(_model.device)
        out = _model.generate(**inputs, max_new_tokens=max_tokens or MAX_NEW_TOKENS,
                              do_sample=False, pad_token_id=_tok.eos_token_id)
        return _tok.decode(out[0][inputs.input_ids.shape[1]:], skip_special_tokens=True).strip()
elif LLM_BACKEND == "anthropic":
    try:
        import anthropic
    except ImportError:
        raise SystemExit(
            "\nLLM_BACKEND is 'anthropic' but the SDK is missing:\n"
            "  pip install anthropic\n"
            "Or set CAPSTONE_LLM_BACKEND=local, which needs no SDK and no key.")

    _key = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if not _key:
        raise SystemExit(
            "\nLLM_BACKEND is 'anthropic' but no API key is set:\n"
            '  PowerShell:  $env:ANTHROPIC_API_KEY = "your-key"\n'
            '  permanent :  setx ANTHROPIC_API_KEY "your-key"   (then open a new shell)\n'
            "Or set CAPSTONE_LLM_BACKEND=local, which needs no key at all.")
    _client = anthropic.Anthropic(api_key=_key)

    def llm(prompt, system="You are a precise financial analysis assistant.", max_tokens=None):
        """Same contract as the other two backends, so nothing upstream knows which ran.

        The one real difference from the Gemini branch: `system` is a TOP-LEVEL parameter
        here, not a message and not a config field. Passing it as a {"role": "system"}
        message is accepted by the SDK and then ignored by the API, so the router would
        silently run with no system prompt and merely answer worse - the I-48 failure
        mode, where every call succeeds and the output is junk.
        """
        hit = _cache_get(ANTHROPIC_LLM, system, prompt)
        if hit is not None:
            return hit
        last = None
        for attempt in range(ANTHROPIC_RETRIES + 1):
            try:
                r = _client.messages.create(
                    model=ANTHROPIC_LLM, system=system,
                    messages=[{"role": "user", "content": prompt}],
                    # No temperature, top_p or top_k: Haiku 5.5 rejects all three, and
                    # the SDK raises TypeError before the request is even sent (I-53).
                    # The other two arms run greedy at temperature 0, so THIS ARM IS NOT
                    # PINNED THE SAME WAY - its determinism rests on the cache alone.
                    #
                    # Thinking off, not adaptive. Adaptive is the default on this model,
                    # it counts toward max_tokens - 700 here, so a reply could stop
                    # before any text - and neither Flash-Lite nor Qwen3-4B reasons
                    # before answering. Leaving it on would vary the vendor and the
                    # reasoning mode at once, which is the one thing this arm exists
                    # not to do.
                    thinking={"type": "disabled"},
                    max_tokens=max_tokens or MAX_NEW_TOKENS)
                # content is a list of blocks; a text reply is one block, but a refusal
                # or a stop-sequence cut can add others. Join the text ones.
                text = "".join(b.text for b in r.content
                               if getattr(b, "type", None) == "text").strip()
                # A refusal is a real outcome on this model and carries no text. Returning
                # "" would reach the evaluation as an empty answer and be marked as a wrong
                # one; the run has to be able to say WHY it is empty. Not cached, because a
                # refusal is not the stable fact that the cache exists to hold.
                if getattr(r, "stop_reason", None) == "refusal":
                    print(f"  [llm] refusal from {ANTHROPIC_LLM} - returning a marker")
                    return text or "[model declined to answer this request]"
                _cache_put(ANTHROPIC_LLM, system, prompt, text)
                return text
            except Exception as e:
                # 429 = rate limit, 529 = overloaded. Both are "come back later"; a 400
                # is a malformed request and retrying it burns quota.
                last = e
                if not any(c in str(e) for c in ("429", "529", "overloaded",
                                                 "rate_limit")):
                    raise
                if attempt == ANTHROPIC_RETRIES:
                    break
                wait = ANTHROPIC_BACKOFF * (2 ** attempt)
                print(f"  [llm] {type(e).__name__} - retry {attempt + 1}/"
                      f"{ANTHROPIC_RETRIES} in {wait:.0f}s")
                time.sleep(wait)
        raise RuntimeError(
            f"Anthropic failed after {ANTHROPIC_RETRIES + 1} attempts. Cached answers "
            f"are kept, so re-running resumes rather than restarting.") from last
else:
    from google import genai
    from google.genai import types

    _key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not _key:
        raise SystemExit(
            "\nLLM_BACKEND is 'gemini' but no API key is set:\n"
            '  PowerShell:  $env:GEMINI_API_KEY = "your-key"\n'
            '  permanent :  setx GEMINI_API_KEY "your-key"   (then open a new shell)\n'
            "  Colab     :  key icon in the sidebar -> GEMINI_API_KEY -> notebook access on\n"
            "Or set LLM_BACKEND = 'local' above, which needs no key at all.")
    _client = genai.Client(api_key=_key,
                           http_options=types.HttpOptions(api_version=GEMINI_API_VERSION))

    def llm(prompt, system="You are a precise financial analysis assistant.", max_tokens=None):
        hit = _cache_get(GEMINI_LLM, system, prompt)
        if hit is not None:
            return hit
        last = None
        for attempt in range(GEMINI_RETRIES + 1):
            try:
                r = _client.models.generate_content(
                    model=GEMINI_LLM, contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system, temperature=0,
                        max_output_tokens=max_tokens or MAX_NEW_TOKENS))
                text = (r.text or "").strip()
                _cache_put(GEMINI_LLM, system, prompt, text)
                return text
            except Exception as e:
                # 429 = daily/minute quota, 503 = capacity. Both are "come back later",
                # not "this request is malformed" - retrying a 400 would just burn quota.
                last = e
                if not any(c in str(e) for c in ("429", "503", "RESOURCE_EXHAUSTED",
                                                 "UNAVAILABLE")):
                    raise
                if attempt == GEMINI_RETRIES:
                    break
                wait = GEMINI_BACKOFF * (2 ** attempt)
                print(f"  [llm] {type(e).__name__} - retry {attempt + 1}/"
                      f"{GEMINI_RETRIES} in {wait:.0f}s")
                time.sleep(wait)
        raise RuntimeError(
            f"Gemini failed after {GEMINI_RETRIES + 1} attempts. Free-tier caps are "
            f"RPM/RPD per model (AI Studio dashboard); a 150-question run needs ~300 "
            f"calls. Cached answers are kept, so re-running resumes rather than "
            f"restarting.") from last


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
MAX_METRICS = 4          # one question, several figures - but not the whole vocabulary
YEAR_BASES = ["calendar", "fiscal"]

# D-13 made calendar the comparison axis, and it stays the default - "fiscal 2023" is
# calendar 2023 for AMD and calendar 2022 for NVIDIA, so a cross-company fiscal query
# compares periods that do not line up. But a question that SAYS "fiscal 2024" should
# be answerable as asked, and the conversion belongs in the WHERE clause, not in the
# model's head: both stores carry both columns, so the basis is a parameter rather
# than arithmetic. Derived from the database so adding a company cannot leave the
# prompt stale - and note the fiscal window ends a year later than the calendar one,
# because MSFT, NVDA and ORCL all have a fiscal 2026.
FISCAL_WINDOW = tuple(conn.execute(
    "SELECT MIN(fiscal_year), MAX(fiscal_year) FROM filings").fetchone())
OFFSET_TICKERS = [r[0] for r in conn.execute(
    "SELECT ticker FROM filings GROUP BY ticker "
    "HAVING MAX(fiscal_year - calendar_year) = 1 ORDER BY ticker")]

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
- fiscal years {f0}-{f1}. {offset} label a fiscal year ONE AHEAD of the calendar year
  it mostly covers, so NVDA fiscal 2024 is calendar 2023. For every other company the
  fiscal year equals the calendar year.
- narrative sections: risk_factors (Item 1A), mda (Item 7)
- peer groups, which OVERLAP - a company is in every group that describes it:
  {peer_groups}

Routes:
- "quantitative": a number, trend or comparison. Answerable from the metrics above.
- "qualitative": reasons, explanations, descriptions, risks - needs filing text.
- "hybrid": needs both, e.g. "did revenue grow and what did management say caused it".
- "unsupported": outside what the system holds - a company not listed, a year outside
  {y0}-{y1} calendar or {f0}-{f1} fiscal, stock prices, forecasts, or a metric that is
  not in the lists above.

Reply with exactly this JSON:
{{"route": one of {routes},
 "tickers": [tickers mentioned, [] means all companies],
 "year_basis": one of {year_bases},
 "start_year": year on that basis, or null,
 "end_year": year on that basis, or null,
 "metrics": [every metric the question needs, from the lists above; [] if none],
 "peer_group": one of {peer_group_names}, or null if the question names no group,
 "computation": one of {computations},
 "section": one of {sections},
 "reasoning": "one short sentence",
 "confidence": 0.0 to 1.0}}

Rules:
- Default to "year_basis": "calendar". Calendar is the only basis on which companies
  are comparable, so use it unless the question explicitly says otherwise.
- If the question explicitly names a FISCAL year ("fiscal 2024", "FY24", "in its
  fiscal year"), set "year_basis": "fiscal" and put the fiscal years the question
  names in start_year / end_year UNCHANGED. Do not convert them yourself - the
  database holds both columns and will do it.
- The year range above is a FACT about this database, not a prediction. Every year in it
  is present, including the most recent one, whose 10-Ks were filed the following year.
  Judge a year by that range alone - never by whether you expect the data to exist yet.
- "unsupported" if the metric or company is not listed, even if it sounds financial.
- computation "value" for a plain lookup, "change" for an absolute increase or decrease,
  "percent_change" for a percentage, "average" for a mean, "trend" for a series over time.
- "metrics" is a LIST. A question that compares two quantities needs both of them:
  "revenue against inventory" is ["revenue", "inventory"], not one or the other. Name at
  most {max_metrics}, and only what the question actually asks for.
- Set "peer_group" when the question names a group instead of companies ("the cloud
  companies", "semiconductor firms"). Leave "tickers" empty in that case - the group's
  members are listed above and will be filled in. If the question names BOTH a group
  and specific companies, put the companies in "tickers".
"""


def route(question):
    trace("route", "QUESTION as received", question)
    prompt = ROUTER_PROMPT.format(
        question=question, tickers=", ".join(TICKERS),
        fact_metrics=", ".join(FACT_METRICS), view_metrics=", ".join(VIEW_METRICS),
        y0=WINDOW[0], y1=WINDOW[1], f0=FISCAL_WINDOW[0], f1=FISCAL_WINDOW[1],
        offset=", ".join(OFFSET_TICKERS), routes=ROUTES, computations=COMPUTATIONS,
        sections=SECTIONS, year_bases=YEAR_BASES, max_metrics=MAX_METRICS,
        peer_group_names=list(PEER_GROUPS),
        peer_groups="\n  ".join(f"{g} = {', '.join(m)}" for g, m in PEER_GROUPS.items()))
    trace("route", "prompt built from the DB vocabulary, sent to llm()", prompt)
    out = llm_json(prompt, system=ROUTER_SYSTEM)
    trace("route", "raw reply from llm(), before any parsing", last_raw.get("text", ""))
    trace("route", "parsed JSON returned by llm_json()", out)

    # A schema keeps the parse honest; it says nothing about whether the route is RIGHT,
    # which is exactly what the router-accuracy evaluation has to measure.
    r = {"route": "hybrid", "tickers": [], "start_year": None, "end_year": None,
         "year_basis": "calendar", "peer_group": None,
         "metrics": [], "metric": None, "computation": "value", "section": "any",
         "reasoning": "router failed to parse - defaulted to hybrid", "confidence": 0.0,
         "raw": ""}
    if out:
        r.update({k: v for k, v in out.items() if k in r})
    r["route"] = r["route"] if r["route"] in ROUTES else "hybrid"
    r["computation"] = r["computation"] if r["computation"] in COMPUTATIONS else "value"
    r["section"] = r["section"] if r["section"] in SECTIONS else "any"
    r["year_basis"] = r["year_basis"] if r["year_basis"] in YEAR_BASES else "calendar"
    # I-43: exact matching here made two silent failures possible. A ticker the model
    # wrote in lower case was dropped, and quant() reads an empty ticker list as "every
    # company" - so a question about NVIDIA quietly became a question about all ten. A
    # metric written "Revenue" or "gross margin" became None and the question died as
    # "no metric identified". Case and separators are noise; normalise them.
    #
    # Deliberately NOT fuzzy matching. "Is this metric held?" is a question the router
    # has to be able to answer no to - "price per bit" and "stock price" must stay
    # unmatched, or the unsupported route stops working.
    _by_ticker = {t.upper(): t for t in TICKERS}
    _by_metric = {m.lower().replace("_", ""): m for m in METRICS}
    asked_tickers = [str(x).strip() for x in (r["tickers"] or []) if str(x).strip()]
    # One question can need several figures - "revenue against inventory", "margin and
    # R&D intensity" - and a single-metric router answered those with half the evidence
    # or none (D-58). `metrics` is the list the quantitative path loops over; `metric`
    # stays as the first of them, because the router-accuracy evaluation scores one
    # expected_metric per row and comparing a list to a string scores every row wrong.
    asked = r["metrics"] if isinstance(r["metrics"], list) else [r["metrics"]]
    if not asked and r.get("metric"):              # a model that answered the old schema
        asked = r["metric"] if isinstance(r["metric"], list) else [r["metric"]]
    asked_metrics = [str(x).strip() for x in asked if str(x or "").strip()]
    r["tickers"] = [_by_ticker[x.upper()] for x in asked_tickers if x.upper() in _by_ticker]
    _norm = lambda m: m.lower().replace(" ", "").replace("-", "").replace("_", "")
    r["metrics"] = list(dict.fromkeys(
        _by_metric[_norm(m)] for m in asked_metrics if _norm(m) in _by_metric
    ))[:MAX_METRICS]
    r["metric"] = r["metrics"][0] if r["metrics"] else None
    _lost = [x for x in asked_tickers if x.upper() not in _by_ticker]
    _lost_metrics = [m for m in asked_metrics if _norm(m) not in _by_metric]
    if _lost or _lost_metrics:
        # A dropped value changes what gets queried, so say so rather than drop it quietly.
        trace("route", "values the model named that the closed sets do not hold",
              {"tickers dropped": _lost or "none",
               "metrics dropped": _lost_metrics or "none",
               "consequence": ("all companies will be queried" if not r["tickers"]
                               and _lost else "")})

    # A named peer group is a list of companies the question did not spell out. Expanding
    # it here means SQL and retrieval both see real tickers, and the answer says which
    # four companies "the cloud average" averaged - the alternative is a confident figure
    # over whichever members the model happened to remember.
    r["peer_group"] = r["peer_group"] if r["peer_group"] in PEER_GROUPS else None
    if r["peer_group"] and not r["tickers"]:
        r["tickers"] = list(PEER_GROUPS[r["peer_group"]])
        trace("route", f"peer group \"{r['peer_group']}\" expanded to its members",
              r["tickers"])
    # A fiscal year is a label each company sets for itself, so "fiscal 2023" denotes a
    # different period for AMD than for NVIDIA. Comparing them is meaningless, and the
    # answer would look perfectly ordinary while doing it. One named company, or calendar.
    if r["year_basis"] == "fiscal" and len(r["tickers"]) != 1:
        trace("route", "year_basis forced back to calendar - fiscal years are not "
                       "comparable across companies", {"tickers": r["tickers"] or "all"})
        r["year_basis"] = "calendar"

    r["raw"] = last_raw.get("text", "")
    for y in ("start_year", "end_year"):
        r[y] = int(r[y]) if isinstance(r[y], (int, float, str)) and str(r[y]).isdigit() else None

    # I-41: the router returns "unsupported" while every parameter it extracted is valid.
    # "Liabilities is not a stored or computed metric in the system" - about a metric listed
    # in its own prompt. "2025 is outside the available data range of 2016-2025" - which
    # contradicts itself. The checks above ask whether the FIELDS are legal; this asks
    # whether the ROUTE is consistent with them, and overrides only when the model's stated
    # grounds for declining are demonstrably false.
    #
    # Deliberately narrow. It needs a named, valid company - so a question about an
    # out-of-corpus one, where the ticker is dropped or never named, is never rescued; a
    # real metric, so "stock price" still declines; and years inside the window, so a
    # forecast still declines. `route_raw` keeps the model's own answer, because router
    # accuracy has to be measurable before this correction as well as after.
    r["route_raw"] = r["route"]
    if ROUTE_GUARD and r["route"] == "unsupported":
        named = (out or {}).get("tickers") or []
        asked_metrics = [str(m) for m in ((out or {}).get("metrics")
                                          or [(out or {}).get("metric")]) if m]
        years = [y for y in (r["start_year"], r["end_year"]) if y is not None]
        bounds = FISCAL_WINDOW if r["year_basis"] == "fiscal" else WINDOW
        grounds_hold = (
            not r["tickers"]                                  # no valid company named
            or [t for t in named if t not in TICKERS]         # it named one we do not hold
            or not r["metrics"]                               # no real metric
            or any(m not in METRICS for m in asked_metrics)    # it asked for an unreal one
            or any(not bounds[0] <= y <= bounds[1] for y in years))
        if not grounds_hold:
            r["route"] = "qualitative" if r["section"] in ("risk_factors", "mda") else "quantitative"
            trace("route", "ROUTE OVERRIDDEN - the stated grounds are false (I-41)",
                  {"said": "unsupported", "because": r["reasoning"],
                   "but": {"metric": r["metric"], "tickers": r["tickers"],
                           "years": years or "none given", "basis": r["year_basis"]},
                   "routed": r["route"]})
            r["reasoning"] = (f"router said unsupported - \"{r['reasoning']}\" - but the "
                              f"metric, company and years it extracted are all valid, so "
                              f"that reason does not hold (I-41)")

    trace("route", "params AFTER closed-set validation (what the paths actually get)",
          {k: v for k, v in r.items() if k != "raw"})
    return r

"""## 5. Quantitative path - parameterised SQL, never free-text SQL

The router chooses WHAT to ask for; these templates decide how to ask it. The LLM cannot
reach the database, so it cannot invent a column, a filter or an arithmetic step.
"""

last_query = {}          # the SQL actually executed, kept for the trace


def quant_one(params, metric):
    """One metric, end to end. Each metric has its own unit, its own fact-or-view branch
    and its own restatement and split handling, so they are fetched one at a time and
    joined by quant() rather than merged into a single query."""
    tickers = params["tickers"] or TICKERS
    y0 = params["start_year"] or WINDOW[0]
    y1 = params["end_year"] or params["start_year"] or WINDOW[1]
    # "Did revenue grow in 2024?" names one year, but a change needs two. The router
    # returns what the question says, so the prior year is added here rather than asked
    # of the model: with y0 == y1 the series holds one row, first and last are the same
    # row, and every change came out as exactly zero (found by the evaluation, 19 rows).
    if params["computation"] in ("change", "percent_change") and y0 == y1:
        y0 = max(WINDOW[0], y0 - 1)
        trace("quant", f"change over a single year: widened the range to {y0}-{y1}")
    marks = ",".join("?" * len(tickers))
    # Both stores carry both year columns, so honouring a fiscal-year question is a
    # column choice, not arithmetic. Picked from a two-item whitelist, never from
    # model text, so it is safe to interpolate into the SQL.
    ycol = "fiscal_year" if params.get("year_basis") == "fiscal" else "calendar_year"
    trace("quant", "router nulls resolved into concrete filters",
          {"metric": metric, "source": METRICS[metric]["source"], "unit": METRICS[metric]["unit"],
           "tickers": tickers, "y0": y0, "y1": y1, "placeholders": marks,
           "year_basis": params.get("year_basis", "calendar"), "year_column": ycol})

    if METRICS[metric]["source"] == "view":
        sql = (f"SELECT ticker, calendar_year, fiscal_year, {metric} AS value, "
               f"accession_number FROM v_ratios WHERE ticker IN ({marks}) "
               f"AND {ycol} BETWEEN ? AND ? ORDER BY ticker, {ycol}")
        args = (*tickers, y0, y1)
    else:
        sql = (f"SELECT f.ticker, f.calendar_year, f.fiscal_year, f.value, f.unit, "
               f"f.restated, f.derived, f.note, f.accession_number, "
               f"f.value_as_reported, f.split_factor, f.source_accn, f.source_filed, "
               f"f.concept_as_reported, f.concept_used, f.component_accns, "
               f"f.restated_in, f.restated_in_filed, f.tag_conflict, fl.doc_url "
               f"FROM financial_facts f JOIN filings fl USING (accession_number) "
               f"WHERE f.ticker IN ({marks}) AND f.metric = ? "
               f"AND f.{ycol} BETWEEN ? AND ? ORDER BY f.ticker, f.{ycol}")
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

    def fmt_any(v, u):
        if v is None or pd.isna(v):
            return "not reported"
        if u == "ratio":
            return f"{v * 100:.1f}%"
        if u == "USD/shares":
            # Two decimals is how a filing prints EPS, but a split-adjusted figure needs a
            # third to exist at all: NVIDIA's calendar-2020 EPS is 0.173, not 0.17 (D-45).
            return f"${v:,.3f}" if abs(v) < 1 else f"${v:,.2f}"
        if u == "shares":
            return f"{v:,.0f} shares"
        return f"${v:,.0f}"

    def fmt(v):
        return fmt_any(v, unit)

    def fmt_delta(v):                       # a change in a ratio is percentage POINTS
        return f"{v * 100:+.1f} pp" if unit == "ratio" else fmt(v)

    comp, out = params["computation"], []
    for tk, g in rows.groupby("ticker"):
        g = g.sort_values(ycol)
        first, last = g.iloc[0], g.iloc[-1]
        span = f"{int(first[ycol])}->{int(last[ycol])}"
        if comp == "change":
            out.append(f"{tk}: {fmt_delta(last['value'] - first['value'])} change ({span}, "
                       f"{fmt(first['value'])} -> {fmt(last['value'])})")
        elif comp == "percent_change" and first["value"]:
            pct = (last["value"] - first["value"]) / abs(first["value"]) * 100
            out.append(f"{tk}: {pct:+.1f}% ({span}, "
                       f"{fmt(first['value'])} -> {fmt(last['value'])})")
        elif comp == "average":
            out.append(f"{tk}: average {fmt(g['value'].mean())} over "
                       f"{int(g[ycol].min())}-{int(g[ycol].max())}")
        else:
            out.append(f"{tk}: " + ", ".join(
                f"{int(getattr(r, ycol))}={fmt(r.value)}" for r in g.itertuples()))
    flags = []
    # A company the question asked about and the database has no row for. Dropping it
    # silently leaves the answer listing three companies where four were asked for, and
    # nothing marks the fourth as missing rather than as zero - PLTR and META report no
    # inventory at all, which is half the answer to "revenue against inventory" (D-58).
    absent = [t for t in tickers if t not in set(rows["ticker"])]
    if absent:
        flags.append(f"the filings report no {metric} for {', '.join(absent)} over "
                     f"{y0}-{y1} - the figure is absent, not zero")
    if "restated" in rows and rows["restated"].any():
        flags.append("some values were restated after their original filing")
    if "derived" in rows and rows["derived"].any():
        flags.append("some values are derived, not reported as a line item")
    # D-53: a growth rate computed across a change of XBRL concept is not comparing like
    # with like, and the deleted v_growth view was the only thing that said so. Six of the
    # nine companies with 2017 and 2018 revenue switched concept at ASC 606, Micron - the
    # fastest grower - among them, which is the trap B6 sets and X10 tests. `concept_used`
    # is already on every fetched row, so this needs no query.
    if "concept_used" in rows and comp in ("change", "percent_change", "trend"):
        for tk, g in rows.groupby("ticker"):
            used = list(dict.fromkeys(g.sort_values("calendar_year")["concept_used"].dropna()))
            if len(used) > 1:
                flags.append(f"{tk} changed XBRL concept inside this span "
                             f"({' -> '.join(used)}), so the two ends are not strictly "
                             f"like for like")
    notes = [n for n in rows.get("note", pd.Series(dtype=str)).dropna().unique() if n]

    # Every figure gets a citation key and a traceable source, so a numeric claim in the
    # answer can be checked the same way a quoted sentence can: [N3] must exist, and the
    # value the answer states must be the value behind it.
    # One figure can need several citations, and D-45 says which. A value lifted straight
    # out of its own filing needs one. A restated value needs two - the filing it is about
    # and the filing it came from, each with the figure IT prints. A split-adjusted value
    # needs the same two plus the conversion, because no filing prints the stored number
    # (I-27). A derived value needs its operands, each with its own filing. The keys stay
    # one-per-figure; the citations hang off the figure.

    def as_filed(v, factor):
        """What the SOURCE filing printed, before D-18's split conversion."""
        if not factor or factor == 1 or pd.isna(factor):
            return v
        if unit == "USD/shares":            # value = source / factor
            return v * factor
        if unit == "shares":                # value = source * factor
            return v / factor
        return v

    def components(parts):
        """Every fact behind a derived figure or a ratio, keyed (ticker, year, metric)."""
        if not parts:
            return {}
        q = (f"SELECT ticker, calendar_year, metric, value, unit, accession_number, "
             f"source_accn, source_filed FROM financial_facts "
             f"WHERE ticker IN ({','.join('?' * len(tickers))}) "
             f"AND metric IN ({','.join('?' * len(parts))}) "
             f"AND calendar_year BETWEEN ? AND ?")
        got = pd.read_sql_query(q, conn, params=(*tickers, *parts, y0, y1))
        return {(r.ticker, int(r.calendar_year), r.metric): r for r in got.itertuples()}

    def operands(concept):
        """Operand metric names out of "derived: revenue - cost_of_revenue"."""
        if not concept or not str(concept).startswith("derived:"):
            return [], False
        toks = re.findall(r"_?[a-z_]+", str(concept)[8:])
        pub = [tk for tk in toks if tk in FACT_METRICS]
        return pub, any(tk.startswith("_") for tk in toks)

    part_names = VIEW_PARTS.get(metric, [])
    if METRICS[metric]["source"] == "fact" and "concept_used" in rows:
        for c in rows["concept_used"].dropna().unique():
            part_names += [m for m in operands(c)[0] if m not in part_names]
    part_rows = components(part_names)

    def citations(r):
        cites, key = [], (r.ticker, int(r.calendar_year))
        subject = getattr(r, "accession_number", None)
        src = getattr(r, "source_accn", None)
        factor = getattr(r, "split_factor", 1) or 1
        reported = getattr(r, "value_as_reported", None)
        derived = bool(getattr(r, "derived", 0))

        if subject:                                   # the filing the figure is ABOUT
            cites.append(dict(role="subject", accession_number=subject, filed=None,
                              figure=fmt(reported) if pd.notna(reported) else None,
                              detail=("the filing for this year" if pd.notna(reported)
                                      else "the filing for this year; this figure is computed "
                                           "from the components below, not reported as a "
                                           "line item"
                                      if METRICS[metric]["source"] == "view" else
                                      "the filing for this year did not report this figure "
                                      f"under {getattr(r, 'concept_used', metric)}")))
        if src and src != subject:                    # the filing the value came FROM
            cites.append(dict(role="source", accession_number=src,
                              filed=str(getattr(r, "source_filed", "") or ""),
                              figure=fmt(as_filed(float(r.value), factor)),
                              detail="the most recent filing carrying this value"))
        entered = getattr(r, "restated_in", None)
        # A derived total has no first filing (D-48), and that absence arrives as a float
        # NaN, which is truthy - so test for a real accession, not for truthiness.
        if isinstance(entered, str) and entered.strip() and entered not in (subject, src):
            # Where the figure we store entered the record, as against where it stands
            # today (D-48). Only differs when a later filing reprinted it unchanged.
            cites.append(dict(role="entered", accession_number=entered,
                              filed=str(getattr(r, "restated_in_filed", "") or ""),
                              figure=fmt(as_filed(float(r.value), factor)),
                              detail="the first filing to carry this value"))
        if factor != 1 and not pd.isna(factor):       # printed nowhere: say so (I-27)
            cites.append(dict(role="split", accession_number=None, filed=None,
                              figure=fmt(float(r.value)),
                              detail=f"converted by {factor:g}:1 for a stock split after "
                                     f"{getattr(r, 'source_filed', '') or 'the source filing'}; "
                                     f"no filing prints this figure"))
        if (src == subject and factor == 1 and pd.notna(reported)
                and abs(float(r.value) - float(reported)) > 1e-6):
            # One accession, two figures, and nothing above explains it: a derived value
            # takes its provenance from the first operand, so a later operand can move the
            # total while the citation still points at the original filing (O-23).
            cites.append(dict(role="revision", accession_number=subject, filed=None,
                              figure=fmt(float(r.value)),
                              detail="this filing reports the figure above and is also named "
                                     "as the source, so what moved the value is not "
                                     "recorded - treat the figure as uncitable"))
        for part in (VIEW_PARTS.get(metric) or (operands(getattr(r, "concept_used", None))[0]
                                                if derived else [])):
            pr = part_rows.get((*key, part))
            if pr is None:
                continue
            cites.append(dict(role="component", accession_number=pr.source_accn or pr.accession_number,
                              filed=str(pr.source_filed or ""), figure=fmt_any(pr.value, pr.unit),
                              detail=f"{part}, an input to this figure"))
        if derived and operands(getattr(r, "concept_used", None))[1]:
            cites.append(dict(role="formula", accession_number=subject, filed=None, figure=None,
                              detail=f"{r.concept_used}; operands prefixed _ are tagged in the "
                                     f"filings but not kept as metrics, so their values are "
                                     f"not quotable here"))
            for part in str(getattr(r, "component_accns", "") or "").split("; "):
                if "=" not in part:
                    continue
                name, _, where = part.partition("=")
                accn, _, when = where.partition("@")
                cites.append(dict(role="operand", accession_number=accn, filed=when,
                                  figure=None, detail=f"{name}, taken from this filing"))
        return cites

    facts = []
    for i, r in enumerate(rows.itertuples(), start=1):
        facts.append(dict(key=f"N{i}", ticker=r.ticker, metric=metric,
                          calendar_year=int(r.calendar_year), fiscal_year=int(r.fiscal_year),
                          value=float(r.value), display=fmt(r.value), unit=unit,
                          accession_number=r.accession_number,
                          doc_url=getattr(r, "doc_url", ""),
                          citations=citations(r)))
    summary = "\n".join(out + [f"({f})" for f in flags] + [f"(note: {n})" for n in notes])
    trace("quant", f"citable figures, one key per row ({len(facts)}; first 6 shown)",
          facts[:6])
    trace("quant", 'computation "' + params["computation"] + '" applied in pandas', summary)
    return rows, facts, summary


def quant(params):
    """Every metric the router asked for, under one set of citation keys.

    A metric with no rows is reported as a missing metric, not dropped: "PLTR has no
    inventory" is the answer to half of "compare revenue against inventory", and leaving
    it out is what let the model fill the gap itself (D-58).
    """
    metrics = params.get("metrics") or [params.get("metric")]
    metrics = [m for m in metrics if m]
    if not metrics:
        return pd.DataFrame(), [], "no metric identified"
    if len(metrics) == 1:
        return quant_one(params, metrics[0])

    trace("quant", f"{len(metrics)} metrics asked for - one query each", metrics)
    frames, facts, parts, queries = [], [], [], []
    for m in metrics:
        rows, got, summary = quant_one(params, m)
        queries.append(dict(metric=m, sql=last_query.get("sql"),
                            args=last_query.get("args")))
        if not rows.empty:
            rows = rows.copy()
            rows.insert(0, "metric", m)
            frames.append(rows)
        for f in got:                       # one key space across all the metrics
            f["key"] = f"N{len(facts) + 1}"
            facts.append(f)
        parts.append(f"{m}:\n" + textwrap.indent(summary, "  ") if got
                     else f"{m}: {summary}")

    last_query.clear()
    last_query["queries"] = queries
    summary = "\n".join(parts)
    trace("quant", f"combined: {len(facts)} figures over {len(metrics)} metrics", summary)
    return (pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(),
            facts, summary)

"""## 6. Qualitative path - retrieval with a diversity cap

O-15: risk-factor language barely changes year to year, so the nearest neighbours of a
broad question are often the same paragraph from one company repeated across filings.
Fetching more than needed and capping per filing is what turns five copies into five
different sources.
"""

last_retrieve = {}       # per-stage seconds inside retrieve(), kept for the trace


def retrieve(question, params, k=None):
    if collection is None:
        raise RuntimeError("retrieval needs the vector store, but CAPSTONE_NO_STORE=1")
    # The qualitative path used to report one number, which made "retrieval is slow" an
    # unanswerable complaint: embedding the query, the ANN search and the cross-encoder
    # have very different costs and only one of them scales with RERANK_CANDIDATES.
    last_retrieve.clear()
    # Read at call time, not bound as a default argument: `k=TOP_K` froze the value at
    # import, so reassigning qa.TOP_K from a notebook silently did nothing (I-38).
    k = k or TOP_K
    where = []
    if params["tickers"]:
        where.append({"ticker": {"$in": params["tickers"]}})
    if params["section"] != "any":
        where.append({"section": params["section"]})
    # A change needs two years of NUMBERS but only one year of NARRATIVE: a 10-K explains
    # its OWN year-over-year movement, so the account of a 2022->2023 change lives in the
    # calendar-2023 filing alone. Spanning both admits the 2022 filing, which explains the
    # 2021->2022 change - and an answer then argues with a claim nobody made (the NVIDIA
    # gross-margin case: it cited ..._23-000017 on the prior year's inventory provisions
    # instead of ..._24-000029, which holds the actual cause).
    #
    # Deliberately limited to a TWO-year span. Over a longer range - "how did margin move
    # from 2016 to 2025 and what did management say" - the narrative genuinely spans many
    # filings, and collapsing to the last one would throw the question away.
    ykey = "fiscal_year" if params.get("year_basis") == "fiscal" else "calendar_year"
    y0, y1 = params["start_year"], params["end_year"]
    narrow = (params["computation"] in ("change", "percent_change")
              and y0 and y1 and y1 - y0 == 1)
    if narrow:
        where.append({ykey: y1})
        trace("retrieve", f"two-year change: narrative filtered to the later filing "
                          f"({params.get('year_basis', 'calendar')} {y1}), "
                          f"not {y0}-{y1}")
    else:
        if y0:
            where.append({ykey: {"$gte": y0}})
        if y1:
            where.append({ykey: {"$lte": y1}})
    where = where[0] if len(where) == 1 else ({"$and": where} if where else None)
    trace("retrieve", "metadata filter built from the router params", where)

    how = "bge prefix + question" if QUERY_PREFIX else "raw question, task_type asymmetry"
    trace("retrieve", f"text actually embedded ({QUERY_BACKEND}: {how})",
          QUERY_PREFIX + question)
    _t = time.time()
    q = embed_query(question)
    last_retrieve["embed_query"] = round(time.time() - _t, 2)
    trace("retrieve", f"query vector: {len(q[0])} dims, first 8",
          [round(x, 4) for x in q[0][:8]])
    n_fetch = RERANK_CANDIDATES if USE_RERANKER else RETRIEVE_K
    _t = time.time()
    res = collection.query(query_embeddings=q, n_results=n_fetch, where=where,
                           include=["metadatas", "documents", "distances"])
    last_retrieve["chroma_query"] = round(time.time() - _t, 2)
    trace("retrieve",
          f"candidates returned by Chroma: {len(res['ids'][0])} (asked for {n_fetch})")

    order = list(range(len(res["ids"][0])))
    scores = [None] * len(order)
    last_retrieve["rerank"] = 0.0
    if USE_RERANKER and order:
        # The cross-encoder sees question and passage together; dense order only got us a
        # shortlist. Scores are logits - higher is better, and not comparable to distance.
        # Timed apart from the load: get_reranker() is cached, so the first question of a
        # process pays ~50s of model loading that no later question pays. Without the
        # split, that one-off looks like the reranker being slow on every call.
        _t = time.time()
        rr = get_reranker()
        last_retrieve["rerank_load"] = round(time.time() - _t, 2)
        _t = time.time()
        scores = rr.predict([[question, d] for d in res["documents"][0]]).tolist()
        last_retrieve["rerank"] = round(time.time() - _t, 2)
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
        under_cap = not MAX_PER_FILING or per_filing.get(acc, 0) < MAX_PER_FILING
        kept = len(hits) < k and under_cap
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
                               ("per-filing cap" if not under_cap else "below top_k")))
        if kept:
            per_filing[acc] = per_filing.get(acc, 0) + 1
            hits.append(hit)
    if TRACE:
        trace("retrieve",
              f"diversity cap walk - {len(candidates)} candidates in distance order, "
              + (f"max {MAX_PER_FILING} per filing, " if MAX_PER_FILING else "no cap, ")
              + f"stop at {k}")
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
    lines = []
    for f in facts:
        lines.append(f"[{f['key']}] {f['ticker']} {f['metric']}, calendar {f['calendar_year']} "
                     f"(fiscal {f['fiscal_year']}): {f['display']}")
        for c in f.get("citations") or [dict(role="subject", accession_number=f["accession_number"],
                                             filed=None, figure=None, detail="")]:
            where = (f"accession {c['accession_number']}" if c["accession_number"]
                     else "no filing")
            when = f", filed {c['filed']}" if c.get("filed") else ""
            shows = f" reports {c['figure']}" if c.get("figure") else ""
            lines.append(f"       - {c['role']}: {where}{when}{shows}"
                         + (f" ({c['detail']})" if c.get("detail") else ""))
    out = ("NUMBERS (from the filings database; a figure may carry several citations - the "
           "filing it is about, the filing it came from, its components):\n"
           + "\n".join(lines))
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
    sql, retrieve_stages = {}, {}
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
            t_qual, retrieve_stages = time.time() - t, dict(last_retrieve)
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
                 "total": round(time.time() - t0, 2),
                 **{f"retrieve.{k2}": v for k2, v in retrieve_stages.items()}},
        config=dict(llm=MODEL_NAME,
                    embedder=EMBED_MODEL, collection=COLLECTION, top_k=TOP_K,
                    retrieve_k=RERANK_CANDIDATES if USE_RERANKER else RETRIEVE_K,
                    max_per_filing=MAX_PER_FILING,
                    max_new_tokens=MAX_NEW_TOKENS,
                    reranker=RERANK_MODEL if USE_RERANKER else "none",
                    rerank_candidates=RERANK_CANDIDATES if USE_RERANKER else None,
                    query_backend=QUERY_BACKEND, llm_cache=bool(USE_CACHE)))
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
            cc = f.get("citations") or []
            print(f"  [{f['key']}]{'':<4}{f['ticker']} {f['metric']} {f['calendar_year']} "
                  f"= {f['display']}  ({len(cc)} citation{'' if len(cc) == 1 else 's'}: "
                  f"{', '.join(c['role'] for c in cc) or 'none'})")
            for c in cc:
                print(f"           {c['role']:<10} {c['accession_number'] or '-':<22} "
                      f"{c.get('figure') or '':<18} {c.get('detail', '')[:58]}")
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
        tm, cf = trace["timings"], trace["config"]
        # What RAN, printed next to how long it took. "Retrieval is slow" and "is the
        # reranker even on?" used to be two separate guesses; both are now on this line.
        print(f"   [{tm['total']}s total: route {tm['route']}s, "
              f"retrieve {tm['retrieve']}s"
              + (f" (embed {tm.get('retrieve.embed_query', 0)}s, "
                 f"chroma {tm.get('retrieve.chroma_query', 0)}s, "
                 f"rerank {tm.get('retrieve.rerank', 0)}s"
                 + (f" + {tm['retrieve.rerank_load']}s one-off model load"
                    if tm.get("retrieve.rerank_load") else "") + ")"
                 if "retrieve.embed_query" in tm else "")
              + f", synthesise {tm['synthesise']}s]")
        print(f"   [llm {cf['llm']} | embedder {cf['embedder']} | reranker "
              + (f"{cf['reranker']} over {cf['rerank_candidates']} candidates"
                 if cf["reranker"] != "none" else "OFF")
              + f" | top_k {cf['top_k']} | llm cache "
              + ("on" if cf["llm_cache"] else "OFF") + "]\n" + "-" * 90)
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
