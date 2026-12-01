# Prompt used to produce this dashboard

Tool: Claude (Anthropic), used as the AI coding agent.

## 1. Assignment brief given to the agent (from the course page)

> Choose one country whose economy you would like to monitor. Use ChatGPT Codex, Claude Code, or another AI coding agent to build a dashboard that helps answer your question and updates automatically as new data become available.
>
> 1. **Select and present your data.** Choose 4–8 relevant indicators that will help you visualize the country's performance. Use reliable primary sources, such as central banks, national statistical agencies, or international organizations. Avoid secondary sources such as social media. For each chart, report the units, data frequency, source, and latest observation date. Specify exchange rate quotation conventions and explain any transformations, such as growth rates or rebasing an index. Choose a sample period that provides enough context to interpret recent developments.
> 2. **Automate and verify the refresh.** Configure the dashboard to retrieve data and update its charts on a regular schedule. Display the date and time of the last successful refresh separately from the latest observation date. Check at least one observation from each series against its original source. Demonstrate a successful refresh using a screenshot or log. A successful refresh need not produce different values if the source has released no new data.
> 3. **Submit your work:** your dashboard, your prompt, and evidence of verification.

## 2. My instructions to the agent

> Using this prompt (Screenshotted), I'd like you to follow China. Use 8 relevant indicators, not just 4, but explain to me why you chose the 8. If some don't make sense, notify me. Make the dashboard a theme of shanghai.
>
> If this is necessary for me to run in github, let me know before you start.

(The agent replied that GitHub was needed for the automatic refresh, proposed the 8 indicators with reasons, and flagged the caveats.)

> ok code this up in github, i already have an account. just get me the app.py file and the other requirements like read.me and such. rename the file instead of app.py to like....China monitoring.py

Later instructions, after deploying the app on Streamlit:

> somethign isnt working when running it via streamlit. Any reason why? ...
> there's an error in the app for goods exports ... here's the error: [screenshot of Run details]
> lets remove that from the actual app. The verification is more on my end. ... can you quickly make a word doc also that does the verification on the side so i don't have to personally do it?
> [Course case packet attached] One other thing for the app, Use this to ensure it follows the guidelines. Ask questions before proceeding if you have any

Answers to the agent's follow-up questions: keep 8 series, as the original brief allows; the question is "How are U.S. tariffs affecting China's exports and growth?"; draft the 500-word memo.

## 3. What the agent did with these instructions (summary)

- Picked 8 indicators: real GDP, CPI, PPI, industrial production, retail sales, exports (USD), the 1-year and 5-year Loan Prime Rate, and the USD/CNY central parity.
- Used official primary sources only: the NBS national database, Customs data published in the NBS database, and the PBOC-authorised CFETS. The Federal Reserve H.10 rate is a fallback for the exchange rate only.
- Wrote `China_monitoring.py` (Python, Plotly) and a GitHub Actions workflow that runs daily and commits the refreshed page to `docs/` for GitHub Pages.
- Hand-checked one official observation per series against the original releases and stored them in `verification_checks.json`. The dashboard compares those values with what it downloads.
- Added the question to the dashboard, explained each indicator in terms of it, marked U.S. tariff events on the charts, and printed each chart's latest value and date (following the packet's Colombia example).
- Moved verification to an automatically generated Word report, and drafted the memo.
- Named the file `China_monitoring.py`, with an underscore instead of a space, because a space in a file name breaks command lines and Python imports.
