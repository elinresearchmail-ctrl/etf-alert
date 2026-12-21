"""超跌搶反彈（波段，抱 5 天）

規則（12/17 用證交所 2024/11–2026/12 上市日線回測 1,584 組挑出）：
  近 20 天平均成交值 ≥ 3 億的上市股，RSI14 ≤ 25 或 5 日跌幅 ≥ 20%，當天收紅 K（現價 > 開盤）
  → 13:20 發候選、13:20–13:25 買進；之後碰到 −3% 停損就出場，沒碰到就在第 5 個交易日 13:20 賣出。
  回測（跳空跌破停損用開盤價）：訓練 81 筆每筆 +2.06%、驗證 99 筆每筆 +2.75%（扣成本 0.58%），勝率約 34–42%，靠少數大反彈賺錢。
紀錄：journal/rebound_book.json（持有中）、journal/rebound.csv（已出場）。
"""
from __future__ import annotations

import csv
import json
import os
from datetime import date, datetime, timedelta, timezone

import numpy as np

import sector_strategy as S

TPE = timezone(timedelta(hours=8))
BOOK = S.ROOT / "journal" / "rebound_book.json"
JOURNAL = S.ROOT / "journal" / "rebound.csv"
FEE = 0.001425 * float(os.environ.get("FEE_DISCOUNT", "0.2"))
COST = 2 * FEE + 0.003
RSI_MAX, DROP5, MIN_VAL = 25.0, 0.20, 3e8
STOP, HOLD, MAX_PER_DAY, POOL_N = 0.03, 5, 5, 300
SIZE = 200000
FIELDS = ["買進日", "賣出日", "代號", "名稱", "買進價", "賣出價", "扣成本報酬", "原因"]


def _load() -> dict:
    try:
        return json.loads(BOOK.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"pos": []}


def _save(b: dict) -> None:
    b["saved"] = datetime.now(TPE).isoformat(timespec="seconds")  # GitHub 存檔失敗時，用備份比新舊
    BOOK.parent.mkdir(exist_ok=True)
    BOOK.write_text(json.dumps(b, ensure_ascii=False), encoding="utf-8")


def held_codes() -> list[str]:
    return [p["code"] for p in _load().get("pos", [])]


def _rsi(closes: np.ndarray, n: int = 14) -> float:
    """和回測一樣：Wilder（ewm alpha=1/n）RSI。"""
    d = np.diff(closes)
    if len(d) < n:
        return float("nan")
    up = dn = None
    a = 1 / n
    for x in d:
        u, w = max(x, 0.0), max(-x, 0.0)
        up = u if up is None else up + a * (u - up)
        dn = w if dn is None else dn + a * (w - dn)
    return 100.0 if dn == 0 else 100 - 100 / (1 + up / dn)


def trading_days_between(a: date, b: date) -> int:
    """a 之後到 b（含 b）有幾個交易日。"""
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        if S.is_trading_day(d):
            n += 1
    return n


def _journal(row: dict) -> None:
    JOURNAL.parent.mkdir(exist_ok=True)
    new = not JOURNAL.exists()
    with JOURNAL.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)


def live_manage(quotes: dict, now: datetime, send) -> None:
    """盤中：碰到停損就出場；持有滿 5 個交易日的，13:20 以後賣出。"""
    b = _load()
    pos, keep, out = b.get("pos", []), [], []
    today = now.date()
    for p in pos:
        x = quotes.get(p["code"])
        if p.get("buy") == str(today) or not x or not x.get("price"):
            keep.append(p)
            continue
        px, e = x["price"], p["entry"]
        low = x.get("low") or px
        why = sell = None
        if low <= e * (1 - STOP):  # 盤中碰到停損價：還在停損價之上就以停損價計，已經跌破就用現價
            sell, why = (px if px < e * (1 - STOP) else e * (1 - STOP)), f"停損 {STOP:.0%}"
        elif trading_days_between(date.fromisoformat(p["buy"]), today) >= HOLD and (now.hour, now.minute) >= (13, 20):
            sell, why = px, f"抱滿 {HOLD} 天"
        if sell is None:
            keep.append(p)
            continue
        r = sell / e - 1 - COST
        out.append(f"{'✅' if r > 0 else '⛔'} {p['code']} {p['name']} {e:g} → {sell:g}（{r:+.2%}｜{why}）")
        _journal({"買進日": p["buy"], "賣出日": str(today), "代號": p["code"], "名稱": p["name"], "買進價": e,
                  "賣出價": round(sell, 2), "扣成本報酬": round(r, 5), "原因": why})
    if out:
        b["pos"] = keep
        _save(b)
        send("🔻 超跌搶反彈出場\n" + "\n".join(out) + ("\n" + ("13:20 後賣出（13:25 前盤中成交）" if any("抱滿" in o for o in out) else "")))


def live_pick(mis_quotes, send) -> int:
    """13:20：挑今天的超跌收紅 K 候選（上市股），記進持有清單。回傳檔數。"""
    import daytrade as D
    today = datetime.now(TPE).date()
    b = _load()
    if b.get("picked") == str(today):
        return 0
    pool = D.top_value_codes(POOL_N)
    hist = S.fetch_history(pool, "1y", adjust=False)
    q = mis_quotes(pool)
    held = {p["code"] for p in b.get("pos", [])}
    cand = []
    for c, x in q.items():
        h = hist.get(c)
        if c in held or h is None or x.get("ex") != "tse" or not x.get("price") or not x.get("open"):
            continue
        h = h[h.index.date < today]
        if len(h) < 30:
            continue
        price = x["price"]
        val20 = float((h["close"] * h["volume"]).iloc[-20:].mean())
        if val20 < MIN_VAL or price <= x["open"]:  # 成交值不夠、或今天不是紅 K
            continue
        closes = np.append(h["close"].values.astype(float), price)
        r = _rsi(closes)
        d5 = price / closes[-6] - 1
        if not (r <= RSI_MAX or d5 <= -DROP5):
            continue
        cand.append((val20, c, x, r, d5))
    cand.sort(reverse=True)
    picks = cand[:MAX_PER_DAY]
    b["picked"] = str(today)
    b.setdefault("pos", []).extend({"code": c, "name": x["name"], "entry": x["price"], "buy": str(today)}
                                   for _, c, x, _, _ in picks)
    _save(b)
    if not picks:
        return 0
    lines = ["🔻 超跌搶反彈候選（13:20）｜13:20–13:25 盤中買進，抱 5 個交易日",
             f"條件：上市、近 20 日均成交值 ≥3 億、RSI14 ≤{RSI_MAX:.0f} 或 5 日跌 ≥{DROP5:.0%}、今天收紅 K", ""]
    for _, c, x, r, d5 in picks:
        lines.append(f"🟥 {c} {x['name']} {x['price']:g}｜RSI {r:.0f}｜5 日 {d5:+.1%}｜停損 {x['price'] * (1 - STOP):.2f}")
    lines += ["", f"出場：跌到停損（−{STOP:.0%}）就賣；沒碰到就第 {HOLD} 個交易日 13:20 賣",
              "回測勝率約 35–40%、每筆平均 +2.1～2.8%（常小賠停損，靠少數大反彈），一定要照停損、部位分散｜不構成投資建議"]
    send("\n".join(lines))
    return len(picks)


def oversold_rows(hist: dict) -> list:
    """RSI14 ≤30 的股票：[(rsi, 代號, 收盤, 5日漲跌, 收紅K, 符合搶反彈)]，RSI 低的在前。"""
    rows = []
    for c, h in hist.items():
        if h is None or len(h) < 30:
            continue
        val20 = float((h["close"] * h["volume"]).iloc[-20:].mean())
        if val20 < MIN_VAL:
            continue
        closes = h["close"].values.astype(float)
        r = _rsi(closes)
        if not r <= 30:
            continue
        d5 = closes[-1] / closes[-6] - 1
        red = h["close"].iloc[-1] > h["open"].iloc[-1]
        hit = (r <= RSI_MAX or d5 <= -DROP5) and red
        rows.append((r, c, h["close"].iloc[-1], d5, red, hit))
    rows.sort()
    return rows


def oversold_tag(r: float, hit: bool) -> str:
    return "符合搶反彈" if hit else "收黑K，等收紅K" if r <= RSI_MAX else "接近超跌區"


def overbought_rows(hist: dict) -> list:
    """RSI14 ≥85、近 20 日均成交值 ≥3 億：[(rsi, 代號, 收盤, 20日漲跌)]，RSI 高的在前。"""
    rows = []
    for c, h in hist.items():
        if h is None or len(h) < 30:
            continue
        if float((h["close"] * h["volume"]).iloc[-20:].mean()) < MIN_VAL:
            continue
        closes = h["close"].values.astype(float)
        r = _rsi(closes)
        if r >= 85:
            rows.append((r, c, closes[-1], closes[-1] / closes[-21] - 1 if len(closes) > 21 else float("nan")))
    rows.sort(reverse=True)
    return rows


def oversold_report(hist: dict, names: dict, day_label: str, top: int = 15, rows: list | None = None) -> str | None:
    """收盤後：RSI 過高／過低提醒。
    過高（12/21 用 2 年上市日線統計）：RSI 70–85 之後 10 天平均還漲 2%，不是賣訊；85 以上回檔變深，
    90 以上 5 天內下跌機率 63%、10 天內回檔超過 8% 的機率 71%。
    過低：RSI ≤25 且收紅 K，13:20 推超跌搶反彈。"""
    rows = oversold_rows(hist) if rows is None else rows
    high = overbought_rows(hist)
    if not rows and not high:
        return None
    lines = [f"🌡 RSI 過高／過低提醒 {day_label}（近 20 日均成交值 ≥3 億）"]
    if high:
        lines += ["", f"🔥 過熱 RSI14 ≥85：{len(high)} 檔"]
        for r, c, px, d20 in high[:top]:
            tag = "🔥 極度過熱（≥90）：歷史上 5 天內下跌機率 63%" if r >= 90 else "⚠️ 過熱：回檔幅度開始變大，不追高"
            lines.append(f"  {c} {names.get(c, '')} {px:g}｜RSI {r:.1f}｜20 日 {d20:+.0%}｜{tag}")
    if rows:
        lines += ["", f"🔻 超跌 RSI14 ≤30：{len(rows)} 檔"]
        for r, c, px, d5, red, hit in rows[:top]:
            tag = ("✅ 今天符合搶反彈（RSI 低＋收紅 K）" if hit else
                   "⏳ 超跌但收黑 K，等收紅 K" if r <= RSI_MAX else "👀 接近超跌區（RSI 25–30）")
            lines.append(f"  {c} {names.get(c, '')} {px:g}｜RSI {r:.1f}｜5 日 {d5:+.1%}｜{tag}")
    lines += ["", "說明：RSI 70–85 是強勢延續區（之後 10 天平均還漲約 2%），85 以上才算過熱、90 以上極度過熱",
              f"RSI ≤25 且當天收紅 K，13:20 會推「超跌搶反彈」（上市股，抱 5 天、停損 −{STOP:.0%}）｜不構成投資建議"]
    return "\n".join(lines)
