# China Economic Monitor · 中国经济监测 (Shanghai edition)

**Question: How are U.S. tariffs affecting China's exports and growth?**

A self-updating dashboard of 8 official indicators for China's economy, styled after the Shanghai skyline at night (Huangpu River navy, Oriental Pearl Tower neon pink, Bund gold).

`China_monitoring.py` downloads the data from official sources, saves every series as a CSV, and writes the dashboard to `docs/index.html`. A GitHub Actions workflow runs the script every day and commits the results. GitHub Pages then publishes `docs/` as a website.

```
China_monitoring.py              <- the whole app (fetch -> cache -> build page)
requirements.txt                 <- Python packages
verification_checks.json         <- hand-checked official values the verification report compares against
.github/workflows/refresh.yml    <- daily schedule (02:17 UTC = 10:17 Shanghai) + manual "Run workflow" button
docs/                            <- created by the first run: index.html, data/*.csv, refresh_log.csv
PROMPT.md                        <- the instructions used to produce the dashboard
VERIFICATION.md                  <- template for your data checks + refresh evidence
```

---

## Setup (about 10 minutes, all in the browser)

1. **Create a repository.** On GitHub, click **New repository**. Give it a name (for example `china-monitor`) and make it **Public**: GitHub Pages is free for public repos. Tick *Add a README* so the repo isn't empty.
2. **Upload the files.** Click **Add file → Upload files** and drag in everything from this folder, *including the `.github` folder*. On a Mac, `.github` is hidden in Finder; press **Cmd + Shift + .** to show it.
   *If the `.github` folder won't upload:* click **Add file → Create new file**, type `.github/workflows/refresh.yml` as the file name (the slashes create the folders), paste in the contents of `refresh.yml`, and commit.
3. **Allow the workflow to save its results.** Go to **Settings → Actions → General → Workflow permissions**, choose **Read and write permissions**, and click **Save**.
4. **Run it once by hand.** Open the **Actions** tab, enable workflows if GitHub asks, then click **Refresh China dashboard → Run workflow**. The first run downloads the full sample from 2016, which takes a few minutes. Later runs only re-pull the last two years.
5. **Turn on the website.** Go to **Settings → Pages → Build and deployment**. Set Source to *Deploy from a branch*, Branch to `main`, and Folder to `/docs`, then click **Save**. After a minute or two the page is live at `https://<your-username>.github.io/<repo-name>/`.

After that the workflow runs every day by itself. You can also press **Run workflow** whenever you like.

### Streamlit

The same file is also a Streamlit app. When Streamlit launches it, it shows the interactive dashboard instead of running as a script:

- **Streamlit Community Cloud:** set the main file to `China_monitoring.py`. Make sure `requirements.txt` and the `.streamlit/` folder (dark Shanghai theme) are in the repo root.
- **On your computer:** `streamlit run China_monitoring.py`

The app shows the data the GitHub Actions job has saved in `docs/data/`. It also re-checks the official sources itself, at most every 6 hours, and a sidebar button lets you trigger that check by hand. If a source can't be reached, the app shows the saved data with a STALE badge, and the sidebar's *Run details* names the error.

### Running it on your own computer (optional)

```bash
pip install -r requirements.txt
python China_monitoring.py            # refresh + rebuild
python China_monitoring.py --full     # re-download everything since 2016
python China_monitoring.py --offline  # rebuild the page from cached CSVs, no downloads
```

---

## How the dashboard answers the question

- **Direct effect:** exports and industrial production.
- **Overall growth:** GDP.
- **Can domestic demand take up the slack?** Retail sales and consumer prices.
- **Export pricing:** producer prices.
- **Currency and policy responses:** the yuan and the Loan Prime Rate.

Gold dotted lines numbered 1–7 on the exports, GDP, industrial production and yuan charts mark U.S. tariff events from 2018 to 2026. The dates come from China Briefing's US-China tariff tracker (last updated 24 Jul 2026), and the full timeline is listed below the charts. Following the course packet's example, each chart also prints its latest value and date in the bottom-right corner.

## The 8 indicators and why they were chosen

The set covers the four standard angles of a macro dashboard: **growth** (1, 4, 5), **prices** (2, 3), **external sector** (6, 8) and **policy** (7).

| # | Indicator | Units / frequency | Source | Why |
|---|---|---|---|---|
| 1 | Real GDP growth | % y/y, quarterly | NBS | The broadest single measure of output; China sets an annual GDP target. |
| 2 | CPI inflation | % y/y, monthly | NBS | Household inflation. Readings near zero point to weak demand and deflation risk. |
| 3 | PPI | % y/y, monthly | NBS | Factory-gate prices: pricing power, commodity pass-through and industrial margins. |
| 4 | Industrial production | % y/y real, monthly | NBS | The supply side; manufacturing is China's largest sector. |
| 5 | Retail sales | % y/y nominal, monthly | NBS | The main monthly read on household consumption. |
| 6 | Goods exports (USD) | % y/y, monthly | Customs (GAC), via the NBS database | External demand and exposure to trade policy. |
| 7 | Loan Prime Rate, 1-year and 5-year | % p.a., monthly fixing | CFETS / NIFC, authorised by the PBOC | The benchmark for new bank loans; the 5-year rate prices mortgages. |
| 8 | USD/CNY central parity | CNY per USD, daily | CFETS, authorised by the PBOC | Currency pressure and capital flows. **A higher number means a weaker yuan.** |

**Sample period:** January 2016 to the latest release. The LPR starts in August 2019, when the reformed LPR began. Ten years gives context for the 2018–19 trade war, COVID-19, the property downturn and the recent low-inflation period.

**Transformations:**
- GDP, CPI and PPI are published by NBS as indices where the same period last year = 100. The script converts them to growth by subtracting 100.
- Everything else is used exactly as published.
- NBS rebased CPI and PPI to 2025 in January 2026. The NBS database splits CPI into 2016-2020, 2021-2025 and 2026- tables, and the script stitches the three together.

## Things that may not make sense (read before presenting)

- **January gap.** NBS and Customs publish industrial production, retail sales and exports for January and February *combined*. January is blank on those charts, and February shows the official Jan–Feb growth rate.
- **Retail sales are nominal.** They are not adjusted for inflation, unlike industrial production and GDP, which are real.
- **The NBS data portal has no documented public API.** The script uses the JSON endpoints behind the NBS website itself, the same approach as the open-source AKShare library. If NBS changes its site, the affected charts keep their last good data and show a red **STALE** badge, and the Actions log records the error.
- **Possible blocking of GitHub's servers.** NBS or CFETS might block requests from GitHub's US-based servers. If the first run shows failures for those series, check the log in the Actions tab. For the exchange rate only, the script automatically switches to the Federal Reserve's H.10 rate (FRED series DEXCHUS), and the chart then names that source instead.
- **Release lag.** NBS updates its database roughly three working days after each press release, so the dashboard may lag a headline by a few days.

## How the refresh is shown

- The page header shows **"Last successful refresh"** (UTC and Shanghai time). This is separate from each chart's **"Latest observation"**, which is the period the data refer to.
- `docs/data/refresh_log.csv` gets one row per series per run: run time, status, latest observation, latest value and source.
- `docs/data/last_run_log.txt` holds the full console output of the most recent run. Each run's log is also kept in the **Actions** tab.
- **Verification report (Word):** every refresh writes `docs/verification_report.docx`, and the Streamlit sidebar has a download button for it. The report compares one hand-checked official value per series (from `verification_checks.json`) with what the dashboard downloaded and marks each one MATCH or MISMATCH. It also lists each series' refresh status and the most recent refresh-log entries. It isn't shown on the dashboard itself.
