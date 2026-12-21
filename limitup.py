"""收盤漲停榜：依「第一次碰到漲停」的時間排序，帶族群，並區分一字鎖、鎖死沒開、打開又鎖回。

資料：
  ・當日收盤、漲跌：證交所 STOCK_DAY_ALL（上市）＋櫃買中心 OpenAPI（上櫃），昨收＝收盤−漲跌
  ・第一次漲停的時間、有沒有打開：Yahoo 1 分 K（抓不到就退回 5 分 K；都抓不到只標「時間不明」）
  ・族群：sectors.yaml；不在裡面的用證交所／櫃買的產業別
"""
from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

import sector_strategy as S

TPE = timezone(timedelta(hours=8))
INDUSTRY = {"01": "水泥", "02": "食品", "03": "塑膠", "04": "紡織", "05": "電機機械", "06": "電器電纜", "08": "玻璃陶瓷",
            "09": "造紙", "10": "鋼鐵", "11": "橡膠", "12": "汽車", "14": "建材營造", "15": "航運", "16": "觀光餐旅",
            "17": "金融", "18": "貿易百貨", "19": "綜合", "20": "其他", "21": "化學", "22": "生技醫療", "23": "油電燃氣",
            "24": "半導體", "25": "電腦週邊", "26": "光電", "27": "通信網路", "28": "電子零組件", "29": "電子通路",
            "30": "資訊服務", "31": "其他電子", "32": "文化創意", "33": "農業科技", "35": "綠能環保", "36": "數位雲端",
            "37": "運動休閒", "38": "居家生活"}


def _tick(p: float) -> float:
    return 0.01 if p < 10 else 0.05 if p < 50 else 0.1 if p < 100 else 0.5 if p < 500 else 1 if p < 1000 else 5


def limit_up(prev: float) -> float:
    import math
    up = prev * 1.1
    t = _tick(up)
    return round(math.floor(round(up / t, 6)) * t, 2)


def fetch_close() -> dict[str, dict]:
    """{代號: {name, open, high, low, close, prev, ex}}，只留一般股票（4 碼、非 00 開頭的 ETF）。"""
    out = {}
    try:
        t = S._get_text("https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY_ALL?response=json").strip()
        if t.startswith("{"):
            j = json.loads(t)
            fields, data = j.get("fields") or [], j.get("data") or []
        else:
            rows = [r for r in csv.reader(io.StringIO(t)) if r]
            fields, data = rows[0], rows[1:]
        f = {n.strip(): k for k, n in enumerate(fields)}
        g = lambda r, n: S._num(r[f[n]]) if n in f else None  # noqa: E731
        now = datetime.now(TPE)
        roc = f"{now.year - 1911}{now:%m%d}"
        if "日期" in f and data and str(data[0][f["日期"]]).strip() != roc:  # 還是前一天的資料就不發
            print("漲停榜：證交所今天的收盤還沒出來", data[0][f["日期"]])
            data = []
        for r in data:
            c = str(r[f.get("證券代號", 1)]).strip()
            cl, ch = g(r, "收盤價"), g(r, "漲跌價差")
            if cl and ch is not None:
                out[c] = dict(name=str(r[f.get("證券名稱", 2)]).strip(), open=g(r, "開盤價"), high=g(r, "最高價"),
                              low=g(r, "最低價"), close=cl, prev=round(cl - ch, 2), ex="tse")
    except Exception as e:  # noqa: BLE001
        print("漲停榜：證交所收盤失敗", repr(e))
    tpex = None
    for _ in range(3):  # 櫃買 OpenAPI 偶爾逾時，重試
        try:
            tpex = S._get_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes")
            break
        except Exception as e:  # noqa: BLE001
            print("漲停榜：櫃買收盤重試", repr(e))
    try:
        for r in tpex or []:
            c = str(r.get("SecuritiesCompanyCode", "")).strip()
            cl, ch = S._num(r.get("Close")), S._num(r.get("Change"))
            if cl and ch is not None:
                out[c] = dict(name=str(r.get("CompanyName", "")).strip(), open=S._num(r.get("Open")),
                              high=S._num(r.get("High")), low=S._num(r.get("Low")), close=cl, prev=round(cl - ch, 2), ex="otc")
    except Exception as e:  # noqa: BLE001
        print("漲停榜：櫃買收盤失敗", repr(e))
    return {c: v for c, v in out.items() if re.fullmatch(r"[1-9]\d{3}", c)}


def industry_map() -> dict[str, str]:
    m = {}
    for url in ("https://openapi.twse.com.tw/v1/opendata/t187ap03_L", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"):
        try:
            for r in S._get_json(url):
                c = str(r.get("公司代號") or r.get("SecuritiesCompanyCode") or "").strip()
                k = str(r.get("產業別") or r.get("SecuritiesIndustryCode") or "").strip().zfill(2)
                if c and k in INDUSTRY:
                    m[c] = INDUSTRY[k]
        except Exception as e:  # noqa: BLE001
            print("漲停榜：產業別抓取失敗", url, repr(e))
    return m


def sector_map() -> dict[str, list[str]]:
    """sectors.yaml（波段族群）＋ strong_watch.yaml（題材族群）合併；同義的族群名稱統一。"""
    alias = {"IPC": "工業電腦"}
    m: dict[str, list[str]] = {}
    add = lambda c, g: m.setdefault(c, []).append(alias.get(g, g)) if alias.get(g, g) not in m.get(c, []) else None  # noqa: E731
    try:
        for sec, codes in S.load_sectors().items():
            for c in codes:
                add(str(c), sec)
    except Exception as e:  # noqa: BLE001
        print("漲停榜：族群讀取失敗", repr(e))
    try:
        import strong_watch as SW
        for g, c, _ in SW.load():
            add(c, g)
    except Exception as e:  # noqa: BLE001
        print("漲停榜：題材族群讀取失敗", repr(e))
    return m


def yahoo_intraday(code: str, ex: str):
    """今天的 1 分 K（抓不到改 5 分 K）。回傳 list[(HH:MM, high, low)] 或 None。"""
    import yfinance as yf
    sym = code + (".TW" if ex == "tse" else ".TWO")
    today = datetime.now(TPE).date()
    for iv in ("1m", "5m"):
        try:
            df = yf.Ticker(sym).history(period="1d", interval=iv)
            if df is None or df.empty:
                continue
            idx = df.index.tz_convert(TPE) if df.index.tz is not None else df.index.tz_localize(TPE)
            rows = [(t.strftime("%H:%M"), float(h), float(lo)) for t, h, lo in zip(idx, df["High"], df["Low"]) if t.date() == today]
            if rows:
                return rows
        except Exception as e:  # noqa: BLE001
            print("漲停榜：分 K 失敗", sym, iv, repr(e))
    return None


def batch_intraday(codes_ex: dict) -> dict:
    """一次下載全部漲停股的 1 分 K（一檔一檔抓太慢，12/21 掃描超過時間）。回傳 {代號: bars}。"""
    import yfinance as yf
    syms = {c + (".TW" if ex == "tse" else ".TWO"): c for c, ex in codes_ex.items()}
    out = {}
    if not syms:
        return out
    today = datetime.now(TPE).date()
    try:
        df = yf.download(list(syms), period="1d", interval="1m", group_by="ticker", progress=False,
                         auto_adjust=False, threads=True)
        for sym, c in syms.items():
            try:
                g = df[sym] if len(syms) > 1 else df
                g = g.dropna(subset=["High", "Low"])
                idx = g.index.tz_convert(TPE) if g.index.tz is not None else g.index.tz_localize(TPE)
                rows = [(t.strftime("%H:%M"), float(h), float(lo)) for t, h, lo in zip(idx, g["High"], g["Low"]) if t.date() == today]
                if rows:
                    out[c] = rows
            except Exception:  # noqa: BLE001
                pass
    except Exception as e:  # noqa: BLE001
        print("漲停榜：批次分 K 失敗", repr(e))
    return out


def analyse(q: dict, bars) -> dict:
    up = limit_up(q["prev"])
    eps = _tick(up) * 0.01
    if q["open"] and q["low"] and abs(q["open"] - up) < eps and abs(q["low"] - up) < eps:
        return dict(kind="一字鎖", first="09:00", opens=0, up=up)
    if not bars:
        return dict(kind="時間不明", first=None, opens=None, up=up)
    first = next((hm for hm, h, lo in bars if h >= up - eps), None)
    if first is None:  # 分 K 的高點對不到漲停價（資料誤差）
        return dict(kind="時間不明", first=None, opens=None, up=up)
    # 第一次碰到漲停之後：連續「低點在漲停價之下」的 K 棒算一次打開
    opens, below = 0, False
    for hm, h, lo in bars:
        if hm <= first:
            continue
        if lo < up - eps:
            if not below:
                opens += 1
            below = True
        else:
            below = False
    return dict(kind="鎖死沒開" if opens == 0 else f"打開 {opens} 次又鎖回", first=first, opens=opens, up=up)


def collect(day_label: str | None = None, intraday=yahoo_intraday, closes: dict | None = None) -> dict | None:
    """漲停股整理成資料（文字版、LINE 卡片共用）。"""
    q = closes if closes is not None else fetch_close()
    if not q:
        return None
    hits = {c: v for c, v in q.items() if v.get("prev") and v["close"] >= limit_up(v["prev"]) - _tick(v["close"]) * 0.01}
    if not hits:
        return None
    secs, ind = sector_map(), industry_map()
    need = {c: v["ex"] for c, v in hits.items() if not (v["open"] and v["low"] and v["open"] == v["low"] == v["close"])}
    pre = batch_intraday(need) if intraday is yahoo_intraday else {}
    import time as _t
    t0 = _t.time()
    rows = []
    for c, v in hits.items():
        bars = None
        if c in need:
            bars = pre.get(c)
            if bars is None and _t.time() - t0 < 180:  # 批次沒抓到的才一檔一檔補，最多補 3 分鐘
                bars = intraday(c, v["ex"])
        a = analyse(v, bars)
        grp = "、".join(secs.get(c, [])[:2]) or ind.get(c, "")
        rows.append(dict(t=a["first"] or "99:99", code=c, name=v["name"], close=v["close"], kind=a["kind"], grp=grp))
    rows.sort(key=lambda r: (r["t"], r["code"]))
    cnt = Counter(r["kind"] if r["kind"] in ("一字鎖", "鎖死沒開", "時間不明") else "打開又鎖回" for r in rows)
    grp_cnt = Counter(g for r in rows for g in (r["grp"].split("、") if r["grp"] else ["未分類"]))
    return dict(label=day_label or datetime.now(TPE).strftime("%m/%d"), rows=rows, cnt=cnt, grp_cnt=grp_cnt)


def text(d: dict) -> str:
    rows, cnt, label = d["rows"], d["cnt"], d["label"]
    icon = {"一字鎖": "🔒", "鎖死沒開": "🔐", "時間不明": "❔"}
    lines = [f"🔥 收盤漲停榜 {label}｜共 {len(rows)} 檔：一字鎖 {cnt['一字鎖']}、鎖死沒開 {cnt['鎖死沒開']}、"
             f"打開又鎖回 {cnt['打開又鎖回']}" + (f"、時間不明 {cnt['時間不明']}" if cnt["時間不明"] else ""),
             "族群：" + "、".join(f"{g} {n}" for g, n in d["grp_cnt"].most_common(8)), ""]
    one = [r for r in rows if r["kind"] == "一字鎖"]
    if one:
        lines.append("🔒【一字鎖｜開盤就鎖、全天沒打開，最強】")
        lines += [f"  {r['code']} {r['name']}［{r['grp'] or '－'}］{r['close']:g}" for r in one]
        lines.append("")
    lines.append("依第一次漲停的時間排序（🔒一字鎖＝開盤就鎖、全天沒打開；🔐鎖死沒開＝鎖上後沒再打開）")
    for r in rows[:60]:
        t = "時間?" if r["t"] == "99:99" else r["t"]
        lines.append(f"{icon.get(r['kind'], '🔓')} {t} {r['code']} {r['name']}［{r['grp'] or '－'}］{r['close']:g}｜{r['kind']}")
    if len(rows) > 60:
        lines.append(f"…另外 {len(rows) - 60} 檔")
    lines.append("分 K 用 Yahoo（1 分 K，抓不到改 5 分 K），時間可能差 1–5 分鐘｜僅為整理，不構成投資建議")
    return "\n".join(lines)


def report(day_label: str | None = None, intraday=yahoo_intraday, closes: dict | None = None) -> str | None:
    d = collect(day_label, intraday, closes)
    return text(d) if d else None


if __name__ == "__main__":
    msg = report()
    print(msg)
    if msg:
        S.send_telegram(msg, only_owner=False)
