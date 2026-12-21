"""隔日沖策略：收盤前買進當天最強的股票，隔天早上賣出。

選股（當天 13:20 判斷，13:20–13:25 盤中買進；紀錄用 13:20 的價格）：
  - 今天漲幅 ≥ up（4%／6%／8%）
  - 收在高檔：離當日高點不超過整根 K 棒的 near（10%／25%）
  - 量能放大：今天成交量 ≥ 前 5 日均量 × vol（1.5／2 倍）
  - 流動性：當天成交值前 150 大（股票池＝最近成交值前 300 大）
  - 漲停鎖死的要不要買（limit：exclude 不買，因為收盤常排不到；include 照買）
  - 大盤（mkt：None 不看；"up" 加權指數今天收紅才做）
出場（exit）：隔天開盤賣（open）或隔天收盤賣（close）
成本：買賣手續費 0.1425% × 折扣 × 2 ＋ 證交稅 0.3%（不是當沖，稅率 0.3%）
每天最多買 MAX_PER_DAY 檔（成交值大的優先）

  python overnight.py optimize   # 回測篩選，寫 overnight_params.json，發報告
"""
from __future__ import annotations

import itertools
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

import sector_strategy as S

TPE = timezone(timedelta(hours=8))
PARAMS_FILE = S.ROOT / "overnight_params.json"
BOOK = S.ROOT / "journal" / "overnight_book.json"
JOURNAL = S.ROOT / "journal" / "overnight.csv"
FEE = 0.001425 * float(os.environ.get("FEE_DISCOUNT", "0.2"))
COST = 2 * FEE + 0.003
MAX_PER_DAY = int(os.environ.get("ON_MAX_PER_DAY", "5"))
POOL_N = int(os.environ.get("ON_POOL", "300"))
GRID = {"up": [0.04, 0.06, 0.08], "near": [0.10, 0.25], "vol": [1.5, 2.0, 2.8],
        "limit": os.environ.get("ON_LIMIT", "exclude").split(","), "mkt": [None, "up"],
        # tpsl：隔天盤中賺 2% 停利、賠 5% 停損，都沒碰到收盤前賣（參考 12/10 網路上 XQ 隔日沖的出場）
        "exit": ["open", "close", "tpsl"],
        # minv：當天成交量至少幾張（太冷門的隔天不好賣）
        "minv": [None, 3000]}
TP, SL = 0.02, 0.05
# 不管哪種出場：隔天開盤一字鎖漲停就不賣，等漲停打開才賣；整天鎖死就留到再隔天（最多 5 天）
# 漲停鎖死的股票收盤幾乎排不到，回測假設買得到會高估成績，所以預設不買（ON_LIMIT=exclude,include 可以兩種都測）


def label(p: dict) -> str:
    return (f"漲≥{p['up']:.0%}｜收在高檔（離高點≤{p['near']:.0%}）｜量≥{p['vol']}倍"
            f"｜{'漲停鎖死不買' if p['limit'] == 'exclude' else '漲停也買'}"
            f"｜{'所屬大盤收紅才做' if p['mkt'] == 'up' else '不看大盤'}"
            + (f"｜當天量≥{p['minv']:,}張" if p.get("minv") else "")
            + f"｜{EXIT_TXT.get(p['exit'], p['exit'])}｜隔天鎖漲停續抱、打開才賣")


EXIT_TXT = {"open": "隔天開盤賣", "close": "隔天收盤賣", "tpsl": f"隔天盤中賺{TP:.0%}停利／賠{SL:.0%}停損、都沒到收盤前賣"}


def features(hist: dict) -> dict:
    """把每檔日線排成表：漲幅、離高點、量比、成交值排名、是否鎖漲停、隔天開／收。"""
    f = {k: pd.DataFrame({c: df[k] for c, df in hist.items()}) for k in ("open", "high", "low", "close", "volume")}
    prev = f["close"].shift(1)
    rng = (f["high"] - f["low"]).replace(0, np.nan)
    out = {
        "ret": f["close"] / prev - 1,
        "near": ((f["high"] - f["close"]) / rng).fillna(0),
        "vr": f["volume"] / f["volume"].rolling(5).mean().shift(1),
        "value": f["close"] * f["volume"],
        "locked": (f["close"] >= prev * 1.095) & (f["close"] >= f["high"]),
        "close": f["close"],
        "next_open": f["open"].shift(-1),
        "next_close": f["close"].shift(-1),
        "o": f["open"], "h": f["high"], "l": f["low"], "volume": f["volume"],
    }
    out["vrank"] = out["value"].rank(axis=1, ascending=False)
    return out


def picks_for_day(F: dict, i: int, p: dict, index_up: dict, otc_codes: set | None = None) -> list[tuple[str, float]]:
    """第 i 天符合條件的股票（依成交值排序，最多 MAX_PER_DAY 檔）。回傳 [(代號, 成交值)]。
    index_up：{"tse": {日期: 加權收紅}, "otc": {日期: 櫃買收紅}}；上櫃股票看櫃買、上市看加權。"""
    d = F["ret"].index[i].date()
    row = lambda k: F[k].iloc[i]  # noqa: E731
    ok = (row("ret") >= p["up"]) & (row("near") <= p["near"]) & (row("vr") >= p["vol"]) & (row("vrank") <= 150) \
        & (row("close") >= 10)
    if p.get("minv"):
        ok &= row("volume") >= p["minv"] * 1000
    if p["limit"] == "exclude":
        ok &= ~row("locked").fillna(False)
    codes = ok[ok.fillna(False)].index
    if p["mkt"] == "up":  # 各看各的大盤：上櫃看櫃買指數、上市看加權（櫃買缺資料就看加權）
        tse, otc = index_up.get("tse", {}), index_up.get("otc", {})
        codes = [c for c in codes
                 if (otc.get(d, tse.get(d, False)) if otc_codes and c in otc_codes else tse.get(d, False))]
    vals = row("value")[list(codes)].sort_values(ascending=False)
    return list(vals.items())[:MAX_PER_DAY]


def exit_px(F: dict, i: int, c: str, e: float, exit_mode: str):
    """第 i 天收盤用 e 買進，照出場規則算賣出價（日線模擬）。
    隔天開盤一字鎖漲停（開＝低＝漲停）整天不賣、留到下一天；開在漲停但盤中打開，就用漲停價賣。"""
    n = len(F["close"].index)
    for k in range(i + 1, min(i + 6, n)):
        pc = F["close"].iloc[k - 1][c]
        o, h, l, cl = (F[x].iloc[k][c] for x in ("o", "h", "l", "close"))
        if any(pd.isna(v) for v in (pc, o, h, l, cl)):
            return None
        up = pc * 1.095
        if o >= up and l >= o * 0.999:
            continue  # 整天鎖漲停：續抱
        if o >= up:
            return o  # 開在漲停、盤中打開：打開就賣，約漲停價
        if exit_mode == "open":
            return o
        if exit_mode == "tpsl":
            tp, sl = e * (1 + TP), e * (1 - SL)
            if o >= tp or o <= sl:
                return o
            hit_tp, hit_sl = h >= tp, l <= sl
            if hit_tp and hit_sl:
                return sl if o < e else tp  # 同一天兩邊都碰到：開低先算停損、開高先算停利
            return tp if hit_tp else sl if hit_sl else cl
        return cl
    k = min(i + 5, n - 1)
    v = F["close"].iloc[k][c]
    return None if pd.isna(v) else v


def backtest(F: dict, p: dict, idx_range, index_up: dict, otc_codes: set | None = None) -> list[float]:
    rets = []
    for i in idx_range:
        for c, _ in picks_for_day(F, i, p, index_up, otc_codes):
            e = F["close"].iloc[i][c]
            if pd.isna(e) or e <= 0:
                continue
            x = exit_px(F, i, c, e, p["exit"])
            if x is not None and pd.notna(x):
                rets.append(x / e - 1 - COST)
    return rets


def stats(rets):
    if not rets:
        return {"n": 0, "win": 0.0, "exp": 0.0, "payoff": 0.0}
    w = [r for r in rets if r > 0]
    l = [-r for r in rets if r <= 0]
    return {"n": len(rets), "win": len(w) / len(rets), "exp": float(np.mean(rets)),
            "payoff": (np.mean(w) / np.mean(l)) if w and l else 9.99}


def fmt(s):
    return f"{s['n']}筆 勝率{s['win']:.0%} 每筆{s['exp']:+.2%} 盈虧比{s['payoff']:.2f}"


def index_up_days() -> dict:
    """{"tse": {日期: 加權收紅}, "otc": {日期: 櫃買收紅}}"""
    import yfinance as yf
    out = {}
    for key, sym in (("tse", "^TWII"), ("otc", "^TWOII")):
        try:
            d = yf.download(sym, period="3y", interval="1d", progress=False, auto_adjust=False)
            c = d["Close"].squeeze() if "Close" in d else d.xs("Close", axis=1, level=0).squeeze()
            c.index = pd.to_datetime(c.index).tz_localize(None).normalize()
            out[key] = {k.date(): bool(v > 0) for k, v in c.pct_change().dropna().items()}
        except Exception as e:  # noqa: BLE001
            print(sym, "抓取失敗：", e)
            out[key] = {}
    return out


def optimize():
    import daytrade as D
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and not S.is_trading_day(datetime.now(TPE)):
        print("今天休市，不重跑")
        return
    pool = D.top_value_codes(POOL_N)
    hist = S.fetch_history(pool, "2y", adjust=False)
    if not hist:
        S.send_telegram("🌙 隔日沖篩選失敗：抓不到日線資料", only_owner=True)
        return
    F = features(hist)
    n = len(F["ret"].index) - 1  # 最後一天沒有隔天
    split = int(n * 2 / 3)
    train, test = range(25, split), range(split, n)
    iu = index_up_days()
    otc_codes = D.otc_set(list(hist))
    otc_made = False
    if not iu.get("otc") and otc_codes:  # Yahoo 沒有櫃買指數：用上櫃股成交值加權合成每天漲跌
        oc = [c for c in otc_codes if c in hist]
        if len(oc) >= 5:
            cl = pd.DataFrame({c: hist[c]["close"] for c in oc})
            val = cl * pd.DataFrame({c: hist[c]["volume"] for c in oc})
            ret = cl.pct_change()
            w = val.where(ret.notna())
            avg = (ret * w).sum(axis=1) / w.sum(axis=1)
            iu["otc"] = {pd.Timestamp(k).date(): bool(v > 0) for k, v in avg.dropna().items()}
            otc_made = bool(iu["otc"])
    min_train, min_test = int(os.environ.get("MIN_TRADES_TRAIN", "15")), int(os.environ.get("MIN_TRADES_TEST", "15"))
    min_exp, min_win = float(os.environ.get("MIN_EXP", "0.002")), float(os.environ.get("MIN_WIN", "0.33"))
    rows = []
    for combo in itertools.product(*GRID.values()):
        p = dict(zip(GRID, combo))
        rows.append({"p": p, "train": stats(backtest(F, p, train, iu, otc_codes)),
                     "test": stats(backtest(F, p, test, iu, otc_codes))})
    ok = [r for r in rows if r["train"]["n"] >= min_train and r["train"]["exp"] >= min_exp and r["train"]["win"] >= min_win]
    simple = lambda p: (p["mkt"] is not None) + (p["limit"] == "exclude")  # noqa: E731
    def ranker(pool):  # 跟最高勝率差 5 個百分點以內算同一級，同級比每筆報酬
        top = max((r["train"]["win"] for r in pool), default=0)
        inb = lambda r: r["train"]["win"] >= top - 0.05 - 1e-9  # noqa: E731
        return lambda r: (0 if inb(r) else 1, 0 if inb(r) else -int(r["train"]["win"] * 20),
                          -round(r["train"]["exp"], 4), simple(r["p"]))
    ok.sort(key=ranker(ok))
    test_ok = lambda r: (r["test"]["n"] >= min_test and r["test"]["exp"] >= min_exp  # noqa: E731
                         and r["test"]["win"] >= min_win)
    best = next((r for r in ok if test_ok(r)), None)
    # 換參數門檻（12/21）：昨天用的組合重算還合格就沿用，不合格才換。
    # 12/19 觀察版從「量≥1.5倍」（實測 28 筆每筆 +1.34%）跳成「量≥2.8倍、大盤收紅」，條件太嚴、12/21 一檔都沒有
    prev_p = None
    if PARAMS_FILE.exists():
        try:
            prev_p = json.loads(PARAMS_FILE.read_text(encoding="utf-8")).get("params")
        except Exception:  # noqa: BLE001
            pass
    same = lambda a, b: json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)  # noqa: E731
    kept = next((r for r in ok if prev_p and same(r["p"], prev_p) and test_ok(r)), None)
    if kept:
        best = kept
    watch = None
    if not best:  # 你要保留隔日沖：沒有正式過關時，挑「訓練期至少不賠、驗證期過關」的當觀察版照發
        cand = [r for r in rows if r["train"]["n"] >= min_train and r["train"]["exp"] > 0
                and r["train"]["win"] >= min_win and test_ok(r)]
        cand.sort(key=ranker(cand))
        watch = next((r for r in cand if prev_p and same(r["p"], prev_p)), None) or (cand[0] if cand else None)
        kept = watch if (watch and prev_p and same(watch["p"], prev_p)) else None
    d0, d1, d2 = F["ret"].index[25], F["ret"].index[split], F["ret"].index[n - 1]
    lines = [f"🌙 隔日沖策略篩選（{len(rows)} 組，股票池＝成交值前 {POOL_N} 大）",
             f"訓練 {d0:%Y/%m/%d}–{d1:%Y/%m/%d}｜驗證 {d1:%Y/%m/%d}–{d2:%Y/%m/%d}",
             f"收盤買、隔天賣；已扣成本 {COST:.2%}／筆（手續費＋證交稅 0.3%）；每天最多 {MAX_PER_DAY} 檔",
             f"門檻：訓練 ≥{min_train} 筆、驗證 ≥{min_test} 筆；兩段每筆都要賺 ≥{min_exp:.1%}、勝率都要 ≥{min_win:.0%}",
             f"大盤條件：上市看加權、上櫃看櫃買（上櫃 {len(otc_codes)} 檔｜櫃買指數 {'用上櫃股合成' if otc_made else ('有' if iu.get('otc') else '缺，改看加權')}）",
             f"訓練期過關 {len(ok)} 組", ""]
    shown, seen = [], set()
    for r in (ok or sorted(rows, key=lambda r: -r["train"]["exp"])):
        sig = (r["train"]["n"], round(r["train"]["exp"], 5), r["test"]["n"], round(r["test"]["exp"], 5))
        if sig not in seen:
            seen.add(sig)
            shown.append(r)
        if len(shown) >= 3:
            break
    if not ok:
        lines.append("最接近的組合（未過關）：")
    for r in shown:
        good = r["test"]["n"] >= min_test and r["test"]["exp"] >= min_exp and r["test"]["win"] >= min_win
        if not ok:
            why = [w for w, bad in (("訓練期筆數不足", r["train"]["n"] < min_train),
                                    (f"訓練期每筆賺不到 {min_exp:.1%}", r["train"]["exp"] < min_exp),
                                    (f"訓練期勝率低於 {min_win:.0%}", r["train"]["win"] < min_win)) if bad]
            mark = "✖"
            tail = f"（{'、'.join(why)}）" if why else ""
        else:
            mark, tail = ("✅" if good else "❌"), ""
        lines += [f"{mark} {label(r['p'])}{tail}", f"   訓練 {fmt(r['train'])}", f"   驗證 {fmt(r['test'])}"]
    if best:
        lines += [f"🏆 採用{'（沿用昨天的設定，重算仍過關）' if kept else ''}：{label(best['p'])}", f"   訓練 {fmt(best['train'])}", f"   驗證 {fmt(best['test'])}",
                  "", "✅ 每天 13:20 發隔日沖候選，隔天開盤後發出場結果"]
        PARAMS_FILE.write_text(json.dumps({"params": best["p"], "label": label(best["p"]), "train": best["train"],
                                           "test": best["test"], "updated": str(datetime.now(TPE).date())},
                                          ensure_ascii=False, indent=1), encoding="utf-8")
    elif watch:
        lines += [f"👀 觀察用（沒正式過關，照你的要求保留{'；沿用昨天的設定' if kept else ''}）：{label(watch['p'])}",
                  f"   訓練 {fmt(watch['train'])}", f"   驗證 {fmt(watch['test'])}",
                  "", f"⚠️ 訓練期每筆只賺 {watch['train']['exp']:+.2%}（門檻 {min_exp:.1%}），扣掉滑價可能打平；"
                      "13:20 照發候選，建議小部位，看實測成績再決定"]
        PARAMS_FILE.write_text(json.dumps({"params": watch["p"], "label": label(watch["p"]), "train": watch["train"],
                                           "test": watch["test"], "watch": True, "updated": str(datetime.now(TPE).date())},
                                          ensure_ascii=False, indent=1), encoding="utf-8")
    else:
        lines += ["⚠️ 沒有組合通過驗證（連訓練期不賠、驗證期過關的觀察版都沒有），不發隔日沖訊號"]
        if PARAMS_FILE.exists():
            PARAMS_FILE.unlink()
    lines.append("提醒：用日線回測，假設收盤價買得到（已排除漲停鎖死、排不到的股票）；"
                 "股票池用最近的成交值排名，可能偏向近期強勢股。僅為規則篩選，不構成投資建議")
    msg = "\n".join(lines)
    print(msg)
    S.send_telegram(msg)


# ---------------------------------------------------------------- 盤中（由 daytrade.py live 呼叫）
def load_params() -> dict | None:
    try:
        return json.loads(PARAMS_FILE.read_text(encoding="utf-8"))["params"]
    except Exception:  # noqa: BLE001
        return None


def _load_book() -> dict:
    try:
        return json.loads(BOOK.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def live_pick(mis_quotes, mret, send, mret_otc=None) -> int:
    """13:20 用即時報價挑隔日沖候選，發通知並記下來（隔天開盤算成績）。回傳檔數。"""
    import daytrade as D
    p = load_params()
    if not p:
        return 0
    today = datetime.now(TPE).date()
    if _load_book().get("date") == str(today):
        return 0  # 今天已經發過
    tse_up = bool(mret and mret[0] > 0)
    otc_up = bool(mret_otc[0] > 0) if mret_otc else tse_up
    if p["mkt"] == "up" and not tse_up and not otc_up:
        send("🌙 隔日沖：加權、櫃買今天都沒收紅，今天不做")
        BOOK.parent.mkdir(exist_ok=True)
        BOOK.write_text(json.dumps({"date": str(today), "picks": [], "params": p,
                                    "carry": _load_book().get("carry", [])}, ensure_ascii=False), encoding="utf-8")
        return 0
    pool = D.top_value_codes(POOL_N)
    hist = S.fetch_history(pool, "3mo", adjust=False)
    q = mis_quotes(pool)
    cand = []
    for c, x in q.items():
        h = hist.get(c)
        if h is None or len(h) < 6 or not x.get("prev") or not x.get("high") or not x.get("low"):
            continue
        h = h[h.index.date < today]
        avg5 = h["volume"].iloc[-5:].mean()
        price, prev = x["price"], x["prev"]
        ret = price / prev - 1
        rng = x["high"] - x["low"]
        near = (x["high"] - price) / rng if rng > 0 else 0
        vr = x["vol"] * 1000 / avg5 if avg5 else 0
        up_px, _ = D.limit_prices(prev)
        at_limit = price >= up_px
        locked = at_limit and not (x.get("ask") and x["ask"] <= up_px)  # 漲停但還有賣單＝沒鎖死，買得到
        if ret < p["up"] or near > p["near"] or vr < p["vol"] or price < 10:
            continue
        if p.get("minv") and x["vol"] < p["minv"]:
            continue  # 當天量太少
        if locked:
            continue  # 漲停鎖死（委賣掛光）收盤排不到，一律不發；漲停但還有賣單的照常
        if p["mkt"] == "up" and not (otc_up if x.get("ex") == "otc" else tse_up):
            continue  # 所屬大盤沒收紅
        cand.append((price * x["vol"], c, x, ret, vr, at_limit))
    cand.sort(reverse=True)
    picks = cand[:MAX_PER_DAY]
    BOOK.parent.mkdir(exist_ok=True)
    carry = _load_book().get("carry", [])  # 鎖漲停續抱、還沒賣掉的（明天繼續處理）
    BOOK.write_text(json.dumps({"date": str(today), "params": p, "carry": carry, "picks": [
        {"code": c, "name": x["name"], "price": x["price"], "buy": str(today)} for _, c, x, _, _, _ in picks]},
        ensure_ascii=False), encoding="utf-8")
    if not picks:
        send("🌙 隔日沖：今天沒有符合條件的股票")
        return 0
    lines = ["🌙 隔日沖候選（13:20）｜13:20–13:25 盤中買進（13:25 後進入收盤集合競價）", label(p)]
    try:
        meta = json.loads(PARAMS_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        meta = {}
    if meta.get("watch"):
        lines.append(f"👀 觀察版：回測訓練期每筆只賺 {meta['train']['exp']:+.2%}、驗證期 {meta['test']['exp']:+.2%}，建議小部位")
    lines.append("")
    for _, c, x, ret, vr, locked in picks:
        lines.append(f"🟥 {c} {x['name']} {x['price']:g}（{ret:+.2%}｜量 {vr:.1f} 倍{'｜漲停未鎖死，還有賣單' if locked else ''}）")
    lines += ["", f"明天{EXIT_TXT.get(p['exit'], '').replace('隔天', '')}；開盤鎖漲停就續抱、打開才賣｜僅為規則訊號，不構成投資建議"]
    send("\n".join(lines))
    return len(picks)


def pending_codes(today) -> list[str]:
    """今天要處理賣出的隔日沖股票：昨天（或更早）買的＋鎖漲停續抱的。"""
    book = _load_book()
    out = [x["code"] for x in book.get("carry", []) if not x.get("sold")]
    if book.get("date") and book["date"] != str(today) and not book.get("done"):
        out += [x["code"] for x in book.get("picks", []) if not x.get("sold")]
    return out


def live_exit(quotes: dict, now, send, final: bool = False) -> bool:
    """隔天盤中處理賣出，寫進 journal/overnight.csv。回傳是否今天都處理完。
    規則：開盤一字鎖漲停（還沒有賣單）先不賣，漲停打開才賣；13:15 還鎖著就續抱到明天。
    沒鎖漲停時照出場方式：開盤賣／盤中賺 2% 停利、賠 5% 停損、都沒到 13:15 賣／13:15 賣。"""
    import csv
    import daytrade as D
    book = _load_book()
    today = str(now.date())
    p = book.get("params") or {}
    mode = p.get("exit", "open")
    items = [x for x in book.get("carry", []) if not x.get("sold")]
    if book.get("date") and book["date"] != today and not book.get("done"):
        items += [x for x in book.get("picks", []) if not x.get("sold")]
    if not items:
        return True
    rows, lines = [], []
    for pk in items:
        x = quotes.get(pk["code"]) or {}
        px, op, prev = x.get("price"), x.get("open"), x.get("prev")
        if not px:
            continue
        e = pk["price"]
        up_px = D.limit_prices(prev)[0] if prev else None
        locked = bool(up_px and px >= up_px and not (x.get("ask") and x["ask"] <= up_px))
        sell, why = None, ""
        if locked:
            if final:
                pk["held"] = pk.get("held", 0) + 1
                lines.append(f"🔒 {pk['code']} {pk['name']} 鎖漲停 {px:g}（{px / e - 1 - COST:+.2%}），續抱到明天")
            continue
        if op and up_px and op >= up_px:
            sell, why = px, "漲停打開"
        elif mode == "open" and op:
            sell, why = op, "開盤賣"
        elif mode == "tpsl":
            if px >= e * (1 + TP):
                sell, why = px, f"停利 {TP:.0%}"
            elif px <= e * (1 - SL):
                sell, why = px, f"停損 {SL:.0%}"
            elif final:
                sell, why = px, "收盤前賣"
        elif final:
            sell, why = px, "收盤前賣"
        if sell is None:
            continue
        pk["sold"] = True
        r = sell / e - 1 - COST
        rows.append({"買進日": pk.get("buy", book.get("date")), "賣出日": today, "代號": pk["code"], "名稱": pk["name"],
                     "買進價": e, "賣出價": round(sell, 2), "扣成本報酬": round(r, 5)})
        lines.append(f"{'✅' if r > 0 else '⛔'} {pk['code']} {pk['name']} {e:g} → {sell:g}（{r:+.2%}｜{why}）")
    if rows:
        JOURNAL.parent.mkdir(exist_ok=True)
        new = not JOURNAL.exists()
        with JOURNAL.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            if new:
                w.writeheader()
            w.writerows(rows)
    if rows or (final and lines):
        msg = [f"🌙 隔日沖出場"] + lines
        if rows:
            msg.append(f"這次賣出 {len(rows)} 檔｜每檔 20 萬試算合計 {sum(r['扣成本報酬'] for r in rows) * 200000:+,.0f} 元")
        send("\n".join(msg))
    left = [x for x in items if not x.get("sold")]
    if book.get("date") != today:
        book["done"] = not [x for x in book.get("picks", []) if not x.get("sold")]
    if final:
        # 還鎖漲停的：搬到 carry 明天繼續（鎖死賣不掉就只能續抱，直到打開）
        keep = left
        if book.get("date") != today:
            book["carry"] = [x for x in book.get("carry", []) if not x.get("sold") and x in keep] + \
                            [x for x in book.get("picks", []) if not x.get("sold") and x in keep]
            book["picks"] = [x for x in book.get("picks", []) if x.get("sold")]
            book["done"] = True
    BOOK.write_text(json.dumps(book, ensure_ascii=False), encoding="utf-8")
    return final or not left


if __name__ == "__main__":
    {"optimize": optimize}[sys.argv[1] if len(sys.argv) > 1 else "optimize"]()
