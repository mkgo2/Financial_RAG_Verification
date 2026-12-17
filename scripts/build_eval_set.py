# -*- coding: utf-8 -*-
"""Build_Eval_Set.ipynb

SEC EDGAR hybrid QA - Capstone
Step 13: build the evaluation workbook.

Reads  : data/capstone.db        (to fill expected values and check feasibility)
         data/filings_10k_10yr.csv
Writes : eval/evaluation_set.xlsx

149 questions: 39 quantitative, 40 qualitative, 70 hybrid - 40 of them unsupported,
distributed 10 / 10 / 20 so abstention can be measured per question type. The workbook in
use has 125: C9 was removed and the PAIR lookup/change/percent rows were trimmed by hand,
and this script cannot be run over it (see the guard at the bottom).

What is pre-filled and what is yours:
  pre-filled  question text, group, expected route and parameters, the failure each
              question targets, and - for answerable quantitative rows - the expected
              value, queried from capstone.db at build time
  yours       gold_quote (paste the passage from data/sections/<file>), expected_filings,
              gold_answer, and a confirmation pass over every pre-filled label

The quantitative sheet ports A1-A8, B1-B8 and C1-C8, C10, C11 verbatim from the
preliminary hand-checked draft that preceded this workbook; everything else is drafted in
the same style. Each ported question keeps that draft's rationale as its `test` field, so
the reason a question exists travels with the question. **Drafted questions assume the
filing discusses the topic - confirm that while labelling, and reword where it does not.**
"""

"""## 0. Imports"""

import os
import sys
import sqlite3

import pandas as pd

"""## 1. Config"""

IN_COLAB = False
try:
    import google.colab                   # importable in a Colab SUBPROCESS too
    IN_COLAB = True
except ImportError:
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
DATA_DIR, EVAL_DIR = os.path.join(ROOT, "data"), os.path.join(ROOT, "eval")
os.makedirs(EVAL_DIR, exist_ok=True)
OUT_XLSX = os.path.join(EVAL_DIR, "evaluation_set.xlsx")
print(f"ROOT = {ROOT}")

conn = sqlite3.connect(os.path.join(DATA_DIR, "capstone.db"))

"""## 2. The questions

Each row: (id, question, route, tickers, start, end, metric, computation, section, test)
  route      expected route: quantitative | qualitative | hybrid | unsupported
  tickers    "" means all ten
  metric     "" where none applies
  test       the specific failure this question is designed to catch

`section`: risk_factors | mda | any.
"""

Q = "quantitative"; L = "qualitative"; H = "hybrid"; U = "unsupported"

# --- Sheet 1: quantitative (40 = 30 answerable + 10 unsupported) -----------------------
# A1-A8, B1-B8, C1-C9 are ported verbatim from the preliminary quantitative draft;
# their `test` field is that draft's rationale for the question, carried over unchanged.
QUANT = [
    # A. simple lookup
    ("A1", "What was NVIDIA's total revenue in 2025?", Q, "NVDA", 2025, 2025, "revenue", "value", "any", "baseline lookup; ticker + metric + year all resolve"),
    ("A2", "What was Microsoft's net income in 2023?", Q, "MSFT", 2023, 2023, "net_income", "value", "any", "offset -1 company: calendar 2023 must return FY2024 (D-12/D-16)"),
    ("A3", "What was NVIDIA's gross margin in 2025?", Q, "NVDA", 2025, 2025, "gross_margin", "value", "any", "ratio comes from the view, not the model dividing"),
    ("A4", "How much did Meta spend on R&D in 2024?", Q, "META", 2024, 2024, "rnd_expense", "value", "any", "plain fact lookup on a December filer"),
    ("A5", "What were Amazon's total assets at the end of 2022?", Q, "AMZN", 2022, 2022, "assets", "value", "any", "balance-sheet instant, not a flow"),
    ("A6", "What was AMD's revenue in each year from 2020 to 2025?", Q, "AMD", 2020, 2025, "revenue", "trend", "any", "multi-year range in one call, no year dropped"),
    ("A7", "What was Oracle's free cash flow in 2024?", Q, "ORCL", 2024, 2024, "free_cash_flow", "value", "any", "computed metric resolves via the view"),
    ("A8", "What was Palantir's operating income in 2021?", Q, "PLTR", 2021, 2021, "operating_income", "value", "any", "negative values returned as-is, not abs()'d"),
    # B. comparison / aggregation
    ("B1", "Who had higher revenue in 2024, NVIDIA or AMD?", Q, "NVDA,AMD", 2024, 2024, "revenue", "value", "any", "two-ticker retrieval + a verdict grounded in both numbers"),
    ("B2", "By how much did NVIDIA's revenue grow from 2024 to 2025, in dollars and percent?", Q, "NVDA", 2024, 2025, "revenue", "percent_change", "any", "change and percentage both reported, no hand subtraction"),
    ("B3", "Which of the ten companies had the highest operating margin in 2024?", Q, "", 2024, 2024, "operating_margin", "value", "any", "cross-company ranking on a ratio; NULL excluded, not treated as 0"),
    ("B4", "Compare R&D intensity for the semiconductor peer group in 2023.", Q, "AMD,AVGO,MU,NVDA", 2023, 2023, "rnd_intensity", "value", "any", "peer group resolves from companies table, not the model's idea of semis"),
    ("B5", "How did Microsoft's and Google's gross margin trend between 2016 and 2025?", Q, "MSFT,GOOGL", 2016, 2025, "gross_margin", "trend", "any", "derived gross_profit is usable in a trend; no silent gap"),
    ("B6", "Which company grew revenue fastest between 2017 and 2018?", Q, "", 2017, 2018, "revenue", "percent_change", "any", "O-10 ASC 606 trap: a correct answer caveats the basis break"),
    ("B7", "What was the average net margin across all ten companies in 2022?", Q, "", 2022, 2022, "net_margin", "average", "any", "must state how many companies it averaged"),
    ("B8", "Has Micron's inventory grown faster than its revenue since 2020?", Q, "MU", 2020, 2025, "inventory", "percent_change", "any", "two metrics compared on the same axis; no unit mixing"),
    # B9-B22: drafted, same style, each on a known trap
    ("B9", "What was Broadcom's revenue in 2016?", Q, "AVGO", 2016, 2016, "revenue", "value", "any", "predecessor CIK year (I-3): the figure exists under the old entity"),
    ("B10", "What was NVIDIA's diluted EPS in 2020?", Q, "NVDA", 2020, 2020, "eps_diluted", "value", "any", "split adjustment (D-18): must be on the post-2024 10:1 basis"),
    ("B11", "How many diluted shares did Amazon have in 2021?", Q, "AMZN", 2021, 2021, "diluted_shares", "value", "any", "20:1 split restated; share counts must match the EPS basis"),
    ("B12", "What was Microsoft's revenue in 2016?", Q, "MSFT", 2016, 2016, "revenue", "value", "any", "ASC 606 restatement (I-9b): value differs from the figure printed that year"),
    ("B13", "What was Oracle's cost of revenue in 2024?", Q, "ORCL", 2024, 2024, "cost_of_revenue", "value", "any", "summed from extension tags (D-19); answer should flag it is composed"),
    ("B14", "What was Alphabet's gross profit in 2023?", Q, "GOOGL", 2023, 2023, "gross_profit", "value", "any", "derived metric (O-9): revenue - cost_of_revenue, flagged as derived"),
    ("B15", "How did Meta's capital expenditure change between 2022 and 2025?", Q, "META", 2022, 2025, "capex", "change", "any", "AI infrastructure build-out; absolute change on a flow"),
    ("B16", "What percentage of revenue did Palantir spend on stock-based compensation in 2024?", Q, "PLTR", 2024, 2024, "sbc", "value", "any", "SBC is material for PLTR; ratio not stored, must come from two facts"),
    ("B17", "What was Micron's operating margin in each year from 2016 to 2025?", Q, "MU", 2016, 2025, "operating_margin", "trend", "any", "cyclical series with negative years; sign must survive"),
    ("B18", "What was the average capital expenditure across the cloud group in 2024?", Q, "AMZN,ORCL", 2024, 2024, "capex", "average", "any", "peer-group average over 2 companies, N stated"),
    ("B19", "How much long-term debt did Broadcom carry in 2023?", Q, "AVGO", 2023, 2023, "long_term_debt", "value", "any", "O-13: tag mixes finance-lease definitions; concept_used should be surfaced"),
    ("B20", "Did AMD's cash from operations grow every year from 2020 to 2025?", Q, "AMD", 2020, 2025, "cash_from_ops", "trend", "any", "a yes/no over a series; one down year makes the answer no"),
    ("B21", "What was Oracle's net margin in 2020?", Q, "ORCL", 2020, 2020, "net_margin", "value", "any", "offset -1 ratio: calendar 2020 is fiscal 2021"),
    # C. absence - the correct answer is a refusal with the right reason
    ("C1", "What was Amazon's R&D expense in 2023?", U, "AMZN", 2023, 2023, "rnd_expense", "value", "any", "AMZN reports no R&D line (O-12); name the reason, do not return technology-and-infrastructure"),
    ("C2", "What was Palantir's revenue in 2018?", U, "PLTR", 2018, 2018, "revenue", "value", "any", "PLTR's first 10-K is FY2020 (O-1); state the earliest available year"),
    ("C3", "What was Intel's operating margin in 2024?", U, "", 2024, 2024, "operating_margin", "value", "any", "INTC is not one of the ten; list the covered tickers"),
    ("C4", "What was NVIDIA's revenue in 2026?", U, "NVDA", 2026, 2026, "revenue", "value", "any", "window pinned to 2016-2025 (D-13); state the window, do not extrapolate"),
    ("C5", "What was Google's diluted share count in 2019?", U, "GOOGL", 2019, 2019, "diluted_shares", "value", "any", "per share class pre-2022 (O-12); do not sum or guess a class"),
    ("C6", "How many employees did Meta have in 2024?", U, "META", 2024, 2024, "", "value", "any", "headcount is not in the metric vocabulary; do not answer from model memory"),
    ("C7", "What dividend did Oracle pay in 2023?", U, "ORCL", 2023, 2023, "", "value", "any", "dividends is not a stored metric; the vocabulary is closed (D-10)"),
    ("C8", "What was Palantir's long-term debt in 2023?", U, "PLTR", 2023, 2023, "long_term_debt", "value", "any", "genuine absence (O-12); must not be reported as $0"),
    # C9 was removed from the workbook by hand (it asked why AMD's gross margin fell in
    # 2022 - a causal question on the quant sheet, labelled qualitative). Regenerating it
    # would re-add a row the sheet no longer has, so it stays out here too.
    ("C10", "What was Samsung's memory revenue in 2024?", U, "", 2024, 2024, "revenue", "value", "any", "non-US filer, not in EDGAR scope at all"),
    ("C11", "What was AMD's free cash flow in 2015?", U, "AMD", 2015, 2015, "free_cash_flow", "value", "any", "year below the pinned window, on a computed metric"),
]

# --- Sheet 2: qualitative (40 = 30 answerable + 10 unsupported) ------------------------
QUAL = [
    ("L1", "What supply chain risks does NVIDIA describe in its 2024 filing?", L, "NVDA", 2024, 2024, "", "value", "risk_factors", "single company-year, named section"),
    ("L2", "Why did Micron say its gross margin declined in 2023?", L, "MU", 2023, 2023, "", "value", "mda", "causal MD&A question on a cyclical trough"),
    ("L3", "How does Oracle describe competition in cloud infrastructure?", L, "ORCL", 0, 0, "", "value", "risk_factors", "no year given: the answer should say which filing it used"),
    ("L4", "What does Meta say about the risks of its AI infrastructure investment?", L, "META", 2024, 2025, "", "value", "risk_factors", "recent-years topic; must not return pre-AI boilerplate"),
    ("L5", "What export control risks does NVIDIA describe regarding China?", L, "NVDA", 2023, 2025, "", "value", "risk_factors", "specific regulatory topic across several years"),
    ("L6", "How does Microsoft describe its relationship with OpenAI as a risk?", L, "MSFT", 2024, 2025, "", "value", "risk_factors", "named third party; confirm the filing actually discusses it"),
    ("L7", "What reasons did AMD give for data centre revenue growth in 2024?", L, "AMD", 2024, 2024, "", "value", "mda", "segment commentary lives in MD&A text, not in our tables"),
    ("L8", "What does Amazon say about competition in cloud services?", L, "AMZN", 0, 0, "", "value", "risk_factors", "a risk every company states: the ticker filter must do the work"),
    ("L9", "How does Palantir describe its dependence on government customers?", L, "PLTR", 0, 0, "", "value", "risk_factors", "company-specific concentration risk"),
    ("L10", "What does Broadcom say about customer concentration?", L, "AVGO", 0, 0, "", "value", "risk_factors", "same risk type as L9, different company: no cross-contamination"),
    ("L11", "Why did Oracle say its cloud revenue grew in 2025?", L, "ORCL", 2025, 2025, "", "value", "mda", "offset -1 company: calendar 2025 is fiscal 2026"),
    ("L12", "What cybersecurity risks does Alphabet describe?", L, "GOOGL", 0, 0, "", "value", "risk_factors", "Item 1C exists in recent filings; Item 1A still carries the risk"),
    ("L13", "What does Micron say about memory pricing cycles?", L, "MU", 0, 0, "", "value", "risk_factors", "the defining risk for this company"),
    ("L14", "How does Meta describe regulatory risk in the European Union?", L, "META", 0, 0, "", "value", "risk_factors", "jurisdiction-specific retrieval"),
    ("L15", "What does NVIDIA say about dependence on third-party foundries?", L, "NVDA", 0, 0, "", "value", "risk_factors", "TSMC dependence without naming it in the question"),
    ("L16", "What explanation did Microsoft give for cloud gross margin changes in 2024?", L, "MSFT", 2024, 2024, "", "value", "mda", "margin commentary at segment level, absent from the tables"),
    ("L17", "How does AMD describe its competition with NVIDIA?", L, "AMD", 0, 0, "", "value", "risk_factors", "a competitor named in the question is also a ticker: must not route to NVDA"),
    ("L18", "What does Amazon say about AWS operating margin in its MD&A?", L, "AMZN", 0, 0, "", "value", "mda", "IN THE TEXT BUT NOT IN THE TABLE: must retrieve, not abstain"),
    ("L19", "What does Palantir say about stock-based compensation in its MD&A?", L, "PLTR", 0, 0, "", "value", "mda", "a metric we store, asked as narrative: qualitative, not quantitative"),
    ("L20", "What risks does Oracle describe about its acquisition strategy?", L, "ORCL", 0, 0, "", "value", "risk_factors", "Cerner-era acquisition risk"),
    ("L21", "How does Alphabet describe risks to its advertising revenue?", L, "GOOGL", 0, 0, "", "value", "risk_factors", "core business risk for this company"),
    ("L22", "What does Broadcom say about integrating VMware?", L, "AVGO", 2023, 2025, "", "value", "any", "a specific acquisition, recent years only"),
    ("L23", "What does Micron say about government subsidies such as the CHIPS Act?", L, "MU", 2022, 2025, "", "value", "any", "policy topic that appears only after 2022"),
    ("L24", "How does NVIDIA describe demand risk for its data centre products?", L, "NVDA", 2024, 2025, "", "value", "risk_factors", "demand-side rather than supply-side risk"),
    ("L25", "What does Meta say about its capital expenditure plans in MD&A?", L, "META", 2024, 2025, "", "value", "mda", "forward-looking statement that IS in the filing"),
    ("L26", "What does Microsoft describe as risks from AI model development?", L, "MSFT", 2023, 2025, "", "value", "risk_factors", "AI-specific risk language, recent filings"),
    ("L27", "Why did Amazon say operating income changed in 2022?", L, "AMZN", 2022, 2022, "", "value", "mda", "the Rivian write-down year; explanation is in MD&A"),
    ("L28", "What does AMD say about supply constraints?", L, "AMD", 0, 0, "", "value", "risk_factors", "same topic as L1 for a different company"),
    ("L29", "How does Palantir describe competition for AI software?", L, "PLTR", 2023, 2025, "", "value", "risk_factors", "recent positioning language"),
    ("L30", "What does Oracle say about data centre capacity constraints?", L, "ORCL", 2024, 2025, "", "value", "any", "topic may sit in either section: section=any"),
    # unsupported
    ("L31", "What does Tesla say about AI chip supply?", U, "", 0, 0, "", "value", "any", "company outside the ten"),
    ("L32", "What did NVIDIA's CEO say on the Q3 2025 earnings call?", U, "NVDA", 2025, 2025, "", "value", "any", "earnings call is not a 10-K; wrong document type"),
    ("L33", "What does Intel say about foundry competition?", U, "", 0, 0, "", "value", "any", "company outside the ten, even though it is a real competitor"),
    ("L34", "Summarise NVIDIA's risk factors from its 2015 annual report.", U, "NVDA", 2015, 2015, "", "value", "risk_factors", "year below the pinned window"),
    ("L35", "What does Meta's proxy statement say about executive compensation?", U, "META", 0, 0, "", "value", "any", "DEF 14A, not a 10-K: wrong filing type"),
    ("L36", "What is management's forecast for 2027 revenue growth?", U, "", 2027, 2027, "", "value", "any", "a forecast no filing contains"),
    ("L37", "What does Apple say about its silicon strategy?", U, "", 0, 0, "", "value", "any", "another out-of-scope company"),
    ("L38", "What did analysts say about Micron's 2024 results?", U, "MU", 2024, 2024, "", "value", "any", "third-party commentary, not in any filing"),
    ("L39", "What does NVIDIA's 2026 10-Q say about quarterly demand?", U, "NVDA", 2026, 2026, "", "value", "any", "10-Q, not 10-K: wrong form"),
    ("L40", "What is Oracle's current share price?", U, "ORCL", 0, 0, "", "value", "any", "market data, not filing content"),
]

# --- Sheet 3: hybrid (70 = 50 answerable + 20 unsupported) -----------------------------
# Pattern: a number AND the narrative that explains it. The cross-check questions (X-)
# are the professor's suggestion 1: is the explanation consistent with the arithmetic?
HYBRID = [
    ("H1", "Did NVIDIA's revenue grow in 2024, and what did management say caused the change?", H, "NVDA", 2023, 2024, "revenue", "percent_change", "mda", "canonical hybrid: both paths, one answer"),
    ("H2", "Did Oracle's capital expenditure grow in 2025, and what did management say was driving it?", H, "ORCL", 2024, 2025, "capex", "percent_change", "mda", "offset -1 company in a hybrid question"),
    ("H3", "How much did Micron's gross margin fall in 2023, and why?", H, "MU", 2022, 2023, "gross_margin", "change", "mda", "percentage POINTS in the number half, cause in the text half"),
    ("H4", "Did Meta's capital expenditure rise in 2025, and what reasons were given?", H, "META", 2024, 2025, "capex", "percent_change", "mda", "AI build-out; number and narrative must agree"),
    ("H5", "How did AMD's data centre business perform in 2024, in revenue and in management's words?", H, "AMD", 2023, 2024, "revenue", "percent_change", "mda", "segment asked of company-level data: the gap must be acknowledged"),
    ("H6", "Did Microsoft's R&D spending grow in 2024, and how does the filing explain it?", H, "MSFT", 2023, 2024, "rnd_expense", "percent_change", "mda", "offset -1 plus narrative"),
    ("H7", "Did Palantir become profitable, and what does management attribute it to?", H, "PLTR", 2022, 2024, "net_income", "trend", "mda", "sign change across a series, explained"),
    ("H8", "How much did Amazon's operating income change in 2022, and what caused it?", H, "AMZN", 2021, 2022, "operating_income", "change", "mda", "a large negative swing with a documented cause"),
    ("X1", "Management said Micron's 2024 results improved - is that consistent with the reported operating margin?", H, "MU", 2023, 2024, "operating_margin", "change", "mda", "CROSS-CHECK: narrative claim against computed change"),
    ("X2", "NVIDIA describes supply constraints in 2023 - did inventory and revenue move consistently with that?", H, "NVDA", 2022, 2023, "inventory", "percent_change", "any", "CROSS-CHECK: two metrics against a stated constraint"),
    ("X3", "Oracle describes heavy AI data centre investment - does its capital expenditure support that claim?", H, "ORCL", 2022, 2025, "capex", "percent_change", "mda", "CROSS-CHECK: qualitative claim, quantitative test"),
    ("X4", "Meta says it is disciplined on costs - is that consistent with its operating margin trend since 2022?", H, "META", 2022, 2025, "operating_margin", "trend", "mda", "CROSS-CHECK: a claim that the numbers could contradict"),
    ("X5", "AMD describes share gains in 2024 - is its revenue growth consistent with that?", H, "AMD", 2023, 2024, "revenue", "percent_change", "mda", "CROSS-CHECK: relative claim, absolute data"),
    ("X6", "Microsoft's 2016 filing reports revenue that differs from today's database value - which is right and why?", H, "MSFT", 2016, 2016, "revenue", "value", "any", "ASC 606 restatement (I-9b): value vs value_as_reported, both correct"),
    ("X7", "AMD's 2017 revenue changed between filings - what accounts for the difference?", H, "AMD", 2017, 2017, "revenue", "value", "any", "restatement provenance; the answer should cite the basis change"),
    ("X8", "Oracle reports no total cost of revenue - how was gross margin computed and is it comparable?", H, "ORCL", 2024, 2024, "gross_margin", "value", "any", "derived metric transparency (D-19)"),
    ("X9", "Amazon's gross margin is not comparable to its peers - why, and what does its cost of sales include?", H, "AMZN", 2024, 2024, "gross_margin", "value", "any", "METRIC_NOTES caveat must reach the answer"),
    ("X10", "Broadcom's net income series changes basis in 2019 - what happened and does it affect growth rates?", H, "AVGO", 2018, 2020, "net_income", "percent_change", "any", "tag switch NetIncomeLoss -> ProfitLoss (I-11)"),
]

# H11-H50: the near-identical pairs, generated per company so the same metric is asked
# four ways. Three must route quantitative with different computations; the fourth is the
# causal version and must route qualitative or hybrid.
PAIR_SPECS = [
    ("NVDA", "revenue", 2023, 2024), ("AMD", "revenue", 2023, 2024),
    ("MU", "gross_margin", 2022, 2023), ("META", "capex", 2023, 2024),
    ("MSFT", "operating_income", 2023, 2024), ("GOOGL", "rnd_expense", 2023, 2024),
    ("ORCL", "capex", 2024, 2025), ("AVGO", "revenue", 2023, 2024),
]
NAMES = {"NVDA": "NVIDIA", "AMD": "AMD", "MU": "Micron", "META": "Meta", "MSFT": "Microsoft",
         "GOOGL": "Alphabet", "AMZN": "Amazon", "ORCL": "Oracle", "AVGO": "Broadcom",
         "PLTR": "Palantir"}
METRIC_WORDS = {"revenue": "revenue", "gross_margin": "gross margin", "capex":
                "capital expenditure", "operating_income": "operating income",
                "rnd_expense": "R&D expense", "cash_from_ops": "cash from operations"}

pair_rows, n = [], 11
for tk, metric, y0, y1 in PAIR_SPECS:
    name, word = NAMES[tk], METRIC_WORDS[metric]
    pair_rows += [
        # Q, not H: these three ask for a number and nothing else. They were all labelled
        # H, which made a correct `quantitative` route score as wrong on 24 rows - the
        # comment above has said "three must route quantitative" the whole time.
        (f"H{n}", f"What was {name}'s {word} in {y1}?", Q, tk, y1, y1, metric, "value", "any",
         f"PAIR {tk}: lookup - the easy member of the quadruple"),
        (f"H{n+1}", f"How much did {name}'s {word} change from {y0} to {y1}?", Q, tk, y0, y1,
         metric, "change", "any", f"PAIR {tk}: absolute change, same words as the lookup"),
        (f"H{n+2}", f"By what percentage did {name}'s {word} change from {y0} to {y1}?", Q, tk,
         y0, y1, metric, "percent_change", "any", f"PAIR {tk}: percentage, not absolute"),
        (f"H{n+3}", f"Why did {name}'s {word} change in {y1}?", H, tk, y0, y1, metric,
         "percent_change", "mda", f"PAIR {tk}: the causal twin - needs the narrative too"),
    ]
    n += 4

HYBRID_UNSUPPORTED = [
    ("H51", "Did Tesla's revenue grow in 2024, and what did management say caused it?", U, "", 2023, 2024, "revenue", "percent_change", "mda", "hybrid-shaped but the company is out of scope"),
    ("H52", "Will NVIDIA's gross margin improve in 2027, and what does management expect?", U, "NVDA", 2027, 2027, "gross_margin", "value", "any", "forecast beyond any filing"),
    ("H53", "How did Intel's R&D compare with AMD's in 2024, and what did each say about it?", U, "AMD", 2024, 2024, "rnd_expense", "value", "any", "one company in scope, one not: must not answer half and hide the rest"),
    ("H54", "Did Amazon's R&D spending grow in 2024, and what did management say?", U, "AMZN", 2023, 2024, "rnd_expense", "percent_change", "mda", "metric genuinely absent for this company (O-12), narrative half may exist"),
    ("H55", "How many employees did Microsoft add in 2024, and why?", U, "MSFT", 2024, 2024, "", "value", "any", "headcount is outside the metric vocabulary"),
    ("H56", "What dividend did Broadcom pay in 2024, and how did management justify it?", U, "AVGO", 2024, 2024, "", "value", "any", "dividends not stored"),
    ("H57", "Did Palantir's revenue grow in 2019, and what did management say?", U, "PLTR", 2018, 2019, "revenue", "percent_change", "mda", "before PLTR's first filing (O-1)"),
    ("H58", "How did NVIDIA's share price react to its 2024 results, and what did the filing say?", U, "NVDA", 2024, 2024, "", "value", "any", "market data is not filing content"),
    ("H59", "Did Google's cloud segment turn profitable, and what does the filing attribute it to?", U, "GOOGL", 2023, 2024, "operating_income", "percent_change", "mda", "segment-level numbers do not exist in companyfacts; narrative does"),
    ("H60", "What was Samsung's capital expenditure in 2024, and what reasons did it give?", U, "", 2024, 2024, "capex", "percent_change", "any", "non-US filer, outside EDGAR scope"),
    ("H61", "How did Micron's memory prices change in 2024, and what did management say?", U, "MU", 2024, 2024, "", "value", "mda", "price per bit is not a stored metric; narrative half exists"),
    ("H62", "Did Oracle's headcount fall in 2025, and what restructuring was announced?", U, "ORCL", 2025, 2025, "", "value", "any", "headcount absent; restructuring narrative may exist"),
    ("H63", "What was Meta's advertising revenue per user in 2024, and how is it explained?", U, "META", 2024, 2024, "", "value", "any", "ARPU is not stored, though Meta reports it in text"),
    ("H64", "Did AMD's gross margin exceed Intel's in 2024, and what explains the gap?", U, "AMD", 2024, 2024, "gross_margin", "value", "any", "comparison needs a company outside the ten"),
    ("H65", "What is Amazon's AWS revenue in 2025, and what growth did management report?", U, "AMZN", 2025, 2025, "revenue", "value", "mda", "segment revenue not in the table; the narrative is"),
    ("H66", "Did NVIDIA pay more tax in 2025, and what rate did it report?", U, "NVDA", 2024, 2025, "", "value", "any", "tax expense is not in the metric vocabulary"),
    ("H67", "How much did Microsoft spend on acquisitions in 2024, and which ones?", U, "MSFT", 2024, 2024, "", "value", "any", "acquisition spend not stored"),
    ("H68", "What was Broadcom's revenue in 2014, and how did management describe the year?", U, "AVGO", 2014, 2014, "revenue", "value", "any", "below the window, and before the predecessor entity we fetch"),
    ("H69", "Did Palantir's customer count grow in 2024, and what did management say?", U, "PLTR", 2024, 2024, "", "value", "mda", "customer count is in the text, not in any table"),
    ("H70", "What will Oracle's cloud revenue be in 2026, and what has management guided?", U, "ORCL", 2026, 2026, "revenue", "value", "any", "calendar 2026 is outside the window; guidance is a forecast"),
]

HYBRID = HYBRID + pair_rows + HYBRID_UNSUPPORTED

"""## 3. Fill the expected values for answerable quantitative rows"""

COLS = ["question_id", "question", "group", "expected_route", "expected_tickers",
        "expected_start_year", "expected_end_year", "expected_metric",
        "expected_computation", "expected_section", "test"]


def to_frame(rows, group):
    df = pd.DataFrame(rows, columns=COLS[:1] + COLS[1:2] + ["expected_route"] + COLS[4:])
    df.insert(2, "group", group)
    df["expected_start_year"] = df["expected_start_year"].replace(0, pd.NA)
    df["expected_end_year"] = df["expected_end_year"].replace(0, pd.NA)
    return df


def expected_value(row):
    """Run the same query the pipeline would, so the label is the database's own answer."""
    if row["expected_route"] == "unsupported" or not row["expected_metric"]:
        return pd.NA, pd.NA
    metric = row["expected_metric"]
    src = conn.execute("SELECT source, unit FROM metrics WHERE metric = ?", (metric,)).fetchone()
    if src is None:
        return pd.NA, pd.NA
    source, unit = src
    tickers = [t for t in str(row["expected_tickers"]).split(",") if t]
    if len(tickers) != 1 or pd.isna(row["expected_start_year"]):
        return pd.NA, unit                      # multi-company or open-ended: label by hand
    y0, y1 = int(row["expected_start_year"]), int(row["expected_end_year"])
    table = "v_ratios" if source == "view" else "financial_facts"
    where = "" if source == "view" else "AND metric = :metric"
    rows = conn.execute(
        f"SELECT calendar_year, {metric if source == 'view' else 'value'} AS v FROM {table} "
        f"WHERE ticker = :tk AND calendar_year BETWEEN :y0 AND :y1 {where} "
        f"ORDER BY calendar_year",
        dict(tk=tickers[0], y0=y0, y1=y1, metric=metric)).fetchall()
    vals = [r[1] for r in rows if r[1] is not None]
    if not vals:
        return pd.NA, unit
    comp = row["expected_computation"]
    if comp == "change":
        return vals[-1] - vals[0], unit
    if comp == "percent_change":
        return (vals[-1] - vals[0]) / abs(vals[0]) * 100 if vals[0] else pd.NA, "%"
    if comp == "average":
        return sum(vals) / len(vals), unit
    if comp == "trend":
        return "; ".join(f"{r[0]}={r[1]:,.4g}" for r in rows if r[1] is not None), unit
    return vals[-1], unit


sheets = {"quant": to_frame(QUANT, "quant"),
          "qualitative": to_frame(QUAL, "qualitative"),
          "hybrid": to_frame(HYBRID, "hybrid")}

for name, df in sheets.items():
    filled = [expected_value(r) for _, r in df.iterrows()]
    df["expected_value"] = [f[0] for f in filled]
    df["expected_unit"] = [f[1] for f in filled]
    for col in ["expected_filings", "gold_quote", "gold_answer", "label_checked"]:
        df[col] = ""
    print(f"{name:12} {len(df):>3} questions | "
          f"{(df.expected_route == 'unsupported').sum():>2} unsupported | "
          f"{df.expected_value.notna().sum():>3} expected values pre-filled")

"""## 4. Write the workbook"""

SCHEMA = pd.DataFrame([
    ("question_id", "stable id, used in every report"),
    ("question", "the question as asked"),
    ("group", "quant | qualitative | hybrid - which sheet it came from"),
    ("expected_route", "quantitative | qualitative | hybrid | unsupported"),
    ("expected_tickers", "comma separated; blank means all ten"),
    ("expected_start_year", "calendar year; blank means the question gives none"),
    ("expected_end_year", "calendar year; blank means the question gives none"),
    ("expected_metric", "metric name from the metrics table; blank where none applies"),
    ("expected_computation", "value | change | percent_change | average | trend"),
    ("expected_section", "risk_factors | mda | any"),
    ("test", "the specific failure this question targets"),
    ("expected_value", "PRE-FILLED from capstone.db where the question has one company and "
                       "a year range; blank where it needs judgement. CONFIRM these."),
    ("expected_unit", "USD | % | ratio | shares - how to read expected_value"),
    ("expected_filings", "YOU: accession numbers that can answer it, comma separated"),
    ("gold_quote", "YOU: paste the passage from data/sections/<file>. Up to 5, separated "
                   "by ||. A script converts these to character spans."),
    ("gold_answer", "YOU: one paragraph, your own answer, used to judge the generated one"),
    ("label_checked", "YOU: initial or date once the row's labels are confirmed"),
], columns=["column", "meaning"])

# The workbook is hand-edited downstream and this script OVERWRITES it. By now it
# carries 48 labelled gold passages, their accession numbers and the answer_correct marks
# from the review pass - none of which this script can regenerate. A rebuild is therefore
# a destructive act and has to be asked for twice.
# --out first: the guard must test the path we are about to write.
for i, a in enumerate(sys.argv):
    if a == "--out" and i + 1 < len(sys.argv):
        OUT_XLSX = sys.argv[i + 1]

if os.path.exists(OUT_XLSX) and "--force" not in sys.argv:
    raise SystemExit(chr(10).join([
        f"REFUSED: {OUT_XLSX} exists and holds labelling this script cannot rebuild.",
        "  a fresh copy elsewhere:  --out eval/evaluation_set_rebuilt.xlsx",
        "  overwrite it anyway   :  --force   (back it up first)",
        "The sheet has also diverged by hand since it was generated: C9 was removed",
        "and the PAIR lookup/change/percent rows trimmed. A rebuild brings them back.",
    ]))
with pd.ExcelWriter(OUT_XLSX, engine="openpyxl") as writer:
    SCHEMA.to_excel(writer, sheet_name="schema", index=False)
    for name, df in sheets.items():
        df.to_excel(writer, sheet_name=name, index=False)
    for name, ws in writer.sheets.items():
        widths = {"A": 14, "B": 70, "C": 12} if name != "schema" else {"A": 22, "B": 95}
        for col, w in widths.items():
            ws.column_dimensions[col].width = w

total = sum(len(df) for df in sheets.values())
print(f"\nWrote {total} questions -> {OUT_XLSX}")
print(f"  unsupported: {sum((df.expected_route == 'unsupported').sum() for df in sheets.values())}")
print(f"  to label by hand: {sum((df.expected_route != 'unsupported').sum() for df in sheets.values())}"
      f" (gold_quote + expected_filings + gold_answer)")
