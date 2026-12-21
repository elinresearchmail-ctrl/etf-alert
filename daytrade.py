"""當沖策略：回測篩選（optimize）與盤中即時訊號（live）。

三套策略（盤中 5 分鐘 K 線判斷，13:15 一律平倉）：
  ORB   開盤區間突破：開盤前 N 分鐘的高低點為區間，之後收盤突破高點（或跌破低點）且量能放大就進場；
        停損在區間中線（或另一端），停利 = 停損距離 × R 倍
  LEAD  強勢族群龍頭追價：前一天族群判定「起漲」的龍頭，盤中站上 VWAP 且創當日新高就做多；
        跌破 VWAP（或從進場價回落 X%）出場
  FADE  紅盤衝高回落放空（現股當沖先賣）：開盤跳空或盤中漲幅 ≥ G%，之後跌破 VWAP（跳空型另要跌破開盤價），
        但股價仍在平盤以上（紅盤）才放空；可選只限前一天「起跌」族群；站上當日高點停損，回到昨收或 2R 停利
  MOMO  強勢股順勢做多：前一天成交值前 100 大的股票，大盤夠強、個股漲幅夠、帶量創當日新高且在 VWAP 之上就追；
        跌破 VWAP（或從高點回落 1.5%）出場
大盤開關：每套策略都可選「看加權指數」——做多要指數強、放空要指數弱，跟其他參數一起回測
K 線確認：可選「實體 K 棒」或「K 線型態（吞噬、錘子、流星）」——做多要多方 K 線、放空要空方 K 線
國際盤開關：可選「看美股費半（前一晚）」或「費半＋即時國際盤（那斯達克期貨、日經、韓綜合，盤中每分鐘更新）」
——做多要同方向偏多、放空要偏空
漲停（含碰過漲停）不放空、貼近漲停不追
成本：手續費 0.1425% × 2（可設折扣）＋ 當沖證交稅 0.15%

  python daytrade.py optimize   # 用 Yahoo 近 60 天 5 分 K 回測所有參數組合，存 daytrade_params.json（每個交易日收盤後自動重跑）
  python daytrade.py live       # 盤中每 10 秒抓證交所即時報價，只發通過篩選的策略訊號
"""
from __future__ import annotations

import copy
import itertools
import json
import os
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd

import sector_strategy as S

TPE = timezone(timedelta(hours=8))
FEE = 0.001425 * float(os.environ.get("FEE_DISCOUNT", "0.2"))  # 手續費 2 折
DAYTRADE_TAX = 0.0015
COST = 2 * FEE + DAYTRADE_TAX          # 來回成本（佔成交金額）
EXIT_HHMM = (13, 15)
LAST_ENTRY = (13, 0)                    # 13:00 以後不再進新單（離平倉太近）                    # 強制平倉時間
MAX_STOP = float(os.environ.get("DT_MAX_STOP", "0.03"))  # 當沖停損上限 3%（離進場價最多 3%）


FLIP_DIP, FLIP_REL = 0.015, 0.02   # 翻紅提醒：大盤曾跌 1.5% 以上又翻紅；個股比大盤強 2% 以上
FLIP_SL, FLIP_TP = 0.02, 0.03     # 提醒附的參考停損／停利（回測 48 組裡最好的一組）
STOP_CAP = {"DIP": float(os.environ.get("DT_DIP_STOP", "0.045"))}
STOP_CAP["DIPB"] = STOP_CAP["DIP"]  # 個別策略的停損上限（拉回做多要給低點空間）
SIZE = {"DIP": 130000, "DIPB": 130000}                    # 建議部位：停損寬的策略部位小一點，讓每筆最大虧損差不多
BASE_SIZE = 200000                        # 其他策略每筆 20 萬


def stop_cap(strat: str | None) -> float:
    return STOP_CAP.get(strat or "", MAX_STOP)


def cap_stop(entry: float, stop: float, side: int, strat: str | None = None) -> float:
    """停損距離上限：一般 3%，拉回做多 4.5%。"""
    m = stop_cap(strat)
    return max(stop, entry * (1 - m)) if side == 1 else min(stop, entry * (1 + m))
PARAMS_FILE = S.ROOT / "daytrade_params.json"
STATE_FILE = S.ROOT / "daytrade_state.json"
JOURNAL = S.ROOT / "journal" / "daytrade.csv"   # 每筆當沖訊號的實際結果（盤後報告、週報用）
JOURNAL_COLS = ["日期", "策略", "代號", "名稱", "方向", "進場時間", "進場價", "出場時間", "出場價", "報酬", "扣成本報酬", "原因"]


def journal_append(row: dict):
    import csv
    JOURNAL.parent.mkdir(exist_ok=True)
    new = not JOURNAL.exists()
    with JOURNAL.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=JOURNAL_COLS)
        if new:
            w.writeheader()
        w.writerow(row)   # 盤中狀態（重啟時接續，不重發、不漏出場）
MIN_STOP = 0.005                                # 停損距離不到 0.5% 的訊號不發（多半是貼著漲跌停）
SHORT_STOP_MAX = float(os.environ.get("DT_SHORT_STOP_MAX", "0.07"))  # 空單停損最高設在昨收 +7%


def tick(p: float) -> float:
    return 0.01 if p < 10 else 0.05 if p < 50 else 0.1 if p < 100 else 0.5 if p < 500 else 1 if p < 1000 else 5


def limit_prices(prev: float) -> tuple[float, float]:
    """台股漲停價、跌停價（依升降單位取整）。"""
    import math
    up, dn = prev * 1.1, prev * 0.9
    up = math.floor(round(up / tick(up), 6)) * tick(up)   # 漲停價往下取整
    dn = math.ceil(round(dn / tick(dn), 6)) * tick(dn)    # 跌停價往上取整
    return round(up, 2), round(dn, 2)


def to_tick(x: float, up: bool) -> float:
    """依台股升降單位取整：up=True 往上、False 往下。"""
    import math
    t = tick(x)
    n = round(x / t, 6)
    return round((math.ceil(n) if up else math.floor(n)) * t, 2)


def fit_levels(prev: float, side: int, stop: float, target: float | None) -> tuple[float, float | None]:
    """停損、停利一定落在當天漲跌停之間，並取整到升降單位（往對自己保守的方向）。"""
    up, dn = limit_prices(prev)
    if side == 1:
        stop = to_tick(max(stop, dn), up=True)
        target = None if target is None else to_tick(min(target, up), up=False)
    else:
        stop = to_tick(min(stop, up), up=False)
        target = None if target is None else to_tick(max(target, dn), up=True)
    return stop, target


def short_cap(prev: float) -> float:
    """空單停損上限：昨收 +7%（依升降單位往下取整）。"""
    return to_tick(prev * (1 + SHORT_STOP_MAX), up=False)

GRIDS = {
    "ORB": {"range_min": [15, 30], "vol_mult": [1.0, 1.5], "target_r": [1.5, 2.0, 3.0],
            "stop": ["mid", "edge"], "side": ["long", "both"], "min_width": [0.005, 0.01], "mkt": [None, "swing", "high"], "ext": [None], "kbar": [None, "body", "pattern"]},
    "LEAD": {"start": ["09:30", "10:00"], "exit": ["vwap", "trail1.5"], "need_hot": [True, False], "mkt": [None, 0.0, "swing", "high"], "ext": [None], "kbar": [None, "body", "pattern"]},
    # 紅盤衝高回落放空，兩套可以同時啟用：翻黑空（大盤翻黑才空）、急殺空（大盤還在紅盤但急殺才空）
    "FADE": {"gap": [0.02, 0.03, 0.05], "trigger": ["gap", "rise"], "only_weak": [True, False],
             "start": ["09:05", "09:15"], "target": ["prevclose", "r2"], "mkt": [0.0], "ext": [None], "kbar": [None, "body", "pattern"]},
    "FADE2": {"gap": [0.02, 0.03, 0.05], "trigger": ["gap", "rise"], "only_weak": [True, False],
              "start": ["09:05", "09:15"], "target": ["prevclose", "r2"], "mkt": ["crash", "crash2", "bouncefail"], "ext": [None], "kbar": [None, "body", "pattern"],
              # maxr：大盤還漲這麼多就不空（12/03 大漲盤急殺後空 3 檔全停損）；一律最多到 +1%（大漲盤急殺改用買進）
              "maxr": [0.0, 0.005, 0.01]},
    # 順勢急殺空（參考 12/02 那種盤）：大盤急殺／翻黑時，空「比大盤弱」而且跌破 VWAP 或開盤 30 分低點的股票，
    # 停損、停利都用固定百分比（賺賠對稱）；below：可不可以空在平盤以下
    "FADE3": {"imkt": ["crash", "black"], "rel": [0.01, 0.02], "brk": ["vwap", "orl"], "below": [False, True],
              "tp": [0.02, 0.03], "sl": [0.02, 0.03], "start": ["09:15", "09:30"], "ext": [None],
              "kbar": [None, "body"], "maxr": [0.0, 0.005, 0.01],
              # nodn：已經跌超過 5%、或開盤就開低超過 0.7% 的不空（12/09 用 65 天資料檢查：
              # 三段期間勝率都提高約 8 個百分點，套用實盤上限後勝率 58%→65%）
              "filt": [None, "nodn"]},
    # 開低走低順勢空（12/07 那種盤）：大盤開低走低、在今天低點附近，或反彈不過前高又轉弱時，
    # 空比大盤弱、跌破 VWAP 或開盤 30 分低點的股票；不要求「急殺」，所以慢慢盤跌的日子也抓得到
    "FADE4": {"imkt": ["gapdn"], "rel": [0.01, 0.02], "brk": ["vwap", "orl"], "below": [True],
              "tp": [0.02, 0.03], "sl": [0.02, 0.03], "start": ["09:30", "10:00"], "end": ["11:30", "12:30"],
              "ext": [None], "kbar": [None, "body"], "maxr": [0.0]},
    # 大漲急殺買進（12/03 的想法）：大盤今天曾大漲 ihi 以上，盤中急殺從高點回落 dd，指數開始回升時，
    # 買今天還強（漲 ≥sret）、從高點拉回 ≥sdd、這根突破前一根高點的股票；停利 tp、停損 sl（固定百分比）
    "DIPBUY": {"ihi": [0.01, 0.015], "dd": [0.006, 0.01], "sret": [0.0, 0.02], "sdd": [0.015, 0.03],
               "tp": [0.015, 0.02, 0.03], "sl": [0.015, 0.02], "kbar": [None, "body"], "ext": [None]},
    "MOMO": {"start": ["09:15", "09:45"], "up": [0.02, 0.04], "mkt": [0.0, 0.005, "swing", "high"], "vol_mult": [1.0, 1.5],
             "exit": ["vwap", "trail1.5"], "mexit": [None, 0.005, 0.01], "ext": [None], "kbar": [None, "body", "pattern"]},
    # 紅盤拉回轉強做多：開高的強勢股拉回跌破 VWAP 後重新站回（大盤創高不能空時，反過來做多）
    # protect：賺到 1% 以後保護獲利——be＝停損拉到成本上方（不讓賺的變賠）、trail＝從最高點回落 1% 就出
    # mexit：做多後大盤從進場以來的高點回落這麼多就先出（None＝不看，抱到停利／停損／13:15）
    # exit：停利點——vwap 再破 VWAP 出、hod 今天高點、mid 進場到今天高點的一半、p1.5／p2 賺 1.5%／2% 就出
    # （不用保本：照你的意思維持原本的停損，只把停利放近一點，避免賺過又抱到賠）
    "DIP": {"gap": [0.02, 0.03, 0.05], "start": ["09:15", "09:45"], "exit": ["vwap", "hod", "mid", "p1.5", "p2"],
            "end": ["10:30", "11:30", "13:00"],  # 最晚進場時間：12/01 實測 11:45 後才進場的全部賠
            # sl：停損——low 今天低點下方（原本，12/02 實測常常 3–4%）、sym 跟停利一樣遠（賺 1.5% 就停利→賠 1.5% 就停損）
            "sl": ["low", "sym"],
            "mexit": [None], "protect": [None],
            "mkt": [None, "high"], "ext": [None], "kbar": [None, "body", "pattern"]},  # 翻黑／急殺一律不做多（固定規則）
}
NAMES = {"ORB": "開盤區間突破", "LEAD": "強勢龍頭追價", "FADE": "翻黑空（衝高回落）", "FADE2": "急殺空（衝高回落）",
         "MOMO": "強勢股順勢做多",
         "DIP": "紅盤拉回轉強做多", "FADE_ALL": "翻黑空（不限族群備援）", "FADE3": "順勢急殺空",
         "DIPBUY": "大漲急殺買進", "FADE4": "開低走低順勢空", "DIPB": "多頭日跳空拉回做多（觀察）"}
BASE_STRAT = {"FADE_ALL": "FADE", "FADE4": "FADE3", "DIPB": "DIP"}

# ---- 多頭日自動做多（觀察）
# 前一天加權指數收盤站上月線＝多頭日，自動開啟下面的做多策略（不用手動改 bias.txt）。
# 12/17 用 69 天 5 分 K＋證交所加權日線驗證：這組在多頭日前後兩段每筆 +0.55%／+0.24%（勝率 65%／53%），
# 同一組在非多頭日每筆 −0.47%。2,528 組裡只有少數過關，可能是運氣，所以先當「觀察訊號」、不計成績；
# 實盤累積 OBS_N 筆後：每筆平均 ≥ OBS_MIN 自動轉正式，否則自動關掉。
OBS = {"DIPB": {"gap": 0.03, "start": "09:15", "exit": "hod", "end": "11:30", "sl": "low", "mexit": None,
                "protect": None, "mkt": "high", "ext": None, "kbar": None}}
OBS_BASE_NAME = {"DIPB": "多頭日跳空拉回做多"}
OBS_N, OBS_MIN = 15, 0.002


def taiex_closes(today: date) -> list[tuple[date, float]]:
    """證交所加權指數每日收盤（本月＋前兩個月），失敗改用 Yahoo。只回傳 today 以前的交易日。"""
    out = {}
    try:
        for back in (2, 1, 0):
            y, m = today.year, today.month - back
            while m <= 0:
                y, m = y - 1, m + 12
            j = json.loads(S._get_text(f"https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date={y}{m:02d}01&response=json"))
            for r in j.get("data") or []:
                yy, mm, dd = r[0].split("/")
                out[date(int(yy) + 1911, int(mm), int(dd))] = float(r[4].replace(",", ""))
            time.sleep(1)
    except Exception as e:  # noqa: BLE001
        print("證交所加權日線抓取失敗，改用 Yahoo：", repr(e))
    if len(out) < 21:
        try:
            import yfinance as yf
            df = yf.download("^TWII", period="3mo", interval="1d", progress=False, auto_adjust=False)
            col = df["Close"]
            col = col.iloc[:, 0] if getattr(col, "ndim", 1) > 1 else col
            out = {ts.date(): float(v) for ts, v in col.dropna().items()}
        except Exception as e:  # noqa: BLE001
            print("Yahoo 加權日線也抓不到：", repr(e))
    return sorted((d, v) for d, v in out.items() if d < today)


def bull_regime(today: date):
    """前一交易日加權收盤 > 20 日均線＝多頭日。回傳 (是否多頭, 收盤, 月線)；抓不到資料回傳 (None, None, None)。"""
    xs = taiex_closes(today)
    if len(xs) < 20:
        return None, None, None
    closes = [v for _, v in xs[-20:]]
    ma20 = sum(closes) / 20
    return closes[-1] > ma20, closes[-1], ma20


def obs_status(key: str) -> tuple[str, int, float]:
    """觀察策略的實盤紀錄：未滿 OBS_N 筆＝obs；滿了平均 ≥ OBS_MIN＝live，否則 off。"""
    import csv
    rets = []
    if JOURNAL.exists():
        with JOURNAL.open(encoding="utf-8") as f:
            rets = [float(r["扣成本報酬"]) for r in csv.DictReader(f)
                    if str(r.get("策略", "")).startswith(OBS_BASE_NAME[key])]
    n, m = len(rets), (sum(rets) / len(rets) if rets else 0.0)
    if n < OBS_N:
        return "obs", n, m
    return ("live" if m >= OBS_MIN else "off"), n, m


def is_obs(strategy_name: str) -> bool:
    return "觀察" in str(strategy_name)  # 備援版用同一套規則，只是參數不同
TOP_N = int(os.environ.get("DT_TOP_N", "100"))   # 每天成交值前 N 大納入股票池


# ---------------------------------------------------------------- 資料
DATA5 = S.ROOT / "data5m"                       # 自己累積的 5 分 K（每天一個檔，Yahoo 只給最近 60 天）
MAX_DAYS = int(os.environ.get("DT_MAX_DAYS", "250"))  # 回測最多用多少天（太多會跑很久）
INDEX_SYMS = ("^TWII", "^TWOII", "NQ=F", "^N225", "^KS11")
OTC_INDEX = "^TWOII"                      # 櫃買指數：上櫃股票看它，上市股票看加權


OTC_CACHE = DATA5 / "otc_codes.json"  # 上次抓到的上櫃清單，網路都抓不到時用


def _codes_from(rows, keys=("SecuritiesCompanyCode", "Code", "代號", "股票代號", "公司代號")) -> set:
    out = set()
    for r in rows or []:
        v = next((r.get(k) for k in keys if r.get(k)), None)
        if v is None:  # 欄位名稱不同：找名字裡有 Code 的欄位
            v = next((x for k, x in r.items() if "code" in str(k).lower()), None)
        v = str(v or "").strip()
        if v[:1].isdigit():
            out.add(v)
    return out


def otc_set(codes) -> set:
    """哪些是上櫃股票。依序試：櫃買中心上櫃行情清單 → 證交所上市全部行情（不在裡面的就是上櫃）→
    上市公司清單（00 開頭 ETF 當上市）→ 上次存的清單。全部失敗才回傳空集合＝全部看加權。"""
    codes = list(codes)
    otc = None
    try:
        got = _codes_from(S._get_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"))
        if len(got) > 300:
            otc, how = got, "櫃買中心清單"
    except Exception as e:  # noqa: BLE001
        print("上櫃清單抓取失敗：", e)
    if otc is None:
        try:
            listed = _codes_from(S._get_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"))
            if len(listed) > 800:
                otc, how = {c for c in codes if c not in listed}, "證交所上市行情反推"
        except Exception as e:  # noqa: BLE001
            print("上市行情清單抓取失敗：", e)
    if otc is None:
        try:
            listed = _codes_from(S._get_json("https://openapi.twse.com.tw/v1/opendata/t187ap03_L"))
            if len(listed) > 500:
                otc, how = {c for c in codes if c not in listed and not c.startswith("00")}, "上市公司清單反推"
        except Exception as e:  # noqa: BLE001
            print("上市公司清單抓取失敗：", e)
    if otc is not None and not any(c in otc for c in codes):
        print(f"上櫃判斷：{how} 跟股票池沒有交集，當作抓取失敗")
        otc = None
    if otc is not None:
        try:
            old = set(json.loads(OTC_CACHE.read_text())) if OTC_CACHE.exists() else set()
            OTC_CACHE.parent.mkdir(parents=True, exist_ok=True)
            OTC_CACHE.write_text(json.dumps(sorted((old - set(codes)) | {c for c in codes if c in otc})))
        except Exception:  # noqa: BLE001
            pass
        res = {c for c in codes if c in otc}
        try:  # 網路清單偶爾回傳怪資料（12/09 出現過「上櫃 0 檔」）：比上次存的少一半以上，就把存的也併進來
            cached = set(json.loads(OTC_CACHE.read_text())) & set(codes)
            if len(res) < len(cached) * 0.5:
                print(f"上櫃判斷：{how} 只有 {len(res)} 檔，比上次存的 {len(cached)} 檔少很多，併用存的清單")
                res |= cached
        except Exception:  # noqa: BLE001
            pass
        print(f"上櫃判斷：{how}，{len(res)} 檔")
        return res
    try:
        cached = set(json.loads(OTC_CACHE.read_text()))
        print(f"上櫃判斷：網路都抓不到，用上次存的清單（{len(cached)} 檔）")
        return {c for c in codes if c in cached}
    except Exception:  # noqa: BLE001
        print("上櫃判斷：全部失敗，全部看加權")
        return set()


def load_stored(syms: list[str] | tuple) -> dict[str, pd.DataFrame]:
    """讀 data5m/ 裡累積的 5 分 K（台北時間、不含時區）。"""
    files = sorted(DATA5.glob("*.csv.gz"))[-MAX_DAYS:] if DATA5.exists() else []
    if not files:
        return {}
    want = set(syms)
    parts = []
    for f in files:
        try:
            df = pd.read_csv(f, dtype={"sym": str})
            parts.append(df[df["sym"].isin(want)])
        except Exception as e:  # noqa: BLE001
            print("讀取失敗", f.name, e)
    if not parts:
        return {}
    allp = pd.concat(parts)
    allp["dt"] = pd.to_datetime(allp["dt"])
    out = {}
    for sym, g in allp.groupby("sym"):
        out[sym] = g.set_index("dt").sort_index()[["open", "high", "low", "close", "volume"]]
    return out


def _merge(stored: dict, fresh: dict) -> dict:
    # 已存的優先、Yahoo 只補缺的時間點：Yahoo 每次給的 5 分 K 會有小差異，存下來的固定住，回測才不會每跑一次結果都不同
    out = dict(stored)
    for c, df in fresh.items():
        out[c] = df if c not in out else out[c].combine_first(df).sort_index()
    return out


def collect():
    """收盤後把 Yahoo 最近 60 天的 5 分 K 存進 data5m/（每天一檔，已有的日期會合併），讓回測資料越存越多。"""
    import yfinance as yf
    sectors = S.load_sectors()
    codes = sorted({c for cs in sectors.values() for c in cs} | set(top_value_codes(TOP_N * 2)) | watch_codes())
    data = _yahoo_intraday(codes)
    for sym in INDEX_SYMS:
        try:
            raw = yf.download(sym, period="60d", interval="5m", progress=False, auto_adjust=False)
            if raw is None or raw.empty:
                continue
            if isinstance(raw.columns, pd.MultiIndex):
                raw.columns = raw.columns.get_level_values(0)
            df = raw.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna(subset=["close"])
            idx = pd.to_datetime(df.index)
            idx = idx.tz_convert("Asia/Taipei") if idx.tz is not None else idx.tz_localize("Asia/Taipei")
            df.index = idx.tz_localize(None)
            data[sym] = df
        except Exception as e:  # noqa: BLE001
            print(sym, "抓取失敗：", e)
    if not data:
        print("沒有抓到任何 5 分 K")
        return
    rows = []
    for sym, df in data.items():
        d = df.reset_index().rename(columns={df.index.name or "index": "dt"})
        d.columns = ["dt", "open", "high", "low", "close", "volume"]
        d.insert(0, "sym", sym)
        rows.append(d)
    allr = pd.concat(rows)
    allr["day"] = allr["dt"].dt.date
    DATA5.mkdir(exist_ok=True)
    n_new = 0
    for day, g in allr.groupby("day"):
        f = DATA5 / f"{day}.csv.gz"
        g = g.drop(columns="day").copy()
        g["dt"] = g["dt"].dt.strftime("%Y-%m-%d %H:%M")
        for k in ("open", "high", "low", "close"):
            g[k] = g[k].round(3)
        g["volume"] = g["volume"].fillna(0).astype("int64")
        if f.exists():
            old = pd.read_csv(f, dtype={"sym": str})
            g = pd.concat([old, g]).drop_duplicates(subset=["sym", "dt"], keep="first")  # 已存的優先，固定住
        else:
            n_new += 1
        g.sort_values(["sym", "dt"]).to_csv(f, index=False, compression="gzip")
    total = len(list(DATA5.glob("*.csv.gz")))
    print(f"5 分 K 已存：新增 {n_new} 天，共 {total} 天（{len(data)} 檔）")


def fetch_intraday(codes: list[str]) -> dict[str, pd.DataFrame]:
    """5 分 K（台北時間）：自己累積的 data5m/ ＋ Yahoo 最近 60 天。"""
    return _merge(load_stored(codes), _yahoo_intraday(codes))


def _yahoo_today(codes: list[str]) -> dict[str, pd.DataFrame]:
    """最近 5 天的 5 分 K（盤中重啟補 K 棒用；指數代號原樣，個股自動加 .TW／.TWO）。"""
    import yfinance as yf
    out = {}
    for suffix in ("", ".TW", ".TWO"):
        todo = [c for c in codes if c not in out and ((suffix == "") == c.startswith("^"))]
        if not todo:
            continue
        raw = yf.download([c + suffix for c in todo], period="5d", interval="5m", auto_adjust=False,
                          group_by="ticker", progress=False, threads=True, prepost=False)
        for c in todo:
            try:
                df = raw[c + suffix] if isinstance(raw.columns, pd.MultiIndex) else raw
                df = df.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
            except KeyError:
                continue
            if len(df):
                idx = pd.to_datetime(df.index)
                idx = idx.tz_convert("Asia/Taipei") if idx.tz is not None else idx.tz_localize("Asia/Taipei")
                df.index = idx.tz_localize(None)
                out[c] = df
    return out


def _yahoo_intraday(codes: list[str]) -> dict[str, pd.DataFrame]:
    """Yahoo 近 60 天 5 分 K（台北時間）。"""
    import yfinance as yf
    out = {}
    for suffix in (".TW", ".TWO"):
        todo = [c for c in codes if c not in out]
        if not todo:
            break
        raw = yf.download([c + suffix for c in todo], period="60d", interval="5m", auto_adjust=False,
                          group_by="ticker", progress=False, threads=True, prepost=False)
        for c in todo:
            try:
                df = raw[c + suffix] if isinstance(raw.columns, pd.MultiIndex) else raw
                df = df.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
            except KeyError:
                continue
            if len(df) > 100:
                idx = pd.to_datetime(df.index)
                idx = idx.tz_convert("Asia/Taipei") if idx.tz is not None else idx.tz_localize("Asia/Taipei")
                df.index = idx.tz_localize(None)
                out[c] = df
    return out


def is_stock(c: str) -> bool:
    return len(c) == 4 and c.isdigit() and not c.startswith("0")


def watch_codes() -> set:
    """強勢股追蹤清單（strong_watch.yaml）：一起放進盯盤與回測的股票池。"""
    try:
        import strong_watch as SW
        return SW.watch_codes()
    except Exception as e:  # noqa: BLE001
        print("強勢股清單讀取失敗：", e)
        return set()


def top_value_codes(n: int) -> list[str]:
    """最近一個交易日（官方收盤行情）成交值前 n 大的個股（排除 ETF）。"""
    _, rows = S.fetch_today_official()
    val = {c: r["close"] * r["volume"] for c, r in rows.items() if is_stock(c) and r["close"] >= 10}
    return [c for c, _ in sorted(val.items(), key=lambda x: -x[1])[:n]]


def hot_by_day(pool: list[str], n: int) -> tuple[dict, dict]:
    """回測用：每個交易日成交值前 n 大（只在 pool 內排），以及每天收盤價。"""
    hist = S.fetch_history(pool, "1y" if MAX_DAYS > 90 else "6mo", adjust=False)
    if not hist:
        return {}, {}
    val = pd.DataFrame({c: df["close"] * df["volume"] for c, df in hist.items()})
    close = pd.DataFrame({c: df["close"] for c, df in hist.items()})
    hot = {d.date(): set(row.dropna().sort_values(ascending=False).index[:n]) for d, row in val.iterrows()}
    closes = {d.date(): row.dropna().to_dict() for d, row in close.iterrows()}
    return hot, closes


def _close_series(df):
    if df is None or df.empty:
        return None
    return df["Close"].squeeze() if "Close" in df else df.xs("Close", axis=1, level=0).squeeze()


def fetch_us(symbol: str = "^SOX") -> dict:
    """美股（預設費城半導體）前一晚漲跌：回傳 {台股日期: 該日開盤前最後一個美股交易日的漲跌幅}。"""
    import yfinance as yf
    try:
        dc = _close_series(yf.download(symbol, period="1y", interval="1d", progress=False, auto_adjust=False))
    except Exception as e:  # noqa: BLE001
        print(symbol, "抓取失敗：", e)
        return {}
    if dc is None:
        return {}
    dc.index = pd.to_datetime(dc.index).tz_localize(None).normalize()
    ret = dc.pct_change().dropna()
    if ret.empty:
        return {}
    us_days = [x.date() for x in ret.index]
    vals = [float(v) for v in ret.to_numpy()]
    out, k = {}, -1
    d = us_days[0] + timedelta(days=1)
    end = datetime.now(TPE).date() + timedelta(days=1)
    while d <= end:  # 每個日曆日 → 該日之前最後一個美股交易日的漲跌（台股開盤時已知）
        while k + 1 < len(us_days) and us_days[k + 1] < d:
            k += 1
        if k >= 0 and (d - us_days[k]).days <= 5:
            out[d] = vals[k]
        d += timedelta(days=1)
    print(f"{symbol} 日線：{len(us_days)} 天")
    return out


def fetch_index(symbols=("^TWII",)) -> dict:
    """指數盤中漲跌（多個指數取平均）：回傳 {台北日期: {(時, 分): 相對昨收漲跌幅}}（Yahoo 5 分 K）。"""
    parts = [_fetch_index_one(sym) for sym in symbols]
    parts = [x for x in parts if x]
    if not parts:
        return {}
    out = {}
    for d in set().union(*parts):
        keys = set().union(*(x.get(d, {}).keys() for x in parts))
        out[d] = {k: float(np.mean([x[d][k] for x in parts if k in x.get(d, {})])) for k in keys}
    return out


def _fetch_index_one(symbol: str) -> dict:
    import yfinance as yf
    try:
        intra = yf.download(symbol, period="60d", interval="5m", progress=False, auto_adjust=False)
        daily = yf.download(symbol, period="2y", interval="1d", progress=False, auto_adjust=False)
    except Exception as e:  # noqa: BLE001
        print(symbol, "抓取失敗：", e)
        return {}
    if intra is None or intra.empty or daily is None or daily.empty:
        return {}
    ic, dc = _close_series(intra), _close_series(daily)
    idx = pd.to_datetime(ic.index)
    idx = idx.tz_convert("Asia/Taipei") if idx.tz is not None else idx.tz_localize("Asia/Taipei")
    ic.index = idx.tz_localize(None)
    st = load_stored([symbol]).get(symbol)
    if st is not None and not st.empty:  # 合併自己累積的資料
        ic = ic.combine_first(st["close"]).sort_index()
    dc.index = pd.to_datetime(dc.index).tz_localize(None).normalize()
    dd = sorted(x.date() for x in dc.index)
    dmap = {x.date(): float(v) for x, v in dc.items()}
    out = {}
    for d, bars in ic.groupby(ic.index.date):
        prev = max((x for x in dd if x < d), default=None)
        if prev is None:
            continue
        out[d] = {(t.hour, t.minute): float(v) / dmap[prev] - 1 for t, v in bars.items()}
    print(f"{symbol} 5 分 K：{len(out)} 天")
    return out


def daily_context(sectors) -> tuple[dict, dict]:
    """每個交易日收盤後的族群狀態 → 隔天當沖用。回傳 ({日期: {代號: 狀態}}, {日期: {代號: 收盤}})。"""
    hist = S.fetch_history(sorted({c for cs in sectors.values() for c in cs}), "1y", adjust=False)
    p = S.build_panel(hist)
    cache = S.precompute(p, sectors)
    ctx, closes = {}, {}
    dates = p["close"].index
    for i in range(61, len(dates)):
        d = dates[i].date()
        tags = {}
        for s in S.sector_table(p, sectors, i, cache):
            hot = s["value_ratio"] >= S.PARAMS["VALUE_RATIO"]
            if s["stage"] == "起漲":
                tags[s["rank"][0]] = "lead_hot" if hot else "lead"
            if s["short_stage"] == "起跌":
                for c in s["rank"]:
                    tags.setdefault(c, "weak")
        ctx[d] = tags
        closes[d] = p["close"].iloc[i].to_dict()
    return ctx, closes


# ---------------------------------------------------------------- 單日模擬（回測用）
def _hm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def prepare(data: dict[str, pd.DataFrame]) -> dict:
    """把每檔每天的 5 分 K 先轉成陣列（含 VWAP），回測各種參數時重複使用。"""
    out = {}
    for code, df in data.items():
        for d, bars in df.groupby(df.index.date):
            if len(bars) < 12:
                continue
            t = [(x.hour, x.minute) for x in bars.index]
            o, h, l, c, v = (bars[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close", "volume"))
            cv = np.cumsum(v)
            vwap = np.where(cv > 0, np.cumsum(c * v) / np.maximum(cv, 1), c)
            exit_i = next((k for k, x in enumerate(t) if x >= (13, 10)), len(t) - 1)  # 13:10 那根收盤 ≈ 13:15 平倉
            out.setdefault(d, {})[code] = (t, o, h, l, c, v, vwap, exit_i, np.maximum.accumulate(h), np.minimum.accumulate(l))
    return out


JUMP_15M = float(os.environ.get("DT_JUMP_15M", "0.005"))   # 急殺／急拉：15 分鐘內指數變動 ≥ 0.5%
JUMP_HL = float(os.environ.get("DT_JUMP_HL", "0.01"))       # 或從當日高點回落／低點反彈 ≥ 1%


OR_END = (9, 15)    # 指數開盤區間：09:00–09:15
LATE_FROM = (10, 0)  # 10:00 以後的急殺：漲了一段後從高點殺下來，不用跌破開盤區


BOUNCE_MIN = float(os.environ.get("DT_BOUNCE_MIN", "0.003"))  # 急殺後反彈至少 0.3% 才算一次反彈
TURN_DOWN = float(os.environ.get("DT_TURN_DOWN", "0.002"))   # 從反彈高點再掉 0.2% 算轉弱


def index_states(series: dict) -> dict:
    """{(時,分): 漲跌幅} → {(時,分): (漲跌幅, 近15分變動, 距高, 距低, 跌破開盤區, 10點後急殺, 反彈不過高轉弱)}。"""
    out, hi, lo = {}, -9.0, 9.0
    crash, low_after, bounce_hi = False, None, None
    keys = sorted(series)
    for i, k in enumerate(keys):
        r = series[k]
        if r > hi:  # 創新高：急殺的劇本重來
            crash, low_after, bounce_hi = False, None, None
        hi, lo = max(hi, r), min(lo, r)
        win = [series[x] for x in keys[:i + 1] if (k[0] * 60 + k[1]) - (x[0] * 60 + x[1]) <= 15]
        dn, up = r - max(win), r - min(win)  # 近 15 分鐘從高點跌了多少／從低點漲了多少
        chg = dn if abs(dn) >= abs(up) else up
        orl = [series[x] for x in keys[:i + 1] if x < OR_END]
        broke = k >= OR_END and bool(orl) and r < min(orl)   # 跌破開盤 15 分鐘的最低點
        late = k >= LATE_FROM and r - hi <= -JUMP_HL and chg <= -JUMP_15M  # 10:00 後從高點殺 1% 以上、而且是急殺
        # 反彈不過高：先從高點殺 1% 以上 → 反彈至少 0.3% 但沒過前高 → 從反彈高點再掉 0.2%
        if k >= OR_END and r - hi <= -JUMP_HL:
            crash = True
        if crash:
            if low_after is None or r < low_after:
                low_after, bounce_hi = r, None
            elif r > low_after:
                bounce_hi = r if bounce_hi is None else max(bounce_hi, r)
        lhf = bool(crash and bounce_hi is not None and bounce_hi - low_after >= BOUNCE_MIN
                   and bounce_hi < hi and r <= bounce_hi - TURN_DOWN)
        out[k] = (r, chg, r - hi, r - lo, broke, late, lhf)
    return out


def kbar_ok(mode, side: int, o, h, l, c, po, pc) -> bool:
    """K 線確認（訊號那根 5 分 K；po/pc＝前一根開收）。
    None：不看；"body"：實體 K 棒——做多要紅 K 且收在高檔（收盤在整根上 40% 內），放空要黑 K 且收在低檔；
    "pattern"：型態——做多要吞噬紅 K 或長下影線（錘子），放空要吞噬黑 K 或長上影線（流星）。"""
    if mode is None:
        return True
    rng = h - l
    if rng <= 0:
        return False
    body = abs(c - o)
    if mode == "body":
        return (c > o and (c - l) / rng >= 0.6) if side == 1 else (c < o and (h - c) / rng >= 0.6)
    if side == 1:
        engulf = c > o and pc is not None and pc < po and c >= po and o <= pc
        hammer = (min(o, c) - l) >= 2 * max(body, rng * 0.05) and (c - l) / rng >= 0.5
        return engulf or hammer
    engulf = c < o and pc is not None and pc > po and c <= po and o >= pc
    star = (h - max(o, c)) >= 2 * max(body, rng * 0.05) and (h - c) / rng >= 0.5
    return engulf or star


K_LABEL = {None: "", "body": "｜K棒確認（多紅K收高、空黑K收低）", "pattern": "｜K線型態（吞噬／錘子／流星）"}


NEAR_HIGH = float(os.environ.get("DT_NEAR_HIGH", "0.003"))  # 指數離當日高點 0.3% 內＝還在創高


BIG_UP = 0.01  # 大盤漲 1% 以上＝大漲盤：急殺不空，改用「大漲急殺買進」


def maxr_ok(prm, st) -> bool:
    """小漲（< maxr，最多 +1%）時急殺才可以空；大漲盤一律不空。翻黑後照常可空。"""
    mx = prm.get("maxr")
    mx = BIG_UP if mx is None else min(mx, BIG_UP)
    return not st or not isinstance(st, tuple) or st[0] < mx


FILT_DN, FILT_GAP = 0.05, 0.007


def filt_ok(prm, ret_now: float, gap: float) -> bool:
    """順勢急殺空的追加過濾：已經跌太多（容易反彈）或一開盤就開低的不空。"""
    if prm.get("filt") != "nodn":
        return True
    return ret_now > -FILT_DN and gap > -FILT_GAP


def read_bias() -> str:
    """今日多空偏向：repo 根目錄 bias.txt 寫「long 12/08」（偏多）／「short 12/08」（偏空）／「auto」。
    一定要寫日期，只有那一天有效；日期不是今天就自動回到 auto，避免忘了改回來。"""
    v = os.environ.get("DT_BIAS", "")
    if not v:
        try:
            v = (__import__("pathlib").Path(__file__).resolve().parent / "bias.txt").read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001
            v = "auto"
    parts = v.strip().lower().split()
    mode = parts[0] if parts else "auto"
    if mode not in ("long", "short"):
        return "auto"
    today = datetime.now(TPE)
    days = {f"{today:%m/%d}", f"{today.month}/{today.day}", f"{today:%Y-%m-%d}", f"{today:%m%d}"}
    if len(parts) < 2 or parts[1] not in days:
        print(f"bias.txt 的日期不是今天（{' '.join(parts)}），今天用 auto")
        return "auto"
    return mode


BIAS = read_bias()


def long_ok(st) -> bool:
    """固定規則：大盤翻黑、或正在急殺（15 分鐘跌 ≥0.5%，或從高點回落 ≥1% 而且跌破開盤區低點）就不做多。"""
    if not st or not isinstance(st, tuple):
        return True
    r, chg, off_hi = st[0], st[1], st[2]
    broke = st[4] if len(st) > 4 else True
    return not (r < 0 or chg <= -JUMP_15M or (off_hi <= -JUMP_HL and broke))


def short_ok(st) -> bool:
    """固定規則：加權指數紅盤而且還在當日高點附近（一直創高）就不放空；急殺、翻黑、離高點有距離才可以空。"""
    if not st:
        return True
    r, chg, off_hi, off_lo = st[:4] if isinstance(st, tuple) else (st, 0.0, -1.0, 0.0)
    return not (r > 0 and off_hi > -NEAR_HIGH)


def neg(thr):
    return -thr if isinstance(thr, (int, float)) else thr


def mkt_ok(st, side: int, thr) -> bool:
    """大盤開關。st＝(漲跌幅, 15 分變動, 距高, 距低)。
    thr=None 不看大盤；數字：做多要漲幅 ≥ thr、放空要漲幅 ≤ thr；
    "swing"：做多要指數翻紅或急拉，放空要指數翻黑或急殺（15 分鐘跌 ≥0.5% 或從高點回落 ≥1%）。"""
    if thr is None:
        return True
    if st is None:
        return False
    r, chg, off_hi, off_lo = st[:4] if isinstance(st, tuple) else (st, 0.0, 0.0, 0.0)
    broke = st[4] if isinstance(st, tuple) and len(st) > 4 else True  # 跌破指數開盤區低點
    late = st[5] if isinstance(st, tuple) and len(st) > 5 else False  # 10:00 後從高點急殺 1%
    lhf = st[6] if isinstance(st, tuple) and len(st) > 6 else False   # 急殺後反彈不過高、轉弱
    if thr == "bouncefail":  # 急殺後反彈不過前高又轉弱才空（不追殺在最低點）
        return side == -1 and lhf
    if thr == "crash2":  # 急殺空第二種：跌破開盤區的急殺，或 10:00 後從高點急殺 1% 以上（今天 11 點那種）
        if side == -1:
            return r > 0 and (((chg <= -JUMP_15M or off_hi <= -JUMP_HL) and broke) or late)
        return False
    if thr == "crash":  # 大盤還在紅盤，但急殺（15 分鐘跌 ≥0.5% 或從高點回落 ≥1%）
        if side == -1:  # 急殺還要跌破指數開盤 15 分鐘的最低點，開盤後的震盪不算
            return r > 0 and (chg <= -JUMP_15M or off_hi <= -JUMP_HL) and broke
        return r < 0 and (chg >= JUMP_15M or off_lo >= JUMP_HL)
    if thr == "high":  # 大盤紅盤而且還在當日高點附近（一直創高）：只做多
        return side == 1 and r > 0 and off_hi > -NEAR_HIGH
    if thr == "swing":
        if side == 1:
            return r >= 0 or chg >= JUMP_15M or off_lo >= JUMP_HL
        return r <= 0 or ((chg <= -JUMP_15M or off_hi <= -JUMP_HL) and broke)
    return r >= thr if side == 1 else r <= thr


def at_time(series: dict | None, hm):
    """取 hm 當下（或之前最近一根）的指數漲跌幅。"""
    if not series:
        return None
    if hm in series:
        return series[hm]
    earlier = [k for k in series if k <= hm]
    return series[max(earlier)] if earlier else None


# 不用前一晚費半／日韓股的漲跌來擋訊號（台股、美股常脫鉤）；舊參數檔裡有 ext 也一律不看。費半、日韓只在開盤訊息當參考
IGNORE_EXT = os.environ.get("DT_USE_EXT", "0") != "1"


def ext_ok(ext, side: int, us, asia) -> bool:
    """國際盤開關：us＝前一晚費半漲跌；asia＝日經＋韓綜合此刻漲跌。做多要 ≥0、放空要 ≤0。"""
    if ext is None or IGNORE_EXT:
        return True
    vals = [us] + ([asia] if ext == "us+asia" else [])
    if any(v is None for v in vals):
        return False
    return all(v >= 0 for v in vals) if side == 1 else all(v <= 0 for v in vals)


def simulate_day(strategy: str, prm: dict, arr: tuple, prev_close: float, tag: str | None,
                 mkt: dict | None = None, hot: bool = False, us: float | None = None, asia: dict | None = None,
                 detail: dict | None = None):
    """arr：一檔股票一天的 5 分 K 陣列；mkt：{(時,分): 指數漲跌幅}；hot：前一天成交值前 N 大。
    回傳 (方向, 報酬率含成本) 或 None。"""
    strategy = BASE_STRAT.get(strategy, strategy)
    if not prev_close:
        return None
    t, o, h, l, c, v, vwap, exit_i, hmax, lmin = arr
    up_px, dn_px = limit_prices(prev_close)
    mret = (lambda k: mkt.get(t[k])) if mkt else (lambda k: None)
    ext = prm.get("ext")
    kb = prm.get("kbar")
    xok = lambda k, side: (ext_ok(ext, side, us, at_time(asia, t[k]) if ext == "us+asia" else None)  # noqa: E731
                           and kbar_ok(kb, side, o[k], h[k], l[k], c[k], o[k - 1] if k else None, c[k - 1] if k else None))

    def run_trade(k, side, stop, target, trail=None, vwap_exit=False, mexit=None, protect=None, dipbuy=False):
        if k >= exit_i or t[k] >= LAST_ENTRY:
            return None
        entry = o[k]
        if side == -1 and (hmax[k] >= up_px - tick(up_px) or entry >= up_px - tick(up_px)):
            return None  # 碰過漲停不空
        if side == 1 and entry >= up_px - tick(up_px):
            return None  # 漲停買不到
        if side == 1 and k > 0 and not dipbuy and not long_ok(mret(k - 1)):
            return None  # 大盤翻黑／急殺不做多
        stop = cap_stop(entry, stop, side, strategy)
        stop = min(stop, short_cap(prev_close)) if side == -1 else max(stop, dn_px)
        stop, target = fit_levels(prev_close, side, stop, target or None)
        if abs(stop / entry - 1) < MIN_STOP:
            return None
        peak = entry
        ipk = None  # 進場後大盤最高漲跌幅

        def done(j, px, why):
            if detail is not None:
                detail.update(val=float((c[:k] * v[:k]).sum()),
                              side=side, entry=round(entry, 2), t_in=f"{t[k][0]:02d}:{t[k][1]:02d}", stop=stop,
                              target=target, exit=round(px, 2), t_out=f"{t[j][0]:02d}:{t[j][1]:02d}", why=why)
            return side, ((px / entry - 1) if side == 1 else (1 - px / entry)) - COST  # 空單：以進場金額算（原本 entry/px-1 會高估）

        for j in range(k, exit_i + 1):
            if side == 1:
                if l[j] <= stop:
                    return done(j, stop, "獲利保護出場" if stop >= entry else "停損")
                if target and h[j] >= target:
                    return done(j, target, "停利")
                peak = max(peak, h[j])
                if trail and c[j] <= peak * (1 - trail):
                    return done(j, c[j], "高點回落")
                if vwap_exit and c[j] < vwap[j]:
                    return done(j, c[j], "跌破VWAP")
                m = mret(j) if mexit else None
                if m:
                    ipk = m[0] if ipk is None else max(ipk, m[0])
                    if m[0] - ipk <= -mexit:
                        return done(j, c[j], "大盤回落")
                if protect and peak >= entry * (1 + PROTECT_AT):  # 這根結束後才調停損（下一根起生效，不偷看）
                    stop = max(stop, protect_stop(protect, entry, peak))
            else:
                if h[j] >= stop:
                    return done(j, stop, "停損")
                if target and l[j] <= target:
                    return done(j, target, "停利")
        return done(exit_i, c[exit_i], "13:15平倉")

    if strategy == "ORB":
        n = prm["range_min"] // 5
        if n + 1 >= exit_i:
            return None
        rh, rl = h[:n].max(), l[:n].min()
        if (rh - rl) / prev_close < prm["min_width"]:
            return None
        avg_v = v[:n].mean()
        mid = (rh + rl) / 2
        for k in range(n, exit_i):
            vol_ok = v[k] >= prm["vol_mult"] * avg_v
            if c[k] > rh and vol_ok and mkt_ok(mret(k), 1, prm.get("mkt")) and xok(k, 1):
                stop = mid if prm["stop"] == "mid" else rl
                risk = o[k + 1] - stop if k + 1 < len(o) else 0
                if risk <= 0:
                    return None
                return run_trade(k + 1, 1, stop, o[k + 1] + prm["target_r"] * risk)
            if prm["side"] == "both" and c[k] < rl and vol_ok and o[min(k + 1, len(o) - 1)] >= prev_close \
                    and mkt_ok(mret(k), -1, neg(prm.get("mkt"))) and short_ok(mret(k)) and xok(k, -1):
                stop = mid if prm["stop"] == "mid" else rh
                risk = stop - o[k + 1] if k + 1 < len(o) else 0
                if risk <= 0:
                    return None
                return run_trade(k + 1, -1, stop, o[k + 1] - prm["target_r"] * risk)
        return None

    if strategy == "LEAD":
        if tag not in (("lead_hot",) if prm["need_hot"] else ("lead", "lead_hot")):
            return None
        st = _hm(prm["start"])
        for k in range(1, exit_i):
            if t[k] < st:
                continue
            if c[k] > vwap[k] and c[k] >= hmax[k] and mkt_ok(mret(k), 1, prm.get("mkt")) and xok(k, 1):
                if prm["exit"] == "vwap":
                    return run_trade(k + 1, 1, stop=min(lmin[k], vwap[k] * 0.99), target=None, vwap_exit=True)
                return run_trade(k + 1, 1, stop=o[min(k + 1, len(o) - 1)] * 0.97, target=None, trail=0.015)
        return None

    if strategy in ("FADE", "FADE2"):
        if prm["only_weak"] and tag != "weak":
            return None
        trig = prev_close * (1 + prm["gap"])
        if prm["trigger"] == "gap" and o[0] < trig:
            return None
        st = _hm(prm["start"])
        for k in range(1, exit_i):
            if t[k] < st:
                continue
            if prm["trigger"] == "rise" and hmax[k] < trig:
                continue  # 盤中還沒漲到門檻
            below_open = c[k] < o[0] if prm["trigger"] == "gap" else True
            if below_open and c[k] < vwap[k] and mkt_ok(mret(k), -1, prm.get("mkt")) and short_ok(mret(k)) \
                    and maxr_ok(prm, mret(k)) and xok(k, -1):
                if k + 1 >= len(o) or o[k + 1] < prev_close:
                    return None  # 已經跌回平盤下，不追空
                stop = hmax[k] * 1.002
                entry = o[k + 1]
                target = prev_close if prm["target"] == "prevclose" else entry - 2 * (stop - entry)
                return run_trade(k + 1, -1, stop, max(target, prev_close) if prm["target"] == "prevclose" else target)
        return None

    if strategy == "DIPBUY":
        for k in range(1, exit_i):
            if t[k] < (9, 30):
                continue
            if t[k] > (12, 30):
                return None
            if not dipbuy_ok(prm, mret(k), c[k] / prev_close - 1, c[k], h[k - 1], float(np.max(h[:k + 1]))) \
                    or not xok(k, 1):
                continue
            if k + 1 >= len(o):
                return None
            entry = o[k + 1]
            return run_trade(k + 1, 1, entry * (1 - prm["sl"]), entry * (1 + prm["tp"]), dipbuy=True)
        return None

    if strategy == "FADE3":
        st, en = _hm(prm["start"]), _hm(prm.get("end") or "11:30")
        for k in range(1, exit_i):
            if t[k] < st:
                continue
            if t[k] > en:
                return None
            m = mret(k)
            if not fade3_ok(prm, m, c[k] / prev_close - 1, c[k], c[k - 1], vwap[k],
                            float(np.min(l[:6])) if k >= 6 else None, prev_close) or not xok(k, -1) \
                    or not filt_ok(prm, c[k] / prev_close - 1, o[0] / prev_close - 1):
                continue
            if k + 1 >= len(o) or (not prm["below"] and o[k + 1] < prev_close):
                return None
            entry = o[k + 1]
            return run_trade(k + 1, -1, entry * (1 + prm["sl"]), entry * (1 - prm["tp"]))
        return None

    if strategy == "MOMO":
        if not hot:
            return None
        st = _hm(prm["start"])
        for k in range(3, exit_i):
            if t[k] < st:
                continue
            if not mkt_ok(mret(k), 1, prm["mkt"]) or not xok(k, 1):
                continue
            if c[k] / prev_close - 1 < prm["up"] or c[k] <= vwap[k] or c[k] < hmax[k]:
                continue
            if v[k] < prm["vol_mult"] * v[:k].mean() or c[k] >= up_px * 0.985:
                continue
            if prm["exit"] == "vwap":
                return run_trade(k + 1, 1, stop=vwap[k] * 0.99, target=None, vwap_exit=True, mexit=prm.get("mexit"))
            return run_trade(k + 1, 1, stop=o[min(k + 1, len(o) - 1)] * 0.97, target=None, trail=0.015,
                             mexit=prm.get("mexit"))
        return None

    if strategy == "DIP":
        if o[0] < prev_close * (1 + prm["gap"]):
            return None
        st, en = _hm(prm["start"]), _hm(prm.get("end") or "13:00")
        dipped = False
        for k in range(1, exit_i):
            if t[k] > en:
                return None
            if c[k] < vwap[k]:
                dipped = True
                continue
            if t[k] < st or not dipped:
                continue
            if not mkt_ok(mret(k), 1, prm["mkt"]) or not xok(k, 1) or c[k] >= up_px * 0.985:
                continue
            if k + 1 >= len(o):
                return None
            if prm["exit"] != "vwap":
                tgt = dip_target(prm["exit"], o[k + 1], hmax[k])
                if tgt is None:
                    return None  # 離今天高點不到 1%，扣掉成本沒什麼賺頭
                stp = o[k + 1] * (2 - tgt / o[k + 1]) if prm.get("sl") == "sym" else lmin[k] * 0.998
                return run_trade(k + 1, 1, stop=stp, target=tgt, mexit=prm.get("mexit"),
                                 protect=prm.get("protect"))
            return run_trade(k + 1, 1, stop=max(lmin[k] * 0.998, vwap[k] * 0.985), target=None, vwap_exit=True,
                             mexit=prm.get("mexit"), protect=prm.get("protect"))
        return None
    return None


def otc_proxy(day_bars: dict, prev_close: dict, otc_codes: set, min_n: int = 5) -> dict:
    """Yahoo 沒有櫃買指數 5 分 K 時，用股票池裡的上櫃股合成：各檔相對昨收漲跌，依成交值加權平均。
    day_bars：{代號: prepare 後的陣列}；回傳 {(時,分): 漲跌幅}，上櫃股太少就回傳空的。"""
    rows = []
    for code, arr in day_bars.items():
        pc = prev_close.get(code)
        if code not in otc_codes or not pc:
            continue
        t, c, v = arr[0], arr[4], arr[5]
        w = float(np.sum(c * v))
        if w <= 0:
            continue
        rows.append((dict(zip(t, c / pc - 1)), w))
    if len(rows) < min_n:
        return {}
    keys = sorted(set().union(*(r[0].keys() for r in rows)))
    out = {}
    for k in keys:
        num = sum(w * r[k] for r, w in rows if k in r)
        den = sum(w for r, w in rows if k in r)
        if den > 0:
            out[k] = float(num / den)
    return out


def backtest(strategy, prm, prepared, ctx, closes, days, hot=None, index=None, sector_codes=None, us=None, asia=None,
             otc_index=None, otc_codes=None):
    """股票池 = 族群股 ＋ 前一天成交值前 N 大（和盤中一致）。"""
    res = []
    hot, index, sector_codes, us, asia = hot or {}, index or {}, sector_codes or set(), us or {}, asia or {}
    ctx_days = sorted(set(ctx) | set(closes))
    for d in days:
        prev = max((x for x in ctx_days if x < d), default=None)
        if prev is None or d not in prepared:
            continue
        tags, hset, pc = ctx.get(prev, {}), hot.get(prev, set()), closes.get(prev, {})
        for code, arr in prepared[d].items():
            if code not in sector_codes and code not in hset:
                continue
            ix = (otc_index or {}).get(d) if otc_codes and code in otc_codes else None  # 上櫃看櫃買指數
            det = {}
            r = simulate_day(strategy, prm, arr, pc.get(code), tags.get(code), ix or index.get(d), code in hset,
                             us.get(d), asia.get(d), detail=det)
            if r and r[0] == -1 and S.is_financial(code):  # 空方避開金融股（和盤中一致）
                continue
            if r:
                res.append({"date": d, "code": code, "side": r[0], "ret": r[1],
                            "t_in": det.get("t_in", ""), "t_out": det.get("t_out", ""), "val": det.get("val", 0.0)})
    return pd.DataFrame(res)


def stats(df):
    if df.empty:
        return {"n": 0, "win": 0.0, "exp": 0.0, "payoff": 0.0}
    r = df["ret"]
    w, l = r[r > 0], r[r <= 0]
    aw, al = (w.mean() if len(w) else 0.0), (-l.mean() if len(l) else 0.0)
    return {"n": int(len(r)), "win": float(len(w) / len(r)), "exp": float(r.mean()),
            "payoff": float(aw / al) if al else 9.99}


def capped(df):
    """照實盤上限重算：同一天依進場時間先後，同時最多 MAX_OPEN 檔、一天最多 MAX_PER_DAY 筆。
    回測會把一天幾十檔同時出現的訊號全算進去，實盤只做得到前幾筆，成績可能差很多。"""
    if df.empty or "t_in" not in df:
        return df
    keep = []
    for _, g in df.groupby("date"):
        held, n = [], 0
        g = g.assign(_v=-g["val"]) if "val" in g else g.assign(_v=0.0)
        for i, r in g.sort_values(["t_in", "_v"]).iterrows():  # 同時出現：成交值大的優先（跟盤中一致）
            held = [x for x in held if x > r["t_in"]]
            if len(held) >= MAX_OPEN or n >= MAX_PER_DAY:
                continue
            keep.append(i)
            held.append(r["t_out"] or "99:99")
            n += 1
    return df.loc[keep]


CAP_MIN_TRADES = int(os.environ.get("DT_CAP_MIN_TRADES", "8"))


def fmt(s):
    return f"{s['n']}筆 勝率{s['win']:.0%} 每筆{s['exp']:+.2%} 盈虧比{s['payoff']:.2f}"


def mkt_label(prm, side=1):
    m = prm.get("mkt")
    if m is None:
        return "不看大盤"
    if m == "swing":
        return "大盤翻紅或急拉才做" if side == 1 else "大盤翻黑或急殺才空"
    if m == "high":
        return "大盤紅盤創高時才做多"
    if m == "crash":
        return "大盤紅盤急殺才空" if side == -1 else "大盤黑盤急拉才做"
    if m == "crash2":
        return "大盤紅盤急殺才空（含10點後從高點殺1%）"
    if m == "bouncefail":
        return "大盤急殺後反彈不過高才空"
    if side == 1:
        return f"大盤≥{m:+.1%}才做"
    return "大盤翻黑才空" if m == 0 else f"大盤≤{m:+.1%}才空"


EXT_LABEL = {None: "", "us": "｜看費半", "us+asia": "｜看費半＋即時國際盤"}
if IGNORE_EXT:  # 不看國際盤：標籤也不顯示，免得誤會
    EXT_LABEL = {k: "" for k in EXT_LABEL}


def label(strategy, prm):
    strategy = BASE_STRAT.get(strategy, strategy)
    return _label2(strategy, prm) + EXT_LABEL[prm.get("ext")] + K_LABEL[prm.get("kbar")]


def _label2(strategy, prm):
    if strategy in ("MOMO", "FADE3", "DIPBUY"):
        return _label(strategy, prm) + (f"｜大盤漲≥{prm['maxr']:.1%}就不空" if prm.get("maxr") is not None else "")
    if strategy == "ORB" and prm.get("side") == "both" and prm.get("mkt") not in (None, "high"):
        return _label(strategy, prm) + ("｜順大盤（多要紅或急拉、空要黑或急殺）" if prm["mkt"] == "swing"
                                        else "｜順大盤（多要紅、空要黑）")
    return (_label(strategy, prm) + f"｜{mkt_label(prm, -1 if strategy in ('FADE', 'FADE2') else 1)}"
            + (f"｜大盤漲≥{prm['maxr']:.1%}就不空" if prm.get("maxr") is not None else ""))


PROTECT_AT = 0.01     # 賺到 1% 才啟動獲利保護
PROTECT_TRAIL = 0.01  # trail：從最高點回落 1% 出場


def protect_stop(mode, entry, peak):
    return entry * 1.003 if mode == "be" else peak * (1 - PROTECT_TRAIL)  # be：成本上方 0.3%（蓋過手續費＋稅）


def protect_text(mode) -> str:
    return {"be": f"賺 {PROTECT_AT:.0%} 後停損拉到成本（保本）",
            "trail": f"賺 {PROTECT_AT:.0%} 後從最高點回落 {PROTECT_TRAIL:.0%} 就出"}.get(mode, "")


DIP_EXIT_NAME = {"vwap": "再破VWAP出", "hod": "回今日高點停利", "mid": "漲到今日高點的一半就停利",
                 "p1.5": "賺1.5%就停利", "p2": "賺2%就停利"}


def dip_target(mode: str, entry: float, hod: float):
    """拉回做多的停利價。hod／mid 要離今天高點至少 1% 才做（不然扣掉成本沒賺頭），回傳 None＝不做。"""
    if mode in ("hod", "mid"):
        if hod < entry * 1.01:
            return None
        return hod if mode == "hod" else entry + (hod - entry) / 2
    return entry * (1 + float(mode[1:]) / 100)


def fade3_ok(prm, m, ret, close, prev_bar_close, vwap, orl, prev_close) -> bool:
    """順勢急殺空的進場條件（回測、盤中共用）。m＝大盤狀態 (漲跌幅, 15分變動, 距高, 距低, 破開盤區低點, …)。"""
    if not m or not isinstance(m, tuple) or not maxr_ok(prm, m):
        return False
    r, chg, off_hi = m[0], m[1], m[2]
    broke = m[4] if len(m) > 4 else True
    if prm["imkt"] == "crash":
        if not ((chg <= -JUMP_15M or off_hi <= -JUMP_HL) and broke):
            return False
    elif prm["imkt"] == "gapdn":
        # 開低走低：大盤跌 ≥0.5%，而且在今天低點 0.3% 以內，或反彈不過前高又轉弱
        off_lo = m[3] if len(m) > 3 else 0.0
        lhf = bool(m[6]) if len(m) > 6 else False
        if not (r <= -0.005 and (off_lo <= 0.003 or lhf)):
            return False
    elif not (r < 0 and off_hi <= -0.005):
        return False
    if ret - r > -prm["rel"]:  # 要比大盤弱 rel 以上
        return False
    if prm["brk"] == "vwap":
        if not (close < vwap and close < prev_bar_close):
            return False
    elif orl is None or close >= orl:
        return False
    if not prm["below"] and close < prev_close:
        return False
    return True


def dipbuy_ok(prm, m, ret, close, prev_bar_high, day_high) -> bool:
    """大漲急殺買進的進場條件（回測、盤中共用）。"""
    if not m or not isinstance(m, tuple):
        return False
    r, chg, off_hi = m[0], m[1], m[2]
    ihi = r - off_hi  # 大盤今天到目前的最高漲幅
    if ihi < prm["ihi"] or off_hi > -prm["dd"] or r <= 0 or chg <= 0:
        return False  # 要：今天曾大漲、已從高點殺下來、還在紅盤、15 分鐘內開始回升
    if ret < prm["sret"] or close > day_high * (1 - prm["sdd"]):
        return False  # 股票要還強，而且從高點拉回夠多
    return close > prev_bar_high  # 這根突破前一根高點＝止跌轉強


def mexit_label(prm) -> str:
    return ((f"｜{protect_text(prm['protect'])}" if prm.get("protect") else "")
            + (f"｜大盤從進場後高點回落{prm['mexit']:.1%}就出" if prm.get("mexit") else ""))


def _label(strategy, prm):
    if strategy == "DIPBUY":
        return (f"09:30–12:30｜大盤今天曾漲≥{prm['ihi']:.1%}、從高點殺≥{prm['dd']:.1%}、還紅盤而且開始回升"
                f"｜股票漲≥{prm['sret']:.0%}、從高點拉回≥{prm['sdd']:.1%}、突破前一根高點｜停利{prm['tp']:.1%}、停損{prm['sl']:.1%}")
    if strategy == "FADE3":
        mk = {"crash": "急殺", "gapdn": "開低走低（跌≥0.5%、在今日低點附近或反彈不過高）"}.get(prm["imkt"], "翻黑而且從高點回落0.5%")
        return (f"{prm['start']}–{prm.get('end') or '11:30'}｜大盤{mk}"
                f"｜比大盤弱≥{prm['rel']:.0%}｜跌破{'VWAP' if prm['brk'] == 'vwap' else '開盤30分低點'}"
                f"｜{'平盤下也空' if prm['below'] else '只空平盤以上'}｜停利{prm['tp']:.0%}、停損{prm['sl']:.0%}"
                + ("｜已跌>5%或開低>0.7%不空" if prm.get("filt") == "nodn" else ""))
    if strategy == "DIP":
        return (f"開盤跳空≥{prm['gap']:.0%}｜{prm['start']}後"
                + (f"、{prm['end']}前" if prm.get("end") and prm["end"] != "13:00" else "") + "｜跌破VWAP後站回就買"
                f"｜{DIP_EXIT_NAME.get(prm['exit'], prm['exit'])}"
                + ("｜停損跟停利一樣遠" if prm.get("sl") == "sym" and prm.get("exit") != "vwap" else "")
                + f"{mexit_label(prm)}")
    if strategy == "MOMO":
        return (f"{prm['start']}後｜漲≥{prm['up']:.0%}｜{mkt_label(prm, 1)}｜量{prm['vol_mult']}x"
                f"｜{'破VWAP出' if prm['exit'] == 'vwap' else '回落1.5%出'}{mexit_label(prm)}")
    if strategy == "ORB":
        return (f"區間{prm['range_min']}分｜量{prm['vol_mult']}x｜停利{prm['target_r']}R｜停損{'中線' if prm['stop'] == 'mid' else '另一端'}"
                f"｜{'只做多' if prm['side'] == 'long' else '多空'}｜區間≥{prm['min_width']:.1%}")
    if strategy == "LEAD":
        return f"{prm['start']}後｜{'破VWAP出' if prm['exit'] == 'vwap' else '回落1.5%出'}｜{'只限量能放大族群' if prm['need_hot'] else '不限量能'}"
    return (f"{'開盤跳空' if prm['trigger'] == 'gap' else '盤中漲'}≥{prm['gap']:.0%}｜{'只限起跌族群' if prm['only_weak'] else '不限族群'}"
            f"｜{prm['start']}後｜停利{'回昨收' if prm['target'] == 'prevclose' else '2R'}")


MAX_OPEN = int(os.environ.get("DT_MAX_OPEN", "3"))        # 同一套策略最多同時持有幾檔（12/02 一分鐘進 4 檔一起停損）
MAX_PER_DAY = int(os.environ.get("DT_MAX_PER_DAY", "5"))  # 同一套策略一天最多幾筆
MIN_PF = float(os.environ.get("DT_MIN_PF", "0.6"))  # 盈虧比門檻：12/02 拉回做多盈虧比 0.55，實盤賺 1.5% 賠 3–4%


def pf_ok(st: dict) -> bool:
    return st.get("payoff", 9.99) >= MIN_PF


def optimize():
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and not S.is_trading_day(datetime.now(TPE)):
        print("今天休市，資料沒有更新，不重跑")
        return
    sectors = S.load_sectors()
    S.load_best_params()
    sector_codes = {c for cs in sectors.values() for c in cs} | watch_codes()  # 族群股＋強勢股追蹤清單
    pool = top_value_codes(TOP_N * 2)
    hot, hot_closes = hot_by_day(pool, TOP_N) if pool else ({}, {})
    recent = sorted(hot)[-(MAX_DAYS + 10):]
    codes = sorted(sector_codes | {c for d in recent for c in hot[d]})
    print(f"股票池：族群 {len(sector_codes)} 檔 ＋ 成交值前 {TOP_N} 大（近期出現過 {len(codes) - len(sector_codes)} 檔）")
    data = fetch_intraday(codes)
    if not data:
        S.send_telegram("⚡ 當沖策略篩選失敗：抓不到 5 分 K 資料", only_owner=True)
        return
    prepared = prepare(data)
    index = {d: index_states(x) for d, x in fetch_index().items()}
    otc_index = {d: index_states(x) for d, x in fetch_index((OTC_INDEX,)).items()}
    otc_codes = otc_set(codes)
    us = fetch_us("^SOX")
    asia = fetch_index(tuple(GLOBAL_LIVE))
    ctx, closes = daily_context(sectors)
    for d, row in hot_closes.items():
        closes.setdefault(d, {})
        for c, v in row.items():
            closes[d].setdefault(c, v)
    otc_src = "有" if otc_index else "缺（上櫃也看加權）"
    if otc_codes:  # Yahoo 缺的日子，用上櫃股合成
        ctx_days = sorted(set(ctx) | set(closes))
        made = 0
        for d in prepared:
            if d in otc_index:
                continue
            prev = max((x for x in ctx_days if x < d), default=None)
            px = otc_proxy(prepared[d], closes.get(prev, {}), otc_codes) if prev else {}
            if px:
                otc_index[d] = index_states(px)
                made += 1
        if made:
            otc_src = f"用上櫃股成交值加權合成（{made} 天）" if made == len(otc_index) else f"有（{made} 天用上櫃股合成）"
    days = sorted(prepared)
    split = len(days) * 2 // 3
    train, test = days[:split], days[split:]
    min_train, min_test = int(os.environ.get("MIN_TRADES_TRAIN", "15")), int(os.environ.get("MIN_TRADES_TEST", "15"))
    min_win = float(os.environ.get("MIN_WIN", "0.33"))
    min_exp = float(os.environ.get("MIN_EXP", "0.002"))  # 每筆至少賺 0.2%（扣成本後），留給實際下單的滑價  # 勝率低於 33% 直接淘汰（訓練、驗證都要過）
    lines = [f"⚡ 當沖策略篩選（Yahoo 5 分 K，{days[0]:%m/%d}–{days[-1]:%m/%d} 共 {len(days)} 天）",
             f"訓練 {train[0]:%m/%d}–{train[-1]:%m/%d}｜驗證 {test[0]:%m/%d}–{test[-1]:%m/%d}",
             f"股票池：族群股＋每天成交值前 {TOP_N} 大｜加權指數 {'有' if index else '缺'}｜櫃買指數 {otc_src}（上櫃 {len(otc_codes)} 檔）｜費半 {'有' if us else '缺'}｜即時國際盤 {'有' if asia else '缺'}",
             f"已扣成本 {COST:.2%}／筆（手續費＋當沖稅 0.15%）；13:15 強制平倉",
             f"門檻：訓練 ≥{min_train} 筆、驗證 ≥{min_test} 筆；兩段每筆都要賺 ≥{min_exp:.1%}（留給滑價）、勝率都要 ≥{min_win:.0%}、"
             f"盈虧比都要 ≥{MIN_PF:g}（避免賺小賠大）；驗證期套用實盤上限（同時 {MAX_OPEN} 檔、一天 {MAX_PER_DAY} 筆）重算也要過關"]
    chosen, all_res = {}, []
    # 換參數門檻（12/19 驗證）：昨天用的組合今天重算還過關就沿用，不過關才換。
    # 用 11/09–12/18 模擬「每晚重新最佳化」隔天的實際成績：每晚重選 每筆 +0.45%（盈虧比 0.83）；
    # 舊的還過關就沿用 每筆 +0.53%（盈虧比 1.19），參數不會天天跳、實盤跟回測比較對得起來。
    prev_prm = {}
    if PARAMS_FILE.exists():
        try:
            prev_prm = {k: v["params"] for k, v in json.loads(PARAMS_FILE.read_text(encoding="utf-8")).get("strategies", {}).items()}
        except Exception:  # noqa: BLE001
            pass
    same = lambda a, b: json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)  # noqa: E731
    for strat, grid in GRIDS.items():
        rows = []
        for combo in itertools.product(*grid.values()):
            prm = dict(zip(grid, combo))
            tr = stats(backtest(strat, prm, prepared, ctx, closes, train, hot, index, sector_codes, us, asia, otc_index, otc_codes))
            te_df = backtest(strat, prm, prepared, ctx, closes, test, hot, index, sector_codes, us, asia, otc_index, otc_codes)
            te = stats(te_df)
            rows.append({"strategy": strat, "prm": prm, "train": tr, "test": te, "cap": stats(capped(te_df))})
            print(f"[{strat}] {label(strat, prm)}  訓練 {fmt(tr)}  驗證 {fmt(te)}", flush=True)
        all_res += rows
        ok = [r for r in rows if r["train"]["n"] >= min_train and r["train"]["exp"] >= min_exp and r["train"]["win"] >= min_win
              and pf_ok(r["train"])]
        # 勝率高的優先；成績一樣時，選條件比較少的（越簡單越不容易是湊出來的）
        simple = lambda prm: sum(prm.get(k) is not None for k in ("mkt", "ext", "kbar"))  # noqa: E731
        # 跟最高勝率差 5 個百分點以內的算同一級，同級比每筆賺多少；再一樣就選條件少的
        # （固定分級會有邊界：69% 和 70% 被切開，選到每筆少賺很多的那組）
        top = max((r["train"]["win"] for r in ok), default=0)
        band = lambda r: r["train"]["win"] >= top - 0.05 - 1e-9  # noqa: E731
        ok.sort(key=lambda r: (0 if band(r) else 1, 0 if band(r) else -int(r["train"]["win"] * 20),
                               -round(r["train"]["exp"], 4), simple(r["prm"])))
        # 驗證期還要用「實盤上限」（同時 3 檔、一天 5 筆）重算一次也過關：回測一天幾十檔同時出訊號，
        # 實盤只做得到最早的幾筆，那幾筆不一定好（12/09 檢查：紅盤拉回做多全部算 +0.03%，套上限變 -0.36%）
        cap_ok = lambda r: (r["cap"]["n"] >= CAP_MIN_TRADES and r["cap"]["exp"] >= min_exp  # noqa: E731
                            and r["cap"]["win"] >= min_win and pf_ok(r["cap"]))
        passes = lambda r: (r["test"]["n"] >= min_test and r["test"]["exp"] >= min_exp  # noqa: E731
                            and r["test"]["win"] >= min_win and pf_ok(r["test"]) and cap_ok(r))
        best = next((r for r in ok if passes(r)), None)
        kept = next((r for r in ok if strat in prev_prm and same(r["prm"], prev_prm[strat]) and passes(r)), None)
        if kept:
            best = kept
        lines += ["", f"【{NAMES[strat]}】{len(rows)} 組，訓練期過關 {len(ok)} 組"]
        if not ok:  # 沒過關也列出最接近的 3 組，看是筆數不夠還是虧錢
            near = sorted(rows, key=lambda r: -r["train"]["exp"] if r["train"]["n"] else 9)[:3]
            lines.append("最接近的組合（未過關）：")
            for r in near:
                why = ("筆數不足" if r["train"]["n"] < min_train else f"每筆賺不到 {min_exp:.1%}" if r["train"]["exp"] < min_exp
                       else f"勝率低於 {min_win:.0%}")
                lines += [f"✖ {label(strat, r['prm'])}（{why}）", f"   訓練 {fmt(r['train'])}", f"   驗證 {fmt(r['test'])}"]
        shown, seen = [], set()
        for r in ok:  # 成績完全一樣的組合只列一個
            sig = (r["train"]["n"], round(r["train"]["exp"], 5), r["test"]["n"], round(r["test"]["exp"], 5))
            if sig not in seen:
                seen.add(sig)
                shown.append(r)
            if len(shown) >= 3:
                break
        for r in shown:
            good = (r["test"]["n"] >= min_test and r["test"]["exp"] >= min_exp and r["test"]["win"] >= min_win
                    and pf_ok(r["test"]) and cap_ok(r))
            lines += [f"{'✅' if good else '❌'} {label(strat, r['prm'])}", f"   訓練 {fmt(r['train'])}", f"   驗證 {fmt(r['test'])}",
                      f"   驗證（套實盤上限）{fmt(r['cap'])}"]
        if best:
            chosen[strat] = best
            lines += [f"🏆 採用{'（沿用昨天的設定，重算仍過關）' if kept else ''}：{label(strat, best['prm'])}",
                      f"   訓練 {fmt(best['train'])}", f"   驗證 {fmt(best['test'])}",
                      f"   驗證（套實盤上限）{fmt(best['cap'])}"]
            if strat == "FADE" and best["prm"]["only_weak"]:
                # 採用的只空起跌族群：沒有起跌族群的日子（例如族群剛轉強、大盤卻急殺）會整天沒空單，
                # 所以另外挑一組「不限族群」的當備援，一樣要訓練、驗證都過關
                backup = next((r for r in ok if not r["prm"]["only_weak"] and "FADE_ALL" in prev_prm
                               and same(r["prm"], prev_prm["FADE_ALL"]) and passes(r)), None) or \
                    next((r for r in ok if not r["prm"]["only_weak"] and passes(r)), None)
                if backup:
                    chosen["FADE_ALL"] = backup
                    lines += [f"🛟 備援（不限族群，沒有起跌族群時也能空）：{label(strat, backup['prm'])}",
                              f"   訓練 {fmt(backup['train'])}", f"   驗證 {fmt(backup['test'])}"]
                else:
                    lines.append("🛟 備援（不限族群）：沒有組合通過驗證，只空起跌族群")
        else:
            lines.append("⚠️ 沒有組合通過驗證，盤中不發這套策略的訊號")
    old = {}
    if PARAMS_FILE.exists():
        try:
            old = {k: v["label"] for k, v in json.loads(PARAMS_FILE.read_text(encoding="utf-8")).get("strategies", {}).items()}
        except Exception:  # noqa: BLE001
            pass
    new = {k: label(k, v["prm"]) for k, v in chosen.items()}
    out = {"updated": datetime.now(TPE).strftime("%Y-%m-%d %H:%M"),
           "strategies": {k: {"params": v["prm"], "label": label(k, v["prm"]), "train": v["train"], "test": v["test"]}
                          for k, v in chosen.items()}}
    PARAMS_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    lines += ["", f"✅ 盤中訊號啟用：{'、'.join(NAMES[k] for k in chosen) or '無'}",
              "提醒：只有 60 天資料、樣本少；未計入滑價與當沖資格限制。僅為規則篩選，不構成投資建議"]
    msg = "\n".join(lines)
    print(msg)
    scheduled = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    if new != old or not scheduled:
        S.send_telegram(("🔄 當沖策略依最近行情更新\n" if new != old and old else "") + msg)  # 有變才發給所有人
    else:
        S.send_telegram(f"⚡ 當沖策略今日重新篩選：沿用 {'、'.join(NAMES[k] for k in new) or '無'}（設定不變）", only_owner=True)
    (S.ROOT / "results").mkdir(exist_ok=True)
    (S.ROOT / "results" / "daytrade_optimize.json").write_text(
        json.dumps(all_res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


# ---------------------------------------------------------------- 回放：某一天照策略會怎麼做
REPLAY_EXTRA: dict = {  # 對照組：沒啟用的設定也拿來比，看當天如果用了會怎樣
    "急殺空（含10點後從高點殺1%）": ("FADE2", {"gap": 0.03, "trigger": "rise", "only_weak": False, "start": "09:15",
                                        "target": "prevclose", "mkt": "crash2", "ext": None, "kbar": None}),
    "反彈不過高空": ("FADE2", {"gap": 0.03, "trigger": "rise", "only_weak": False, "start": "09:15",
                             "target": "prevclose", "mkt": "bouncefail", "ext": None, "kbar": None}),
    "翻黑空（不限族群、跳空≥3%、K線型態）": ("FADE", {"gap": 0.03, "trigger": "gap", "only_weak": False, "start": "09:15",
                                           "target": "prevclose", "mkt": 0.0, "ext": None, "kbar": "pattern"}),
    "順勢急殺空（大盤急殺、比大盤弱1%、破VWAP、平盤下也空、停利停損2%）": (
        "FADE3", {"imkt": "crash", "rel": 0.01, "brk": "vwap", "below": True, "tp": 0.02, "sl": 0.02, "start": "09:15",
                  "ext": None, "kbar": None}),
    "大漲急殺買進（大盤曾漲1%、殺0.6%、股票拉回1.5%、停利停損2%）": (
        "DIPBUY", {"ihi": 0.01, "dd": 0.006, "sret": 0.0, "sdd": 0.015, "tp": 0.02, "sl": 0.02, "kbar": None, "ext": None}),
    "開低走低順勢空（大盤跌0.5%在低點附近、比大盤弱1%、破開盤30分低點、停利停損2%）": (
        "FADE4", {"imkt": "gapdn", "rel": 0.01, "brk": "orl", "below": True, "tp": 0.02, "sl": 0.02, "start": "09:30",
                  "end": "12:30", "ext": None, "kbar": None, "maxr": 0.0}),
    "急殺空（盤中漲≥2%版）": ("FADE2", {"gap": 0.02, "trigger": "rise", "only_weak": False, "start": "09:15",
                                  "target": "prevclose", "mkt": "crash2", "ext": None, "kbar": "body"}),
}


def replay(day_str: str | None = None):
    """用 Yahoo 5 分 K 重跑某一天（預設今天）：啟用中的策略＋對照組，逐筆列出進出場，發給你自己。"""
    sectors = S.load_sectors()
    S.load_best_params()
    day = datetime.strptime(day_str.strip().replace("/", "-").replace(".", "-"), "%Y-%m-%d").date() \
        if day_str and day_str.strip() else datetime.now(TPE).date()
    enabled = {k: v["params"] for k, v in json.loads(PARAMS_FILE.read_text(encoding="utf-8")).get("strategies", {}).items()} \
        if PARAMS_FILE.exists() else {}
    runs = [(NAMES[k], k, v) for k, v in enabled.items()] + [(f"對照：{n}", k, v) for n, (k, v) in REPLAY_EXTRA.items()]
    if "DIP" in enabled:  # 對照：同一套拉回做多，換不同停利點
        base = {**enabled["DIP"], "protect": None, "mexit": None}
        for mode in ("hod", "mid", "p1.5", "p2"):
            if enabled["DIP"].get("exit") != mode or enabled["DIP"].get("protect"):
                runs.append((f"對照：{NAMES['DIP']}｜{DIP_EXIT_NAME[mode]}", "DIP", {**base, "exit": mode}))
    sector_codes = {c for cs in sectors.values() for c in cs} | watch_codes()  # 族群股＋強勢股追蹤清單
    pool = top_value_codes(TOP_N * 2)
    hot, hot_closes = hot_by_day(pool, TOP_N) if pool else ({}, {})
    prevs = sorted(d for d in hot if d < day)
    prev = prevs[-1] if prevs else None
    hset = hot.get(prev, set())
    codes = sorted(sector_codes | hset)
    data = fetch_intraday(codes)
    prepared = prepare(data).get(day, {})
    if not prepared:
        S.send_telegram(f"🔁 回放 {day}：抓不到這天的 5 分 K", only_owner=True)
        return
    index = {d: index_states(x) for d, x in fetch_index().items()}
    otc_ix = {d: index_states(x) for d, x in fetch_index((OTC_INDEX,)).items()}.get(day, {})
    otc_codes = otc_set(list(prepared))
    us, asia = fetch_us("^SOX"), fetch_index(tuple(GLOBAL_LIVE))
    ctx, closes = daily_context(sectors)
    pc = {**hot_closes.get(prev, {}), **closes.get(prev, {})}
    otc_made = False
    if not otc_ix and otc_codes:  # Yahoo 沒有櫃買指數：用上櫃股合成
        px = otc_proxy(prepared, pc, otc_codes)
        if px:
            otc_ix, otc_made = index_states(px), True
    tags = ctx.get(prev, {})
    names = {}
    try:
        names = {str(r["公司代號"]).strip(): str(r["公司簡稱"]).strip()
                 for r in S._get_json("https://openapi.twse.com.tw/v1/opendata/t187ap03_L")}
    except Exception:  # noqa: BLE001
        pass
    miss = [c for c in prepared if c not in names]
    if miss:  # 上櫃股名稱不在上市清單，用即時報價補
        try:
            names.update({c: q["name"] for c, q in mis_quotes(miss).items() if q.get("name")})
        except Exception:  # noqa: BLE001
            pass
    ix = index.get(day, {})
    ix_close = ix[max(ix)][0] if ix else None
    ox_close = otc_ix[max(otc_ix)][0] if otc_ix else None
    lines = [f"🔁 策略回放 {day:%m/%d}（用當天 5 分 K 重跑，跟盤中邏輯相同）",
             (f"加權指數收盤 {ix_close:+.2%}" if ix_close is not None else "加權指數：缺")
             + (f"｜櫃買指數收盤 {ox_close:+.2%}{'（上櫃股合成）' if otc_made else ''}" if ox_close is not None else "｜櫃買指數：缺"),
             f"股票池 {len(prepared)} 檔｜已扣成本 {COST:.2%}／筆｜拉回做多每筆 {SIZE.get('DIP', BASE_SIZE) // 10000} 萬、其他 {BASE_SIZE // 10000} 萬試算", ""]
    for title, strat, prm in runs:
        trades = []
        for code, arr in prepared.items():
            if code not in sector_codes and code not in hset:
                continue
            det = {}
            r = simulate_day(strat, prm, arr, pc.get(code), tags.get(code), (otc_ix if code in otc_codes and otc_ix else ix),
                             code in hset,
                             us.get(day), asia.get(day), detail=det)
            if r:
                trades.append((det["t_in"], code, r[1], det))
        trades.sort()
        rets = [x[2] for x in trades]
        win = sum(r > 0 for r in rets)
        head = f"【{title}】{label(strat, prm)}"
        if not trades:
            lines += [head, "  今天沒有訊號", ""]
            continue
        lines += [head, f"  {len(trades)} 筆｜勝率 {win / len(trades):.0%}｜每筆 {sum(rets) / len(rets):+.2%}"
                        f"｜合計 {sum(rets) * SIZE.get(strat, BASE_SIZE):+,.0f} 元"]
        for t_in, code, r, d in trades[:25]:
            side = "多" if d["side"] == 1 else "空"
            lines.append(f"  {'✅' if r > 0 else '⛔'} {t_in} {side} {code} {names.get(code, '')} {d['entry']:g}→{d['exit']:g}（{d['t_out']} {d['why']}）{r:+.2%}")
        if len(trades) > 25:
            lines.append(f"  …另外 {len(trades) - 25} 筆")
        lines.append("")
    lines.append("回放用 5 分 K 開盤價進場，實際盤中是 10 秒報價，進出價會有小差異")
    S.send_telegram("\n".join(lines), only_owner=True)


# ---------------------------------------------------------------- 盤中即時
def _num(x):
    try:
        s = str(x).replace(",", "").strip()
        return float(s) if s not in ("", "-", "--") else None
    except ValueError:
        return None


def mis_quotes(codes: list[str]) -> dict[str, dict]:
    """證交所即時報價（上市、上櫃都試，查得到的才回傳）。"""
    out = {}
    chans = [f"tse_{c}.tw" for c in codes] + [f"otc_{c}.tw" for c in codes]
    for k in range(0, len(chans), 40):
        url = ("https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch="
               + "|".join(chans[k:k + 40]) + f"&_={int(time.time() * 1000)}")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0",
                                                   "Referer": "https://mis.twse.com.tw/stock/index.jsp"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                j = json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            print("mis error:", e)
            continue
        for m in j.get("msgArray") or []:
            c = str(m.get("c", "")).strip()
            pos = lambda v: v if v and v > 0 else None  # noqa: E731  報價 0／"-" 都當成沒有
            z = pos(_num(m.get("z")))
            bid = pos(_num(str(m.get("b", "")).split("_")[0]))
            ask = pos(_num(str(m.get("a", "")).split("_")[0]))
            traded = z is not None
            if z is None:  # 這一刻沒成交：用買賣價中間（只有一邊就用那一邊；漲跌停鎖住時常只剩一邊）
                # 12/10 大立光：原本直接用最佳買價 4150，但當天最低成交 4155，空單回補被記成沒成交過的價格
                z = (bid + ask) / 2 if bid and ask else (bid or ask)
            if not c or z is None:
                continue
            out[c] = {"name": m.get("n", ""), "price": z, "open": pos(_num(m.get("o"))), "high": pos(_num(m.get("h"))),
                      "low": pos(_num(m.get("l"))), "prev": pos(_num(m.get("y"))), "vol": _num(m.get("v")) or 0,
                      "date": m.get("d"), "time": m.get("t"), "ex": m.get("ex"),
                      "ask": ask, "bid": bid, "traded": traded}  # 最佳賣價：漲停時有它代表還買得到
        time.sleep(1)
    return out


GLOBAL_LIVE = {"NQ=F": "那指期", "^N225": "日經", "^KS11": "韓綜合"}


_GLOBAL_PREV: dict = {}


NQ_BEAR = -0.003  # 那指期跌超過 0.3% 才算「偏弱」（12/15 顯示 -0.00% 也被當成偏弱）


def weak_codes() -> set:
    """前一天收盤的空方觀察清單（弱勢股雷達分數最高的 20 檔）：一起放進盯盤股票池。"""
    try:
        import strong_watch as SW
        return {x["code"] for x in SW.load_weak().get("picks", [])}
    except Exception as e:  # noqa: BLE001
        print("空方觀察清單讀取失敗：", e)
        return set()


def short_morning_msg() -> str | None:
    """08:50 今日空方觀察：前一天弱勢股雷達前段班＋美股期貨、日韓即時盤。"""
    import strong_watch as SW
    d = SW.load_weak()
    picks = d.get("picks", [])
    if not picks:
        return None
    avg, each = None, {}
    try:
        avg, each = global_now()
    except Exception as e:  # noqa: BLE001
        print("國際盤抓取失敗：", e)
    mood = "、".join(f"{GLOBAL_LIVE.get(k, k)} {v:+.2%}" for k, v in each.items())
    nq = each.get("NQ=F")
    bear = nq is not None and nq <= NQ_BEAR
    lines = [f"🐻 今日空方觀察（{d.get('day', '?')} 收盤的弱勢股，前 {min(10, len(picks))} 檔）"]
    if mood:
        lines.append(f"國際盤：{mood}")
    lines.append("👉 美股期貨偏弱：今天空方優先，做多部位減半" if bear else "美股期貨沒有轉弱：空單只等盤中急殺、翻黑訊號")
    lines.append("")
    for x in picks[:10]:
        tags = "、".join(t for t in x.get("tags", []) if not t.startswith("⚠️"))
        warn = "（負乖離大，小心反彈）" if any(t.startswith("⚠️") for t in x.get("tags", [])) else ""
        lines.append(f"  {x['code']} {x.get('name', '')} 昨收 {x['close']:g}（{x['chg']:+.1%}）｜{x['score']}分｜{tags}{warn}")
    lines += ["",
              "做法：不要開盤就追空。等開盤後反彈不過 VWAP（均價）或跌破開盤後低點，再看系統的「翻黑空／順勢急殺空」訊號",
              "這些股票今天也會加進當沖盯盤名單；平盤以下不能放空的限制照規定",
              "僅為策略規則的機械式篩選，不構成投資建議"]
    return "\n".join(lines)


def global_now() -> tuple[float | None, dict]:
    """即時國際盤：那斯達克期貨＋日經＋韓綜合，各自相對昨收漲跌與平均（Yahoo，可能延遲幾分鐘）。
    昨收一天只抓一次；盤中每次只抓一批 5 分 K。"""
    import yfinance as yf
    syms = list(GLOBAL_LIVE)
    each = {}
    try:
        raw = yf.download(syms, period="5d", interval="5m", progress=False, auto_adjust=False,
                          group_by="ticker", threads=True)
    except Exception as e:  # noqa: BLE001
        print("國際盤即時抓取失敗：", e)
        return None, {}
    for sym in syms:
        try:
            d = raw[sym]["Close"].dropna() if isinstance(raw.columns, pd.MultiIndex) else raw["Close"].dropna()
            if d.empty:
                continue
            idx = pd.to_datetime(d.index)
            idx = idx.tz_convert("Asia/Taipei") if idx.tz is not None else idx.tz_localize("Asia/Taipei")
            last_day = idx[-1].date()  # 用台北日期：期貨夜盤屬於隔天交易日
            key = (sym, last_day)
            if key not in _GLOBAL_PREV:
                dd = _close_series(yf.download(sym, period="10d", interval="1d", progress=False, auto_adjust=False))
                prev = [v for x, v in dd.items() if pd.to_datetime(x).date() < last_day] if dd is not None else []
                _GLOBAL_PREV[key] = float(prev[-1]) if prev else None
            if _GLOBAL_PREV[key]:
                each[sym] = float(d.iloc[-1]) / _GLOBAL_PREV[key] - 1
        except Exception as e:  # noqa: BLE001
            print(sym, "即時抓取失敗：", e)
    return (float(np.mean(list(each.values()))) if each else None), each


class Live:
    def __init__(self, enabled: dict, tags: dict):
        self.enabled, self.tags = enabled, tags
        self.st: dict[str, dict] = {}     # 每檔的盤中狀態
        self.pos: dict[tuple, dict] = {}  # (策略, 代號) → 部位
        self.done: set = set()           # 今天已經做過的 (策略, 代號)
        self.opened: set = set()         # 今天真的進場的 (策略, 代號)：算一天筆數上限用
        self.swing_sent = False          # 今天 08:50 波段多方提醒發過了沒
        self.flip_sent = False           # 今天「大盤跌深翻紅」提醒發過了沒
        self.ix_low = 0.0                # 今天加權指數（5 分 K 收盤）最低漲跌幅
        self.hot: set = set()            # 前一天成交值前 N 大
        self.mret = None                 # 這一檔看的大盤狀態（上市＝加權、上櫃＝櫃買）
        self.mret_tse = None             # 加權指數狀態
        self.mret_otc = None             # 櫃買指數狀態
        self.ix_series_otc: dict = {}
        self.ix_series: dict = {}        # {(時, 分): 加權指數漲跌幅}
        self._cur = None                 # 正在判斷的那一檔（K 線確認用）
        self.us = None                   # 前一晚費半漲跌
        self.asia = None                 # 日經＋韓綜合即時漲跌
        self.nq = None                   # 那斯達克期貨即時漲跌：黑的時候做多保守（部位減半），不擋訊號

    def update(self, q: dict, now: datetime):
        for c, x in q.items():
            if not x.get("price") or x["price"] <= 0:
                continue
            s = self.st.setdefault(c, {"pv": 0.0, "cv": 0.0, "last_vol": None, "bars": [], "bar_start": None,
                                      "bar_vol0": x["vol"], "range": None, "name": x["name"]})
            if s["last_vol"] is not None and x["vol"] > s["last_vol"]:
                dv = x["vol"] - s["last_vol"]
                s["pv"] += dv * x["price"]
                s["cv"] += dv
            s["last_vol"] = x["vol"]
            s["name"] = x.get("name") or s.get("name")
            s["price"] = x["price"]
            s["bid"], s["ask"], s["traded"] = x.get("bid"), x.get("ask"), x.get("traded", True)
            s["ex"] = x.get("ex") or s.get("ex")
            for k in ("open", "high", "low", "prev"):  # 這次沒給（0／空白）就沿用上一次的值
                if x.get(k):
                    s[k] = x[k]
                else:
                    s.setdefault(k, None)
            s["vwap"] = s["pv"] / s["cv"] if s["cv"] else x["price"]
            slot = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
            if s["bar_start"] != slot:  # 新的 5 分鐘：結算上一根
                if s["bar_start"] is not None:
                    s["bars"].append({"t": s["bar_start"], "open": s["bo"], "high": s["bh"], "low": s["bl"],
                                      "close": s["prev_price"], "vol": x["vol"] - s["bar_vol0"]})
                s["bar_start"], s["bar_vol0"] = slot, x["vol"]
                s["bo"] = s["bh"] = s["bl"] = x["price"]
                s["new_bar"] = True
            s["bh"], s["bl"] = max(s["bh"], x["price"]), min(s["bl"], x["price"])
            s["prev_price"] = x["price"]

    def backfill(self, bars_by_code: dict, now: datetime, ix_bars=None, ix_prev=None):
        """盤中重啟時，用今天已經走完的 5 分 K 補回 K 棒、均價（VWAP）和大盤走勢：
        不補的話重啟後均價、開盤 30 分低點、大盤狀態都從零算，訊號會跟回測對不起來。
        bars_by_code：{代號: DataFrame(open/high/low/close/volume，台北時間)}，volume 用股數。"""
        slot = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
        n = 0
        for c, df in bars_by_code.items():
            if df is None or df.empty or c in self.st:
                continue
            df = df[[ts.date() == now.date() for ts in df.index]]
            rows = [(ts, r) for ts, r in df.iterrows() if ts.replace(tzinfo=TPE) < slot]
            if not rows:
                continue
            lots = [float(r["volume"]) / 1000 for _, r in rows]
            pv = sum(float(r["close"]) * v for (_, r), v in zip(rows, lots))
            cv = sum(lots)
            self.st[c] = {"pv": pv, "cv": cv, "last_vol": None, "range": None, "name": c, "bar_start": None,
                          "bar_vol0": 0.0, "vwap": pv / cv if cv else float(rows[-1][1]["close"]),
                          "bars": [{"t": ts.replace(tzinfo=TPE), "open": float(r["open"]), "high": float(r["high"]),
                                    "low": float(r["low"]), "close": float(r["close"]), "vol": v}
                                   for (ts, r), v in zip(rows, lots)]}
            n += 1
        if ix_bars is not None and ix_prev:
            for ts, r in ix_bars.iterrows():
                if ts.date() == now.date() and ts.replace(tzinfo=TPE) < slot:
                    self.ix_series.setdefault((ts.hour, ts.minute), float(r["close"]) / ix_prev - 1)
        print(f"盤中重啟：補回 {n} 檔今天的 5 分 K、大盤 {len(self.ix_series)} 個點")

    def refresh_index(self, now: datetime):
        """大盤狀態只用「已經走完的 5 分鐘」收盤算，跟回測（Yahoo 5 分 K 收盤）同一套：
        原本用每分鐘的值，會比回測多看到 5 分 K 裡面的高低點，急殺判斷跟回測對不起來。"""
        slot = (now.hour, now.minute - now.minute % 5)

        def five(series):
            out = {}
            for (h, m), v in sorted(series.items()):
                k = (h, m - m % 5)
                if k < slot:
                    out[k] = v  # 每 5 分鐘留最後一筆 ≈ 那根 5 分 K 的收盤
            return index_states(out)[max(out)] if out else None

        tse = five(self.ix_series)
        if tse is not None:
            self.mret_tse = self.mret = tse
        otc = five(self.ix_series_otc)
        if otc is not None:
            self.mret_otc = otc

    def flip_alert(self, now: datetime, send):
        """大盤跌深翻紅提醒（12/16 V 轉那種盤）：加權指數 5 分 K 收盤曾跌 ≥FLIP_DIP，之後收回平盤以上，
        12:00 前一天只發一次，列出當下比大盤強 ≥FLIP_REL、站上均價、還沒漲停的前 5 檔。
        只是提醒、不是正式訊號：9 月以來 11 次翻紅有一半以上又翻黑（回測每筆約打平），不記進成績單。"""
        if self.flip_sent:
            return
        slot = (now.hour, now.minute - now.minute % 5)
        done = sorted((k, v) for k, v in
                      {(h, m - m % 5): v for (h, m), v in sorted(self.ix_series.items())}.items() if k < slot)
        if not done:
            return
        self.ix_low = min(self.ix_low, min(v for _, v in done))
        (lh, lm), last = done[-1]
        if (lh, lm) >= (12, 0) or self.ix_low > -FLIP_DIP or last <= 0:
            return
        self.flip_sent = True
        otc = self.mret_otc[0] if self.mret_otc is not None else None
        picks = []
        for c, s in self.st.items():
            px, prev, vw = s.get("price"), s.get("prev"), s.get("vwap")
            if not px or not prev or not vw or px <= vw or not s.get("traded", True):
                continue
            up = limit_prices(prev)[0]
            if px >= up - tick(up):  # 已經漲停（或差一檔）買不到，不列
                continue
            m = otc if s.get("ex") == "otc" and otc is not None else last
            rel = px / prev - 1 - m
            if rel >= FLIP_REL:
                picks.append((s.get("pv", 0.0), c, s, px, px / prev - 1, rel))
        picks.sort(key=lambda x: -x[0])  # 成交值大的優先（流動性）
        lines = [f"🔄 大盤翻紅提醒｜加權今天最低 {self.ix_low:+.2%} → 現在 {last:+.2%}（{lh:02d}:{lm:02d} 收盤）",
                 f"比大盤強 ≥{FLIP_REL:.0%}、站上均價、還沒漲停（成交值大的在前）："]
        for _, c, s, px, r, rel in picks[:5]:
            lines.append(f"  {c} {s.get('name', '')} {px:g}（{r:+.1%}，比大盤強 {rel:+.1%}）"
                         f"｜停損 {to_tick(px * (1 - FLIP_SL), False):g}／停利 {to_tick(px * (1 + FLIP_TP), True):g}")
        if not picks:
            lines.append("  （目前沒有符合的個股）")
        lines += ["⚠️ 只是提醒、不是正式訊號：9 月以來 11 次跌深翻紅，一半以上之後又翻黑，回測每筆約打平。",
                  "要做請小部位、照停損；大盤再跌回平盤下就出場。不記入成績單｜不構成投資建議"]
        send("\n".join(lines))

    def xok(self, strat, side):
        ext = self.enabled[strat].get("ext")
        if not ext_ok(ext, side, self.us, self.asia):
            return False
        bars = self._cur["bars"] if self._cur else []
        if not bars:
            return self.enabled[strat].get("kbar") is None
        b, pb = bars[-1], (bars[-2] if len(bars) > 1 else None)
        return kbar_ok(self.enabled[strat].get("kbar"), side, b["open"], b["high"], b["low"], b["close"],
                       pb["open"] if pb else None, pb["close"] if pb else None)

    def check(self, now: datetime, send):
        hm = (now.hour, now.minute)
        if hm >= LAST_ENTRY:
            return
        # 同一時間好幾檔都出訊號、名額不夠時，成交值大的優先（12/09 用 65 天資料比較：比照代號順序，
        # 順勢急殺空每筆 +0.55%→+0.63%、翻黑空 +0.42%→+0.47%）；回測的實盤上限也用同一個順序
        for c, s in sorted(self.st.items(), key=lambda x: -x[1].get("pv", 0.0)):
            if not s.get("new_bar") or not s["bars"] or not s.get("open") or not s.get("prev") \
                    or not s.get("high") or not s.get("low"):
                continue
            s["new_bar"] = False
            self._cur = s
            self.mret = self.mret_otc if s.get("ex") == "otc" and self.mret_otc is not None else self.mret_tse
            bar = s["bars"][-1]
            hm = (bar["t"].hour, bar["t"].minute)  # 用「訊號那根 K」的開始時間判斷時段，跟回測一致（原本用現在時間，早一根進場）
            name = f"{c} {s['name']}"
            # ---- ORB
            prm = self.enabled.get("ORB")
            if prm and ("ORB", c) not in self.done:
                end = (9, prm["range_min"])
                if s["range"] is None and hm >= end and s.get("started_before_range"):
                    s["range"] = (s["high"], s["low"], np.mean([b["vol"] for b in s["bars"]]) if s["bars"] else 0)
                if s["range"]:
                    rh, rl, av = s["range"]
                    if (rh - rl) / s["prev"] >= prm["min_width"]:
                        vol_ok = bar["vol"] >= prm["vol_mult"] * av
                        mid = (rh + rl) / 2
                        if bar["close"] > rh and vol_ok and mkt_ok(self.mret, 1, prm.get("mkt")) and self.xok("ORB", 1):
                            stop = mid if prm["stop"] == "mid" else rl
                            risk = s["price"] - stop
                            if risk > 0:
                                self.open("ORB", c, 1, s["price"], stop, s["price"] + prm["target_r"] * risk, send, name)
                        elif prm["side"] == "both" and bar["close"] < rl and vol_ok and s["price"] >= s["prev"] \
                                and mkt_ok(self.mret, -1, neg(prm.get("mkt"))) and short_ok(self.mret) \
                                and self.xok("ORB", -1):
                            stop = mid if prm["stop"] == "mid" else rh
                            risk = stop - s["price"]
                            if risk > 0:
                                self.open("ORB", c, -1, s["price"], stop, s["price"] - prm["target_r"] * risk, send, name)
            # ---- LEAD
            prm = self.enabled.get("LEAD")
            tag = self.tags.get(c)
            if prm and ("LEAD", c) not in self.done and tag in (("lead_hot",) if prm["need_hot"] else ("lead", "lead_hot")):
                if hm >= _hm(prm["start"]) and bar["close"] > s["vwap"] and bar["close"] >= s["high"] * 0.999 \
                        and mkt_ok(self.mret, 1, prm.get("mkt")) and self.xok("LEAD", 1):
                    stop = s["vwap"] * 0.99 if prm["exit"] == "vwap" else s["price"] * 0.97
                    self.open("LEAD", c, 1, s["price"], stop, None, send, name,
                              note="跌破 VWAP 出場" if prm["exit"] == "vwap" else "從高點回落 1.5% 出場")
            # ---- FADE／FADE2（紅盤空：現股當沖先賣；同一檔一天只空一次）
            for fk in ("FADE", "FADE_ALL", "FADE2"):
                self._fade(fk, c, s, bar, hm, tag, send, name)
            # ---- FADE3（順勢急殺空）
            prm = self.enabled.get("FADE3")
            if prm and not any((k, c) in self.done for k in ("FADE", "FADE_ALL", "FADE2", "FADE3", "FADE4")) \
                    and _hm(prm["start"]) <= hm <= _hm(prm.get("end") or "11:30") and s.get("prev"):
                bars = s.get("bars") or []
                early = [b["low"] for b in bars if (b["t"].hour, b["t"].minute) < (9, 30)]
                orl = min(early) if early and hm >= (9, 30) else None
                pbc = bars[-2]["close"] if len(bars) > 1 else bar["open"]
                if fade3_ok(prm, self.mret, s["price"] / s["prev"] - 1, bar["close"], pbc, s["vwap"], orl, s["prev"]) \
                        and (prm["below"] or s["price"] >= s["prev"]) and self.xok("FADE3", -1) \
                        and filt_ok(prm, s["price"] / s["prev"] - 1, s["open"] / s["prev"] - 1):
                    px = s["price"]
                    self.open("FADE3", c, -1, px, px * (1 + prm["sl"]), px * (1 - prm["tp"]), send, name,
                              note=f"大盤{'急殺' if prm['imkt'] == 'crash' else '翻黑'}｜比大盤弱、跌破"
                                   f"{'VWAP' if prm['brk'] == 'vwap' else '開盤30分低點'}｜現股當沖先賣")
            # ---- FADE4（開低走低順勢空）
            prm = self.enabled.get("FADE4")
            if prm and not any((k, c) in self.done for k in ("FADE", "FADE_ALL", "FADE2", "FADE3", "FADE4")) \
                    and _hm(prm["start"]) <= hm <= _hm(prm.get("end") or "11:30") and s.get("prev"):
                bars = s.get("bars") or []
                early = [b["low"] for b in bars if (b["t"].hour, b["t"].minute) < (9, 30)]
                orl = min(early) if early and hm >= (9, 30) else None
                pbc = bars[-2]["close"] if len(bars) > 1 else bar["open"]
                if fade3_ok(prm, self.mret, s["price"] / s["prev"] - 1, bar["close"], pbc, s["vwap"], orl, s["prev"]) \
                        and self.xok("FADE4", -1):
                    px = s["price"]
                    self.open("FADE4", c, -1, px, px * (1 + prm["sl"]), px * (1 - prm["tp"]), send, name,
                              note=f"大盤開低走低｜比大盤弱、跌破{'VWAP' if prm['brk'] == 'vwap' else '開盤30分低點'}"
                                   "｜現股當沖先賣")
            # ---- DIPBUY（大漲急殺買進）
            prm = self.enabled.get("DIPBUY")
            if prm and not any((k, c) in self.done for k in ("DIP", "DIPB", "DIPBUY")) and (9, 30) <= hm <= (12, 30) \
                    and s.get("prev"):
                bars = s.get("bars") or []
                pbh = bars[-2]["high"] if len(bars) > 1 else None
                if pbh is not None and dipbuy_ok(prm, self.mret, s["price"] / s["prev"] - 1, bar["close"], pbh, s["high"]) \
                        and self.xok("DIPBUY", 1):
                    px = s["price"]
                    self.open("DIPBUY", c, 1, px, px * (1 - prm["sl"]), px * (1 + prm["tp"]), send, name,
                              note="大漲盤急殺後，大盤開始回升｜強勢股拉回後突破前一根高點")
            # ---- DIP（紅盤拉回轉強做多）／DIPB（多頭日自動開啟的同一套規則，觀察中）
            for dk in ("DIP", "DIPB"):
                prm = self.enabled.get(dk)
                if not prm or any((k, c) in self.done for k in ("DIP", "DIPB")):
                    continue
                if s.get("open") and s["open"] >= s["prev"] * (1 + prm["gap"]):
                    if bar["close"] < s["vwap"]:
                        s["dipped"] = True
                    elif s.get("dipped") and _hm(prm["start"]) <= hm <= _hm(prm.get("end") or "13:00") and s["price"] > s["vwap"] \
                            and mkt_ok(self.mret, 1, prm["mkt"]) and self.xok(dk, 1):
                        up_px, _ = limit_prices(s["prev"])
                        if s["price"] < up_px * 0.985:
                            if prm["exit"] != "vwap":
                                tgt = dip_target(prm["exit"], s["price"], s["high"])
                                if tgt is not None:
                                    stp = s["price"] * (2 - tgt / s["price"]) if prm.get("sl") == "sym" else s["low"] * 0.998
                                    self.open(dk, c, 1, s["price"], stp, tgt, send, name,
                                              note=f"拉回後站回 VWAP｜停利＝{DIP_EXIT_NAME[prm['exit']]}")
                            else:
                                self.open(dk, c, 1, s["price"], max(s["low"] * 0.998, s["vwap"] * 0.985), None, send, name,
                                          note="拉回後站回 VWAP｜再跌破 VWAP 出場", vwap_exit=True)
            # ---- MOMO（強勢股順勢做多）
            prm = self.enabled.get("MOMO")
            if prm and ("MOMO", c) not in self.done and c in self.hot and hm >= _hm(prm["start"]) \
                    and mkt_ok(self.mret, 1, prm["mkt"]) and self.xok("MOMO", 1) and len(s["bars"]) >= 3:
                up_px, _ = limit_prices(s["prev"])
                avg_v = np.mean([b["vol"] for b in s["bars"][:-1]]) if len(s["bars"]) > 1 else 0
                if bar["close"] / s["prev"] - 1 >= prm["up"] and bar["close"] > s["vwap"] \
                        and bar["close"] >= s["high"] * 0.999 and bar["vol"] >= prm["vol_mult"] * avg_v \
                        and s["price"] < up_px * 0.985 and s["price"] > s["vwap"]:
                    stop = s["vwap"] * 0.99 if prm["exit"] == "vwap" else s["price"] * 0.97
                    self.open("MOMO", c, 1, s["price"], stop, None, send, name,
                              note=("跌破 VWAP 出場" if prm["exit"] == "vwap" else "從高點回落 1.5% 出場")
                              + (f"｜大盤 {self.mret[0]:+.2%}" if self.mret is not None else ""))

    def _fade(self, fk, c, s, bar, hm, tag, send, name):
        prm = self.enabled.get(fk)
        if not prm or any((k, c) in self.done for k in ("FADE", "FADE_ALL", "FADE2", "FADE3", "FADE4")):
            return
        if prm["only_weak"] and tag != "weak":
            return
        trig = s["prev"] * (1 + prm["gap"])
        hit = s["open"] >= trig if prm["trigger"] == "gap" else s["high"] >= trig
        below_open = bar["close"] < s["open"] if prm["trigger"] == "gap" else True
        if hit and hm >= _hm(prm["start"]) and below_open and bar["close"] < s["vwap"] \
                and s["price"] < s["vwap"] and (prm["trigger"] != "gap" or s["price"] < s["open"]) \
                and s["price"] >= s["prev"] and mkt_ok(self.mret, -1, prm.get("mkt")) and short_ok(self.mret) \
                and maxr_ok(prm, self.mret) \
                and self.xok(fk, -1):
            stop = s["high"] * 1.002
            target = s["prev"] if prm["target"] == "prevclose" else s["price"] - 2 * (stop - s["price"])
            note = "紅盤現股當沖先賣｜" + {"FADE": "大盤翻黑", "FADE_ALL": "大盤翻黑（不限族群備援）"}.get(fk, "大盤紅盤急殺")
            self.open(fk, c, -1, s["price"], stop, target, send, name, note=note)

    def open(self, strat, c, side, price, stop, target, send, name, note="", vwap_exit=None):
        s = self.st[c]
        if not s.get("traded", True):  # 這一刻沒成交：進場價用實際成交得到的那一邊（空單看買價、多單看賣價）
            adj = s.get("bid") if side == -1 else s.get("ask")
            if adj and price:
                k = adj / price
                price, stop = adj, stop * k
                target = target * k if target else target
        if side == 1 and strat != "DIPBUY" and not long_ok(self.mret):
            print(f"略過 {name}：大盤翻黑／急殺，不做多")
            return
        r_now = self.mret[0] if isinstance(self.mret, tuple) and self.mret else None
        if BIAS == "long" and side == -1 and not (r_now is not None and r_now < 0):
            print(f"略過 {name}：今日偏多，大盤沒翻黑不放空")
            return
        if BIAS == "short" and side == 1 and not (r_now is not None and r_now > 0):
            print(f"略過 {name}：今日偏空，大盤沒翻紅不做多")
            return
        if side == -1 and S.is_financial(c):
            print(f"略過 {name}：空方避開金融股")
            self.done.add((strat, c))
            return
        if sum(1 for k in self.pos if k[0] == strat) >= MAX_OPEN:
            print(f"略過 {name}：{NAMES.get(strat, strat)} 已同時持有 {MAX_OPEN} 檔")
            return
        if sum(1 for k in self.opened if k[0] == strat) >= MAX_PER_DAY:
            print(f"略過 {name}：{NAMES.get(strat, strat)} 今天已經做 {MAX_PER_DAY} 筆")
            return
        up, dn = limit_prices(s["prev"])
        seen_hi = max([s.get("high") or 0, s.get("bh") or 0] + [b["high"] for b in s.get("bars", [])])
        if side == -1 and (price >= up - tick(up) or seen_hi >= up - tick(up)):  # 跟回測一樣：碰到漲停前一檔就算
            print(f"略過 {name}：今天碰過漲停，不放空")
            self.done.add((strat, c))
            return
        if side == 1 and price >= up - tick(up):
            print(f"略過 {name}：漲停/貼近漲停，不追")
            return
        stop = cap_stop(price, stop, side, strat)
        stop = min(stop, short_cap(s["prev"])) if side == -1 else max(stop, dn)
        stop, target = fit_levels(s["prev"], side, stop, target)
        if target is not None and ((side == 1 and target <= price) or (side == -1 and target >= price)):
            target = None  # 停利價已經不在獲利方向（例如貼近漲停），改成只用停損＋13:15 平倉
        if abs(stop / price - 1) < MIN_STOP:
            print(f"略過 {name}：停損距離太近（{abs(stop / price - 1):.2%}）")
            return
        self.done.add((strat, c))
        self.opened.add((strat, c))  # 真的有進場的才算一天 5 筆的額度（略過的不算）
        self.pos[(strat, c)] = {"side": side, "entry": price, "stop": stop, "target": target, "peak": price,
                                "t_in": datetime.now(TPE).strftime("%H:%M"),
                                "name": name, "trail": strat in ("LEAD", "MOMO") and self.enabled[strat]["exit"] != "vwap",
                                "vwap_exit": vwap_exit if vwap_exit is not None else
                                (strat in ("LEAD", "MOMO") and self.enabled[strat]["exit"] == "vwap"),
                                "mexit": (self.enabled.get(strat) or {}).get("mexit") if side == 1 else None,
                                "protect": (self.enabled.get(strat) or {}).get("protect") if side == 1 else None,
                                "ex": s.get("ex")}
        arrow = "🟥 做多" if side == 1 else "🟩 放空"
        size = SIZE.get(strat, BASE_SIZE)
        careful = side == 1 and BIAS != "long" and ((self.nq is not None and self.nq <= NQ_BEAR) or BIAS == "short")
        if careful:
            size = size // 2
        obs = is_obs(NAMES.get(strat, ""))
        msg = [f"{'👀 觀察訊號' if obs else '⚡ 當沖訊號'}｜{NAMES[strat]}", f"{arrow} {name} @ {price:.2f}",
               f"停損 {stop:.2f}｜進場後馬上掛觸價{'買進' if side == -1 else '賣出'}單（{'≥' if side == -1 else '≤'}{stop:.2f}），急拉急殺時比等通知少賠"]
        if target:
            msg.append(f"停利 {target:.2f}")
        if note:
            msg.append(note)
        if self.pos[(strat, c)]["protect"]:
            msg.append(protect_text(self.pos[(strat, c)]["protect"]))
        if self.pos[(strat, c)]["mexit"]:
            msg.append(f"{'櫃買' if s.get('ex') == 'otc' else '加權'}指數從進場後高點回落 {self.pos[(strat, c)]['mexit']:.1%} 就先出場")
        if careful:
            msg.append(f"⚠️ 美股期貨偏弱（那指期 {self.nq:+.2%}）：保守操作，部位減半")
        msg.append(f"建議部位約 {size / 1e4:g} 萬（停損最多虧約 {size * abs(stop / price - 1):,.0f} 元）")
        if obs:
            msg.append(f"👀 多頭日自動開啟、觀察中：不計入當沖成績；累積 {OBS_N} 筆後自動決定轉正式或關閉")
        msg.append("13:15 前一律平倉｜僅為規則訊號，不構成投資建議")
        send("\n".join(msg))

    def save(self, status_sent: bool):
        data = {"date": datetime.now(TPE).strftime("%Y%m%d"), "status_sent": status_sent, "swing_sent": self.swing_sent, "flip_sent": self.flip_sent,
                "done": ["|".join(k) for k in self.done], "opened": ["|".join(k) for k in self.opened],
                "pos": {"|".join(k): v for k, v in self.pos.items()},
                # 每檔今天的 K 棒和均價也存起來：盤中重啟時原樣接回，訊號才跟沒重啟時一樣
                "st": {c: {"pv": x["pv"], "cv": x["cv"], "last_vol": x.get("last_vol"),
                           # 還沒走完的那根 K 也存：重啟後接著算，不會少一根
                           "cur": ([x["bar_start"].isoformat(), x["bo"], x["bh"], x["bl"], x["prev_price"], x["bar_vol0"]]
                                   if x.get("bar_start") is not None and "bo" in x else None),
                           "bars": [[b["t"].isoformat(), b["open"], b["high"], b["low"], b["close"], b.get("vol", 0)]
                                    for b in x.get("bars", [])]}
                       for c, x in self.st.items() if x.get("bars") or x.get("bar_start") is not None},
                "ix": [[h, m, v] for (h, m), v in self.ix_series.items()],
                "ix_otc": [[h, m, v] for (h, m), v in self.ix_series_otc.items()]}
        STATE_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def restore(self) -> bool:
        """回傳今天是否已發過開盤狀態。"""
        try:
            d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return False
        if d.get("date") != datetime.now(TPE).strftime("%Y%m%d"):
            return False
        self.swing_sent = bool(d.get("swing_sent"))
        self.flip_sent = bool(d.get("flip_sent"))
        self.done = {tuple(k.split("|")) for k in d.get("done", [])}
        self.opened = {tuple(k.split("|")) for k in d.get("opened", d.get("done", []))}
        self.pos = {tuple(k.split("|")): v for k, v in d.get("pos", {}).items()}
        self.ix_series.update({(h, m): v for h, m, v in d.get("ix", [])})  # 大盤今天的走勢也接回
        self.ix_series_otc.update({(h, m): v for h, m, v in d.get("ix_otc", [])})
        for c, x in (d.get("st") or {}).items():
            try:
                bars = [{"t": datetime.fromisoformat(b[0]), "open": b[1], "high": b[2], "low": b[3], "close": b[4],
                         "vol": b[5]} for b in x.get("bars", [])]
                st = {"pv": x["pv"], "cv": x["cv"], "last_vol": x.get("last_vol"), "range": None, "name": c,
                      "bar_start": None, "bar_vol0": 0.0, "bars": bars,
                      "vwap": x["pv"] / x["cv"] if x["cv"] else (bars[-1]["close"] if bars else None)}
                cur = x.get("cur")
                if cur:
                    st.update(bar_start=datetime.fromisoformat(cur[0]), bo=cur[1], bh=cur[2], bl=cur[3],
                              prev_price=cur[4], bar_vol0=cur[5])
                self.st[c] = st
            except Exception as e:  # noqa: BLE001
                print("接回 K 棒失敗：", c, e)
        print(f"接續今天狀態：已出過 {len(self.done)} 個訊號，持倉 {len(self.pos)} 筆")
        return bool(d.get("status_sent"))

    def manage(self, now: datetime, send):
        closing = (now.hour, now.minute) >= EXIT_HHMM
        for key, p in list(self.pos.items()):
            s = self.st.get(key[1])
            if not s:
                continue
            px, side = s.get("price"), p["side"]  # 重啟後還沒收到這檔的報價時沒有 price（12/15 模擬抓到會當掉）
            if not px and closing and s.get("bars"):
                px = s["bars"][-1]["close"]  # 收盤前還是沒報價：用最後一根 K 的收盤平倉，不留倉
            if not s.get("traded", True):  # 這一刻沒成交：出場價用實際買得到／賣得到的那一邊（空單回補看賣價、多單賣出看買價）
                px = (s.get("ask") if side == -1 else s.get("bid")) or px
            if not px or px <= 0 or abs(px / p["entry"] - 1) > 0.25:  # 報價異常（0 或離譜跳動）就跳過這一輪
                continue
            p["peak"] = max(p["peak"], px) if side == 1 else min(p["peak"], px)
            why = None
            if closing:
                why = "13:15 收盤前平倉"
            elif (side == 1 and px <= p["stop"]) or (side == -1 and px >= p["stop"]):
                why = "獲利保護出場" if p.get("moved") else "停損"
            elif p["target"] and ((side == 1 and px >= p["target"]) or (side == -1 and px <= p["target"])):
                why = "停利"
            elif p.get("vwap_exit") and px < s["vwap"]:
                why = "跌破 VWAP"
            elif p["trail"] and px <= p["peak"] * 0.985:
                why = "高點回落 1.5%"
            if not why and p.get("mexit"):
                m = self.mret_otc if p.get("ex") == "otc" and self.mret_otc is not None else self.mret_tse
                if m:
                    p["ipk"] = m[0] if p.get("ipk") is None else max(p["ipk"], m[0])
                    if m[0] - p["ipk"] <= -p["mexit"]:
                        why = f"{'櫃買' if p.get('ex') == 'otc' else '加權'}指數從進場後高點回落 {p['mexit']:.1%}"
            if not why and p.get("protect") and side == 1 and p["peak"] >= p["entry"] * (1 + PROTECT_AT):
                new = to_tick(protect_stop(p["protect"], p["entry"], p["peak"]), 1)
                if new > p["stop"]:
                    if not p.get("moved"):
                        send(f"🔒 獲利保護啟動｜{p['name']}\n已賺 {p['peak'] / p['entry'] - 1:+.1%}，停損上移到 {new:g}"
                             f"（{protect_text(p['protect'])}）")
                    p["stop"], p["moved"] = new, True
            if why:
                ret = (px / p["entry"] - 1) if side == 1 else (1 - px / p["entry"])  # 空單賺賠以進場金額計
                send(f"{'✅' if ret - COST > 0 else '⛔'} 當沖出場{'（觀察）' if is_obs(NAMES.get(key[0], '')) else ''}｜{why}\n{p['name']} {p['entry']:.2f} → {px:.2f}"
                     f"\n約 {ret:+.2%}（扣成本 {ret - COST:+.2%}）")
                code, _, nm = p["name"].partition(" ")
                try:
                    journal_append({"日期": now.strftime("%Y-%m-%d"), "策略": NAMES.get(key[0], key[0]), "代號": code,
                                    "名稱": nm, "方向": "多" if side == 1 else "空", "進場時間": p.get("t_in", ""),
                                    "進場價": round(p["entry"], 2), "出場時間": now.strftime("%H:%M"), "出場價": round(px, 2),
                                    "報酬": round(ret, 5), "扣成本報酬": round(ret - COST, 5), "原因": why})
                except Exception as e:  # noqa: BLE001
                    print("寫入當沖紀錄失敗：", e)
                del self.pos[key]


def dt_summary(send):
    """13:15 平倉後直接發今天的當沖小結（不靠盤後讀 GitHub 上的紀錄，存檔失敗也不會漏）。"""
    import csv
    today = datetime.now(TPE).strftime("%Y-%m-%d")
    rows = []
    if JOURNAL.exists():
        with JOURNAL.open(encoding="utf-8") as f:
            rows = [r for r in csv.DictReader(f) if r.get("日期") == today]
    if not rows:
        send("📋 今日當沖小結：今天沒有當沖交易")
        return
    size = lambda r: SIZE.get(next((k for k, v in NAMES.items() if v == r["策略"]), ""), BASE_SIZE)  # noqa: E731
    lines = [f"📋 今日當沖小結 {today[5:].replace('-', '/')}"]
    obs_rows = [r for r in rows if is_obs(r["策略"])]
    rows = [r for r in rows if not is_obs(r["策略"])]
    for r in obs_rows:
        lines.append(f"👀 {r['策略']}｜{r['方向']} {r['代號']} {r['名稱']} {r['進場價']}→{r['出場價']}"
                     f"（{r['進場時間']}–{r['出場時間']}）{float(r['扣成本報酬']):+.2%}｜{r['原因']}（不計成績）")
    if not rows:
        lines.append("正式訊號：今天沒有當沖交易")
        send("\n".join(lines))
        return
    rets = [float(r["扣成本報酬"]) for r in rows]
    for r in rows:
        lines.append(f"{'✅' if float(r['扣成本報酬']) > 0 else '⛔'} {r['策略']}｜{r['方向']} {r['代號']} {r['名稱']}"
                     f" {r['進場價']}→{r['出場價']}（{r['進場時間']}–{r['出場時間']}）{float(r['扣成本報酬']):+.2%}｜{r['原因']}")
    win = sum(x > 0 for x in rets) / len(rets)
    pnl = sum(float(r["扣成本報酬"]) * size(r) for r in rows)
    lines.append(f"合計 {len(rets)} 筆｜勝率 {win:.0%}｜每筆 {np.mean(rets):+.2%}｜照建議部位試算 {pnl:+,.0f} 元")
    send("\n".join(lines))


SWING_AT, SWING_UNTIL = (8, 50), (9, 30)  # 波段多方開盤前提醒：08:50 發，09:30 以後才啟動就不發了


def swing_morning_msg() -> str:
    """昨天收盤的波段做多訊號（今天開盤進場）＋今天開盤要出場的部位，開盤前再提醒一次。"""
    import re
    import paper
    S.load_best_params()
    book = paper._load_book()
    names = {}
    try:
        for line in (S.ROOT / "sectors.yaml").read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*-\s*(\w+)\s*#\s*(.+)", line)
            if m:
                names[m.group(1)] = m.group(2).strip()
    except Exception:  # noqa: BLE001
        pass
    held = {x.get("sector") for x in book.get("open", [])}
    longs = [x for x in book.get("pending", []) if x.get("mode") in S.LONG_MODES
             and x.get("sector") not in held]  # 同族群已經持有，開盤不會再買，不提醒
    exits = [x for x in book.get("open", []) if x.get("exit_why") and x.get("mode") in S.LONG_MODES]
    codes = sorted({c for x in longs for c in x.get("long", [])} | {c for x in exits for c in x.get("long", {})})
    q = {}
    if codes:
        try:
            q = mis_quotes(codes)
        except Exception as e:  # noqa: BLE001
            print("開盤前報價抓取失敗：", e)
    nm = lambda c: f"{c} {names.get(c) or (q.get(c) or {}).get('name', '')}".strip()  # noqa: E731
    last = book.get("last")
    lines = [f"🧭 波段多方｜開盤前提醒（{last[5:].replace('-', '/') if last else '?'} 收盤訊號，今天開盤進場）"]
    if last and last < str(max((d for d in [datetime.now(TPE).date() - timedelta(days=k) for k in range(1, 8)]
                                if S.is_trading_day(datetime.combine(d, datetime.min.time(), TPE))), default=last)):
        lines.append("⚠️ 前一個交易日的波段掃描沒有更新，以下可能不是最新訊號")
    if not longs:
        lines.append("今天沒有波段做多訊號")
    for x in longs:
        mode = "🚀 族群做多" if x["mode"] == "多頭" else "🔁 強勢股拉回"
        lines.append(f"{mode}｜{x['sector']}")
        for c in x.get("long", []):
            prev = (q.get(c) or {}).get("prev")
            up = limit_prices(prev)[0] if prev else None
            stop = f"停損約 {to_tick(prev * (1 - x['stop']), True):g}（-{x['stop']:.1%}，實際以開盤成交價算）" if prev \
                else f"停損 -{x['stop']:.1%}（以開盤成交價算）"
            if x["mode"] == "多頭":
                tail = f"或跌破{S.PARAMS['LONG_EXIT_MA'][2:]}日線出場"
            else:
                pe = S.PARAMS.get("PULL_EXIT", "high")
                tail = ((f"回到前高 {to_tick(x['target'], False):g} 停利，" if x.get("target") else "") + "跌破月線出場"
                        if pe == "high" else f"跌破{pe[2:]}日線出場")
            size = (x.get("size") or {}).get("long", {}).get(c)
            lines.append(f"  多 {nm(c)}" + (f"｜昨收 {prev:g}" if prev else "")
                         + (f"｜部位約總資金 {size:.0%}" if size else ""))
            lines.append(f"  {stop}｜{tail}")
            if up:
                lines.append(f"  開盤漲停（{up:g}）買不到就不追")
    if exits:
        lines += ["", "📤 今天開盤要出場"]
        for x in exits:
            for c in x.get("long", {}):
                lines.append(f"  賣 {nm(c)}｜原因：{x['exit_why']}")
    lines.append("僅為策略規則的機械式篩選，不構成投資建議")
    return "\n".join(lines)


def swing_morning(bot, status_sent: bool, wait: bool = False):
    """08:50 發一次（重啟不重發）。wait=True：還沒到 08:50 就等。"""
    if bot.swing_sent:
        return
    now = datetime.now(TPE)
    if (now.hour, now.minute) >= SWING_UNTIL:
        return
    if (now.hour, now.minute) < SWING_AT:
        if not wait:
            return
        target = now.replace(hour=SWING_AT[0], minute=SWING_AT[1], second=0, microsecond=0)
        time.sleep(max(0.0, (target - now).total_seconds()))
    try:
        S.send_telegram(swing_morning_msg())
    except Exception as e:  # noqa: BLE001
        print("波段開盤前提醒失敗：", repr(e))
    try:
        if BIAS == "long":
            S.send_telegram("📈 今日偏多模式\n・做多照常、部位不減碼（就算美股期貨是黑的）\n"
                            "・空單只在大盤翻黑（跌破昨收）時才做\n・要改回自動：把 bias.txt 改成 auto")
        else:
            msg = short_morning_msg()
            if msg:
                if BIAS == "short":
                    msg += "\n\n📉 今日偏空模式：做多只在大盤翻紅時才做、部位減半"
                S.send_telegram(msg)
    except Exception as e:  # noqa: BLE001
        print("今日空方觀察失敗：", repr(e))
    bot.swing_sent = True
    bot.save(status_sent)


def live():
    if not S.is_trading_day(datetime.now(TPE)):
        print("今天休市，不執行")
        return
    bot0 = Live({}, {})
    status_sent = bot0.restore()  # 今天是否已發過開盤狀態（重啟不重發）

    def status(text):
        nonlocal status_sent
        if not status_sent:
            S.send_telegram(text)
            status_sent = True
            bot0.save(True)

    import overnight as ON
    import rebound as RB
    on_p = ON.load_params()                       # 隔日沖：今天 13:20 要不要挑股
    on_book = ON._load_book()                     # 隔日沖：昨天買的，今天要賣
    on_pending = ON.pending_codes(datetime.now(TPE).date())  # 昨天買的＋鎖漲停續抱的
    enabled = {}
    if PARAMS_FILE.exists():
        enabled = {k: v["params"] for k, v in json.loads(PARAMS_FILE.read_text(encoding="utf-8")).get("strategies", {}).items()}
    regime_line = None
    try:  # 多頭日自動開啟觀察中的做多策略（不用手動設 bias.txt）
        bull, ixc, ma20 = bull_regime(datetime.now(TPE).date())
        if bull is None:
            regime_line = "📊 多空判斷：抓不到加權日線，今天不開多頭日策略"
        else:
            regime_line = (f"📊 多空判斷：昨天加權 {ixc:,.0f} {'站上' if bull else '在'}月線 {ma20:,.0f}"
                           f"{'' if bull else ' 之下'} → {'多頭日' if bull else '非多頭日'}")
            for k, prm in OBS.items():
                stt, n, m = obs_status(k)
                if stt == "off":
                    regime_line += f"\n・{OBS_BASE_NAME[k]}：觀察 {n} 筆每筆 {m:+.2%}，沒過門檻已自動關閉"
                    continue
                if stt == "live":
                    NAMES[k] = OBS_BASE_NAME[k]
                if bull:
                    enabled[k] = prm
                    regime_line += (f"\n・自動開啟 {NAMES[k]}" + (f"（觀察中 {n}/{OBS_N} 筆，每筆 {m:+.2%}）" if stt == "obs" else "（已轉正式）"))
    except Exception as e:  # noqa: BLE001
        print("多空判斷失敗（照常盯盤）：", repr(e))
    rb_held = []
    try:
        rb_held = RB.held_codes()                 # 超跌搶反彈：持有中的（盯停損、第 5 天賣）
    except Exception as e:  # noqa: BLE001
        print("讀取搶反彈持有失敗：", repr(e))
    # 超跌搶反彈每天 13:20 都要挑股，所以就算沒有當沖策略也跑完整天
    sectors = S.load_sectors()
    S.load_best_params()
    hot = set()
    try:
        hot = set(top_value_codes(TOP_N))
    except Exception as e:  # noqa: BLE001
        print("成交值排行抓取失敗：", e)
    codes = sorted((({c for cs in sectors.values() for c in cs} | hot | watch_codes() | weak_codes()) if enabled else set())
                   | set(on_pending) | set(rb_held))
    print(f"盯盤 {len(codes)} 檔（成交值前 {TOP_N} 大 {len(hot)} 檔）")
    ctx, _ = daily_context(sectors)
    today = datetime.now(TPE).date()
    prev = max((d for d in ctx if d < today), default=None)
    tags = ctx.get(prev, {})
    print(f"啟用：{list(enabled)}；前一交易日 {prev}：起漲龍頭 {[c for c, t in tags.items() if t.startswith('lead')]}，"
          f"起跌族群個股 {len([1 for t in tags.values() if t == 'weak'])} 檔")
    bot = Live(enabled, tags)
    bot.hot = hot
    bot.us = fetch_us("^SOX").get(today)
    bot.asia, each = global_now()
    bot.nq = each.get("NQ=F")
    asia_at = time.time()
    bot.restore()
    t0 = datetime.now(TPE)
    if (9, 5) <= (t0.hour, t0.minute) < EXIT_HHMM and enabled:  # 盤中才啟動（重啟）：補回今天已經走完的 K 棒
        try:
            ix_raw = _yahoo_today(["^TWII"]).get("^TWII")
            ix_prev = None
            if ix_raw is not None and not ix_raw.empty:
                before = ix_raw[[ts.date() < t0.date() for ts in ix_raw.index]]
                ix_prev = float(before["close"].iloc[-1]) if len(before) else None
            bot.backfill(_yahoo_today(codes), t0, ix_raw, ix_prev)
        except Exception as e:  # noqa: BLE001
            print("盤中重啟補 K 棒失敗（照常盯盤）：", repr(e))
    status("\n".join(["⚡ 今日當沖啟用（09:00–13:15 盯盤）：" if enabled else "⚡ 今日當沖：沒有策略過關"]
                      + [f"・{NAMES[k]}：{label(k, v)}" for k, v in enabled.items()]
                      + ([f"🌙 隔日沖：13:20 發候選｜{ON.label(on_p)}"] if on_p else [])
                      + ([f"🌙 昨天隔日沖 {len(on_pending)} 檔，今天{ON.EXIT_TXT.get((on_book.get('params') or {}).get('exit', 'open'), '').replace('隔天', '')}（開盤鎖漲停就續抱）"]
                         if on_pending else [])
                      + [f"🔻 超跌搶反彈：13:20 發候選" + (f"｜持有 {len(rb_held)} 檔（{'、'.join(rb_held)}），盯 −{RB.STOP:.0%} 停損、滿 {RB.HOLD} 天 13:20 賣" if rb_held else "")]
                      + [f"🌏 費半昨晚 {bot.us:+.2%}" if bot.us is not None else "🌏 費半：抓不到",
                         "🌏 目前 " + ("｜".join(f"{GLOBAL_LIVE[k]} {v:+.2%}" for k, v in each.items()) or "抓不到"),
                         "🇺🇸 美股期貨（那指期）黑的時候：做多照發，但建議部位減半（保守）",
                         f"停損最多 {MAX_STOP:.0%}（拉回做多 {stop_cap('DIP'):.1%}）｜漲停或碰過漲停的股票不放空｜大盤紅盤又在創高時不放空（可做多）｜空單停損最高：今天漲幅 +{SHORT_STOP_MAX:.0%}",
                         "訊號出現才會通知，沒訊號代表條件沒到"]
                      + ([regime_line] if regime_line else [])))
    bot.save(status_sent)
    sent = lambda text: S.send_telegram(text)  # noqa: E731  發給所有訂閱者

    while True:
        now = datetime.now(TPE)
        if not bot.swing_sent and (now.hour, now.minute) >= SWING_AT:
            swing_morning(bot, status_sent)
        if (now.hour, now.minute) < (9, 0):
            time.sleep(20)
            continue
        try:
            if time.time() - asia_at > 60:  # 國際盤每分鐘更新
                a, each_now = global_now()
                bot.asia = a if a is not None else bot.asia
                bot.nq = each_now.get("NQ=F", bot.nq)
                asia_at = time.time()
            q = mis_quotes(codes + ["t00", "o00"])
            ix = q.pop("t00", None)  # 加權指數
            ox = q.pop("o00", None)  # 櫃買指數
            if ix and ix.get("price") and ix.get("prev"):
                bot.ix_series[(now.hour, now.minute)] = ix["price"] / ix["prev"] - 1  # 每分鐘留最後一筆
            if ox and ox.get("price") and ox.get("prev"):
                bot.ix_series_otc[(now.hour, now.minute)] = ox["price"] / ox["prev"] - 1
            bot.refresh_index(now)
            if q and next(iter(q.values())).get("date") not in (None, today.strftime("%Y%m%d")):
                print("即時報價不是今天的（休市？），結束")
                S.send_telegram("⚡ 今天盤中沒有即時報價（臨時休市／颱風假？），當沖停止盯盤", only_owner=True)
                return
            for c in q:  # 開盤區間結束前就在跑的，ORB 才算得到區間
                st = bot.st.get(c)
                if st is None and "ORB" in enabled and (now.hour, now.minute) < (9, enabled["ORB"]["range_min"]):
                    bot.st.setdefault(c, {"pv": 0.0, "cv": 0.0, "last_vol": None, "bars": [], "bar_start": None,
                                          "bar_vol0": q[c]["vol"], "range": None, "name": q[c]["name"]})["started_before_range"] = True
            try:  # 單次出錯不要讓整天的盯盤停掉：記下來、通知一次，下一輪照跑
                bot.update(q, now)
                if enabled:
                    bot.check(now, sent)
                bot.flip_alert(now, sent)
                bot.manage(now, sent)
                bot.save(status_sent)
            except Exception as e:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                if not getattr(bot, "_err_sent", False):
                    S.send_telegram(f"⚠️ 當沖盯盤出錯（系統會繼續跑）：{e!r}", only_owner=True)
                    bot._err_sent = True
            if on_pending and (now.hour, now.minute) >= (9, 1):  # 隔日沖：昨天買的今天賣
                final = (now.hour, now.minute) >= EXIT_HHMM
                if ON.live_exit({c: q[c] for c in on_pending if c in q}, now, sent, final=final):
                    on_pending = []
            if rb_held and (now.hour, now.minute) >= (9, 1):  # 超跌搶反彈：盯停損
                try:
                    RB.live_manage({c: q[c] for c in rb_held if c in q}, now, sent)
                    rb_held = RB.held_codes()
                except Exception as e:  # noqa: BLE001
                    print("搶反彈盯盤失敗：", repr(e))
        except Exception as e:  # noqa: BLE001  單次出錯不中斷整天
            print("loop error:", repr(e))
        if (now.hour, now.minute) >= EXIT_HHMM and not on_pending:
            try:
                dt_summary(sent)
            except Exception as e:  # noqa: BLE001
                print("當沖小結失敗：", repr(e))
            while (datetime.now(TPE).hour, datetime.now(TPE).minute) < (13, 20):  # 隔日沖、搶反彈都等到 13:20
                time.sleep(20)
            if on_p:
                try:
                    ON.live_pick(mis_quotes, bot.mret_tse, sent, bot.mret_otc)
                except Exception as e:  # noqa: BLE001
                    print("隔日沖挑股失敗：", repr(e))
            try:  # 超跌搶反彈：先處理滿 5 天的賣出，再挑今天的候選
                held = RB.held_codes()
                if held:
                    RB.live_manage(mis_quotes(held), datetime.now(TPE), sent)
                RB.live_pick(mis_quotes, sent)
            except Exception as e:  # noqa: BLE001
                print("搶反彈挑股失敗：", repr(e))
            print("收工")
            return
        time.sleep(10)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "optimize"
    if cmd == "replay":
        replay(sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else None)
    else:
        {"optimize": optimize, "live": live, "collect": collect}[cmd]()
