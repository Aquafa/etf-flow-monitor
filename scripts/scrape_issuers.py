"""各國股市 ETF 資金流 — 改用發行商公開資料自行計算(2026-11-30 起取代 scrape_stocks.py)。

為什麼換:Trackinsight 的 API 對所有非瀏覽器請求回 202 空回應(人機驗證),
GitHub Actions、伺服器、本機程式都拿不到;繞過人機驗證不做。

方法:淨流量 = 每日「流通股數變化 × 當日淨值」(業界計算 ETF 申贖流量的標準做法)。
  - iShares 歷史:每檔基金產品頁的「Data Download」(BlackRock get-fund-document,XML 試算表)
    內含 Historical 工作表 = 成立以來每日 NAV 與 Shares Outstanding → 直接回補完整歷史。
    (舊的 products/<id>/....ajax 下載連結 2026-11 已失效,只回產品頁 HTML。)
    歷史不足 / 有缺口 / 超過 FULL_REFRESH_DAYS 沒整包更新時才下載(每檔 2~4MB)。
  - iShares 當日:product screener JSON 一次回傳全部基金的 NAV 與總淨資產,股數 = 淨資產 ÷ NAV,
    補上最新一天(整包下載失敗時也靠它逐日累積)。
  - SPY:State Street 公開的 NAV 歷史 xlsx(含每日股數,完整歷史)。
  - Global X(GREK/ARGT)會擋程式請求(429)、VanEck(VNM)也拿不到 → 不納入;挪威改用 iShares ENOR。

歷史存在 data/etf_history.json(一行一天,git diff 才小),"_full" 記錄各檔最後一次整包下載日。
輸出 data/stocks.json,格式沿用舊版(countries / segments),歷史不足的期間值為 null。
任何來源失敗 → 照樣寫出能用的資料,但 exit 1 讓 workflow 紅燈。
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import time
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
HIST = DATA / "etf_history.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
BOT_UA = "etf-flow-monitor/1.0 (+https://github.com/Aquafa/etf-flow-monitor)"
ISHARES_SCREENER = ("https://www.ishares.com/us/product-screener/product-screener-v3.1.jsn?"
                    "dcrPath=/templatedata/config/product-screener-v3/data/en/us-ishares/"
                    "ishares-product-screener-backend-config&siteEntryPassthrough=true")
BLK_FUND_DOC = ("https://www.blackrock.com/varnish-api/blk-one01-product-data/product-data/api/v1/"
                "get-fund-document?appType=PRODUCT_PAGE&appSubType=ISHARES&targetSite=us-ishares"
                "&locale=en_US&portfolioId={pid}&component=fundDownload&userType=individual")
SSGA_NAVHIST = ("https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/"
                "etfs/us/navhist-us-en-{t}.xlsx")
KEEP_DAYS = 400
FULL_REFRESH_DAYS = 7

COUNTRIES = {
    "SPY": "美國", "EWJ": "日本", "MCHI": "中國", "EWT": "台灣", "EWY": "韓國",
    "INDA": "印度", "EWU": "英國", "EWG": "德國", "EWQ": "法國",
    "EWI": "義大利", "EWP": "西班牙", "EWN": "荷蘭", "EWL": "瑞士",
    "EWD": "瑞典", "ENOR": "挪威", "EPOL": "波蘭", "TUR": "土耳其",
    "EWC": "加拿大", "EWW": "墨西哥", "EWZ": "巴西",
    "EWA": "澳洲", "EWS": "新加坡", "EWH": "香港",
    "EWM": "馬來西亞", "THD": "泰國", "EIDO": "印尼", "EPHE": "菲律賓",
    "EIS": "以色列", "KSA": "沙烏地阿拉伯", "EZA": "南非",
}
EXCLUDED = "希臘 GREK、阿根廷 ARGT（Global X）、越南 VNM（VanEck）發行商封鎖程式存取，不納入"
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


def get(url, timeout=90, ua=UA):
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def ymd(n: int) -> str:
    s = str(n)
    return f"{s[:4]}-{s[4:6]}-{s[6:]}"


def _num(x: str) -> float:
    return float(x.replace(",", "").strip())


def fetch_ishares(tickers):
    """回傳 ({ticker: (date, shares, nav)}(當日值), {ticker: portfolioId})。"""
    d = json.loads(get(ISHARES_SCREENER))
    by = {v.get("localExchangeTicker"): v for v in d.values()}
    pids = {v.get("localExchangeTicker"): pid for pid, v in d.items()
            if v.get("localExchangeTicker") in tickers}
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
            # 淨資產 ÷ NAV 有尾差;iShares 股數是申購單位的整數倍 → 四捨五入到千股
            out[t] = (ymd(nav_d), int(round(tna / nav, -3)), float(nav))
        else:
            missing.append(t)
    if missing:
        print(f"  iShares screener 缺: {missing}", file=sys.stderr)
    return out, pids


def fetch_ishares_history(pid) -> dict:
    """iShares Data Download 的 Historical 工作表 → {date: (shares, nav)}(成立以來每日)。"""
    text = get(BLK_FUND_DOC.format(pid=pid), timeout=120, ua=BOT_UA).decode("utf-8", "replace")
    m = re.search(r'<ss:Worksheet ss:Name="Historical">(.*?)</ss:Worksheet>', text, re.S)
    if not m:
        raise RuntimeError("沒有 Historical 工作表")
    rows = re.findall(r"<ss:Row[^>]*>(.*?)</ss:Row>", m.group(1), re.S)

    def cells(r):
        return [re.sub(r"<[^>]+>", "", c).strip()
                for c in re.findall(r"<ss:Cell[^>]*>(.*?)</ss:Cell>", r, re.S)]

    head = cells(rows[0]) if rows else []
    try:
        i_d, i_nav, i_sh = head.index("As Of"), head.index("NAV per Share"), head.index("Shares Outstanding")
    except ValueError:
        raise RuntimeError(f"Historical 欄位變了: {head}") from None
    out = {}
    for r in rows[1:]:
        c = cells(r)
        try:
            dt = datetime.strptime(c[i_d], "%b %d, %Y").date().isoformat()
            nav, shares = _num(c[i_nav]), _num(c[i_sh])
        except (ValueError, IndexError):
            continue
        if nav > 0 and shares > 0:
            out[dt] = (round(shares), nav)
    if len(out) < 30:
        raise RuntimeError(f"Historical 只解析到 {len(out)} 筆")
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


def needs_full(series: dict, last_full: str | None, today: date) -> bool:
    """歷史不夠一年、最新一筆離今天太久(有缺口)、或太久沒整包更新 → 重新下載完整歷史。"""
    if not series or not last_full:
        return True
    first, last = date.fromisoformat(min(series)), date.fromisoformat(max(series))
    return ((last - first).days < 366 or (today - last).days > 5
            or (today - date.fromisoformat(last_full)).days >= FULL_REFRESH_DAYS)


def write_hist(hist: dict):
    """一行一天:每天只多幾十行 diff,不會每次 commit 都整個檔案重寫。寫 tmp 驗證後再取代。"""
    keys = sorted(hist)
    parts = []
    for t in keys:
        v = hist[t]
        if t == "_full":
            parts.append(f'"{t}":' + json.dumps(v, sort_keys=True))
        else:
            body = ",\n".join(f'"{d}":{json.dumps(v[d])}' for d in sorted(v))
            parts.append(f'"{t}":{{\n{body}\n}}')
    tmp = HIST.with_suffix(".tmp")
    tmp.write_text("{\n" + ",\n".join(parts) + "\n}\n", encoding="utf-8")
    json.loads(tmp.read_text(encoding="utf-8"))  # 寫壞就不覆蓋
    tmp.replace(HIST)


def main():
    DATA.mkdir(exist_ok=True)
    hist = json.loads(HIST.read_text(encoding="utf-8")) if HIST.exists() else {}
    full_at = hist.pop("_full", {})
    today = datetime.now(timezone.utc).date()

    seg_tickers = {t for _, _, ts in SEGMENTS for t in ts}
    ishares = sorted((set(COUNTRIES) | seg_tickers) - SSGA_TICKERS)
    errors = []
    current, pids = {}, {}
    try:
        current, pids = fetch_ishares(ishares)
    except Exception as e:  # noqa: BLE001
        errors.append(f"iShares screener: {e}")
    fulls = 0
    force = os.environ.get("FORCE_FULL") == "1"  # workflow 手動執行可勾選:全部重新整包下載
    for t in ishares:
        if not force and not needs_full(hist.get(t, {}), full_at.get(t), today):
            continue
        if t not in pids:
            if current or not errors:  # screener 整個掛掉時上面已記過錯
                errors.append(f"iShares {t}: 找不到 portfolioId")
            continue
        # 連續下載時偶爾回傳空的 Historical 工作表(實測 34 檔中 4 檔,重抓就正常)→ 間隔＋重試
        for attempt in range(3):
            time.sleep(2 if attempt == 0 else 15)
            try:
                hist[t] = {d: [sh, nav] for d, (sh, nav) in fetch_ishares_history(pids[t]).items()}
                full_at[t] = today.isoformat()
                fulls += 1
                break
            except Exception as e:  # noqa: BLE001
                err = e
        else:
            errors.append(f"iShares {t} 歷史: {err}")
    for t, (d, sh, nav) in current.items():
        s = hist.setdefault(t, {})
        if d not in s:  # 整包歷史已有的日子以整包(精確股數)為準
            s[d] = [sh, nav]
    print(f"iShares 整包歷史下載 {fulls} 檔")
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

    # 裁掉太舊的(整包歷史從成立日起,只留 KEEP_DAYS)
    cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
    for t in hist:
        hist[t] = {d: v for d, v in hist[t].items() if d >= cutoff}
    write_hist({**hist, "_full": full_at})

    countries = []
    for t, name in COUNTRIES.items():
        s = hist.get(t)
        if not s:
            continue
        last = max(s)
        asof = date.fromisoformat(last)
        fl = daily_flows(s)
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
        "historyFrom": min((min(s) for s in hist.values() if s), default=None),
        "excluded": EXCLUDED,
        "errors": errors,
        "countries": countries,
        "segments": segments,
        "watchlist": None,
    }
    tmp = DATA / "stocks.json.tmp"
    tmp.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    tmp.replace(DATA / "stocks.json")
    ready = sum(1 for c in countries if c["flow1y"] is not None)
    print(f"{len(countries)} countries（1 年資料齊全 {ready} 國）, "
          f"segments={[s['key'] for s in segments]}, errors={len(errors)}")
    # 任何來源失敗都讓 workflow 紅燈;能用的資料上面已寫出,commit 步驟用 if: always() 照樣提交
    if errors or not countries:
        sys.exit(1)


if __name__ == "__main__":
    main()
