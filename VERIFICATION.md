# Evidence of verification

## A. Data checks: one observation per series against its original source

The "Official value" column was taken from the original releases listed below (checked 30 Nov 2026). After your first successful run, fill in "Dashboard value" from the **Verification** table at the bottom of the dashboard, which fills itself in automatically, or from `docs/data/verification_results.json`.

| Series | Period | Official value | Original source (published / last updated) | Dashboard value | Match? |
|---|---|---|---|---|---|
| Real GDP growth | 2026 Q3 | 4.5% y/y | [NBS – Preliminary Accounting Results of GDP for Q3 2026](https://www.stats.gov.cn/english/PressRelease/202610/t20261021_1965671.html) (21 Oct 2026) | | |
| CPI | Oct 2026 | +0.7% y/y | [NBS – Consumer Price Index in October 2026](https://www.stats.gov.cn/english/PressRelease/202611/t20261111_1965808.html) (Chinese original 9 Nov 2026) | | |
| PPI | Oct 2026 | +5.7% y/y | [NBS – Industrial Producer Price Indexes in October 2026](https://www.stats.gov.cn/english/PressRelease/202611/t20261111_1965806.html) (Chinese original 9 Nov 2026) | | |
| Industrial production | Oct 2026 | +4.8% y/y | [NBS – Industrial Production Operation in October 2026](https://www.stats.gov.cn/english/PressRelease/202611/t20261117_1965883.html) (17 Nov 2026) | | |
| Retail sales | Oct 2026 | +0.4% y/y | [NBS – National Economy … in October](https://www.stats.gov.cn/english/PressRelease/202611/t20261116_1965843.html) (16 Nov 2026) | | |
| Exports (USD) | Oct 2026 | +35.2% y/y | GAC data release of 10 Nov 2026, as reported by [SCMP](https://www.scmp.com/economy/economic-indicators/article/3373871/chinas-imports-outpace-exports-october-beijing-seeks-address-imbalance). **The GAC page itself could not be retrieved; confirm at http://english.customs.gov.cn/ before submitting.** | | |
| 1-year LPR | 20 Nov 2026 | 3.00% | [CFETS/NIFC LPR history](https://www.chinamoney.com.cn/english/bmklpr/) (retrieved 30 Nov 2026) | | |
| 5-year LPR | 20 Nov 2026 | 3.50% | [CFETS/NIFC LPR history](https://www.chinamoney.com.cn/english/bmklpr/) (retrieved 30 Nov 2026) | | |
| USD/CNY central parity | 30 Nov 2026 | 6.7080 | [CFETS central parity history](https://www.chinamoney.com.cn/english/bmkcpr/) (retrieved 30 Nov 2026) | | |

## B. Successful refresh

Add these after the workflow has run:

1. A screenshot of the **Actions** tab showing a green ✓ "Refresh China dashboard" run, including its date and time.
2. A screenshot of the dashboard header showing **Last successful refresh: …**, next to a chart's **Latest observation** date.
3. The log: `docs/data/last_run_log.txt` (console output) and `docs/data/refresh_log.csv` (one row per series per run). Run the workflow twice to show that a second refresh succeeds even when the values don't change.
