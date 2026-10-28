# Per-share facts where `value` differs from `value_as_reported`

Generated 2026-10-27 from `data/capstone.db` and the cached `companyfacts` pools.
The last column asks: does any 10-K ever filed report `value` for this concept and
period end? See NOTES I-27 - the answer is decided entirely by `split_factor`.

## `diluted_shares`

| ticker | calendar | fiscal | as reported | database `value` | split | restated | printed in |
|---|---|---|---|---|---|---|---|
| AMD | 2017 | 2017 | 1,039,000,000 | 952,000,000 | 1 | yes | `0000002488-19-000011` (2019-02-08) |
| AMZN | 2016 | 2016 | 484,000,000 | 9,680,000,000 | 20 | no | **printed nowhere** |
| AMZN | 2017 | 2017 | 493,000,000 | 9,860,000,000 | 20 | no | **printed nowhere** |
| AMZN | 2018 | 2018 | 500,000,000 | 10,000,000,000 | 20 | no | **printed nowhere** |
| AMZN | 2019 | 2019 | 504,000,000 | 10,080,000,000 | 20 | no | **printed nowhere** |
| AMZN | 2020 | 2020 | 510,000,000 | 10,198,000,000 | 1 | yes | `0001018724-23-000004` (2023-02-03) |
| AMZN | 2021 | 2021 | 515,000,000 | 10,296,000,000 | 1 | yes | `0001018724-23-000004` (2023-02-03) |
| AVGO | 2016 | 2016 | 383,000,000 | 3,830,000,000 | 10 | no | **printed nowhere** |
| AVGO | 2017 | 2017 | 421,000,000 | 4,210,000,000 | 10 | no | **printed nowhere** |
| AVGO | 2018 | 2018 | 431,000,000 | 4,310,000,000 | 10 | no | **printed nowhere** |
| AVGO | 2019 | 2019 | 419,000,000 | 4,190,000,000 | 10 | no | **printed nowhere** |
| AVGO | 2020 | 2020 | 421,000,000 | 4,210,000,000 | 10 | no | **printed nowhere** |
| AVGO | 2021 | 2021 | 429,000,000 | 4,290,000,000 | 10 | no | **printed nowhere** |
| AVGO | 2022 | 2022 | 423,000,000 | 4,232,000,000 | 1 | yes | `0001730168-24-000139` (2024-12-20) |
| AVGO | 2023 | 2023 | 427,000,000 | 4,272,000,000 | 1 | yes | `0001730168-24-000139` (2024-12-20) |
| NVDA | 2016 | 2017 | 649,000,000 | 25,960,000,000 | 40 | no | **printed nowhere** |
| NVDA | 2017 | 2018 | 632,000,000 | 25,280,000,000 | 40 | no | **printed nowhere** |
| NVDA | 2018 | 2019 | 625,000,000 | 25,000,000,000 | 40 | no | **printed nowhere** |
| NVDA | 2019 | 2020 | 618,000,000 | 24,720,000,000 | 10 | yes | **printed nowhere** |
| NVDA | 2020 | 2021 | 628,000,000 | 25,100,000,000 | 10 | yes | **printed nowhere** |
| NVDA | 2021 | 2022 | 2,535,000,000 | 25,350,000,000 | 10 | no | **printed nowhere** |
| NVDA | 2022 | 2023 | 2,507,000,000 | 25,070,000,000 | 1 | yes | `0001045810-25-000023` (2025-02-26) |
| NVDA | 2023 | 2024 | 2,494,000,000 | 24,940,000,000 | 1 | yes | `0001045810-25-000023` (2025-02-26) |

## `eps_diluted`

| ticker | calendar | fiscal | as reported | database `value` | split | restated | printed in |
|---|---|---|---|---|---|---|---|
| AMD | 2017 | 2017 | 0.04 | -0.03 | 1 | yes | `0000002488-19-000011` (2019-02-08) |
| AMZN | 2016 | 2016 | 4.9 | 0.245 | 20 | no | **printed nowhere** |
| AMZN | 2017 | 2017 | 6.15 | 0.3075 | 20 | no | **printed nowhere** |
| AMZN | 2018 | 2018 | 20.14 | 1.007 | 20 | no | **printed nowhere** |
| AMZN | 2019 | 2019 | 23.01 | 1.151 | 20 | no | **printed nowhere** |
| AMZN | 2020 | 2020 | 41.83 | 2.09 | 1 | yes | `0001018724-23-000004` (2023-02-03) |
| AMZN | 2021 | 2021 | 64.81 | 3.24 | 1 | yes | `0001018724-23-000004` (2023-02-03) |
| AVGO | 2016 | 2016 | -4.86 | -0.486 | 10 | no | **printed nowhere** |
| AVGO | 2017 | 2017 | 4.02 | 0.402 | 10 | no | **printed nowhere** |
| AVGO | 2018 | 2018 | 28.44 | 2.844 | 10 | no | **printed nowhere** |
| AVGO | 2019 | 2019 | 6.43 | 0.643 | 10 | no | **printed nowhere** |
| AVGO | 2020 | 2020 | 6.33 | 0.633 | 10 | no | **printed nowhere** |
| AVGO | 2021 | 2021 | 15 | 1.5 | 10 | no | **printed nowhere** |
| AVGO | 2022 | 2022 | 26.53 | 2.65 | 1 | yes | `0001730168-24-000139` (2024-12-20) |
| AVGO | 2023 | 2023 | 32.98 | 3.3 | 1 | yes | `0001730168-24-000139` (2024-12-20) |
| GOOGL | 2018 | 2018 | 43.7 | 2.185 | 20 | no | **printed nowhere** |
| GOOGL | 2019 | 2019 | 49.16 | 2.458 | 20 | no | **printed nowhere** |
| GOOGL | 2020 | 2020 | 58.61 | 2.93 | 1 | yes | `0001652044-23-000016` (2023-02-03) |
| GOOGL | 2021 | 2021 | 112.2 | 5.61 | 1 | yes | `0001652044-23-000016` (2023-02-03) |
| MSFT | 2016 | 2017 | 2.71 | 3.25 | 1 | yes | `0001564590-18-019062` (2018-08-03) |
| NVDA | 2016 | 2017 | 2.57 | 0.06425 | 40 | no | **printed nowhere** |
| NVDA | 2017 | 2018 | 4.82 | 0.1205 | 40 | no | **printed nowhere** |
| NVDA | 2018 | 2019 | 6.63 | 0.1658 | 40 | no | **printed nowhere** |
| NVDA | 2019 | 2020 | 4.52 | 0.113 | 10 | yes | **printed nowhere** |
| NVDA | 2020 | 2021 | 6.9 | 0.173 | 10 | yes | **printed nowhere** |
| NVDA | 2021 | 2022 | 3.85 | 0.385 | 10 | no | **printed nowhere** |
| NVDA | 2022 | 2023 | 1.74 | 0.17 | 1 | yes | `0001045810-25-000023` (2025-02-26) |
| NVDA | 2023 | 2024 | 11.93 | 1.19 | 1 | yes | `0001045810-25-000023` (2025-02-26) |
| ORCL | 2016 | 2017 | 2.21 | 2.24 | 1 | yes | `0001564590-19-023119` (2019-06-21) |
| ORCL | 2017 | 2018 | 0.9 | 0.85 | 1 | yes | `0001564590-19-023119` (2019-06-21) |

