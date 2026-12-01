#!/usr/bin/env python3
"""
China Economic Monitor - Shanghai edition  (中国经济监测 · 上海版)
=====================================================================

Fetches 8 macro indicators for China from official sources, keeps a local
cache of every series, and rebuilds a static HTML dashboard (docs/index.html)
that GitHub Pages serves.  A GitHub Actions workflow runs this script on a
schedule, so the dashboard refreshes itself whenever the sources publish.

Sources
-------
* National Bureau of Statistics of China (NBS) national database
  https://data.stats.gov.cn  - GDP, CPI, PPI, industrial production,
  retail sales, exports (exports are compiled by China Customs and published
  in the NBS database).
* China Foreign Exchange Trade System / National Interbank Funding Center
  (CFETS), the publisher authorised by the People's Bank of China (PBOC)
  https://www.chinamoney.com.cn  - Loan Prime Rate, USD/CNY central parity.
* Fallback for the exchange rate only (used if CFETS cannot be reached and no
  cached CFETS data exist): Federal Reserve Board H.10 via FRED (DEXCHUS).

Usage
-----
    python China_monitoring.py            # incremental refresh + rebuild
    python China_monitoring.py --full     # re-download the whole sample
    python China_monitoring.py --offline  # rebuild HTML from cache only

The NBS endpoints used here are the JSON endpoints behind the NBS data
portal's own web page (the same approach as the open-source AKShare
library).  They are not a documented public API, so NBS can change them;
if that happens the script keeps showing the last good data, marks the
chart "STALE", and logs the error.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go

try:  # curl_cffi impersonates a real browser's TLS fingerprint (NBS needs it)
    from curl_cffi import requests as http_lib

    def new_session():
        return http_lib.Session(impersonate="chrome")
except ImportError:  # pragma: no cover - plain requests as a fallback
    import requests as http_lib

    def new_session():
        return http_lib.Session()


# --------------------------------------------------------------------------
# Paths & settings
# --------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
DATA = DOCS / "data"                     # cache lives inside docs/ so the CSVs are downloadable
META_FILE = DATA / "meta.json"
LOG_FILE = DATA / "refresh_log.csv"
CHECKS_FILE = ROOT / "verification_checks.json"

SAMPLE_START = dt.date(2016, 1, 1)       # ~10 years: trade war, COVID, property slump, deflation
INCREMENTAL_YEARS = 2                    # on normal runs re-pull the last 2 years (captures revisions)
TIMEOUT = 30
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36")
SHANGHAI = ZoneInfo("Asia/Shanghai")


def log(msg: str) -> None:
    print(f"[{dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M:%S}Z] {msg}", flush=True)


def with_retries(fn, *args, attempts: int = 3, pause: float = 2.0, **kwargs):
    last = None
    for i in range(attempts):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            last = exc
            log(f"  attempt {i + 1}/{attempts} failed: {exc}")
            time.sleep(pause * (i + 1))
    raise last


# --------------------------------------------------------------------------
# NBS client (data.stats.gov.cn, new portal launched 2026)
# --------------------------------------------------------------------------
class NBS:
    BASE = "https://data.stats.gov.cn/dg/website/publicrelease/web/external"
    PAGE = "https://data.stats.gov.cn/dg/website/page.html#/pc/national/monthData"
    # Root catalog ids (resolved live; these are the values seen on 2026-11-30)
    ROOT_FALLBACK = {1: "fc982599aa684be7969d7b90b1bd0e84",   # 月度数据 monthly
                     2: "a94b8b7365a94874968cabbe392cf679"}   # 季度数据 quarterly

    def __init__(self):
        self.s = new_session()
        self.headers = {
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://data.stats.gov.cn",
            "Referer": self.PAGE,
            "User-Agent": UA,
        }
        self._roots: dict[int, str] = {}
        self._warm = False

    def _warmup(self):
        if not self._warm:
            try:
                self.s.get(self.PAGE, headers=self.headers, timeout=TIMEOUT)
            except Exception as exc:  # noqa: BLE001
                log(f"  NBS warm-up request failed (continuing): {exc}")
            self._warm = True

    @staticmethod
    def _norm(text: str) -> str:
        return re.sub(r"\s+", "", text or "")

    @staticmethod
    def _payload(js):
        if isinstance(js, dict):
            return js.get("data", js)
        return js

    @staticmethod
    def _json(r):
        """Parse JSON, or raise an error that says what NBS actually sent back."""
        try:
            return r.json()
        except ValueError:
            body = " ".join((r.text or "").split())
            raise RuntimeError(f"NBS returned non-JSON (HTTP {r.status_code}, {len(body)} bytes"
                               f"{': ' + body[:120] if body else ', empty body'}) - "
                               "usually rate limiting or no data for that period") from None

    def reset(self):
        """Start a fresh browser-like session (helps after the site starts refusing requests)."""
        self.s = new_session()
        self._warm = False

    def tree(self, pid: str, code: int) -> list[dict]:
        self._warmup()
        r = self.s.get(f"{self.BASE}/new/queryIndexTreeAsync",
                       params={"pid": pid, "code": code}, headers=self.headers, timeout=TIMEOUT)
        r.raise_for_status()
        data = self._payload(self._json(r))
        return data if isinstance(data, list) else []

    def root(self, code: int) -> str:
        if code not in self._roots:
            try:
                nodes = self.tree("", code)
                self._roots[code] = nodes[0]["_id"]
            except Exception as exc:  # noqa: BLE001
                log(f"  could not resolve NBS root {code} ({exc}); using known id")
                self._roots[code] = self.ROOT_FALLBACK[code]
        return self._roots[code]

    def resolve_path(self, code: int, path: list[str]) -> str:
        """Walk the catalog by (Chinese) node names - fallback if a catalog id changed."""
        node = self.root(code)
        for name in path:
            kids = self.tree(node, code)
            match = [k for k in kids if self._norm(k.get("name", "")) == self._norm(name)]
            if not match:
                raise ValueError(f"NBS catalog node not found: {name}")
            node = match[0]["_id"]
        return node

    def indicators(self, cid: str) -> list[dict]:
        self._warmup()
        r = self.s.get(f"{self.BASE}/new/queryIndicatorsByCid",
                       params={"cid": cid, "dt": "", "name": ""}, headers=self.headers, timeout=TIMEOUT)
        r.raise_for_status()
        data = self._payload(self._json(r))
        if isinstance(data, dict):
            data = data.get("list", [])
        return data or []

    def find_indicator(self, cid: str, showname: str) -> str:
        target = self._norm(showname)
        for item in self.indicators(cid):
            if self._norm(item.get("i_showname", "")) == target:
                return item["_id"]
        raise ValueError(f"NBS indicator not found in catalog {cid}: {showname}")

    def es_data(self, cid: str, code: int, indicator_id: str, dts: list[str]) -> list[dict]:
        self._warmup()
        payload = {
            "cid": cid,
            "indicatorIds": [indicator_id],
            "daCatalogId": "",
            "das": [{"text": "全国", "value": "000000000000"}],   # national total
            "showType": "1",
            "rootId": self.root(code),
            "dts": dts,
        }
        r = self.s.post(f"{self.BASE}/stream/esData", json=payload, headers=self.headers, timeout=TIMEOUT)
        r.raise_for_status()
        data = self._payload(self._json(r))
        return data if isinstance(data, list) else []


CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4}


def parse_period(text: str, freq: str) -> dt.date | None:
    """Turn an NBS period label into the first day of that month / quarter."""
    t = re.sub(r"\s+", "", str(text or "")).upper()
    if freq == "Q":
        m = (re.search(r"(\d{4})0?([1-4])SS", t) or re.search(r"(\d{4})Q([1-4])", t)
             or re.search(r"(\d{4})年?第?([1-4一二三四])季", t))
        if m:
            q = m.group(2)
            q = CN_NUM.get(q, None) or int(q)
            return dt.date(int(m.group(1)), 3 * (q - 1) + 1, 1)
        return None
    m = (re.search(r"(\d{4})(\d{2})MM", t) or re.search(r"(\d{4})年(\d{1,2})月", t)
         or re.search(r"(\d{4})-(\d{1,2})", t))
    if m:
        return dt.date(int(m.group(1)), int(m.group(2)), 1)
    return None


def _value_for(item_values: list[dict], indicator_id: str):
    """Pick the value belonging to our indicator out of an esData period item."""
    if not item_values:
        return None
    chosen = None
    for v in item_values:
        ids = {str(v.get(k)) for k in ("_id", "id", "indicatorId", "i_id", "indicator_id") if v.get(k)}
        if indicator_id in ids:
            chosen = v
            break
    if chosen is None:
        chosen = item_values[0]          # we only ask for one indicator per request
    raw = chosen.get("value")
    if raw in (None, "", "--", "-"):
        return None
    try:
        return float(str(raw).replace(",", ""))
    except ValueError:
        return None


NBS_PAUSE = 0.8          # seconds between NBS requests (be polite; avoids rate limiting)
CHUNK_FAILURES: list[str] = []   # year-chunks that could not be downloaded in the current series


def nbs_series(nbs: NBS, code: int, cid: str, indicator_id: str, showname: str,
               path: list[str], start: dt.date, end: dt.date) -> pd.Series:
    """Download one NBS indicator between start and end, one calendar year per request."""
    freq = "Q" if code == 2 else "M"
    # Make sure the catalog / indicator ids are still valid; fall back to name lookup.
    # If the check itself fails (network / rate limit), just use the known ids.
    try:
        inds = nbs.indicators(cid)
    except Exception as exc:  # noqa: BLE001
        log(f"  catalog check skipped ({exc}); using known ids")
        inds = None
    if inds is not None and indicator_id not in [i.get("_id") for i in inds]:
        log(f"  indicator id {indicator_id} not in catalog; looking up by name")
        try:
            indicator_id = nbs.find_indicator(cid, showname)
        except Exception:  # noqa: BLE001
            log(f"  not found by name either; resolving catalog by path {path}")
            cid = nbs.resolve_path(code, path)
            indicator_id = nbs.find_indicator(cid, showname)

    out: dict[dt.date, float] = {}
    consecutive_fail = 0
    for year in range(start.year, end.year + 1):
        if freq == "M":
            m0 = start.month if year == start.year else 1
            m1 = end.month if year == end.year else 12
            dts = [f"{year}{m0:02d}MM-{year}{m1:02d}MM"]
        else:
            q0 = (start.month - 1) // 3 + 1 if year == start.year else 1
            q1 = (end.month - 1) // 3 + 1 if year == end.year else 4
            dts = [f"{year}0{q0}SS-{year}0{q1}SS"]
        items, last_err = None, None
        for attempt in range(3):
            try:
                items = nbs.es_data(cid, code, indicator_id, dts)
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                wait = NBS_PAUSE * 5 * (attempt + 1)
                log(f"  {dts[0]} attempt {attempt + 1}/3 failed: {exc}; new session, waiting {wait:.0f}s")
                nbs.reset()
                time.sleep(wait)
        if items is None:                       # skip this year, keep the rest of the series
            CHUNK_FAILURES.append(f"{dts[0]}: {last_err}")
            consecutive_fail += 1
            if consecutive_fail >= 2 and not out:   # nothing has worked: source is refusing, don't hang
                CHUNK_FAILURES.append(f"stopped after 2 consecutive failed periods (years {year + 1}-{end.year} not tried)")
                break
            continue
        consecutive_fail = 0
        for it in items:
            d = parse_period(it.get("name") or it.get("code") or it.get("dt"), freq)
            if d is None:
                d = parse_period(it.get("code") or "", freq)
            val = _value_for(it.get("values") or [], indicator_id)
            if d is not None and val is not None:
                out[d] = val
        time.sleep(NBS_PAUSE)
    if not out:
        raise RuntimeError("no observations returned. First failure: "
                           + (CHUNK_FAILURES[0] if CHUNK_FAILURES else "empty response"))
    return pd.Series(out, dtype="float64").sort_index()


def last_complete_month(today: dt.date) -> dt.date:
    first = today.replace(day=1)
    prev = first - dt.timedelta(days=1)
    return prev.replace(day=1)


def last_complete_quarter(today: dt.date) -> dt.date:
    q = (today.month - 1) // 3          # 0-based current quarter
    y, q = (today.year, q - 1) if q > 0 else (today.year - 1, 3)
    return dt.date(y, 3 * q + 1, 1)


# --------------------------------------------------------------------------
# NBS series definitions (catalog ids / indicator ids captured 2026-11-30)
# --------------------------------------------------------------------------
CPI_ERAS = [  # NBS splits CPI tables by base period; stitch the eras together
    # (first year, last year, catalog id, headline indicator id, catalog name)
    (2016, 2020, "9d4eec43537742a7ab5d63db97fa2f51", "e5c318ffdbbc4d38898e52b52267eb25",
     "全国居民消费价格分类指数(上年同月=100)(2016-2020)"),
    (2021, 2025, "809d2522b0fe4be89142650341b19083", "4ae9047687934a6390984c21d6ddab96",
     "全国居民消费价格分类指数(上年同月=100)(2021-2025)"),
    (2026, 2100, "5c7452825c7c4dcba391db5ca7f335c5", "53180dfb9c14411ba4b762307c85920c",
     "全国居民消费价格分类指数(上年同月=100)(2026-)"),
]
CPI_PARENT = ["价格指数", "居民消费价格分类指数(上年同月=100)"]


def fetch_cpi(nbs: NBS, start: dt.date, end: dt.date) -> pd.Series:
    parts = []
    for y0, y1, cid, iid, cname in CPI_ERAS:
        a = max(start, dt.date(y0, 1, 1))
        b = min(end, dt.date(y1, 12, 1))
        if a > b:
            continue
        parts.append(nbs_series(nbs, 1, cid, iid, "居民消费价格指数(上年同月=100)",
                                CPI_PARENT + [cname], a, b))
    s = pd.concat(parts).sort_index() if parts else pd.Series(dtype="float64")
    return (s - 100.0).round(2)          # index (same month last year = 100) -> % y/y


def fetch_ppi(nbs, start, end):
    s = nbs_series(nbs, 1, "60e8b361f11c4a878c652a6487a25561", "150633e52b9a470a9a9fd1b296dd6c5b",
                   "工业生产者出厂价格指数(上年同月=100)",
                   ["价格指数", "工业生产者出厂价格分类指数", "工业生产者出厂价格指数(上年同月=100)"],
                   start, end)
    return (s - 100.0).round(2)


def fetch_gdp(nbs, start, end):
    s = nbs_series(nbs, 2, "f9b694c9b79e4ce5958bc88c6410fa67", "170e7f00f8c24ede863c0526b42ae81f",
                   "国内生产总值指数(上年同期=100)当季值",
                   ["国民经济核算", "国内生产总值指数"], start, end)
    return (s - 100.0).round(2)


def _current_with_janfeb(nbs, cid, cur_id, cur_name, cum_id, cum_name, path, start, end):
    """Monthly y/y growth; NBS publishes January+February together, so where the
    February single-month value is blank we use the official Jan-Feb cumulative
    growth for February (January stays blank)."""
    cur = nbs_series(nbs, 1, cid, cur_id, cur_name, path, start, end)
    cum = nbs_series(nbs, 1, cid, cum_id, cum_name, path, start, end)
    for d, v in cum.items():
        if d.month == 2 and (d not in cur.index or pd.isna(cur.get(d))):
            cur.loc[d] = v
    return cur.sort_index()


def fetch_ip(nbs, start, end):
    return _current_with_janfeb(
        nbs, "3f2e14f0542348ed9fe02476eca3450b",
        "ef1b1765960d45a29b4d7c4ca91be916", "规上工业增加值同比增长(%)",
        "21e7072e9f384209aedb56e69a18216e", "规上工业增加值累计增长(%)",
        ["工业", "规上工业增加值增长速度"], start, end)


def fetch_retail(nbs, start, end):
    return _current_with_janfeb(
        nbs, "d0cb882c7f27443ab6b3ef9421901961",
        "aaac57d54d2e465d91bc9f3ea1a8618e", "社会消费品零售总额同比增长(%)",
        "e3ca151b53d347b78d1e179e5ebf1d33", "社会消费品零售总额累计增长(%)",
        ["国内贸易", "社会消费品零售总额"], start, end)


def fetch_exports(nbs, start, end):
    return _current_with_janfeb(
        nbs, "7e11b47c828d4e4e925f1c5a98305558",
        "788f44b0f310403fbd308b77d6f83890", "出口总值同比增长(%)",
        "d857d76d08af4f3b92b24fa29e0ca177", "出口总值累计增长(%)",
        ["对外经济", "货物进出口总额"], start, end)


# --------------------------------------------------------------------------
# CFETS / chinamoney.com.cn (PBOC-authorised publisher)
# --------------------------------------------------------------------------
CFETS_HEADERS = {"User-Agent": UA, "Accept": "application/json, text/plain, */*",
                 "Referer": "https://www.chinamoney.com.cn/"}


def _cfets_get(session, url, params):
    r = session.get(url, params=params, headers=CFETS_HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    js = r.json()
    code = str((js.get("head") or {}).get("rep_code", "200"))
    if code != "200":
        raise RuntimeError(f"CFETS returned rep_code {code}")
    return js


def fetch_lpr(start: dt.date, end: dt.date) -> pd.DataFrame:
    """1-year and 5-year LPR. CFETS only allows <= 1-year query windows."""
    start = max(start, dt.date(2019, 8, 20))          # LPR reform start
    s = new_session()
    url = "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-currency/LprHis"
    rows = {}
    a = start
    while a <= end:
        b = min(a + dt.timedelta(days=360), end)
        js = with_retries(_cfets_get, s, url, {"lang": "CN", "strStartDate": a.isoformat(),
                                                "strEndDate": b.isoformat()})
        for rec in js.get("records") or []:
            d = dt.date.fromisoformat(rec["showDateCN"])
            rows[d] = {"lpr_1y": float(rec["1Y"]), "lpr_5y": float(rec["5Y"])}
        a = b + dt.timedelta(days=1)
        time.sleep(0.3)
    return pd.DataFrame.from_dict(rows, orient="index").sort_index()


def fetch_cny_cfets(start: dt.date, end: dt.date) -> pd.Series:
    """USD/CNY central parity rate (CNY per 1 USD), published 9:15 Beijing time."""
    s = new_session()
    url = "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-ccpr/CcprHisNew"
    out = {}
    a = start
    while a <= end:
        b = min(a + dt.timedelta(days=89), end)
        page, pages = 1, 1
        while page <= pages:
            js = with_retries(_cfets_get, s, url, {"startDate": a.isoformat(), "endDate": b.isoformat(),
                                                    "currency": "USD/CNY", "pageNum": page, "pageSize": 50})
            data = js.get("data") or {}
            pages = int(data.get("pageTotal") or 1)
            for rec in js.get("records") or []:
                vals = rec.get("values") or []
                if vals and vals[0] not in ("", None):
                    out[dt.date.fromisoformat(rec["date"])] = float(vals[0])
            page += 1
            time.sleep(0.3)
        a = b + dt.timedelta(days=1)
    return pd.Series(out, dtype="float64").sort_index()


def fetch_cny_fred(start: dt.date, end: dt.date) -> pd.Series:
    """Fallback: Federal Reserve Board H.10 noon buying rate in New York, via FRED."""
    s = new_session()
    r = s.get("https://fred.stlouisfed.org/graph/fredgraph.csv",
              params={"id": "DEXCHUS", "cosd": start.isoformat()}, headers={"User-Agent": UA}, timeout=TIMEOUT)
    r.raise_for_status()
    from io import StringIO
    df = pd.read_csv(StringIO(r.text))
    df.columns = ["date", "value"]
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df.dropna()
    return pd.Series(df["value"].values, index=[dt.date.fromisoformat(x) for x in df["date"]]).sort_index()


# --------------------------------------------------------------------------
# Indicator metadata  (what the dashboard prints under each chart)
# --------------------------------------------------------------------------
QUESTION = "How are U.S. tariffs affecting China's exports and growth?"
QUESTION_ZH = "美国关税如何影响中国的出口与增长？"
TARIFF_SOURCE = ("China Briefing (Dezan Shira & Associates), US-China tariff tracker, last updated 24 Jul 2026",
                 "https://www.china-briefing.com/news/us-china-tariff-rates-2025/")
TARIFF_EVENTS = [   # (date, short label, description) - dates from TARIFF_SOURCE
    ("2018-07-06", "Trade war begins", "US Section 301 tariffs (25%) on the first US$34bn of Chinese goods take effect; China retaliates."),
    ("2020-02-14", "Phase One cuts", "Phase One deal: US List 4A tariff cut to 7.5%; China halves tariffs on 1,717 US goods."),
    ("2025-04-02", "'Liberation Day'", "34% reciprocal tariff announced; escalation on 8–12 Apr takes the total US rate to 145%."),
    ("2025-05-14", "Geneva truce", "Reciprocal rate cut to 10% for 90 days after the 12 May Geneva talks."),
    ("2025-11-10", "Busan deal", "Fentanyl tariff cut from 20% to 10%; reciprocal 10% rate extended to 10 Nov 2026."),
    ("2026-02-20", "IEEPA ruling", "US Supreme Court strikes down the IEEPA tariffs; a temporary Section 122 tariff follows on 24 Feb."),
    ("2026-07-24", "Forced-labour tariff", "12.5% Section 301 forced-labour tariff takes effect, replacing the expiring Section 122 tariff."),
]
MARKER_SERIES = {"exports", "gdp", "ip", "cny"}     # charts that show the tariff markers

NBS_DB = "https://data.stats.gov.cn/dg/website/page.html"
NBS_RELEASES = "https://www.stats.gov.cn/english/PressRelease/"
CFETS_LPR = "https://www.chinamoney.com.cn/english/bmklpr/"
CFETS_CCPR = "https://www.chinamoney.com.cn/english/bmkcpr/"

SERIES = {
    "gdp": dict(
        zh="国内生产总值 · 实际同比", en="Real GDP growth",
        units="% change on same quarter of previous year (real, constant prices)",
        freq="Quarterly", kind="bar", fmt="{:.1f}%",
        source="National Bureau of Statistics of China (NBS)", source_url=NBS_DB,
        release_url=NBS_RELEASES,
        transform="NBS publishes a GDP index (same quarter last year = 100). Growth = index − 100.",
        why="Growth side of the question: shows whether tariff shocks show up in total output (official 2026 target: 4.5–5%)."),
    "cpi": dict(
        zh="居民消费价格指数 · 同比", en="Consumer price inflation (CPI)",
        units="% change on same month of previous year",
        freq="Monthly", kind="line", fmt="{:.1f}%",
        source="National Bureau of Statistics of China (NBS)", source_url=NBS_DB, release_url=NBS_RELEASES,
        transform="NBS index (same month last year = 100) minus 100. NBS tables are split by base "
                  "period (2016-2020, 2021-2025, 2026-); the three are stitched end to end. NBS rebased "
                  "CPI to 2025 in January 2026.",
        why="Domestic-demand check: very low consumer inflation signals weak home demand, i.e. growth leaning on exports."),
    "ppi": dict(
        zh="工业生产者出厂价格指数 · 同比", en="Producer prices (PPI)",
        units="% change on same month of previous year",
        freq="Monthly", kind="line", fmt="{:.1f}%",
        source="National Bureau of Statistics of China (NBS)", source_url=NBS_DB, release_url=NBS_RELEASES,
        transform="NBS index (same month last year = 100) minus 100. NBS rebased PPI to 2025 in January 2026.",
        why="Export pricing: factory-gate prices show whether exporters are cutting or raising prices as tariffs change."),
    "ip": dict(
        zh="规模以上工业增加值 · 同比", en="Industrial production",
        units="% change on same month of previous year (real value added, enterprises above designated size)",
        freq="Monthly", kind="line", fmt="{:.1f}%",
        source="National Bureau of Statistics of China (NBS)", source_url=NBS_DB, release_url=NBS_RELEASES,
        transform="As published (real growth). NBS reports January and February together: January is blank "
                  "and February shows the official Jan-Feb cumulative growth.",
        why="Factory output is where export demand and tariff shocks hit first."),
    "retail": dict(
        zh="社会消费品零售总额 · 同比", en="Retail sales",
        units="% change on same month of previous year (nominal)",
        freq="Monthly", kind="line", fmt="{:.1f}%",
        source="National Bureau of Statistics of China (NBS)", source_url=NBS_DB, release_url=NBS_RELEASES,
        transform="As published (nominal growth, not price-adjusted). January blank; February = Jan-Feb "
                  "cumulative growth.",
        why="Domestic-demand check: if exports slow under tariffs, can consumers take up the slack?"),
    "exports": dict(
        zh="出口总值（美元）· 同比", en="Goods exports (USD)",
        units="% change on same month of previous year, in US-dollar terms",
        freq="Monthly", kind="line", fmt="{:.1f}%",
        source="General Administration of Customs (GAC), as published in the NBS database",
        source_url=NBS_DB, release_url="http://english.customs.gov.cn/",
        transform="As published. January blank; February = Jan-Feb cumulative growth.",
        why="The core of the question: the direct read on how exports respond to each tariff change."),
    "lpr": dict(
        zh="贷款市场报价利率 (LPR)", en="Loan Prime Rate (policy rate signal)",
        units="% per annum", freq="Monthly fixing (20th of each month); step changes",
        kind="step", fmt="{:.2f}%",
        source="National Interbank Funding Center / CFETS, authorised by the People's Bank of China",
        source_url=CFETS_LPR, release_url=CFETS_LPR,
        transform="None (levels). Series starts August 2019, when the LPR reform took effect.",
        why="Policy response: cuts show the central bank cushioning growth against tariff and property shocks."),
    "cny": dict(
        zh="人民币兑美元中间价", en="Exchange rate: USD/CNY central parity",
        units="Chinese yuan per 1 US dollar (USD/CNY). A higher number means a WEAKER yuan.",
        freq="Daily (business days)", kind="line", fmt="{:.4f}",
        source="CFETS, authorised by the People's Bank of China (central parity, 9:15 Beijing time)",
        source_url=CFETS_CCPR, release_url=CFETS_CCPR,
        transform="None (levels).",
        why="Currency channel: a weaker yuan offsets tariffs for exporters; a stronger yuan makes Chinese goods dearer abroad."),
}
FRED_FX_SOURCE = ("Federal Reserve Board H.10 (noon buying rate, New York), via FRED series DEXCHUS - "
                  "fallback used because CFETS could not be reached")


# --------------------------------------------------------------------------
# Cache helpers
# --------------------------------------------------------------------------
def cache_path(key: str) -> Path:
    return DATA / f"{key}.csv"


def load_cache(key: str) -> pd.DataFrame:
    p = cache_path(key)
    if not p.exists():
        return pd.DataFrame()
    df = pd.read_csv(p, parse_dates=["date"])
    df["date"] = df["date"].dt.date
    return df.set_index("date").sort_index()


def save_cache(key: str, df: pd.DataFrame) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    out = df.copy()
    out.index.name = "date"
    out.sort_index().to_csv(cache_path(key))


def merge(old: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    if old.empty:
        return new.sort_index()
    if new.empty:
        return old
    combined = pd.concat([old[~old.index.isin(new.index)], new])
    return combined.sort_index()


def load_meta() -> dict:
    if META_FILE.exists():
        return json.loads(META_FILE.read_text(encoding="utf-8"))
    return {"series": {}, "last_successful_refresh_utc": None}


def sanity_check(key: str, df: pd.DataFrame) -> None:
    if df.empty:
        raise ValueError("source returned no observations")
    v = df.iloc[:, 0].dropna()
    # Wide bounds: only catch broken parsing (e.g. an index level read as a growth rate), never
    # real extremes. Real examples: exports +154.9% y/y in Feb 2021 (COVID base effect),
    # GDP -6.8% in 2020 Q1 and +18.3% in 2021 Q1, retail sales +34% in Mar 2021.
    lo, hi = {"cny": (4, 10), "lpr": (0, 10), "exports": (-90, 400)}.get(key, (-60, 150))
    bad = v[(v < lo) | (v > hi)]
    if len(bad):
        raise ValueError(f"implausible values, e.g. {bad.index[0]}={bad.iloc[0]}")


# --------------------------------------------------------------------------
# Refresh
# --------------------------------------------------------------------------
def refresh(full: bool) -> dict:
    today = dt.date.today()
    meta = load_meta()
    now_utc = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    nbs = NBS()
    log_rows = []
    any_ok = False

    nbs_fetchers = {"gdp": fetch_gdp, "cpi": fetch_cpi, "ppi": fetch_ppi,
                    "ip": fetch_ip, "retail": fetch_retail, "exports": fetch_exports}

    for key in SERIES:
        old = load_cache(key)
        m = meta["series"].setdefault(key, {})
        backfill = full or old.empty or bool(m.get("incomplete"))
        CHUNK_FAILURES.clear()
        start = SAMPLE_START if backfill else dt.date(today.year - INCREMENTAL_YEARS, 1, 1)
        log(f"{key}: fetching from {start} ({'full backfill' if backfill else 'incremental'})")
        source_used = SERIES[key]["source"]
        try:
            if key in nbs_fetchers:
                end = last_complete_quarter(today) if key == "gdp" else last_complete_month(today)
                s = nbs_fetchers[key](nbs, start, end)
                new = s.to_frame("value")
                time.sleep(3)                    # breathing room between NBS series
            elif key == "lpr":
                new = fetch_lpr(start if backfill else today - dt.timedelta(days=400), today)
            else:  # cny
                cny_start = start if backfill else today - dt.timedelta(days=120)
                if not old.empty and not m.get("source_used", "").startswith("CFETS"):
                    # cache came from the fallback source: rebuild from CFETS rather than mix
                    old, cny_start = pd.DataFrame(), SAMPLE_START
                try:
                    new = fetch_cny_cfets(cny_start, today).to_frame("value")
                    sanity_check(key, new)
                except Exception as exc:  # noqa: BLE001
                    # Never splice two different exchange rates into one line: if the cache
                    # already holds CFETS data, keep it (chart shows STALE) instead of mixing.
                    if not old.empty and m.get("source_used", "").startswith("CFETS"):
                        raise
                    log(f"  CFETS failed ({exc}); trying Federal Reserve H.10 fallback")
                    new = fetch_cny_fred(SAMPLE_START if old.empty else cny_start, today).to_frame("value")
                    source_used = FRED_FX_SOURCE
            sanity_check(key, new)
            merged = merge(old, new)
            save_cache(key, merged)
            m.update(status="ok", last_success_utc=now_utc.isoformat(), error=None,
                     source_used=source_used, n_obs=int(len(merged)),
                     incomplete=bool(CHUNK_FAILURES),
                     warning=(f"{len(CHUNK_FAILURES)} period(s) could not be downloaded and will be "
                              f"retried next run: {'; '.join(CHUNK_FAILURES)[:400]}") if CHUNK_FAILURES else None)
            any_ok = True
            latest_d = merged.index.max()
            latest_v = merged.iloc[-1].to_dict()
            log(f"  OK  {len(new)} rows fetched, latest {latest_d} -> {latest_v}")
            log_rows.append([now_utc.isoformat(), key, "ok", str(latest_d), json.dumps(latest_v),
                             len(new), source_used])
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
            log(f"  FAILED {err}")
            traceback.print_exc()
            m.update(status="stale" if not old.empty else "missing", error=err)
            log_rows.append([now_utc.isoformat(), key, "failed", "", "", 0, err[:300]])
        m["last_attempt_utc"] = now_utc.isoformat()

    if any_ok:
        meta["last_successful_refresh_utc"] = now_utc.isoformat()
    meta["last_attempt_utc"] = now_utc.isoformat()
    DATA.mkdir(parents=True, exist_ok=True)
    META_FILE.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

    new_file = not LOG_FILE.exists()
    with LOG_FILE.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["run_utc", "series", "status", "latest_observation", "latest_value",
                        "rows_fetched", "source_or_error"])
        w.writerows(log_rows)
    return meta


# --------------------------------------------------------------------------
# Dashboard
# --------------------------------------------------------------------------
INK = "#e8ecf4"
INK_2 = "#9aa6bd"
GRID = "rgba(154,166,189,0.14)"
SURFACE = "#111d33"
PEARL = "#e24d8b"      # Oriental Pearl neon pink  (series 1)
BUND = "#d28e05"       # Bund gold                  (series 2)
FONT = "Inter, 'Noto Sans SC', 'PingFang SC', 'Microsoft YaHei', system-ui, sans-serif"


def obs_label(key: str, d: dt.date) -> str:
    if key == "gdp":
        return f"{d.year} Q{(d.month - 1) // 3 + 1}"
    if key in ("cny", "lpr"):
        return d.isoformat()
    return d.strftime("%b %Y")


def make_figure(key: str, df: pd.DataFrame) -> go.Figure:
    spec = SERIES[key]
    fig = go.Figure()
    x = pd.to_datetime(pd.Index(df.index))
    labels = [obs_label(key, d) for d in df.index]
    if key == "lpr":
        for col, name, color in (("lpr_1y", "1-year LPR", PEARL), ("lpr_5y", "5-year LPR", BUND)):
            fig.add_trace(go.Scatter(
                x=x, y=df[col], name=name, mode="lines", line=dict(color=color, width=2, shape="hv"),
                customdata=labels, hovertemplate="%{customdata}<br>" + name + ": %{y:.2f}%<extra></extra>"))
            fig.add_annotation(x=x[-1], y=df[col].iloc[-1], text=f"{name} {df[col].iloc[-1]:.2f}%",
                               showarrow=False, xanchor="left", xshift=6, font=dict(color=INK, size=11))
        fig.update_xaxes(range=[x[0], x[-1] + pd.Timedelta(days=60)])
    elif spec["kind"] == "bar":
        y = df["value"]
        fig.add_trace(go.Bar(x=x, y=y, marker=dict(color=PEARL, cornerradius=4), name=spec["en"],
                             customdata=labels, hovertemplate="%{customdata}: %{y:.1f}%<extra></extra>"))
        fig.update_layout(bargap=0.25)
    else:
        y = df["value"]
        is_fx = key == "cny"
        fig.add_trace(go.Scatter(
            x=x, y=y, mode="lines", connectgaps=False, line=dict(color=PEARL, width=2),
            name=spec["en"], customdata=labels,
            hovertemplate="%{customdata}: " + ("%{y:.4f} CNY per USD" if is_fx else "%{y:.1f}%")
                          + "<extra></extra>"))
        last = y.dropna()
        if len(last):
            fig.add_trace(go.Scatter(x=[pd.Timestamp(last.index[-1])], y=[last.iloc[-1]], mode="markers",
                                     marker=dict(size=9, color=PEARL, line=dict(color=SURFACE, width=2)),
                                     hoverinfo="skip", showlegend=False))
    if key not in ("cny", "lpr"):
        fig.add_hline(y=0, line=dict(color=INK_2, width=1, dash="dot"), opacity=0.6)
    if key in MARKER_SERIES:                       # numbered tariff-event markers
        for n, (d, label, desc) in enumerate(TARIFF_EVENTS, start=1):
            xd = pd.Timestamp(d)
            if xd < x.min():
                continue
            fig.add_vline(x=xd, line=dict(color=BUND, width=1, dash="dot"), opacity=0.55)
            fig.add_annotation(x=xd, y=1.0 if n % 2 else 0.9, yref="paper", text=f"<b>{n}</b>", showarrow=False,
                               font=dict(color=BUND, size=10), bgcolor=SURFACE, hovertext=f"{d}: {label} – {desc}")
    # latest value · date, bottom right (Colombia-example style)
    if key == "lpr":
        tag = f"{df['lpr_1y'].iloc[-1]:.2f} / {df['lpr_5y'].iloc[-1]:.2f} · {obs_label(key, df.index.max())}"
    else:
        ser = df["value"].dropna()
        tag = f"{spec['fmt'].format(ser.iloc[-1]).rstrip('%')} · {obs_label(key, ser.index.max())}" if len(ser) else ""
    fig.add_annotation(x=1, y=-0.14, xref="paper", yref="paper", xanchor="right", yanchor="top", showarrow=False,
                       text=f"<b>{tag}</b>", font=dict(color="#ff9ec4", size=12))
    fig.update_layout(
        template="plotly_dark", paper_bgcolor=SURFACE, plot_bgcolor=SURFACE,
        font=dict(family=FONT, color=INK, size=12), height=300,
        margin=dict(l=48, r=110 if key == "lpr" else 18, t=10, b=62),
        showlegend=key == "lpr",
        legend=dict(orientation="h", y=1.08, x=0, font=dict(color=INK_2)),
        hovermode="x unified" if spec["kind"] != "bar" else "closest",
        hoverlabel=dict(bgcolor="#0b1426", bordercolor=PEARL, font=dict(color=INK, family=FONT)),
        xaxis=dict(gridcolor=GRID, linecolor=GRID, tickfont=dict(color=INK_2), showspikes=True,
                   spikecolor=INK_2, spikethickness=1, spikedash="dot",
                   rangeselector=dict(
                       buttons=[dict(count=2, label="2Y", step="year", stepmode="backward"),
                                dict(count=5, label="5Y", step="year", stepmode="backward"),
                                dict(step="all", label="All")],
                       bgcolor="#0b1426", activecolor="#2a3a5c", font=dict(color=INK_2, size=10),
                       x=1, xanchor="right", y=1.12)),
        yaxis=dict(gridcolor=GRID, zeroline=False, tickfont=dict(color=INK_2),
                   ticksuffix="" if key == "cny" else "%"),
    )
    return fig


SKYLINE_SVG = """
<svg class="skyline" viewBox="0 0 1200 220" preserveAspectRatio="xMaxYMax slice" aria-hidden="true">
  <defs>
    <linearGradient id="sky" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#05091a"/><stop offset="0.65" stop-color="#14204a"/>
      <stop offset="1" stop-color="#3a1f4f"/>
    </linearGradient>
    <linearGradient id="river" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#1a2552"/><stop offset="1" stop-color="#070c1d"/>
    </linearGradient>
  </defs>
  <rect width="1200" height="220" fill="url(#sky)"/>
  <!-- low generic blocks on the left so the title stays readable -->
  <g fill="#0a1024">
    <rect x="0" y="160" width="70" height="30"/><rect x="80" y="150" width="45" height="40"/>
    <rect x="135" y="165" width="80" height="25"/><rect x="225" y="148" width="40" height="42"/>
    <rect x="275" y="160" width="70" height="30"/><rect x="355" y="152" width="50" height="38"/>
    <rect x="415" y="140" width="45" height="50"/><rect x="470" y="128" width="40" height="62"/>
    <rect x="520" y="112" width="45" height="78"/><rect x="575" y="120" width="50" height="70"/>
  </g>
  <!-- Oriental Pearl Tower -->
  <g fill="#0a1024">
    <rect x="688" y="52" width="4" height="138"/>
    <rect x="676" y="125" width="5" height="65" transform="rotate(-8 678 157)"/>
    <rect x="699" y="125" width="5" height="65" transform="rotate(8 702 157)"/>
    <rect x="688" y="30" width="4" height="30"/>
  </g>
  <circle cx="690" cy="135" r="16" fill="#e24d8b" opacity="0.95"/>
  <circle cx="690" cy="82" r="11" fill="#e24d8b" opacity="0.95"/>
  <circle cx="690" cy="56" r="4" fill="#ff9ec4"/>
  <g fill="#0a1024">
    <rect x="735" y="110" width="40" height="80"/>
    <!-- Jin Mao (tiered) -->
    <path d="M800 190 V86 l6 -8 v-10 l5 -6 v-10 l4 -6 v-12 l4 12 v6 l4 6 v10 l5 6 v10 l6 8 V190 Z"/>
    <!-- Shanghai World Financial Center (opening at the top) -->
    <path d="M868 190 L874 40 L904 40 L910 190 Z"/>
    <!-- Shanghai Tower (tapered twist) -->
    <path d="M944 190 C 942 130, 952 70, 964 26 C 978 70, 988 130, 986 190 Z"/>
    <rect x="1015" y="105" width="48" height="85"/><rect x="1072" y="125" width="55" height="65"/>
    <rect x="1135" y="95" width="40" height="95"/>
  </g>
  <rect x="881" y="52" width="16" height="10" fill="#14204a"/>
  <g fill="#d28e05" opacity="0.85">
    <rect x="745" y="122" width="3" height="3"/><rect x="760" y="140" width="3" height="3"/>
    <rect x="1025" y="118" width="3" height="3"/><rect x="1145" y="110" width="3" height="3"/>
    <rect x="530" y="125" width="3" height="3"/><rect x="585" y="135" width="3" height="3"/>
  </g>
  <rect x="0" y="190" width="1200" height="30" fill="url(#river)"/>
  <g stroke="#e24d8b" stroke-width="2" opacity="0.35"><line x1="674" y1="198" x2="706" y2="198"/><line x1="680" y1="206" x2="700" y2="206"/></g>
  <g stroke="#d28e05" stroke-width="2" opacity="0.25"><line x1="940" y1="200" x2="990" y2="200"/><line x1="860" y1="208" x2="920" y2="208"/></g>
</svg>
"""


HOW_TO_READ = ("Exports and industrial production show the direct effect; GDP shows overall growth; retail sales and "
               "consumer prices show whether domestic demand can take up the slack; producer prices show export pricing; "
               "the yuan and the Loan Prime Rate show the currency and policy responses. Gold dotted lines numbered "
               "1–7 mark U.S. tariff events (timeline below the charts).")


def question_html() -> str:
    return (f'<div class="question"><div class="q-label">Question · 研究问题</div>'
            f'<div class="q">{html.escape(QUESTION)}</div><div class="q-zh">{html.escape(QUESTION_ZH)}</div>'
            f'<div class="q-sub">{html.escape(HOW_TO_READ)}</div></div>')


def tariff_timeline_html() -> str:
    rows = "".join(f"<tr><td class='n'>{n}</td><td>{d}</td><td><b>{html.escape(lbl)}</b></td><td>{html.escape(desc)}</td></tr>"
                   for n, (d, lbl, desc) in enumerate(TARIFF_EVENTS, start=1))
    return (f'<table class="tt"><thead><tr><th>#</th><th>Date</th><th>Event</th><th>Detail</th></tr></thead>'
            f'<tbody>{rows}</tbody></table><p class="src">Source: <a href="{TARIFF_SOURCE[1]}" target="_blank" '
            f'rel="noopener">{html.escape(TARIFF_SOURCE[0])}</a>. The truce was later extended from 10 Nov 2026 to '
            f'10 Jan 2027 (SCMP, Nov 2026).</p>')


QUESTION_CSS = """
  .question {{ background:linear-gradient(90deg, rgba(226,77,139,.16), rgba(210,142,5,.08)); border:1px solid #1f2c49;
              border-left:4px solid {pearl}; border-radius:12px; padding:14px 18px; margin:4px 0 18px; }}
  .question .q-label {{ color:{bund}; font-size:12px; font-weight:700; letter-spacing:.04em; text-transform:uppercase; }}
  .question .q {{ font-size:22px; font-weight:800; color:{ink}; margin-top:2px; }}
  .question .q-zh {{ color:{ink2}; font-size:14px; }}
  .question .q-sub {{ color:{ink2}; font-size:13px; margin-top:8px; }}
  table.tt {{ width:100%; border-collapse:collapse; font-size:13px; background:{surface}; color:{ink}; }}
  table.tt th, table.tt td {{ text-align:left; padding:7px 10px; border-bottom:1px solid #1f2c49; vertical-align:top; }}
  table.tt th {{ color:{ink2}; }} table.tt td.n {{ color:{bund}; font-weight:800; }}
  p.src {{ color:{ink2}; font-size:12px; }} p.src a {{ color:#ff9ec4; }}
""".format(pearl=PEARL, bund=BUND, ink=INK, ink2=INK_2, surface=SURFACE)


def fmt_dt(iso: str | None) -> tuple[str, str]:
    if not iso:
        return "never", "—"
    t = dt.datetime.fromisoformat(iso)
    return t.strftime("%Y-%m-%d %H:%M UTC"), t.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M Shanghai")


def run_checks(frames: dict) -> list[dict]:
    if not CHECKS_FILE.exists():
        return []
    checks = json.loads(CHECKS_FILE.read_text(encoding="utf-8"))
    results = []
    for c in checks:
        key, col = c["series"], c.get("column", "value")
        df = frames.get(key)
        got = None
        if df is not None and not df.empty and col in df.columns:
            d = dt.date.fromisoformat(c["period"])
            if d in df.index and pd.notna(df.loc[d, col]):
                got = float(df.loc[d, col])
        if got is None:
            status = "not yet in data"
        else:
            status = "MATCH" if abs(got - float(c["official_value"])) <= float(c.get("tolerance", 0.05)) else "MISMATCH"
        results.append({**c, "dashboard_value": got, "status": status})
    return results


def build_dashboard(meta: dict) -> Path:
    DOCS.mkdir(parents=True, exist_ok=True)
    frames = {k: load_cache(k) for k in SERIES}
    ok_utc, ok_sh = fmt_dt(meta.get("last_successful_refresh_utc"))
    att_utc, _ = fmt_dt(meta.get("last_attempt_utc"))

    tiles, cards = [], []
    for i, (key, spec) in enumerate(SERIES.items()):
        df = frames[key]
        m = meta.get("series", {}).get(key, {})
        status = m.get("status", "missing")
        source = m.get("source_used", spec["source"])
        badge = {"ok": '<span class="badge ok">✓ refreshed</span>',
                 "stale": '<span class="badge stale">⚠ STALE – last fetch failed, showing cached data</span>',
                 "missing": '<span class="badge stale">⚠ no data yet</span>'}.get(status, "")
        if df.empty:
            latest_txt, tile_val, delta_txt = "—", "—", ""
            chart_html = '<div class="empty">No data cached yet. Check the Actions log.</div>'
        else:
            col = "lpr_1y" if key == "lpr" else "value"
            ser = df[col].dropna()
            ld = ser.index.max()
            latest_txt = obs_label(key, ld)
            tile_val = spec["fmt"].format(ser.iloc[-1])
            if len(ser) > 1:
                diff = ser.iloc[-1] - ser.iloc[-2]
                unit = "" if key == "cny" else " pp"
                delta_txt = f"{'▲' if diff > 0 else '▼' if diff < 0 else '■'} {diff:+.{4 if key == 'cny' else 2}f}{unit} vs prior"
            else:
                delta_txt = ""
            fig = make_figure(key, df)
            chart_html = fig.to_html(full_html=False, include_plotlyjs=False,
                                     config={"displaylogo": False, "responsive": True,
                                             "modeBarButtonsToRemove": ["lasso2d", "select2d"]},
                                     div_id=f"chart-{key}")
        tile_label = {"lpr": "1-year LPR", "cny": "USD/CNY fixing"}.get(key, spec["en"].split(" (")[0])
        tiles.append(f"""
        <a class="tile" href="#card-{key}">
          <div class="tile-zh">{html.escape(spec['zh'].split(' · ')[0])}</div>
          <div class="tile-en">{html.escape(tile_label)}</div>
          <div class="tile-val">{html.escape(tile_val)}</div>
          <div class="tile-sub">{html.escape(latest_txt)} · {html.escape(delta_txt)}</div>
        </a>""")
        cards.append(f"""
      <section class="card" id="card-{key}">
        <header>
          <div class="num">{i + 1:02d}</div>
          <div><h2>{html.escape(spec['en'])}</h2><div class="zh">{html.escape(spec['zh'])}</div></div>
          {badge}
        </header>
        <div class="chart">{chart_html}</div>
        <dl class="meta">
          <dt>Units</dt><dd>{html.escape(spec['units'])}</dd>
          <dt>Frequency</dt><dd>{html.escape(spec['freq'])}</dd>
          <dt>Latest observation</dt><dd><strong>{html.escape(latest_txt)}</strong></dd>
          <dt>Source</dt><dd><a href="{spec['source_url']}" target="_blank" rel="noopener">{html.escape(source)}</a>
              · <a href="{spec['release_url']}" target="_blank" rel="noopener">official releases</a>
              · <a href="data/{key}.csv">download CSV</a></dd>
          <dt>Transformation</dt><dd>{html.escape(spec['transform'])}</dd>
          <dt>Why it's here</dt><dd>{html.escape(spec['why'])}</dd>
          <dt>Last fetched OK</dt><dd>{html.escape(fmt_dt(m.get('last_success_utc'))[0])}</dd>
        </dl>
      </section>""")

    checks = run_checks(frames)
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>China Economic Monitor · 中国经济监测 (Shanghai edition)</title>
<script src="https://cdn.plot.ly/plotly-2.35.2.min.js" charset="utf-8"></script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;800&family=Noto+Sans+SC:wght@400;700&display=swap" rel="stylesheet">
<style>
  :root {{ color-scheme: dark; --bg:#070c1d; --surface:{SURFACE}; --line:#1f2c49; --ink:{INK}; --ink2:{INK_2};
          --pearl:{PEARL}; --bund:{BUND}; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--ink); font-family:{FONT}; line-height:1.45; }}
  a {{ color:#ff9ec4; }}
  .hero {{ position:relative; overflow:hidden; border-bottom:1px solid var(--line); }}
  .skyline {{ display:block; width:100%; height:220px; }}
  .hero-text {{ position:absolute; left:0; right:0; top:0; padding:22px 32px; }}
  .hero h1 {{ margin:0; font-size:clamp(22px,3.2vw,38px); font-weight:800; letter-spacing:-0.02em;
             text-shadow:0 0 18px rgba(226,77,139,.55); }}
  .hero .sub {{ color:var(--ink2); margin-top:4px; font-size:14px; }}
  .hero .zh {{ color:var(--bund); font-weight:700; }}
  .status {{ display:flex; flex-wrap:wrap; gap:12px 28px; padding:14px 32px; background:#0b1426;
            border-bottom:1px solid var(--line); font-size:13px; color:var(--ink2); }}
  .status b {{ color:var(--ink); }}
  .status .pill {{ border:1px solid var(--pearl); border-radius:999px; padding:2px 10px; color:var(--ink); }}
  main {{ max-width:1320px; margin:0 auto; padding:24px 24px 60px; }}
  .tiles {{ display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:12px; margin-bottom:26px; }}
  .tile {{ display:block; text-decoration:none; color:inherit; background:var(--surface); border:1px solid var(--line);
          border-top:2px solid var(--pearl); border-radius:10px; padding:12px 14px; }}
  .tile:hover {{ border-color:var(--pearl); }}
  .tile-zh {{ color:var(--bund); font-size:12px; font-weight:700; }}
  .tile-en {{ color:var(--ink2); font-size:12px; }}
  .tile-val {{ font-size:26px; font-weight:800; margin-top:4px; }}
  .tile-sub {{ color:var(--ink2); font-size:11px; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(560px,1fr)); gap:18px; }}
  @media (max-width:640px) {{ .tiles {{ grid-template-columns:repeat(2,minmax(0,1fr)); }} .grid {{ grid-template-columns:1fr; }} .hero-text, .status {{ padding-left:16px; padding-right:16px; }} }}
  .card {{ min-width:0; background:var(--surface); border:1px solid var(--line); border-radius:14px; padding:16px 18px 12px; }}
  .card header {{ display:flex; align-items:flex-start; gap:12px; }}
  .card .num {{ font-weight:800; color:var(--pearl); font-size:20px; min-width:30px; }}
  .card h2 {{ margin:0; font-size:17px; }}
  .card .zh {{ color:var(--bund); font-size:13px; }}
  .badge {{ margin-left:auto; font-size:11px; padding:3px 8px; border-radius:6px; white-space:nowrap; }}
  .badge.ok {{ background:rgba(10,172,35,.15); color:#7be38a; }}
  .badge.stale {{ background:rgba(236,70,71,.18); color:#ff9a9a; white-space:normal; max-width:220px; }}
  .chart {{ margin:6px 0 4px; min-height:300px; overflow:hidden; }}
  .empty {{ height:300px; display:grid; place-items:center; color:var(--ink2); }}
  .meta {{ display:grid; grid-template-columns:140px 1fr; gap:4px 12px; margin:6px 0 0; font-size:12.5px;
          border-top:1px solid var(--line); padding-top:10px; }}
  .meta dt {{ color:var(--ink2); }} .meta dd {{ margin:0; }}
  h3 {{ margin:36px 0 10px; font-size:18px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; background:var(--surface); border-radius:10px; overflow:hidden; }}
  th, td {{ text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); }}
  th {{ color:var(--ink2); font-weight:600; }}
  .st.match {{ color:#7be38a; font-weight:700; }} .st.mismatch {{ color:#ff9a9a; font-weight:700; }}
  .st.not {{ color:var(--ink2); }}
  .notes {{ color:var(--ink2); font-size:13px; }} .notes li {{ margin:4px 0; }}
  footer {{ color:var(--ink2); font-size:12px; text-align:center; padding:20px; border-top:1px solid var(--line); }}
  {QUESTION_CSS.replace("{{", "{").replace("}}", "}")}
</style>
</head>
<body>
<div class="hero">
  {SKYLINE_SVG}
  <div class="hero-text">
    <h1>China Economic Monitor</h1>
    <div class="sub"><span class="zh">中国经济监测 · 上海版</span> &nbsp;·&nbsp; 8 official indicators, refreshed automatically</div>
  </div>
</div>
<div class="status">
  <span class="pill">Last successful refresh: <b>{ok_utc}</b> &nbsp;({ok_sh})</span>
  <span>Last refresh attempt: {att_utc}</span>
  <span>Each chart shows its own <b>latest observation</b> date – that is when the data refer to, not when this page was rebuilt.</span>
</div>
<main>
  {question_html()}
  <div class="tiles">{''.join(tiles)}</div>
  <div class="grid">{''.join(cards)}</div>

  <h3>U.S. tariff timeline · 美国关税时间线</h3>
  {tariff_timeline_html()}

  <h3>Conventions &amp; notes</h3>
  <ul class="notes">
    <li><b>Exchange rate quotation:</b> USD/CNY = Chinese yuan per one US dollar. A rise means the yuan weakened (depreciated); a fall means it strengthened.</li>
    <li><b>Growth rates</b> are year-on-year (vs the same month/quarter a year earlier), as published by NBS – not annualised and not seasonally adjusted.
        Year-on-year rates avoid China's strong Lunar New Year seasonality.</li>
    <li><b>January–February:</b> NBS and Customs publish industrial production, retail sales and exports for January and February combined.
        January is left blank; February shows the official Jan–Feb cumulative growth.</li>
    <li><b>Sample period:</b> January 2016 onward (Loan Prime Rate from August 2019, when the reformed LPR began). This covers the 2018–19 trade war,
        COVID-19 (2020–22), the property downturn (2021–) and the 2023–25 period of low inflation.</li>
    <li><b>Schedule:</b> a GitHub Actions job runs this page's script daily. NBS updates its database roughly three working days after each release,
        so the dashboard can lag a press release by a few days.</li>
    <li>If a source cannot be reached, the chart keeps the last good data and shows a red <b>STALE</b> badge. Full run history:
        <a href="data/refresh_log.csv">refresh_log.csv</a>.</li>
  </ul>
</main>
<script>
  window.addEventListener('load', function () {{
    document.querySelectorAll('.plotly-graph-div').forEach(function (d) {{ Plotly.Plots.resize(d); }});
  }});
</script>
<footer>Built with Python + Plotly · data © their respective publishers (NBS, GAC, CFETS/PBOC) · page generated {html.escape(att_utc)}</footer>
</body>
</html>"""
    out = DOCS / "index.html"
    out.write_text(page, encoding="utf-8")
    (DOCS / ".nojekyll").write_text("", encoding="utf-8")
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "verification_results.json").write_text(json.dumps(checks, indent=2, ensure_ascii=False, default=str),
                                                    encoding="utf-8")
    return out



# --------------------------------------------------------------------------
# Word verification report  (docs/verification_report.docx)
# --------------------------------------------------------------------------
REPORT_FILE = DOCS / "verification_report.docx"


def build_verification_report(meta: dict) -> bytes:
    """Build the verification report as .docx bytes (python-docx)."""
    from io import BytesIO
    from docx import Document
    from docx.enum.section import WD_ORIENT
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor

    frames = {k: load_cache(k) for k in SERIES}
    checks = run_checks(frames)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()

    doc = Document()
    sec = doc.sections[0]
    sec.orientation = WD_ORIENT.LANDSCAPE
    sec.page_width, sec.page_height = Inches(11), Inches(8.5)          # US Letter, landscape
    for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(sec, side, Inches(0.75))

    normal = doc.styles["Normal"]
    normal.font.name, normal.font.size = "Arial", Pt(10.5)
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), "Arial")
    for name, size in (("Title", 22), ("Heading 1", 14)):
        st_ = doc.styles[name]
        st_.font.name, st_.font.size, st_.font.bold = "Arial", Pt(size), True
        st_.font.color.rgb = RGBColor(0x1F, 0x2C, 0x49)
        st_.element.rPr.rFonts.set(qn("w:eastAsia"), "Arial")
        st_.paragraph_format.space_before = Pt(14 if name != "Title" else 0)
        st_.paragraph_format.space_after = Pt(6)
        st_.paragraph_format.keep_with_next = True

    def shade(cell, hex_fill):
        tcpr = cell._tc.get_or_add_tcPr()
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear"); shd.set(qn("w:color"), "auto"); shd.set(qn("w:fill"), hex_fill)
        tcpr.append(shd)

    def hyperlink(paragraph, url, text):
        r_id = paragraph.part.relate_to(url, "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
                                        is_external=True)
        h = OxmlElement("w:hyperlink"); h.set(qn("r:id"), r_id)
        run = OxmlElement("w:r"); rpr = OxmlElement("w:rPr")
        color = OxmlElement("w:color"); color.set(qn("w:val"), "1F5FBF"); rpr.append(color)
        u = OxmlElement("w:u"); u.set(qn("w:val"), "single"); rpr.append(u)
        run.append(rpr); t = OxmlElement("w:t"); t.text = text; t.set(qn("xml:space"), "preserve"); run.append(t)
        h.append(run); paragraph._p.append(h)

    def table(headers, rows, widths, status_col=None):
        t = doc.add_table(rows=1, cols=len(headers))
        t.style = "Table Grid"; t.alignment = WD_TABLE_ALIGNMENT.CENTER; t.autofit = False
        for i, h in enumerate(headers):
            c = t.rows[0].cells[i]; c.text = ""; r = c.paragraphs[0].add_run(h); r.bold = True
            r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF); shade(c, "1F2C49")
        for row in rows:
            cells = t.add_row().cells
            for i, val in enumerate(row):
                para = cells[i].paragraphs[0]
                if isinstance(val, tuple):                      # (text, url) -> hyperlink
                    hyperlink(para, val[1], val[0])
                else:
                    para.add_run("" if val is None else str(val))
                if i == status_col:
                    v = str(val).upper()
                    shade(cells[i], "D9F2DD" if v in ("MATCH", "OK") else
                          "F9D6D6" if v in ("MISMATCH", "FAILED", "STALE", "MISSING") else "EEEEEE")
        for i, w in enumerate(widths):              # grid widths (Word/LibreOffice/Google Docs all read these)
            t.columns[i].width = Inches(w)
        for row in t.rows:
            for i, w in enumerate(widths):
                row.cells[i].width = Inches(w)
                for para in row.cells[i].paragraphs:
                    para.paragraph_format.space_after = Pt(0)
                    for run in para.runs:
                        run.font.size = Pt(9)
        return t

    def para(text, bold_lead=None, size=None):
        p_ = doc.add_paragraph()
        if bold_lead:
            p_.add_run(bold_lead).bold = True
        r = p_.add_run(text)
        if size:
            r.font.size = Pt(size)
        return p_

    ok_utc, ok_sh = fmt_dt(meta.get("last_successful_refresh_utc"))
    n_match = sum(c["status"] == "MATCH" for c in checks)
    n_bad = sum(c["status"] == "MISMATCH" for c in checks)

    doc.add_paragraph("China Economic Monitor – Verification Report", style="Title")
    para(f"{fmt_dt(now)[0]}  ({fmt_dt(now)[1]})", "Report generated: ")
    para(f"{ok_utc}  ({ok_sh})", "Last successful data refresh: ")
    verdict = (f"{n_match} of {len(checks)} checks match the official releases"
               + (f"; {n_bad} MISMATCH – investigate before submitting." if n_bad else ".")
               + (f" {len(checks) - n_match - n_bad} not yet in the data." if len(checks) - n_match - n_bad else ""))
    para(verdict, "Result: ")

    doc.add_paragraph("1. Data checks against the original sources", style="Heading 1")
    para("For each series, one observation was copied from the agency's own release and is compared automatically with "
         "the value the dashboard downloaded. Tolerance: ±0.05 percentage points for rates (rounding in releases), "
         "±0.0001 for the exchange rate.")
    rows = []
    for c in checks:
        name = SERIES[c["series"]]["en"] + {"lpr_1y": " – 1-year", "lpr_5y": " – 5-year"}.get(c.get("column", ""), "")
        dash = "—" if c["dashboard_value"] is None else f"{c['dashboard_value']:g}"
        diff = ("—" if c["dashboard_value"] is None else
                f"{round(c['dashboard_value'] - float(c['official_value']), 4):+g}".replace("+0", "0", 1)
                if round(c['dashboard_value'] - float(c['official_value']), 4) == 0 else
                f"{round(c['dashboard_value'] - float(c['official_value']), 4):+g}")
        rows.append([name, c["period_label"], f"{c['official_value']:g}", dash, diff, c["status"],
                     (c["source_name"], c["source_url"]), c.get("source_date", "")])
    table(["Series", "Period", "Official value", "Dashboard value", "Difference", "Result",
           "Original source (link)", "Source published"], rows,
          [1.5, 0.7, 0.8, 0.85, 0.75, 0.75, 3.15, 1.0], status_col=5)

    doc.add_paragraph("2. Refresh status by series", style="Heading 1")
    para("“Latest observation” is the period the data refer to; “Last fetched OK” is when the dashboard last "
         "downloaded the series successfully. A successful refresh need not change values if no new data were released.")
    rows = []
    for key, spec in SERIES.items():
        m = meta.get("series", {}).get(key, {})
        df = frames[key]
        latest_txt, val_txt, _ = _series_summary(key, df)
        if key == "lpr" and not df.empty:
            val_txt = f"1Y {df['lpr_1y'].iloc[-1]:.2f}% / 5Y {df['lpr_5y'].iloc[-1]:.2f}%"
        rows.append([spec["en"], m.get("status", "missing").upper(), latest_txt, val_txt,
                     fmt_dt(m.get("last_success_utc"))[0], m.get("source_used", spec["source"])])
    table(["Series", "Status", "Latest observation", "Latest value", "Last fetched OK", "Source used"], rows,
          [1.9, 0.75, 1.1, 1.4, 1.45, 2.9], status_col=1)

    doc.add_paragraph("3. Refresh log (most recent runs)", style="Heading 1")
    para("Each run of the scheduled job writes one line per series to docs/data/refresh_log.csv. The latest entries:")
    log_rows = []
    if LOG_FILE.exists():
        with LOG_FILE.open(encoding="utf-8") as f:
            log_rows = list(csv.DictReader(f))[-len(SERIES) * 3:]
    def _val(txt):
        try:
            d = json.loads(txt)
        except (ValueError, TypeError):
            return txt or ""
        if "lpr_1y" in d:
            return f"1Y {d['lpr_1y']:g}% / 5Y {d['lpr_5y']:g}%"
        return " / ".join(f"{v:g}" for v in d.values())

    table(["Run time (UTC)", "Series", "Status", "Latest observation", "Latest value", "Rows fetched"],
          [[r["run_utc"].replace("T", " ").replace("+00:00", ""), r["series"], r["status"].upper(),
            r["latest_observation"], _val(r["latest_value"]) if r["status"] == "ok" else r["source_or_error"][:120],
            r["rows_fetched"]] for r in reversed(log_rows)]
          or [["(no runs logged yet)", "", "", "", "", ""]],
          [1.7, 0.9, 0.8, 1.4, 3.6, 1.1], status_col=2)

    doc.add_paragraph("4. Notes on the checks", style="Heading 1")
    for lead, text in (
        ("Exports: ", "the official value was taken from news coverage of the General Administration of Customs "
                      "release; confirm it on the customs website (english.customs.gov.cn) before submitting."),
        ("Loan Prime Rate and exchange rate: ", "checked against the CFETS/NIFC pages, which are the same official "
                                               "publisher the dashboard downloads from."),
        ("Adding checks: ", "edit verification_checks.json (series, period, official value, source link) and the next "
                            "refresh adds them to this report."),
    ):
        para(text, lead).paragraph_format.space_after = Pt(4)

    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def print_summary(meta: dict) -> None:
    log("Summary (series | status | latest observation | latest value | source):")
    for key in SERIES:
        df = load_cache(key)
        m = meta.get("series", {}).get(key, {})
        if df.empty:
            log(f"  {key:8s} | {m.get('status', 'missing'):7s} | — | — |")
            continue
        last = df.dropna(how="all").iloc[-1]
        log(f"  {key:8s} | {m.get('status', '?'):7s} | {df.index.max()} | "
            f"{', '.join(f'{k}={v:g}' for k, v in last.items())} | {m.get('source_used', '')}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--full", action="store_true", help="re-download the whole sample")
    ap.add_argument("--offline", action="store_true", help="skip downloads; rebuild HTML from cache")
    args = ap.parse_args()

    meta = load_meta() if args.offline else refresh(full=args.full)
    out = build_dashboard(meta)
    print_summary(meta)
    for c in json.loads((DATA / "verification_results.json").read_text(encoding="utf-8")):
        log(f"  check {c['series']:8s} {c['period_label']:>12s}: official {c['official_value']} vs dashboard "
            f"{c['dashboard_value']} -> {c['status']}")
    log(f"Dashboard written to {out}")
    try:
        REPORT_FILE.write_bytes(build_verification_report(meta))
        log(f"Verification report written to {REPORT_FILE}")
    except Exception as exc:  # noqa: BLE001
        log(f"Could not write verification report: {exc}")
    if not args.offline and not any(s.get("status") == "ok" for s in meta.get("series", {}).values()):
        log("ERROR: every series failed to refresh.")
        return 1
    return 0


# --------------------------------------------------------------------------
# Streamlit front end  (used when launched with:  streamlit run China_monitoring.py)
# --------------------------------------------------------------------------
REFRESH_TTL_SECONDS = 6 * 3600      # live re-fetch from the sources at most every 6 hours

ST_CSS = f"""
<style>
  .stApp {{ background:#070c1d; }}
  .block-container {{ padding-top:1rem; max-width:1320px; }}
  .hero {{ position:relative; overflow:hidden; border-radius:14px; border:1px solid #1f2c49; }}
  .hero svg {{ display:block; width:100%; height:200px; }}
  .hero-text {{ position:absolute; left:0; top:0; padding:18px 26px; }}
  .hero .h1 {{ margin:0; padding:0; line-height:1.15; font-size:clamp(22px,3vw,36px); font-weight:800; color:{INK};
             text-shadow:0 0 18px rgba(226,77,139,.55); }}
  .hero .sub {{ color:{INK_2}; font-size:14px; }} .hero .zh {{ color:{BUND}; font-weight:700; }}
  .statusbar {{ display:flex; flex-wrap:wrap; gap:8px 24px; margin:12px 0 18px; font-size:13px; color:{INK_2}; }}
  .statusbar .pill {{ border:1px solid {PEARL}; border-radius:999px; padding:2px 10px; color:{INK}; }}
  .tile {{ background:{SURFACE}; border:1px solid #1f2c49; border-top:2px solid {PEARL}; border-radius:10px;
          padding:10px 14px; margin-bottom:10px; }}
  .tile-zh {{ color:{BUND}; font-size:12px; font-weight:700; }} .tile-en {{ color:{INK_2}; font-size:12px; }}
  .tile-val {{ font-size:26px; font-weight:800; color:{INK}; }} .tile-sub {{ color:{INK_2}; font-size:11px; }}
  .card-h {{ display:flex; gap:10px; align-items:flex-start; }}
  .card-h .num {{ font-weight:800; color:{PEARL}; font-size:20px; }}
  .card-h h3 {{ margin:0; padding:0; font-size:17px; color:{INK}; }} .card-h .zh {{ color:{BUND}; font-size:13px; }}
  .badge {{ margin-left:auto; font-size:11px; padding:3px 8px; border-radius:6px; }}
  .badge.ok {{ background:rgba(10,172,35,.15); color:#7be38a; }}
  .badge.stale {{ background:rgba(236,70,71,.18); color:#ff9a9a; }}
  .meta {{ display:grid; grid-template-columns:130px 1fr; gap:3px 12px; font-size:12.5px; color:{INK};
          border-top:1px solid #1f2c49; padding-top:8px; }}
  .meta dt {{ color:{INK_2}; }} .meta dd {{ margin:0; }} .meta a {{ color:#ff9ec4; }}
</style>
"""


def _series_summary(key: str, df: pd.DataFrame) -> tuple[str, str, str]:
    """(latest observation label, latest value text, change-vs-prior text)"""
    if df.empty:
        return "—", "—", ""
    spec = SERIES[key]
    ser = df["lpr_1y" if key == "lpr" else "value"].dropna()
    latest_txt, tile_val, delta_txt = obs_label(key, ser.index.max()), spec["fmt"].format(ser.iloc[-1]), ""
    if len(ser) > 1:
        diff = ser.iloc[-1] - ser.iloc[-2]
        arrow = "▲" if diff > 0 else "▼" if diff < 0 else "■"
        delta_txt = f"{arrow} {diff:+.{4 if key == 'cny' else 2}f}{'' if key == 'cny' else ' pp'} vs prior"
    return latest_txt, tile_val, delta_txt


def streamlit_app() -> None:
    import streamlit as st

    st.set_page_config(page_title="China Economic Monitor · 中国经济监测", page_icon="🏙️", layout="wide")
    st.markdown(ST_CSS, unsafe_allow_html=True)

    @st.cache_data(ttl=REFRESH_TTL_SECONDS, show_spinner=False)
    def live_refresh(_nonce: int) -> dict:
        return refresh(full=False)

    with st.sidebar:
        st.markdown("### 🏙️ Data refresh")
        st.caption("The page re-checks the official sources automatically at most every "
                   f"{REFRESH_TTL_SECONDS // 3600} hours. A GitHub Actions job also refreshes the data daily.")
        if st.button("Fetch latest data now"):
            live_refresh.clear()

    with st.spinner("Checking NBS and CFETS for new data… (the very first run downloads 10 years and can take a few minutes)"):
        try:
            # CHINA_MONITOR_OFFLINE=1 shows the saved data without contacting the sources (for testing)
            meta = load_meta() if os.environ.get("CHINA_MONITOR_OFFLINE") else live_refresh(0)
        except Exception as exc:  # noqa: BLE001 - never let a source outage blank the page
            st.warning(f"Live refresh failed ({exc}); showing the last saved data.")
            meta = load_meta()

    frames = {k: load_cache(k) for k in SERIES}
    ok_utc, ok_sh = fmt_dt(meta.get("last_successful_refresh_utc"))
    att_utc, _ = fmt_dt(meta.get("last_attempt_utc"))

    st.markdown(f"""<div class="hero">{SKYLINE_SVG}<div class="hero-text"><div class="h1">China Economic Monitor</div>
      <div class="sub"><span class="zh">中国经济监测 · 上海版</span> · 8 official indicators, refreshed automatically</div></div></div>
      <div class="statusbar"><span class="pill">Last successful refresh: <b>{ok_utc}</b> ({ok_sh})</span>
      <span>Last refresh attempt: {att_utc}</span>
      <span>Each chart shows its own <b>latest observation</b> date (the period the data refer to).</span></div>""",
                unsafe_allow_html=True)
    st.markdown("<style>" + QUESTION_CSS.replace("{{", "{").replace("}}", "}") + "</style>" + question_html(),
                unsafe_allow_html=True)

    failed = [SERIES[k]["en"] for k in SERIES if meta.get("series", {}).get(k, {}).get("status") != "ok"]
    if failed:
        st.warning("Not refreshed on the last attempt (showing saved data where available): " + ", ".join(failed)
                   + ". The error for each series is in the sidebar under *Run details*.")

    # KPI tiles: 2 rows x 4
    keys = list(SERIES)
    for row in (keys[:4], keys[4:]):
        for col, key in zip(st.columns(4), row):
            spec = SERIES[key]
            latest_txt, tile_val, delta_txt = _series_summary(key, frames[key])
            label = {"lpr": "1-year LPR", "cny": "USD/CNY fixing"}.get(key, spec["en"].split(" (")[0])
            col.markdown(f"""<div class="tile"><div class="tile-zh">{html.escape(spec['zh'].split(' · ')[0])}</div>
              <div class="tile-en">{html.escape(label)}</div><div class="tile-val">{html.escape(tile_val)}</div>
              <div class="tile-sub">{html.escape(latest_txt)} · {html.escape(delta_txt)}</div></div>""",
                         unsafe_allow_html=True)

    # Chart cards: 2 per row
    for i in range(0, len(keys), 2):
        for col, key in zip(st.columns(2, gap="medium"), keys[i:i + 2]):
            spec, df = SERIES[key], frames[key]
            m = meta.get("series", {}).get(key, {})
            status = m.get("status", "missing")
            source = m.get("source_used", spec["source"])
            latest_txt, _, _ = _series_summary(key, df)
            badge = ('<span class="badge ok">✓ refreshed</span>' if status == "ok" else
                     '<span class="badge stale">⚠ STALE – showing saved data</span>' if status == "stale" else
                     '<span class="badge stale">⚠ no data yet</span>')
            with col.container(border=True):
                st.markdown(f"""<div class="card-h"><div class="num">{keys.index(key) + 1:02d}</div>
                  <div><h3>{html.escape(spec['en'])}</h3><div class="zh">{html.escape(spec['zh'])}</div></div>{badge}</div>""",
                            unsafe_allow_html=True)
                if df.empty:
                    st.info("No data yet for this series – see Run details in the sidebar.")
                else:
                    fig = make_figure(key, df)
                    cfg = {"displaylogo": False}
                    try:
                        st.plotly_chart(fig, width="stretch", config=cfg, key=f"chart-{key}")
                    except TypeError:  # older Streamlit
                        st.plotly_chart(fig, use_container_width=True, config=cfg, key=f"chart-{key}")
                st.markdown(f"""<dl class="meta">
                  <dt>Units</dt><dd>{html.escape(spec['units'])}</dd>
                  <dt>Frequency</dt><dd>{html.escape(spec['freq'])}</dd>
                  <dt>Latest observation</dt><dd><b>{html.escape(latest_txt)}</b></dd>
                  <dt>Source</dt><dd><a href="{spec['source_url']}" target="_blank">{html.escape(source)}</a> ·
                      <a href="{spec['release_url']}" target="_blank">official releases</a></dd>
                  <dt>Transformation</dt><dd>{html.escape(spec['transform'])}</dd>
                  <dt>Why it's here</dt><dd>{html.escape(spec['why'])}</dd>
                  <dt>Last fetched OK</dt><dd>{html.escape(fmt_dt(m.get('last_success_utc'))[0])}</dd></dl>""",
                            unsafe_allow_html=True)
                if not df.empty:
                    st.download_button("Download CSV", df.to_csv().encode("utf-8"), file_name=f"china_{key}.csv",
                                       mime="text/csv", key=f"dl-{key}")

    st.subheader("U.S. tariff timeline · 美国关税时间线")
    st.markdown(tariff_timeline_html(), unsafe_allow_html=True)

    st.subheader("Conventions & notes")
    st.markdown("""
- **Exchange rate quotation:** USD/CNY = Chinese yuan per one US dollar. A rise means the yuan weakened; a fall means it strengthened.
- **Growth rates** are year-on-year, as published by NBS – not annualised, not seasonally adjusted.
- **January–February:** industrial production, retail sales and exports are published for Jan and Feb combined. January is blank; February shows the Jan–Feb cumulative growth.
- **Sample period:** January 2016 onward (Loan Prime Rate from August 2019, when the reformed LPR began).
- If a source cannot be reached, the chart keeps the last good data and shows a red **STALE** badge.
""")

    with st.sidebar:
        with st.expander("Run details"):
            for k in SERIES:
                m = meta.get("series", {}).get(k, {})
                st.markdown(f"**{k}** – {m.get('status', 'missing')}  \n{m.get('error') or m.get('warning') or ''}")
            if LOG_FILE.exists():
                st.download_button("Download refresh log", LOG_FILE.read_bytes(), file_name="refresh_log.csv")
        st.markdown("### 📄 Verification report")
        st.caption("Word document comparing one official value per series with the downloaded data, "
                   "plus the refresh log. Regenerated on every refresh.")
        try:
            st.download_button("Download verification report (.docx)", build_verification_report(meta),
                               file_name="China_monitor_verification_report.docx",
                               mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        except Exception as exc:  # noqa: BLE001
            st.caption(f"Report unavailable: {exc}")


def _running_in_streamlit() -> bool:
    try:
        from streamlit import runtime
        return runtime.exists()
    except Exception:  # noqa: BLE001
        return False


if __name__ == "__main__":
    if _running_in_streamlit():
        streamlit_app()            # streamlit run China_monitoring.py
    else:
        sys.exit(main())           # python China_monitoring.py   (GitHub Actions)
