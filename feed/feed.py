#!/usr/bin/env python3
"""市場熱力圖資料收集器 — 跑在大阪 Oracle 主機,cron 每 5 分鐘。

只用 Python 標準庫,不呼叫任何 AI。產出 feed.json:
  news     中英文財經/幣圈新聞(關鍵字規則分類 + 多空詞判斷)
  tw       台股市值前 N 大的盤中報價(TWSE 公開 API)+ 加權指數
  indices  全球指數 / 期貨 / 宏觀(Yahoo spark,一次多檔)
然後 force-push 到 repo 的 `feed` 分支(單一 commit,不累積歷史),
網頁從 raw.githubusercontent.com 讀。

用法:
  python3 feed.py               收集 + 推送
  python3 feed.py --no-push     只產生 out/feed.json(測試用)
"""
from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
CACHE = HERE / "cache"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
TPE = timezone(timedelta(hours=8))
NOW = datetime.now(timezone.utc)
NEWS_KEEP_H = 36
TW_TOP_N = 90
REPO = "git@github.com:Aquafa/etf-flow-monitor.git"
BRANCH = "feed"
DEPLOY_KEY = Path.home() / ".ssh" / "feed_deploy"


def log(msg):
    print(f"{NOW:%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def get(url, timeout=20, accept=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **({"Accept": accept} if accept else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def get_json(url, timeout=20):
    return json.loads(get(url, timeout, "application/json"))


def write_atomic(path: Path, data: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, path)


# ───────────────────────── 新聞 ─────────────────────────

RSS_SOURCES = [
    # (代號, 顯示名, 語言, 網址)
    ("blocktempo", "動區", "zh", "https://www.blocktempo.com/feed/"),
    ("udn", "經濟日報", "zh", "https://money.udn.com/rssfeed/news/1001/5590?ch=money"),
    ("coindesk", "CoinDesk", "en", "https://www.coindesk.com/arc/outboundfeeds/rss"),
    ("cointelegraph", "Cointelegraph", "en", "https://cointelegraph.com/rss"),
    ("theblock", "The Block", "en", "https://www.theblock.co/rss.xml"),
    ("decrypt", "Decrypt", "en", "https://decrypt.co/feed"),
    ("cnbc", "CNBC", "en", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114"),
    ("marketwatch", "MarketWatch", "en", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    ("bbc", "BBC Business", "en", "https://feeds.bbci.co.uk/news/business/rss.xml"),
]
CNYES = [  # 鉅亨網 JSON API
    ("headline", "鉅亨頭條"), ("tw_stock", "鉅亨台股"), ("wd_stock", "鉅亨國際股"), ("bc", "鉅亨區塊鏈"),
]

# 主題 → 關鍵字。英文用單字邊界比對(不分大小寫;結尾 * = 前綴比對),中文直接子字串。
# 中文刻意避開會誤中的短詞:「利率」會中「毛利率」、「殖利率」會中個股「高殖利率」、「衝突」會中「利益衝突」。
TOPICS = {
    "BTC": ["比特幣", "BTC", "bitcoin"],
    "ETH": ["以太坊", "以太幣", "ETH", "ether", "ethereum"],
    "山寨幣": ["Solana", "SOL", "XRP", "瑞波", "狗狗幣", "Dogecoin", "DOGE", "altcoin", "山寨", "memecoin", "迷因幣", "BNB", "幣安幣"],
    "穩定幣/監管": ["穩定幣", "stablecoin", "USDT", "USDC", "SEC", "CFTC", "監管", "regulation", "regulator", "金管會"],
    "加密市場": ["加密", "crypto*", "區塊鏈", "blockchain", "幣圈", "DeFi", "代幣", "Binance", "幣安", "Coinbase", "交易所", "預測市場", "prediction market*"],
    "加密ETF": ["比特幣ETF", "以太坊ETF", "現貨ETF", "spot ETF", "bitcoin ETF", "ether ETF", "IBIT"],
    "駭客/爆雷": ["駭客", "被盜", "盜走", "hack*", "exploit*", "stolen", "爆雷", "破產", "bankrupt*", "liquidation*", "清算", "爆倉"],
    "聯準會/利率": ["聯準會", "Fed", "FOMC", "Powell", "鮑爾", "降息", "升息", "基準利率", "利率決策", "利率政策", "rate cut*", "rate hike*",
                 "interest rate*", "Treasury yield*", "公債殖利率", "美債殖利率", "債殖利率", "美債", "公債"],
    "通膨/數據": ["CPI", "PCE", "通膨", "inflation", "非農", "payroll", "就業", "jobs report", "失業率", "unemployment", "GDP", "PMI", "零售銷售", "retail sales"],
    "關稅/貿易": ["關稅", "tariff", "貿易戰", "trade war", "出口管制", "export control", "trade deal", "貿易協議"],
    "地緣政治": ["戰爭", "war", "wars", "軍事衝突", "武裝衝突", "軍演", "飛彈", "missile", "制裁", "sanction", "以色列", "Israel", "伊朗", "Iran", "烏克蘭", "Ukraine", "俄羅斯", "Russia", "台海", "中東", "Middle East", "Gaza", "加薩",
             "Hormuz", "荷莫茲", "霍爾木茲", "IRGC", "北韓", "North Korea", "NATO", "北約", "國防", "defense"],
    "AI/半導體": ["AI", "人工智慧", "輝達", "Nvidia", "晶片", "chip", "chips", "半導體", "semiconductor", "台積電", "TSMC", "AMD", "博通", "Broadcom", "OpenAI", "伺服器",
                  "PCB", "HBM", "CoWoS", "GB300", "GB200", "資料中心", "data center*", "機器人", "robot*", "DeepSeek", "Anthropic"],
    "科技巨頭": ["蘋果", "Apple", "微軟", "Microsoft", "谷歌", "Google", "Alphabet", "亞馬遜", "Amazon", "Meta", "特斯拉", "Tesla", "馬斯克", "Musk"],
    "台股": ["台股", "加權指數", "櫃買", "外資", "投信", "鴻海", "聯發科", "台達電", "廣達", "金控"],
    "美股": ["美股", "華爾街", "Wall Street", "S&P 500", "S&P", "Nasdaq", "那斯達克", "道瓊", "Dow", "標普"],
    "中國/港股": ["中國", "China", "Chinese", "陸股", "A股", "港股", "恆生", "Hang Seng", "人民幣", "yuan", "Beijing", "北京", "習近平", "Xi Jinping"],
    "日韓": ["日本", "Japan", "日銀", "BOJ", "日圓", "yen", "日經", "Nikkei", "韓國", "Korea", "KOSPI", "三星", "Samsung"],
    "原油/黃金": ["原油", "油價", "oil", "crude", "OPEC", "黃金", "金價", "gold"],
    "川普": ["川普", "Trump", "白宮", "White House"],
}
BULL = ["大漲", "飆", "漲", "創高", "新高", "反彈", "利多", "流入", "上調", "走高", "勁揚", "攀升", "看漲", "突破", "上攻",
        "surge*", "soar*", "rally", "rallies", "rallied", "jump*", "gain*", "rise", "rises", "rising", "climb*",
        "record high*", "beat*", "upgrade*", "inflow*", "bullish", "rebound*", "boost*", "tops"]
BEAR = ["跌", "重挫", "暴跌", "崩", "下滑", "利空", "流出", "下調", "走低", "疲軟", "回落", "看跌", "賣壓", "警告",
        "plunge*", "slump*", "tumbl*", "fall", "falls", "falling", "drop*", "slide*", "sink*", "crash*", "loss*",
        "downgrade*", "outflow*", "sell-off*", "selloff*", "bearish", "fear*", "warn*", "layoff*"]
BREAKING = ["快訊", "突發", "breaking", "just in", "urgent"]
# 「漲跌」同時含漲與跌 → 先移除再判斷
NEUTRAL_ZH = ["漲跌", "跌漲"]


def _compile(words):
    zh = [w for w in words if re.search(r"[一-鿿]", w)]
    en = [w for w in words if w not in zh]
    alts = [re.escape(w[:-1]) + r"[A-Za-z]*" if w.endswith("*") else re.escape(w) + r"(?![A-Za-z])" for w in en]
    pat_en = re.compile(r"(?<![A-Za-z])(" + "|".join(alts) + r")", re.I) if en else None
    return zh, pat_en


TOPIC_RX = {k: _compile(v) for k, v in TOPICS.items()}
BULL_RX, BEAR_RX, BRK_RX = _compile(BULL), _compile(BEAR), _compile(BREAKING)
CASE_SENSITIVE = {"SOL", "ETH", "BTC", "SEC", "AI", "Fed", "Dow", "Meta", "DOGE", "BNB", "Apple", "Musk"}


def _hits(text, rx):
    zh, en = rx
    n = sum(text.count(w) for w in zh)
    if en:
        for m in en.finditer(text):
            w = m.group(1)
            # 短縮寫要大小寫完全相符,避免 "sol"、"ai"、"fed up" 誤判
            if any(w.lower() == c.lower() for c in CASE_SENSITIVE) and w not in CASE_SENSITIVE:
                continue
            n += 1
    return n


def classify(title):
    tags = [k for k, rx in TOPIC_RX.items() if _hits(title, rx)]
    t = title
    for w in NEUTRAL_ZH:
        t = t.replace(w, "")
    s = _hits(t, BULL_RX) - _hits(t, BEAR_RX)
    return tags, (1 if s > 0 else -1 if s < 0 else 0), bool(_hits(title, BRK_RX))


def _text(el, tag):
    x = el.find(tag)
    return (x.text or "").strip() if x is not None and x.text else ""


def fetch_rss(code, name, lang, url):
    root = ET.fromstring(get(url))
    out = []
    for it in root.iter("item"):
        title = html.unescape(re.sub(r"<[^>]+>", "", _text(it, "title")))
        link = _text(it, "link")
        pub = _text(it, "pubDate") or _text(it, "{http://purl.org/dc/elements/1.1/}date")
        try:
            ts = parsedate_to_datetime(pub).timestamp() if "," in pub or pub[:3].isalpha() else \
                datetime.fromisoformat(pub.replace("Z", "+00:00")).timestamp()
        except Exception:  # noqa: BLE001
            ts = NOW.timestamp()
        if title and link:
            out.append({"t": int(ts), "src": name, "lang": lang, "title": title, "url": link})
    return out


def fetch_cnyes(cat, name):
    d = get_json(f"https://api.cnyes.com/media/api/v1/newslist/category/{cat}?limit=30")
    return [{"t": int(x["publishAt"]), "src": name, "lang": "zh", "title": html.unescape(x["title"]),
             "url": f"https://news.cnyes.com/news/id/{x['newsId']}"} for x in d["items"]["data"]]


def collect_news():
    old = {}
    f = CACHE / "news.json"
    if f.exists():
        for n in json.loads(f.read_text(encoding="utf-8")):
            old[n["url"]] = n
    status = {}
    jobs = [(c, (lambda c=c, n=n, l=l, u=u: fetch_rss(c, n, l, u))) for c, n, l, u in RSS_SOURCES]
    jobs += [(f"cnyes_{c}", (lambda c=c, n=n: fetch_cnyes(c, n))) for c, n in CNYES]
    for code, fn in jobs:
        try:
            items = fn()
            status[code] = len(items)
            for n in items:
                if n["url"] not in old:
                    n["tags"], n["s"], n["brk"] = classify(n["title"])
                    old[n["url"]] = n
        except Exception as e:  # noqa: BLE001
            status[code] = f"ERR {type(e).__name__}"
            log(f"news {code} 失敗: {e}")
    cutoff = NOW.timestamp() - NEWS_KEEP_H * 3600
    future = NOW.timestamp() + 600
    seen_titles, keep = set(), []
    for n in sorted(old.values(), key=lambda x: -x["t"]):
        key = re.sub(r"\W", "", n["title"].lower())[:40]
        if n["t"] < cutoff or key in seen_titles:
            continue
        n["t"] = min(n["t"], int(future))
        seen_titles.add(key)
        keep.append(n)
    write_atomic(f, json.dumps(keep, ensure_ascii=False))
    return keep, status


# ───────────────────────── 台股 ─────────────────────────

TW_INDUSTRY = {
    "01": "水泥", "02": "食品", "03": "塑膠", "04": "紡織", "05": "電機機械", "06": "電器電纜", "08": "玻璃陶瓷",
    "09": "造紙", "10": "鋼鐵", "11": "橡膠", "12": "汽車", "14": "建材營造", "15": "航運", "16": "觀光餐旅",
    "17": "金融保險", "18": "貿易百貨", "19": "綜合", "20": "其他", "21": "化學", "22": "生技醫療", "23": "油電燃氣",
    "24": "半導體", "25": "電腦週邊", "26": "光電", "27": "通信網路", "28": "電子零組件", "29": "電子通路",
    "30": "資訊服務", "31": "其他電子", "35": "綠能環保", "36": "數位雲端", "37": "運動休閒", "38": "居家生活",
}


def tw_universe():
    """市值前 N 大上市公司(每天更新一次)。市值 = 已發行股數 × 前一日收盤。"""
    f = CACHE / "tw_universe.json"
    today = NOW.astimezone(TPE).strftime("%Y-%m-%d")
    if f.exists():
        u = json.loads(f.read_text(encoding="utf-8"))
        if u.get("date") == today:
            return u["stocks"]
    try:
        basic = get_json("https://openapi.twse.com.tw/v1/opendata/t187ap03_L", 60)
        day = get_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", 60)
    except Exception as e:  # noqa: BLE001
        log(f"tw universe 失敗: {e}")
        return json.loads(f.read_text(encoding="utf-8"))["stocks"] if f.exists() else []
    close = {}
    for r in day:
        try:
            close[r["Code"]] = float(r["ClosingPrice"])
        except (ValueError, KeyError):
            pass
    rows = []
    for r in basic:
        code = r["公司代號"].strip()
        try:
            shares = int(r["已發行普通股數或TDR原股發行股數"])
        except ValueError:
            continue
        if code in close and shares > 0:
            rows.append({"c": code, "n": r["公司簡稱"].strip(), "ind": TW_INDUSTRY.get(r["產業別"], "其他"),
                         "cap": round(shares * close[code] / 1e8)})  # 億元
    rows.sort(key=lambda x: -x["cap"])
    stocks = rows[:TW_TOP_N]
    write_atomic(f, json.dumps({"date": today, "stocks": stocks}, ensure_ascii=False))
    return stocks


def _num(x):
    try:
        v = float(x)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def collect_tw():
    stocks = tw_universe()
    f = CACHE / "tw_last.json"
    last = json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
    tpe = NOW.astimezone(TPE)
    in_session = tpe.weekday() < 5 and (8, 55) <= (tpe.hour, tpe.minute) <= (13, 45)
    if last and not in_session and last.get("stocks"):
        return last  # 收盤後沿用最後快照,不打 API
    quotes = {}
    codes = ["t00"] + [s["c"] for s in stocks]
    for i in range(0, len(codes), 45):
        chunk = codes[i:i + 45]
        q = "|".join(f"tse_{c}.tw" for c in chunk)
        try:
            d = get_json("https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch=" + urllib.parse.quote(q, safe="|_."))
            for m in d.get("msgArray", []):
                quotes[m["c"]] = m
        except Exception as e:  # noqa: BLE001
            log(f"tw quote 失敗: {e}")
        time.sleep(0.5)
    if not quotes:
        return last or {}
    out = []
    for s in stocks:
        m = quotes.get(s["c"])
        if not m:
            continue
        y = _num(m.get("y"))
        z = _num(m.get("z")) or _num((m.get("b") or "").split("_")[0]) or y
        if y and z:
            out.append({**s, "p": z, "chg": round((z / y - 1) * 100, 2)})
    idx = quotes.get("t00", {})
    iy, iz = _num(idx.get("y")), _num(idx.get("z"))
    res = {
        "time": f"{idx.get('d', '')} {idx.get('t', '')}".strip(),
        "index": {"p": iz, "chg": round((iz / iy - 1) * 100, 2)} if iy and iz else None,
        "stocks": out,
    }
    write_atomic(f, json.dumps(res, ensure_ascii=False))
    return res


# ───────────────────────── 全球指數 ─────────────────────────

INDICES = [
    # (Yahoo 代號, 中文名, 區域)
    ("^GSPC", "標普500", "美洲"), ("^IXIC", "那斯達克", "美洲"), ("^DJI", "道瓊", "美洲"),
    ("^SOX", "費城半導體", "美洲"), ("^RUT", "羅素2000", "美洲"), ("ES=F", "標普期貨", "美洲"), ("NQ=F", "那指期貨", "美洲"),
    ("^TWII", "台灣加權", "亞太"), ("^N225", "日經225", "亞太"), ("^KS11", "韓國綜合", "亞太"), ("^HSI", "恆生", "亞太"),
    ("000001.SS", "上證", "亞太"), ("^STI", "新加坡", "亞太"), ("^BSESN", "印度Sensex", "亞太"), ("^AXJO", "澳洲200", "亞太"),
    ("^GDAXI", "德國DAX", "歐洲"), ("^FTSE", "英國富時", "歐洲"), ("^FCHI", "法國CAC", "歐洲"), ("^STOXX50E", "歐洲50", "歐洲"),
    ("^VIX", "VIX恐慌", "宏觀"), ("^TNX", "美10年債殖利率", "宏觀"), ("DX-Y.NYB", "美元指數", "宏觀"),
    ("GC=F", "黃金", "宏觀"), ("CL=F", "原油", "宏觀"), ("JPY=X", "美元/日圓", "宏觀"), ("TWD=X", "美元/台幣", "宏觀"),
]


def collect_indices():
    out = []
    meta = {s: (n, r) for s, n, r in INDICES}
    syms = [s for s, _, _ in INDICES]
    for i in range(0, len(syms), 13):
        chunk = syms[i:i + 13]
        url = ("https://query1.finance.yahoo.com/v8/finance/spark?range=1d&interval=15m&symbols="
               + urllib.parse.quote(",".join(chunk)))
        try:
            d = get_json(url)
        except Exception as e:  # noqa: BLE001
            log(f"indices 失敗: {e}")
            continue
        for s in chunk:
            x = d.get(s)
            if not x:
                continue
            closes = [c for c in (x.get("close") or []) if c is not None]
            prev = x.get("chartPreviousClose") or x.get("previousClose")
            price = closes[-1] if closes else None
            if not (prev and price):
                continue
            n, r = meta[s]
            out.append({"sym": s, "name": n, "region": r, "p": round(price, 4),
                        "chg": round((price / prev - 1) * 100, 2), "t": x.get("end"),
                        "spark": [round(c, 4) for c in closes[-40:]]})
        time.sleep(1)
    if out:
        write_atomic(CACHE / "indices_last.json", json.dumps(out, ensure_ascii=False))
        return out
    f = CACHE / "indices_last.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else []


# ───────────────────────── 發佈 ─────────────────────────

def push(path: Path):
    """把 feed.json 以單一 orphan commit force-push 到 feed 分支。"""
    work = HERE / "push"
    env = {**os.environ,
           "GIT_SSH_COMMAND": f"ssh -i {DEPLOY_KEY} -o BatchMode=yes -o IdentitiesOnly=yes",
           "GIT_AUTHOR_NAME": "market-feed", "GIT_AUTHOR_EMAIL": "feed@localhost",
           "GIT_COMMITTER_NAME": "market-feed", "GIT_COMMITTER_EMAIL": "feed@localhost"}

    def git(*a):
        return subprocess.run(["git", *a], cwd=work, env=env, capture_output=True, text=True, timeout=90)

    if not (work / ".git").exists():
        work.mkdir(exist_ok=True)
        git("init", "-q")
    (work / "feed.json").write_bytes(path.read_bytes())
    git("checkout", "-q", "--orphan", "tmp")
    git("add", "feed.json")
    git("commit", "-q", "-m", f"feed {NOW:%Y-%m-%d %H:%M}Z")
    r = git("push", "-q", "-f", REPO, f"HEAD:refs/heads/{BRANCH}")
    git("branch", "-q", "-M", "tmp", "main")
    if r.returncode != 0:
        log(f"push 失敗: {r.stderr.strip()[:300]}")
        return False
    return True


def main():
    t0 = time.time()
    news, status = collect_news()
    tw = collect_tw()
    indices = collect_indices()
    feed = {
        "updated": int(NOW.timestamp()),
        "news": news[:400],
        "news_status": status,
        "tw": tw,
        "indices": indices,
    }
    f = OUT / "feed.json"
    write_atomic(f, json.dumps(feed, ensure_ascii=False, separators=(",", ":")))
    pushed = push(f) if "--no-push" not in sys.argv else None
    log(f"news={len(news)} tw={len(tw.get('stocks', []))} indices={len(indices)} "
        f"size={f.stat().st_size // 1024}KB push={pushed} {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
