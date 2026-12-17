# EDGAR / XBRL reference

Behaviours of the SEC's public data that cost time to discover while building
`ingestion_pipeline.py` and `path_b_financials.py`. Recorded here so they do not have
to be rediscovered; the decisions taken because of them are in [NOTES.md](../NOTES.md).

## Requests

- The SEC rejects requests whose `User-Agent` does not contain a name and an email
  address. The response is a 403 or a "Request Rate Threshold Exceeded" page, which
  looks like rate limiting but usually is not. Stay under ~10 requests/second.
- `response.raise_for_status` without the parentheses silently checks nothing.

## URLs and identifiers

- `data.sec.gov` URLs need the CIK zero-padded to 10 digits (`str(cik).zfill(10)`).
  Archives URLs use the **unpadded** CIK and the accession number **without dashes**.
- `company_tickers.json` is a dict of dicts keyed by row number, so it loads with
  `pd.DataFrame.from_dict(..., orient="index")`.
- A new legal entity gets a new CIK and EDGAR does not merge the histories
  (Broadcom, 2018).

## Submissions

- `submissions` → `filings.recent` holds only the ~1,000 most recent filings of any
  form. Older ones live in `filings.files`, a list of pointers (`name`, `filingCount`,
  `filingFrom`, `filingTo`) to files with the same column schema.
- `reportDate` is the fiscal period end; `filingDate` is the submission date, one to
  three months later.

## companyfacts

- Nesting is `facts → us-gaap → <Concept> → units → USD | shares | USD/shares →
  [points]`, and each point carries `start, end, val, accn, fy, fp, form, filed, frame`.
- **`fy` and `fp` describe the filing, not the period.** Comparative figures from
  earlier years carry the later filing's `fy`.
- Duration concepts have a `start`; instant concepts (balance sheet) have only an `end`.
- Annual durations run 350–380 days. A 52/53-week filer's year is 363–371. Other
  durations present in the data: 90, 181, 272.
- The `frame` field (`CY####`) exists only on a subset of facts, and for June-30 year
  ends it assigns the end year.

## Values and revisions

- The same period is re-reported in later filings. A later report can be **rounder**
  (a precision change) and can differ outright because of a restatement, such as the
  retrospective adoption of ASC 606.
- Revenue has no single tag. Component tags can masquerade as totals, and ASC 606 and
  ASC 605 totals can disagree for the same period.

## Fiscal calendars

- NVDA, AMD, AVGO and MU are 52/53-week filers. Their period ends drift by up to a week
  and can cross a month boundary.

## pandas

- `read_csv` turns a zero-padded CIK such as `0000002488` into `2488` unless the column
  is read with `dtype=str`.
- `pd.Timestamp.today()` includes the time of day, so a window defined relative to it
  makes the dataset drift between runs. Pin the window.
