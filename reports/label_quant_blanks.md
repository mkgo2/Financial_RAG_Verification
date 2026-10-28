# The seven blank `expected_value` cells on the `quant` sheet

Queried from `data/capstone.db` on 2026-10-26 (`v_financials_wide`, `v_ratios`, `v_growth`),
calendar years throughout. These are candidates for you to confirm, not labels: each one
needed a judgement the generator deliberately refused to make (NOTES Step 13), and the
judgement is named under each.

## B1 - Who had higher revenue in 2024, NVIDIA or AMD?

| ticker | fiscal_year | revenue |
|---|---|---|
| NVDA | 2025 | 130,497,000,000 |
| AMD | 2024 | 25,785,000,000 |

**Answer: NVIDIA, by ~5.1x.** The judgement: calendar 2024 for NVDA is fiscal 2025, so a
grader reading the filing cover page sees "fiscal 2025" against AMD's "fiscal 2024". If
`expected_value` holds one number it should be NVDA's, with the comparison in `note`.

## B3 - Which of the ten companies had the highest operating margin in 2024?

NVDA 0.6242, MSFT 0.4562, META 0.4218, GOOGL 0.3211, ORCL 0.3080, AVGO 0.2610,
PLTR 0.1083, AMZN 0.1075, AMD 0.0737, MU 0.0519.

**Answer: NVDA, 0.6242.** All ten companies have a calendar-2024 row, so the ranking is
complete.

## B4 - Compare R&D intensity for the semiconductor peer group in 2023

| ticker | rnd_intensity |
|---|---|
| AMD | 0.2589 |
| MU | 0.2004 |
| AVGO | 0.1467 |
| NVDA | 0.1424 |

**Highest: AMD 0.2589; lowest: NVDA 0.1424.** The judgement: "compare" has no single
expected value. Either store the four-value series the way A6 and B17 do
(`AMD=0.2589; MU=0.2004; AVGO=0.1467; NVDA=0.1424`) or rewrite the question as "which of
the four had the highest R&D intensity in 2023", which is scorable as one value.

## B5 - How did Microsoft's and Google's gross margin trend between 2016 and 2025?

| year | GOOGL | MSFT |
|---|---|---|
| 2016 | 0.6108 | 0.6452 |
| 2017 | 0.5888 | 0.6525 |
| 2018 | 0.5648 | 0.6590 |
| 2019 | 0.5558 | 0.6778 |
| 2020 | 0.5358 | 0.6893 |
| 2021 | 0.5694 | 0.6840 |
| 2022 | 0.5538 | 0.6892 |
| 2023 | 0.5663 | 0.6976 |
| 2024 | 0.5820 | 0.6882 |
| 2025 | 0.5965 | 0.6794 |

**Trend: MSFT rises 0.645 -> 0.698 (2023 peak) then eases to 0.679; GOOGL falls 0.611 ->
0.536 (2020 trough) then recovers to 0.597.** Two series, so the same choice as B4: store
both as `MSFT:2016=...;...` and `GOOGL:...`, or split the question in two.

## B6 - Which company grew revenue fastest between 2017 and 2018?

| ticker | 2017 | 2018 | change_pct | same_concept |
|---|---|---|---|---|
| MU | 20,322,000,000 | 30,391,000,000 | +49.55% | **0** |
| META | 40,653,000,000 | 55,838,000,000 | +37.35% | **0** |
| AMZN | 177,866,000,000 | 232,887,000,000 | +30.93% | **0** |
| GOOGL | 110,855,000,000 | 136,819,000,000 | +23.42% | **0** |
| AMD | 5,253,000,000 | 6,475,000,000 | +23.26% | 1 |
| NVDA | 9,714,000,000 | 11,716,000,000 | +20.61% | **0** |
| AVGO | 17,636,000,000 | 20,848,000,000 | +18.21% | **0** |
| MSFT | 110,360,000,000 | 125,843,000,000 | +14.03% | 1 |
| ORCL | 39,383,000,000 | 39,506,000,000 | +0.31% | 1 |

**Answer: Micron, +49.55%.** Two things the grader should know, both already in the data:
PLTR has no 2017 filing, so this ranks **nine** companies, not ten; and `same_concept = 0`
for seven of the nine, Micron included - the two years are tagged with different XBRL
concepts, so the growth rate crosses a tag switch. The answer is right, and it is also a
good trap: a system that reports it without that caveat is doing exactly what X10 tests.

## B7 - What was the average net margin across all ten companies in 2022?

AMD 0.0559, AMZN -0.0053, AVGO 0.3462, GOOGL 0.2120, META 0.1990, MSFT 0.3415,
MU 0.2824, NVDA 0.1619, ORCL 0.1702, PLTR -0.1961.

**Answer: 0.1568 (unweighted mean of ten companies).** The judgement: unweighted mean of
margins, not aggregate net income over aggregate revenue. Those are different numbers and
the question does not say which; whichever you pick belongs in `expected_computation`.

## B18 - What was the average capital expenditure across the cloud group in 2024?

| ticker | fiscal_year | capex |
|---|---|---|
| AMZN | 2024 | 82,999,000,000 |
| ORCL | 2025 | 21,215,000,000 |

**Answer: 52,107,000,000 (mean of AMZN and ORCL).** The judgement: "the cloud group" is
`AMZN, ORCL` in `expected_tickers`, which leaves out MSFT and GOOGL - both of which sell
cloud and both of which are in the corpus. Either widen the group and recompute, or rename
it in the question so the grader is not testing an unstated definition.
