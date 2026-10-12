# Why the embeddings are local, not Gemini

One page for discussion. Full detail in `NOTES.md` I-21, D-33, O-15.

## The blocker

Every call to the Gemini embedding API returned **`401 UNAUTHENTICATED`** with reason
**`ACCESS_TOKEN_TYPE_UNSUPPORTED`** — the credential type itself was refused, before any
quota or permission check.

## What was tried

| # | Attempt | Result |
|---|---|---|
| 1 | Key from AI Studio, via the SDK | 401 |
| 2 | Imported the key into Colab automatically | "No keys found" — importer could not see the account's keys |
| 3 | Key passed as `?key=` query parameter (raw REST, SDK bypassed) | 401 |
| 4 | Key passed as `x-goog-api-key` header | 401 |
| 5 | Both API versions, `v1` and `v1beta` | 401 on both |
| 6 | Different endpoint (`ListModels` instead of `embedContent`) | 401 |
| 7 | New key created in the Google Cloud console, Generative Language API enabled, key restricted to the Gemini API | 401 |
| 8 | Upgraded `google-genai`; cleared `GOOGLE_CLOUD_*` / Vertex environment variables | 401 |

## Why it failed

Google changed how Gemini API keys work on **28 May 2026**. Every new key from AI Studio
is now an **authorization key** — bound to a Google Cloud service account, format
`AQ.Ab8…`, 53 characters — replacing the older standard key (`AIza…`, 39 characters).
The Generative Language API endpoints used for embeddings reject that credential type.

This is a platform change, not a code defect and not the free-tier limit: quota exhaustion
returns **429**, a disabled API returns **403**. We only ever saw **401**, on every
transport, version and endpoint, with freshly created keys.

The documented alternative is Vertex AI with a service-account JSON credential, which
needs billing enabled and a different client setup. That was judged not worth the cost
three weeks before the deadline, for a step that has a free, equivalent-quality substitute.

## The decision

`EMBED_BACKEND` switches between `"local"` (default) and `"gemini"`. The corpus of 6,986
chunks was embedded locally in about nine minutes on CPU, two on a Colab GPU. Each backend
writes its **own Chroma collection**, because vectors from different models cannot be
compared — switching means re-embedding everything, so one choice is kept for the whole
evaluation.

## Why `BAAI/bge-large-en-v1.5` is a defensible substitute

Selection criteria, in order: (1) strong published retrieval scores, (2) runs free and
offline, (3) 512-token input, which fits our ~500-token chunks, (4) a query/document
asymmetry comparable to Gemini's task types, (5) permissive licence and wide use.

MTEB results published on the model card (BAAI's own evaluation on the standard public
benchmark; we did not re-run it):

| Model | Dim | Seq | MTEB avg (56) | Retrieval (15) |
|---|---|---|---|---|
| **bge-large-en-v1.5 (ours)** | **1024** | **512** | **64.23** | **54.29** |
| bge-base-en-v1.5 | 768 | 512 | 63.55 | 53.25 |
| bge-small-en-v1.5 (first build) | 384 | 512 | 62.17 | 51.68 |
| gte-base | 768 | 512 | 62.39 | 51.14 |
| e5-base-v2 | 768 | 512 | 61.50 | 50.29 |
| text-embedding-ada-002 (OpenAI) | 1536 | 8192 | 60.99 | 49.25 |
| all-mpnet-base-v2 | 768 | 514 | 57.78 | 43.81 |

The honest summary: this is the strongest model in the family, and it scores **above a
widely used commercial API model** — 54.29 on retrieval against `text-embedding-ada-002`
at 49.25. The corpus was first embedded with `bge-small` (51.68) while the API problem was
being diagnosed, then re-embedded with `bge-large` once the backend was settled. The model
name is part of the collection name, so the two stores cannot be confused.

Like Gemini, it is used asymmetrically: the instruction *"Represent this sentence for
searching relevant passages:"* is prefixed to **queries only**, documents are embedded
bare. That mirrors Gemini's `RETRIEVAL_QUERY` / `RETRIEVAL_DOCUMENT` task types.

## What is not claimed

- **No head-to-head comparison on this corpus.** Gemini embeddings could not be produced
  at all, so "comparable quality" rests on public benchmark scores, not on our 10-Ks.
- **MTEB is a general benchmark**, not a financial-filings one. The retrieval evaluation
  planned for this project is the measurement that matters here.
- The 512-token limit truncates the 46 longest chunks (0.7%) by a sentence or two.
- Store size: 152 MB for 6,986 vectors at 1024 dimensions.

## Effect on the project

The retrieval store is built and the qualitative path is unblocked. An API key is still
needed for the **router and answer generation** — one small call per question rather than
7,000 — so the key issue must still be resolved, but it is no longer on the critical path
for ingestion. If the key cannot be fixed, any chat-capable model can fill that role.

## Known issue found in the first retrieval test

Risk-factor language barely changes year to year, so near-identical chunks from one
company crowd out the top-5 (NOTES O-15). The fix belongs in the retrieval step — fetch
more, then cap how many chunks come from any one filing — not in the store.
