"""各國股市 ETF 資金流 — 改用發行商公開資料自行計算(2026-11-30 起取代 scrape_stocks.py)。

為什麼換:Trackinsight 的 API 對所有非瀏覽器請求回 202 空回應(人機驗證),
GitHub Actions、伺服器、本機程式都拿不到;繞過人機驗證不做。

方法:淨流量 = 每日「流通股數變化 × 當日淨值」(業界計算 ETF 申贖流量的標準做法)。
  - iShares:官方 product screener JSON 一次回傳全部基金的 NAV 與總淨資產(含資料日期),
    股數 = 總淨資產 ÷ NAV。只有「當日」值 → 歷史由本腳本每天累積在 data/etf_history.json。
  - SPY:State Street 公開的 NAV 歷史 xlsx(含每日股數,完整歷史)。
  - Global X(GREK/NORW/ARGT)會擋程式請求(429)、VanEck(VNM)也拿不到 → 不納入。

輸出 data/stocks.json,格式沿用舊版(countries / segments),歷史不足的期間值為 null。
"""
from __future__ import annotations

import io
import json
import re
import sys
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
HIST = DATA / "etf_history.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
ISHARES_SCREENER = ("https://www.ishares.com/us/product-screener/product-screener-v3.1.jsn?"
                    "dcrPath=/templatedata/config/product-screener-v3/data/en/us-ishares/"
                    "ishares-product-screener-backend-config&siteEntryPassthrough=true")
SSGA_NAVHIST = ("https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/"
                "etfs/us/navhist-us-en-{t}.xlsx")
KEEP_DAYS = 400

COUNTRIES = {
    "SPY": "美國", "EWJ": "日本", "MCHI": "中國", "EWT": "台灣", "EWY": "韓國",
    "INDA": "印度", "EWU": "英國", "EWG": "德國", "EWQ": "法國",
    "EWI": "義大利", "EWP": "西班牙", "EWN": "荷蘭", "EWL": "瑞士",
    "EWD": "瑞典", "EPOL": "波蘭", "TUR": "土耳其",
    "EWC": "加拿大", "EWW": "墨西哥", "EWZ": "巴西",
    "EWA": "澳洲", "EWS": "新加坡", "EWH": "香港",
    "EWM": "馬來西亞", "THD": "泰國", "EIDO": "印尼", "EPHE": "菲律賓",
    "EIS": "以色列", "KSA": "沙烏地阿拉伯", "EZA": "南非",
}
# 區域 = 代表 ETF 加總(舊版是 Trackinsight 整個 segment,定義不同)
SEGMENTS = [
    ("us", "美國大型股（SPY）", ["SPY"]),
    ("japan", "日本（EWJ）", ["EWJ"]),
    ("china", "中國（MCHI＋FXI）", ["MCHI", "FXI"]),
    ("europe", "歐洲（IEUR＋IEV＋EZU）", ["IEUR", "IEV", "EZU"]),
    ("em", "新興市場（IEMG＋EEM）", ["IEMG", "EEM"]),
    ("latam", "拉丁美洲（ILF＋EWZ＋EWW）", ["ILF", "EWZ", "EWW"]),
    ("global", "全球（ACWI＋URTH）", ["ACWI", "URTH"]),
]
SSGA_TICKERS = {"SPY"}
SEG_MIN_ROWS = 2


def get(url, timeout=90):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def ymd(n: int) -> str:
    s = str(n)
    return f"{s[:4]}-{s[4:6]}-{s[6:]}"


def fetch_ishares(tickers):
    """回傳 {ticker: (date, shares, nav)}(當日值)。"""
    d = json.loads(get(ISHARES_SCREENER))
    by = {v.get("localExchangeTicker"): v for v in d.values()}
    out, missing = {}, []
    for t in tickers:
        v = by.get(t)
        try:
            nav = v["navAmount"]["r"]
            tna = v["totalNetAssetsFund"]["r"]
            nav_d = v["navAmountAsOf"]["r"]
            tna_d = v["totalNetAssetsFundAsOf"]["r"]
        except (TypeError, KeyError):
            missing.append(t)
            continue
        if nav and tna and nav_d == tna_d:
            out[t] = (ymd(nav_d), round(tna / nav), float(nav))
        else:
            missing.append(t)
    if missing:
        print(f"  iShares 缺: {missing}", file=sys.stderr)
    return out


def fetch_ssga(ticker):
    """SSGA NAV 歷史 xlsx(標準庫解析)→ {date: (shares, nav)}。"""
    z = zipfile.ZipFile(io.BytesIO(get(SSGA_NAVHIST.format(t=ticker.lower()))))
    ss = [re.sub(r"<[^>]+>", "", x) for x in
          re.findall(r"<si>.*?</si>", z.read("xl/sharedStrings.xml").decode("utf-8"), re.S)]
    sheet = z.read("xl/worksheets/sheet1.xml").decode("utf-8")
    out = {}
    for row in re.findall(r"<row[^>]*>(.*?)</row>", sheet, re.S):
        cells = {}
        for col, attrs, val in re.findall(r'<c r="([A-Z]+)\d+"([^>]*)>(?:<v>([^<]*)</v>)?', row):
            cells[col] = ss[int(val)] if 't="s"' in attrs and val else val
        try:
            dt = datetime.strptime(cells.get("A", ""), "%d-%b-%Y").date().isoformat()
            nav, shares = float(cells["B"]), float(cells["C"])
        except (ValueError, KeyError):
            continue
        if nav > 0 and shares > 0:
            out[dt] = (round(shares), nav)
    if len(out) < 30:
        raise RuntimeError(f"SSGA {ticker} 只解析到 {len(out)} 筆")
    return out


def daily_flows(series: dict) -> list[tuple[str, float]]:
    """{date: [shares, nav]} → [(date, flow US$m)],第一天沒有前值不算。"""
    ds = sorted(series)
    return [(d, (series[d][0] - series[p][0]) * series[d][1] / 1e6) for p, d in zip(ds, ds[1:])]


def window_sum(series, flows, start: date):
    """start(不含)之後的流量合計;歷史沒涵蓋到 start 就回 None。"""
    first = min(series) if series else None
    if not first or date.fromisoformat(first) > start:
        return None
    return round(sum(f for d, f in flows if date.fromisoformat(d) > start), 1)


def main():
    DATA.mkdir(exist_ok=True)
    hist = json.loads(HIST.read_text(encoding="utf-8")) if HIST.exists() else {}

    seg_tickers = {t for _, _, ts in SEGMENTS for t in ts}
    ishares = sorted((set(COUNTRIES) | seg_tickers) - SSGA_TICKERS)
    errors = []
    try:
        for t, (d, sh, nav) in fetch_ishares(ishares).items():
            hist.setdefault(t, {})[d] = [sh, nav]
    except Exception as e:  # noqa: BLE001
        errors.append(f"iShares: {e}")
    for t in SSGA_TICKERS:
        try:
            for d, (sh, nav) in fetch_ssga(t).items():
                hist.setdefault(t, {})[d] = [sh, nav]
        except Exception as e:  # noqa: BLE001
            errors.append(f"SSGA {t}: {e}")
    if errors:
        print("錯誤: " + "; ".join(errors), file=sys.stderr)
    if not hist:
        sys.exit("沒有任何資料")

    # 裁掉太舊的(SSGA 給的是完整歷史,只留 KEEP_DAYS)
    cutoff = (date.today() - timedelta(days=KEEP_DAYS)).isoformat()
    for t in hist:
        hist[t] = {d: v for d, v in hist[t].items() if d >= cutoff}
    tmp = HIST.with_suffix(".tmp")
    tmp.write_text(json.dumps(hist, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    tmp.replace(HIST)

    countries, history_days = [], {}
    for t, name in COUNTRIES.items():
        s = hist.get(t)
        if not s:
            continue
        last = max(s)
        asof = date.fromisoformat(last)
        fl = daily_flows(s)
        history_days[t] = (asof - date.fromisoformat(min(s))).days
        countries.append({
            "ticker": t, "country": name, "label": "", "asOf": last,
            "aum": round(s[last][0] * s[last][1] / 1e6, 1),
            "flow1w": window_sum(s, fl, asof - timedelta(days=7)),
            "flow1m": window_sum(s, fl, asof - timedelta(days=30)),
            "flow3m": window_sum(s, fl, asof - timedelta(days=91)),
            "flowYtd": window_sum(s, fl, date(asof.year - 1, 12, 31)),
            "flow1y": window_sum(s, fl, asof - timedelta(days=365)),
        })
    countries.sort(key=lambda x: -x["aum"])

    segments = []
    for key, name, members in SEGMENTS:
        per = [dict(daily_flows(hist[m])) for m in members if hist.get(m)]
        if len(per) != len(members):
            continue
        common = sorted(set.intersection(*(set(p) for p in per)))
        rows, cum = [], 0.0
        for d in common:
            f = round(sum(p[d] for p in per), 1)
            cum += f
            rows.append({"date": d, "flow": f, "cumulative": round(cum, 1)})
        if len(rows) >= SEG_MIN_ROWS:
            segments.append({"key": key, "name": name, "members": members, "rows": rows})

    out = {
        "unit": "US$m",
        "source": "iShares / State Street 官方公開資料（股數變化 × 淨值自行計算）",
        "method": "issuer",
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "historyFrom": "2026-11-30",
        "errors": errors,
        "countries": countries,
        "segments": segments,
        "watchlist": None,
    }
    (DATA / "stocks.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    ready = sum(1 for c in countries if c["flow1w"] is not None)
    print(f"{len(countries)} countries（1 週資料已就緒 {ready} 國）, segments={[s['key'] for s in segments]}, errors={len(errors)}")
    if errors and not countries:
        sys.exit(1)


if __name__ == "__main__":
    main()
