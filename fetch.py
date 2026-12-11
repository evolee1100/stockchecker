#!/usr/bin/env python3
"""每日抓取股票資料，寫入 data/data.json 供 index.html 讀取。

只用 Python 標準函式庫，不需要 pip install。
資料來源：Yahoo Finance chart API（免費、免金鑰）。
"""

import json
import re
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import analyze
import buyzone
import digest
import epf
import dividend
import fundamentals
import market
import news
import palm
import translate

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
MYT = timezone(timedelta(hours=8))  # 馬來西亞時間
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"

CHART_URL = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
    "?range=1y&interval=1d&events=div"
)
# 五年份另外抓週線。五年的日線 x 46 檔會讓 data.js 膨脹到 4-5MB，
# 手機載入太慢；週線只有 260 點，長區間看趨勢也夠了。
# 實際抓十年：歷史低點參考價（buyzone.py）要看歷年低點，五年太短。
# 只有近五年存進 series_w 給圖表用，前五年算完參考價就丟掉，資料檔大小不變。
CHART_URL_5Y = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
    "?range=10y&interval=1wk&events=div"
)


def http_json(url, tries=3):
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - 想看到所有失敗原因
            last = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("抓取失敗 {}: {}".format(url, last))


def _round(v):
    """依數量級取合理精度。指數存成 26506.9902 這種四位小數沒有意義，
    而 RM0.655 這種又不能少於三位。"""
    a = abs(v)
    return round(v, 2 if a >= 100 else (3 if a >= 1 else 4))


def pct(now, then):
    if now is None or then is None or then == 0:
        return None
    return round((now / then - 1) * 100, 2)


def fetch_one(stock):
    sym = stock["symbol"]
    raw = http_json(CHART_URL.format(sym=urllib.parse.quote(sym)))
    result = raw["chart"]["result"][0]
    meta = result["meta"]
    ts = result["timestamp"]
    quote = result["indicators"]["quote"][0]

    # 去掉沒有成交的空日子
    series = []
    for i, t in enumerate(ts):
        close = quote["close"][i]
        if close is None:
            continue
        series.append(
            {
                "date": datetime.fromtimestamp(t, MYT).strftime("%Y-%m-%d"),
                "close": round(close, 4),
                "volume": quote["volume"][i] or 0,
                "high": round(quote["high"][i], 4) if quote["high"][i] else None,
                "low": round(quote["low"][i], 4) if quote["low"][i] else None,
            }
        )

    closes = [p["close"] for p in series]
    vols = [p["volume"] for p in series]
    last = closes[-1] if closes else None

    def back(n):
        return closes[-1 - n] if len(closes) > n else None

    # 成交量相對過去 20 日均量，用來看「今天是不是有異常大單在賣」
    recent_vol = vols[-1] if vols else 0
    avg_vol_20 = sum(vols[-21:-1]) / 20 if len(vols) > 21 else None
    vol_ratio = round(recent_vol / avg_vol_20, 2) if avg_vol_20 else None

    divs = []
    for ev in (result.get("events", {}) or {}).get("dividends", {}).values():
        divs.append(
            {
                "date": datetime.fromtimestamp(ev["date"], MYT).strftime("%Y-%m-%d"),
                "amount": ev["amount"],
            }
        )
    divs.sort(key=lambda d: d["date"])

    hi52 = meta.get("fiftyTwoWeekHigh")
    lo52 = meta.get("fiftyTwoWeekLow")

    # 五年週線，長區間用
    weekly, divs10 = [], []
    try:
        wraw = http_json(CHART_URL_5Y.format(sym=urllib.parse.quote(sym)), tries=2)
        wres = wraw["chart"]["result"][0]
        wq = wres["indicators"]["quote"][0]
        for i, t in enumerate(wres["timestamp"]):
            c = wq["close"][i]
            if c is None:
                continue
            weekly.append({"date": datetime.fromtimestamp(t, MYT).strftime("%Y-%m-%d"),
                           "close": _round(c)})
        # 十年派息紀錄，股息體檢（dividend.py）用。上面一年日線的派息只有近一年，看不出趨勢
        for ev in (wres.get("events", {}) or {}).get("dividends", {}).values():
            divs10.append({"date": datetime.fromtimestamp(ev["date"], MYT).strftime("%Y-%m-%d"),
                           "amount": ev["amount"]})
    except Exception:
        pass

    # 近 12 個月派息：跟股息體檢同一個算法，除息日每年差幾天也不會跳（見 dividend.ttm）。
    # 要往回看 12 個月多一點，所以用十年紀錄；抓不到才用一年日線附帶的派息
    merged = {d["date"]: d for d in divs10}
    merged.update({d["date"]: d for d in divs})
    ttm_div = round(dividend.ttm(list(merged.values()), datetime.now(MYT).date())[0], 4)

    # 歷史低點參考價用完整十年；圖表與 3 年／5 年漲跌幅只用近五年（跟以前抓 range=5y 一樣）
    buy_zone = div_info = None
    if buyzone.applicable(stock):
        try:
            buy_zone = buyzone.build(weekly, series, datetime.now(MYT).date())
        except Exception as exc:  # noqa: BLE001 - 參考價算不出來不能拖垮整檔
            print("    參考價計算失敗 {}: {}".format(sym, exc), flush=True)
        try:
            div_info = dividend.build(divs10, weekly, datetime.now(MYT).date())
        except Exception as exc:  # noqa: BLE001
            print("    股息體檢失敗 {}: {}".format(sym, exc), flush=True)
    cut5 = (datetime.now(MYT) - timedelta(days=5 * 365 + 2)).strftime("%Y-%m-%d")
    weekly = [p for p in weekly if p["date"] >= cut5]
    fund = {}
    if stock.get("sa"):
        fund = fundamentals.fetch(stock["sa"])

    feed = news.fetch(stock)

    # 英文資訊統一轉成中文；翻不出來的保留原文，兩邊都留著讓網頁可以切換
    for i, a in enumerate(feed["articles"]):
        a["title_zh"] = translate.text_zh(a["title"])
        # 只取前 3 則的內文：解析網址要打兩次請求，加上抓文與翻譯成本不低，
        # 舊聞點連結看就好
        if i < 3:
            real = news.resolve_google_url(a["url"])
            if real != a["url"]:
                a["source_url"] = real
            body = news.article_body(real)
            if body:
                a["body"] = body
                a["body_zh"] = translate.paragraph_zh(body)
    for i, f in enumerate(feed["filings"]):
        f["title_zh"] = translate.filing_title(f["title"])
        f["source_zh"] = translate.category(f["source"])
        # 持股變動類抓多一點（最多 8 則）：它靠規則解析、不送翻譯，成本低。
        # 原本一律只抓 3 則，導致過半的異動股數解析不出來，加總系統性少算。
        # 其他類型維持 3 則，因為要送去翻譯。
        holding = any(k in (f.get("title_zh") or "") for k in ("持股變動", "權益變動"))
        if i < (8 if holding else 3):
            body_en, info = news.announcement_body(f["url"])
            if isinstance(info, dict):       # 持股變動：規則解析出的結構化結果
                f["body_zh"] = info["text"]
                # key 用來去重：同一筆成交會被第138條與第219條各公告一次
                f["move"] = {k: info[k] for k in ("key", "holder", "act", "shares", "pct")}
            elif body_en and i < 3:
                f["body"] = body_en
                f["body_zh"] = translate.paragraph_zh(body_en)

    if fund.get("analyst_rating"):
        fund["analyst_rating_zh"] = translate.rating(fund["analyst_rating"])
    for k in ("ex_div_date", "earnings_date"):
        if fund.get(k):
            fund[k] = translate.date_zh(fund[k])

    return {
        "symbol": sym,
        "sa": stock.get("sa"),
        # 網頁即時搜尋新聞要用：大馬中文報的稱呼（簡體，例如「马银行」）與英文別名
        "zh": stock.get("zh", []),
        "aliases": stock.get("aliases", []),
        "name": stock.get("name") or meta.get("shortName") or sym,
        "note": stock.get("note", ""),
        "sector": stock.get("sector", "其他"),
        "is_index": bool(stock.get("is_index")),
        "unit": stock.get("unit", ""),
        "dp": stock.get("dp"),          # 指定小數位，穩定幣需要看到第 4 位
        "fundamentals": fund,
        "articles": feed["articles"],
        "filings": feed["filings"],
        "currency": meta.get("currency", ""),
        "price": round(last, 4) if last else None,
        "prev_close": back(1),
        "change_pct_1d": pct(last, back(1)),
        "change_pct_5d": pct(last, back(5)),
        "change_pct_1m": pct(last, back(21)),
        "change_pct_3m": pct(last, back(63)),
        "change_pct_1y": pct(last, closes[0] if closes else None),
        "day_high": meta.get("regularMarketDayHigh"),
        "day_low": meta.get("regularMarketDayLow"),
        "volume": recent_vol,
        "avg_volume_20d": int(avg_vol_20) if avg_vol_20 else None,
        "volume_ratio": vol_ratio,
        "high_52w": hi52,
        "low_52w": lo52,
        "off_52w_high": pct(last, hi52),
        # 用收盤序列比對，不用盤中 fiftyTwoWeekLow（收盤價幾乎不可能剛好等於盤中最低）
        "at_52w_low": bool(len(closes) > 5 and closes[-1] <= min(closes[:-1])),
        "ttm_dividend": ttm_div,
        "yield_pct": round(ttm_div / last * 100, 2) if ttm_div and last else None,
        "dividends": divs[-6:],
        "market_time": datetime.fromtimestamp(
            meta["regularMarketTime"], MYT
        ).strftime("%Y-%m-%d %H:%M"),
        "change_pct_3y": pct(last, weekly[-157]["close"]) if len(weekly) > 157 else None,
        "change_pct_5y": pct(last, weekly[0]["close"]) if weekly else None,
        # 只留網頁真的會用到的欄位。volume/high/low 是算均量與量能倍數用的，
        # 算完就不需要逐點保留——11,632 個點各帶三個多餘欄位，佔了資料檔一半以上。
        "series": [{"date": p["date"], "close": _round(p["close"])} for p in series],
        "series_w": weekly,      # 五年週線
        "buy_zone": buy_zone,    # 歷史低點參考價（buyzone.py），不適用的標的是 None
        "dividend": div_info,    # 股息體檢（dividend.py），只有銀行股與 REIT
    }


def palm_oil():
    """棕櫚油：用 MPOB 官方每日牌價（RM/噸）。

    先前是拿 CME 的美元合約 CPO=F 乘匯率換算，那是估算值。
    MPOB 是馬來西亞棕油局的官方牌價，才是收購商和小園主實際參照的價格。
    """
    series = palm.daily_prices("6M")
    if not series:
        raise RuntimeError("MPOB 沒有回傳價格")

    closes = [p["close"] for p in series]
    last = closes[-1]

    def back(n):
        return closes[-1 - n] if len(closes) > n else None

    window = closes[-30:]
    avg30 = round(sum(window) / len(window), 2)

    feed = news.fetch({"q": "crude palm oil Malaysia", "symbol": "CPO"})
    for i, a in enumerate(feed["articles"]):
        a["title_zh"] = translate.text_zh(a["title"])
        # 只取前 3 則的內文：解析網址要打兩次請求，加上抓文與翻譯成本不低，
        # 舊聞點連結看就好
        if i < 3:
            real = news.resolve_google_url(a["url"])
            if real != a["url"]:
                a["source_url"] = real
            body = news.article_body(real)
            if body:
                a["body"] = body
                a["body_zh"] = translate.paragraph_zh(body)

    return {
        "symbol": "MPOB-CPO",
        "sa": None,
        "name": "毛棕櫚油 CPO",
        "note": "MPOB 官方每日馬來西亞毛棕櫚油牌價",
        "sector": "油棕",
        "is_index": False,
        "unit": "RM/噸",
        "calculator": True,
        "fundamentals": {},
        "articles": feed["articles"],
        "filings": [],
        "currency": "MYR",
        "price": last,
        "prev_close": back(1),
        "change_pct_1d": pct(last, back(1)),
        "change_pct_5d": pct(last, back(5)),
        "change_pct_1m": pct(last, back(21)),
        "change_pct_3m": pct(last, back(63)),
        "change_pct_1y": None,
        "day_high": None, "day_low": None,
        "volume": 0, "avg_volume_20d": None, "volume_ratio": None,
        "high_52w": round(max(closes), 2),
        "low_52w": round(min(closes), 2),
        "range_span": "6M",
        "off_52w_high": pct(last, max(closes)),
        "at_52w_low": False,
        "ttm_dividend": 0, "yield_pct": None, "dividends": [],
        "avg30": avg30,
        "avg30_days": len(window),
        "market_time": series[-1]["date"],
        "series": series,
    }


def flags(s):
    """自動標出值得注意的訊號，讓你一眼看到「今天有事」。"""
    out = []
    span = "6 個月" if s.get("range_span") == "6M" else "52 週"
    if s.get("at_52w_low"):
        out.append({"level": "bad", "text": "創 {}新低".format(span)})
    elif s.get("off_52w_high") is not None and s["off_52w_high"] <= -15:
        out.append(
            {"level": "warn", "text": "距 {}高點 {:.1f}%".format(span, s["off_52w_high"])}
        )
    if s.get("change_pct_1d") is not None and abs(s["change_pct_1d"]) >= 2:
        lvl = "bad" if s["change_pct_1d"] < 0 else "good"
        out.append({"level": lvl, "text": "單日 {:+.2f}%".format(s["change_pct_1d"])})
    if s.get("volume_ratio") and s["volume_ratio"] >= 2:
        out.append({"level": "warn", "text": "成交量放大 {:.1f}x".format(s["volume_ratio"])})
    f = s.get("fundamentals") or {}

    def num(v):
        try:
            return float(str(v).replace("%", "").replace(",", ""))
        except Exception:
            return None

    pb, roe = num(f.get("pb_ratio")), num(f.get("roe"))
    if digest.fund_stale(s):
        # 崩跌股：舊數據算出的低 P/B、高 ROE、高殖利率是假象，不給綠燈
        out.append({"level": "warn", "text": digest.STALE_TEXT})
        pb = None
        roe = roe if roe is not None and roe < 7 else None
    if pb is not None and pb < 1:
        out.append({"level": "good", "text": "P/B {:.2f}（低於帳面淨值）".format(pb)})
    if roe is not None and roe >= 11:
        out.append({"level": "good", "text": "ROE {:.1f}%".format(roe)})
    elif roe is not None and roe < 7 and not s.get("is_index"):
        out.append({"level": "warn", "text": "ROE 偏低 {:.1f}%".format(roe)})
    payout = num(f.get("payout_ratio"))
    if payout is not None and payout > 100:
        out.append({"level": "warn", "text": "派息率 {:.0f}%（高於盈餘）".format(payout)})

    for d in s.get("dividends", []):
        days = (
            datetime.strptime(d["date"], "%Y-%m-%d").date()
            - datetime.now(MYT).date()
        ).days
        if -30 <= days <= 0:
            out.append(
                {"level": "info", "text": "{} 除息 {}".format(d["date"], d["amount"])}
            )
    return out


# 上一份已發布的資料在哪：雲端每次都是乾淨的 checkout（data.json 不進版控），所以抓線上網站那份
PAGES_DATA = "https://{}.github.io/{}/data/data.js".format(
    *(os.environ.get("GITHUB_REPOSITORY") or "evolee1100/stockchecker").split("/", 1))
MAX_FAIL = 0.25        # 超過這個比例抓不到就整次放棄，不發布、不存快照，網站維持上一份


def previous_stocks():
    """上一份已發布的資料，{symbol: stock}。拿不到回傳空 dict（照常更新，只是失敗的那幾檔沒得沿用）。"""
    try:
        with open(os.path.join(DATA_DIR, "data.json"), encoding="utf-8") as fh:
            prev = json.load(fh)
    except Exception:  # noqa: BLE001
        try:
            req = urllib.request.Request(PAGES_DATA + "?t={}".format(int(time.time())),
                                         headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30, context=ssl.create_default_context()) as r:
                txt = r.read().decode("utf-8")
            prev = json.loads(txt[txt.index("{"):txt.rindex(";")])
        except Exception as exc:  # noqa: BLE001
            print("  （拿不到上一份資料，失敗的股票沒得沿用：{}）".format(exc), flush=True)
            return {}
    return {x["symbol"]: x for x in prev.get("stocks", []) if x.get("symbol")}


def stale_copy(old, err):
    """抓不到的股票沿用上一份，並標明「資料未更新」。
    以前直接從清單消失，使用者看不出是抓不到還是被拿掉了。"""
    s = dict(old)
    since = old.get("stale_since") or (old.get("market_time") or "")[:10]
    s["stale_since"] = since
    s["flags"] = [{"level": "warn", "text": "資料未更新（沿用 {}）".format(since)}] + [
        f for f in (old.get("flags") or []) if not f.get("text", "").startswith("資料未更新")]
    print("    → 沿用上一份（{}）：{}".format(since, err), flush=True)
    return s


def main():
    with open(os.path.join(HERE, "watchlist.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)
    prev = previous_stocks()

    # 市場快訊最先做：它在首頁最上面，翻譯額度要先給它，
    # 放在最後的話，額度常在逐檔抓新聞時就被用光
    mk = {}
    try:
        heads = news.market_headlines()
        for a in heads:
            a["title_zh"] = translate.text_zh(a["title"])
            # 大盤快訊是「為什麼今天這樣走」的答案，值得抓內文讓人點開就能讀
            real = news.resolve_google_url(a["url"])
            if real != a["url"]:
                a["source_url"] = real
            body = news.article_body(real)
            if body:
                a["body"] = body
        mk["headlines"] = heads
    except Exception as exc:  # noqa: BLE001
        print("  ✗ 市場快訊: {}".format(exc), flush=True)

    total = len(cfg["stocks"])
    print("開始抓取 {} 檔\n".format(total), flush=True)

    stocks, errors = [], []
    for i, stock in enumerate(cfg["stocks"], 1):
        try:
            s = fetch_one(stock)
            s["flags"] = flags(s)
            stocks.append(s)
            f = s.get("fundamentals") or {}
            print("  [{:2d}/{}] ✓ {:11s} {:18.18s} {:>9} {:+7.2f}%  PB={:>5s} ROE={:>7s} 息={:>7s}  新聞{}/公告{}".format(
                i, total, s["symbol"], s["name"], s["price"], s["change_pct_1d"] or 0,
                f.get("pb_ratio", "-"), f.get("roe", "-"), f.get("div_yield", "-"),
                len(s["articles"]), len(s["filings"])), flush=True)
            time.sleep(0.4)  # 對資料來源客氣一點
        except Exception as exc:  # noqa: BLE001
            print("  [{:2d}/{}] ✗ {}: {}".format(i, total, stock["symbol"], exc), flush=True)
            errors.append({"symbol": stock["symbol"], "error": str(exc)})
            if stock["symbol"] in prev:
                stocks.append(stale_copy(prev[stock["symbol"]], exc))

    try:
        po = palm_oil()
        po["flags"] = flags(po)
        stocks.append(po)
        print("  [--/{}] ✓ {:11s} {:18.18s} {:>9} {:+7.2f}%  30日均價 {}".format(total,
            po["symbol"], po["name"], po["price"], po["change_pct_1d"] or 0, po["avg30"]))
    except Exception as exc:  # noqa: BLE001
        print("  [--/{}] ✗ 棕櫚油: {}".format(total, exc), flush=True)
        errors.append({"symbol": "MPOB-CPO", "error": str(exc)})
        if "MPOB-CPO" in prev:
            stocks.append(stale_copy(prev["MPOB-CPO"], exc))

    # 資料來源整個掛掉時，以前照樣「成功」並發布一個 0 檔的空白網站，還蓋掉當天的快照。
    # 失敗太多就直接結束（exit 1）：後面的存檔、提交、部署都不會跑，網站維持上一份
    if len(errors) > MAX_FAIL * (total + 1):
        raise SystemExit("✗ {} / {} 檔抓不到，超過 {:.0%}，這次不發布，網站維持上一份".format(
            len(errors), total + 1, MAX_FAIL))

    # 加密與美股報的是美元，換算成馬幣才是使用者實際會用到的數字
    fx = next((x["price"] for x in stocks if x["symbol"] == "MYR=X"), None)
    for st in stocks:
        if fx and st.get("unit") == "USD" and st.get("price"):
            st["myr"] = round(st["price"] * fx, 2)
            st["myr_rate"] = fx
        st["digest"] = digest.build(st)

    qs = None
    # ---- 全市場：漲跌排行、IPO（大盤快訊在最前面已經抓好）----
    # 追蹤清單只有 49 檔，看不到自己沒追的股票；這裡補上「整個市場今天怎麼了」
    try:
        qs = market.quotes()
        mv = market.movers(qs)
        slim = lambda q: {k: q[k] for k in ("short", "name", "code", "price", "pct",
                                            "mcap", "sector_zh", "board")}
        mk["movers"] = {"up": [slim(q) for q in mv["up"]],
                        "down": [slim(q) for q in mv["down"]],
                        "universe": mv["universe"], "total": mv["total"]}
        reset = market.board_reset(qs)
        if reset:
            # 開盤前報價表被歸零：排行會是空的。沿用上一份 data.json 的排行（上一個交易日收盤）
            mk.pop("movers")
            try:
                with open(os.path.join(DATA_DIR, "data.json"), encoding="utf-8") as fh:
                    pm = (json.load(fh).get("market") or {}).get("movers")
                if pm and isinstance(pm.get("up"), list):
                    pm = dict(pm, live=False)
                    pm.pop("time", None)
                    mk["movers"] = pm
            except Exception:  # noqa: BLE001
                pass
            print("  開盤前報價表已歸零，漲跌排行沿用上一份", flush=True)
        # 標明這份排行是哪一天的、收盤了沒。每 3 小時更新一次，半夜、清晨、
        # 週末那幾次拿到的是上一個交易日的收盤，不能寫成「今日」
        klse = next((s for s in stocks if s.get("symbol") == "^KLSE"), None)
        if klse and klse.get("market_time") and not reset:
            now = datetime.now(MYT)
            mt = datetime.strptime(klse["market_time"], "%Y-%m-%d %H:%M")
            mk["movers"]["as_of"] = mt.strftime("%Y-%m-%d")
            # Bursa 下午 5 點收盤；收盤後 Yahoo 的時間戳會停在 5 點左右
            if mt.date() == now.date() and (now.hour, now.minute) < (17, 10):
                mk["movers"]["live"] = True
                mk["movers"]["time"] = now.strftime("%H:%M")
        mk["ipo"] = market.ipo_summary(qs, datetime.now(MYT).date())
        # IPO 的業務簡介：星洲日報是簡體，轉繁體；英文的翻成中文
        for it in mk["ipo"]["upcoming"] + mk["ipo"]["recent"]:
            for k in ("business", "about", "name_zh"):
                v = it.get(k)
                if not v:
                    continue
                if k == "about" and sum(c.isupper() for c in v[:80]) >= 40:
                    it.pop(k)                      # 全大寫的是公告標題，不是介紹
                    continue
                if not re.search(r"[一-鿿]", v):
                    # 「beverage blend maker」會被譯成「飲料混合機」；改成「maker of beverage blends」語意才對
                    m = re.match(r"(.+?)\s+(provider|manufacturer|contractor|developer|supplier|"
                                 r"specialist|operator|producer|distributor|maker)$", v, re.I)
                    if m:
                        v = "{} of {}".format(m.group(2), m.group(1))
                it[k] = (translate.trad(v) if re.search(r"[一-鿿]", v)
                         else translate.text_zh(v))
        print("\n全市場 {} 檔，篩選後比較 {} 檔；IPO 即將 {}、近期 {}".format(
            mv["total"], mv["universe"], len(mk["ipo"]["upcoming"]),
            len(mk["ipo"]["recent"])), flush=True)
    except Exception as exc:  # noqa: BLE001 - 全市場資料掛了不能拖垮整份更新
        print("  ✗ 全市場資料: {}".format(exc), flush=True)

    # ---- EPF 每天的買賣（epf.py）。抓不到就用 data/epf.json 裡已經存的，不能拖垮整份更新
    epf_sum = None
    try:
        try:
            est = epf.update(log=lambda m: print(m, flush=True))
        except Exception as exc:  # noqa: BLE001
            print("  ✗ EPF 公告抓不到，用上次存的：{}".format(exc), flush=True)
            est = epf.load()
        epf_sum = epf.summary(est, qs)
        print("  EPF：{} 檔有買賣（近 30 天）".format(len(epf_sum["stocks"])), flush=True)
    except Exception as exc:  # noqa: BLE001
        print("  ✗ EPF 摘要: {}".format(exc), flush=True)

    highlights = analyze.analyse(stocks, datetime.now(MYT).date())
    print("\n重點 {} 條：".format(len(highlights)), flush=True)
    for h in highlights[:5]:
        print("  [{}] {} — {}".format(h["level"], h["name"], h["what"]))

    payload = {
        "title": cfg.get("title", "股票追蹤"),
        "updated_at": datetime.now(MYT).strftime("%Y-%m-%d %H:%M:%S (MYT)"),
        "stocks": stocks,
        "highlights": highlights,
        "market": mk,
        "errors": errors,
        "epf": epf_sum,
    }

    news.save_url_cache(prune=len(errors) < 5)  # 解析過的網址存起來，順便限制大小避免無限膨脹
    translate.save_cache(prune=len(errors) < 5)  # 寫回快取並清掉沒再用到且過長的舊內文與樣板垃圾
    print("翻譯引擎：{}".format(translate.STATS or "全部命中快取"), flush=True)

    os.makedirs(DATA_DIR, exist_ok=True)
    out = os.path.join(DATA_DIR, "data.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)

    # 同時輸出成 JS 檔，這樣 index.html 直接用瀏覽器開啟（file://）也能讀到資料
    with open(os.path.join(DATA_DIR, "data.js"), "w", encoding="utf-8") as fh:
        fh.write("window.STOCK_DATA = ")
        json.dump(payload, fh, ensure_ascii=False)
        fh.write(";\n")

    # 保留每日快照，之後可以回頭看歷史
    snap = os.path.join(DATA_DIR, "history")
    os.makedirs(snap, exist_ok=True)
    stamp = datetime.now(MYT).strftime("%Y-%m-%d")
    with open(os.path.join(snap, stamp + ".json"), "w", encoding="utf-8") as fh:
        json.dump(
            {"updated_at": payload["updated_at"],
             "stocks": [{k: v for k, v in s.items()
                         # series_w（5 年週線）佔了快照 87%，每天都一樣，不存
                         if k not in ("series", "series_w", "articles", "filings")} for s in stocks]},
            fh, ensure_ascii=False, indent=1,
        )

    print("\n寫入 {} （{} 檔）".format(out, len(stocks)))


if __name__ == "__main__":
    main()
