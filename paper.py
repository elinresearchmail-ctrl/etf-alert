"""實測成績：把每天發出的訊號照規則「紙上交易」，記下真實的進出場價與損益。

波段（scan.py 每天收盤後呼叫 update）：
  - 前一天的訊號 → 今天開盤價進場（開盤漲停買不到、平盤下不放空，跟回測一樣）
  - 盤中碰到停損價 → 以停損價（或跳空開盤價）出場
  - 收盤觸發出場條件（跌破均線、族群退潮、時間停損…）→ 隔天開盤出場
  - 部位大小照訊號的建議比例 × 本金（PAPER_CAPITAL，預設 200 萬）
當沖：daytrade.py 盤中每筆出場時寫進 journal/daytrade.csv

報告：每個交易日收盤後一份「今日實測成績」；每週最後一個交易日加發「本週實測成績」，並和回測比較。
"""
from __future__ import annotations

import csv
import json
import os
from datetime import date, datetime, timedelta, timezone

import backtest as B
import sector_strategy as S

TPE = timezone(timedelta(hours=8))
CAPITAL = float(os.environ.get("PAPER_CAPITAL", "2000000"))
DT_SIZE = float(os.environ.get("PAPER_DT_SIZE", "200000"))  # 當沖每筆試算金額
JDIR = S.ROOT / "journal"
BOOK = JDIR / "swing_book.json"
SWING = JDIR / "swing.csv"
DAYTRADE = JDIR / "daytrade.csv"
OVERNIGHT = JDIR / "overnight.csv"
REBOUND = JDIR / "rebound.csv"
SWING_COLS = ["進場日", "出場日", "模式", "族群", "多", "空", "進場價", "出場價", "天數", "報酬", "損益", "原因"]
MODE_NAME = {"多頭": "族群做多", "拉回": "強勢股拉回", "空頭": "族群放空", "配對": "多強空弱"}


def _load_book() -> dict:
    if BOOK.exists():
        try:
            return json.loads(BOOK.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {"pending": [], "open": [], "last": None}


def _save_book(book: dict):
    JDIR.mkdir(exist_ok=True)
    BOOK.write_text(json.dumps(book, ensure_ascii=False, indent=1), encoding="utf-8")


def _append_swing(row: dict):
    JDIR.mkdir(exist_ok=True)
    new = not SWING.exists()
    with SWING.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=SWING_COLS)
        if new:
            w.writeheader()
        w.writerow(row)


def _fmt_px(d: dict) -> str:
    return "/".join(f"{c}@{v:g}" for c, v in d.items())


def _close(pos, p, k, fill_kind_or_px, why, events, nm):
    """平倉並記錄。fill_kind_or_px：'open' 或一個價格 dict。"""
    dates = p["close"].index
    if fill_kind_or_px == "open":
        fills = {c: B.px(p, "open", k, c) for c in list(pos["long"]) + list(pos["short"])}
    else:
        fills = fill_kind_or_px
    gross = sum(a * (fills[c] / pos["entry"][c] - 1) for c, a in pos["long"].items())
    gross -= sum(a * (fills[c] / pos["entry"][c] - 1) for c, a in pos["short"].items())
    net = gross - S.round_trip_cost(sum(pos["long"].values()), sum(pos["short"].values()))
    base = B.pos_base(pos)
    ei = dates.get_loc(pos["entry_date"]) if pos["entry_date"] in dates else k
    row = {"進場日": str(dates[ei].date()), "出場日": str(dates[k].date()), "模式": MODE_NAME.get(pos["mode"], pos["mode"]),
           "族群": pos["sector"], "多": " ".join(nm(c) for c in pos["long"]), "空": " ".join(nm(c) for c in pos["short"]),
           "進場價": _fmt_px(pos["entry"]), "出場價": _fmt_px({c: round(v, 2) for c, v in fills.items()}),
           "天數": k - ei, "報酬": round(net / base, 5), "損益": round(net), "原因": why}
    _append_swing(row)
    events.append(("出場", row))


def update(p, sectors, i: int, sigs: list, cache, nm) -> list:
    """收盤後更新紙上部位。i＝今天在 p 裡的位置。回傳今天發生的事件 [(類型, 內容)]。"""
    dates = p["close"].index
    book = _load_book()
    events = []
    last = dates.get_loc(book["last"]) if book.get("last") in dates else i - 1
    for k in range(last + 1, i + 1):
        today = dates[k].date()
        # 1) 開盤：執行昨天收盤決定的出場
        for pos in list(book["open"]):
            if pos.get("exit_why"):
                pos["entry_i"] = dates.get_loc(pos["entry_date"])
                if B.can_exit(p, k, pos):
                    _close(pos, p, k, "open", pos["exit_why"], events, nm)
                    book["open"].remove(pos)
        # 2) 開盤：執行昨天的進場訊號
        busy = {q["sector"] for q in book["open"]}
        for sig in book["pending"]:
            if sig["sector"] in busy or len(busy) >= S.PARAMS["MAX_SECTORS"]:
                events.append(("略過", f"{MODE_NAME.get(sig['mode'], sig['mode'])} {sig['sector']}：同時持有族群已達上限"))
                continue
            if not B.can_enter(p, k, sig):
                events.append(("略過", f"{MODE_NAME.get(sig['mode'], sig['mode'])} {sig['sector']}：開盤漲停買不到／平盤下不得放空"))
                continue
            lg = {c: f * CAPITAL for c, f in sig["size"]["long"].items()}
            sh = {c: f * CAPITAL for c, f in sig["size"]["short"].items()}
            legs = [({c: a}, {}) for c, a in lg.items()] if sig["mode"] in S.LONG_MODES else \
                [({}, {c: a}) for c, a in sh.items()] if sig["mode"] == "空頭" else [(lg, sh)]
            for l_, s_ in legs:
                entry = {c: round(B.px(p, "open", k, c), 2) for c in list(l_) + list(s_)}
                if any(not v or v != v for v in entry.values()):
                    continue
                pos = {"sector": sig["sector"], "mode": sig["mode"], "long": l_, "short": s_, "entry": entry,
                       "entry_date": str(dates[k].date()), "peak": 0.0, "stop": sig["stop"], "target": sig.get("target")}
                book["open"].append(pos)
                events.append(("進場", pos))
            busy.add(sig["sector"])
        book["pending"] = []
        # 3) 盤中停損
        for pos in list(book["open"]):
            if pos["mode"] == "配對" or pos.get("exit_why"):
                continue
            c = next(iter(pos["long"] or pos["short"]))
            e = pos["entry"][c]
            first = pos["entry_date"] == str(today)
            if pos["mode"] in S.LONG_MODES:
                stop_px = e * (1 - pos["stop"])
                if B.px(p, "low", k, c) > stop_px:
                    continue
                fill = stop_px if first else min(B.px(p, "open", k, c), stop_px)
            else:
                stop_px = e * (1 + pos["stop"])
                if B.px(p, "high", k, c) < stop_px:
                    continue
                fill = stop_px if first else max(B.px(p, "open", k, c), stop_px)
            _close(pos, p, k, {c: fill}, "停損單" if fill == stop_px else "跳空停損", events, nm)
            book["open"].remove(pos)
        # 4) 收盤：檢查出場條件（隔天開盤執行）
        table = S.sector_table(p, sectors, k, cache)
        secs = {s["sector"]: s for s in table}
        for pos in book["open"]:
            if pos.get("exit_why"):
                continue
            pos["entry_i"] = dates.get_loc(pos["entry_date"])
            why = B.should_exit(pos, p, k, secs.get(pos["sector"]))
            pos.pop("entry_i", None)
            if why:
                pos["exit_why"] = why
                events.append(("出場警示", pos))
    # 5) 今天的新訊號 → 明天開盤進場
    for sig in sigs:
        size = S.size_position(p, sig, i, 1.0)
        key = next(iter(sig["long"] or ([sig["short"]] if isinstance(sig["short"], str) else sig["short"] or [])))
        stop = (S.stop_pct(p, key, i, "PULL_STOP") if sig["mode"] == "拉回" else
                S.stop_pct(p, key, i, "LONG_STOP") if sig["mode"] == "多頭" else
                S.stop_pct(p, key, i, "SHORT_STOP") if sig["mode"] == "空頭" else min(S.PARAMS["PAIR_STOP"], S.MAX_STOP))
        book["pending"].append({"sector": sig["sector"], "mode": sig["mode"], "long": list(sig["long"] or []),
                                "short": sig["short"], "target": sig.get("target"), "stop": float(stop),
                                "size": {"long": {c: float(v) for c, v in size["long"].items()},
                                         "short": {c: float(v) for c, v in size["short"].items()}}})
    book["last"] = str(dates[i].date())
    _save_book(book)
    return events


# ---------------------------------------------------------------- 報告
def _read_csv(path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    # 排除報價異常的紀錄（例如出場價 0：盤中抓到空白報價誤判停損）
    return [r for r in rows if not ("出場價" in r and "進場價" in r and _bad(r))
            and not ("賣出價" in r and _bad({"進場價": r.get("買進價"), "出場價": r.get("賣出價")}, 1.0))]


def _bad(r, limit: float = 0.25) -> bool:
    """價格是 0 或漲跌離譜（當沖 >25%）當作報價異常。隔日沖鎖漲停續抱好幾天可能漲超過 25%，放寬到 100%。"""
    try:
        e, x = float(r["進場價"]), float(r["出場價"])
    except (TypeError, ValueError):
        return False  # 波段的進出場價是「代號@價格」格式，不檢查
    return x <= 0 or e <= 0 or abs(x / e - 1) > limit


def _stats(rets: list[float]) -> str:
    if not rets:
        return "0 筆"
    w = [r for r in rets if r > 0]
    l = [-r for r in rets if r <= 0]
    pay = f"{(sum(w) / len(w)) / (sum(l) / len(l)):.2f}" if w and l else "—"
    return f"{len(rets)} 筆｜勝率 {len(w) / len(rets):.0%}｜每筆 {sum(rets) / len(rets):+.2%}｜盈虧比 {pay}"


def dt_size(strategy_name: str) -> float:
    """當沖每筆試算金額：拉回做多 13 萬（停損 4.5%），其他 20 萬。"""
    return 130000 if "拉回" in str(strategy_name) else DT_SIZE


def daily_report(today: date, events: list, p, i: int, nm, official_ok: bool) -> str:
    lines = [f"📒 今日實測成績 {today:%m/%d}"]
    dt = [r for r in _read_csv(DAYTRADE) if r["日期"] == str(today)]
    lines += ["", "⚡【當沖】"]
    obs = [r for r in dt if "觀察" in str(r["策略"])]
    dt = [r for r in dt if "觀察" not in str(r["策略"])]
    for r in obs:
        lines.append(f"👀 {r['策略']}｜{r['方向']} {r['代號']} {r['名稱']} {r['進場價']}→{r['出場價']}"
                     f" {float(r['扣成本報酬']):+.2%}（觀察，不計成績）")
    if dt:
        rets = [float(r["扣成本報酬"]) for r in dt]
        for r in dt:
            lines.append(f"{'✅' if float(r['扣成本報酬']) > 0 else '⛔'} {r['策略']}｜{r['方向']} {r['代號']} {r['名稱']}"
                         f" {r['進場價']}→{r['出場價']}（{r['進場時間']}–{r['出場時間']}）{float(r['扣成本報酬']):+.2%}｜{r['原因']}")
        pnl = sum(float(r["扣成本報酬"]) * dt_size(r["策略"]) for r in dt)
        lines.append(f"合計：{_stats(rets)}｜照建議部位試算 {pnl:+,.0f} 元")
    else:
        lines.append("今天沒有當沖交易")
    on = [r for r in _read_csv(OVERNIGHT) if r["賣出日"] == str(today)]
    lines += ["", "🌙【隔日沖】今天賣出"]
    if on:
        rets = [float(r["扣成本報酬"]) for r in on]
        for r in on:
            lines.append(f"{'✅' if float(r['扣成本報酬']) > 0 else '⛔'} {r['代號']} {r['名稱']} {r['買進價']}→{r['賣出價']}"
                         f"（{r['買進日'][5:].replace('-', '/')} 買）{float(r['扣成本報酬']):+.2%}")
        lines.append(f"合計：{_stats(rets)}｜每檔 {DT_SIZE / 1e4:g} 萬試算 {sum(rets) * DT_SIZE:+,.0f} 元")
    else:
        lines.append("今天沒有隔日沖出場")
    rb = [r for r in _read_csv(REBOUND) if r["賣出日"] == str(today)]
    if rb:
        lines += ["", "🔻【超跌搶反彈】今天出場"]
        for r in rb:
            lines.append(f"{'✅' if float(r['扣成本報酬']) > 0 else '⛔'} {r['代號']} {r['名稱']} {r['買進價']}→{r['賣出價']}"
                         f"（{r['買進日'][5:].replace('-', '/')} 買｜{r['原因']}）{float(r['扣成本報酬']):+.2%}")
        rets = [float(r["扣成本報酬"]) for r in rb]
        lines.append(f"合計：{_stats(rets)}｜每檔 20 萬試算 {sum(rets) * 200000:+,.0f} 元")
    lines += ["", f"📈【波段】（本金 {CAPITAL / 1e4:g} 萬紙上交易）"]
    if not official_ok:
        lines.append("⚠️ 官方收盤資料還沒出來，波段成績明天補算")
    sw_today = [r for r in _read_csv(SWING) if r["出場日"] == str(today)]
    ent = [e[1] for e in events if e[0] == "進場"]
    for pos in ent:
        legs = [f"多 {nm(c)} @{pos['entry'][c]:g}" for c in pos["long"]] + [f"空 {nm(c)} @{pos['entry'][c]:g}" for c in pos["short"]]
        lines.append(f"🟢 進場｜{MODE_NAME.get(pos['mode'], pos['mode'])} {pos['sector']}｜{'、'.join(legs)}")
    for r in sw_today:
        lines.append(f"{'✅' if float(r['報酬']) > 0 else '⛔'} 出場｜{r['模式']} {r['多'] or r['空']}｜{r['天數']} 天"
                     f"｜{float(r['報酬']):+.2%}（{int(float(r['損益'])):+,} 元）｜{r['原因']}")
    for e in events:
        if e[0] == "略過":
            lines.append(f"⏭ {e[1]}")
        if e[0] == "出場警示":
            pos = e[1]
            lines.append(f"🔔 明天開盤出場｜{MODE_NAME.get(pos['mode'], pos['mode'])} "
                         f"{' '.join(nm(c) for c in list(pos['long']) + list(pos['short']))}｜{pos['exit_why']}")
    book = _load_book()
    if book["open"]:
        lines.append("持有中：")
        tot = 0.0
        for pos in book["open"]:
            pnl = 0.0
            for c, a in pos["long"].items():
                pnl += a * (B.px(p, "close", i, c) / pos["entry"][c] - 1)
            for c, a in pos["short"].items():
                pnl -= a * (B.px(p, "close", i, c) / pos["entry"][c] - 1)
            tot += pnl
            names = " ".join(nm(c) for c in list(pos["long"]) + list(pos["short"]))
            lines.append(f"  {MODE_NAME.get(pos['mode'], pos['mode'])} {names}｜{pos['entry_date'][5:].replace('-', '/')} 進場"
                         f"｜未實現 {pnl / B.pos_base(pos):+.2%}（{pnl:+,.0f} 元）")
        lines.append(f"  未實現合計 {tot:+,.0f} 元（未扣出場成本）")
    elif not ent and not sw_today:
        lines.append("目前沒有持股")
    if book["pending"]:
        lines.append(f"明天開盤待進場：{len(book['pending'])} 筆（見波段掃描）")
    return "\n".join(lines)


def week_range(today: date) -> tuple[date, date]:
    start = today - timedelta(days=today.weekday())
    return start, start + timedelta(days=4)


def last_trading_day_of_week(today: date) -> bool:
    d = today + timedelta(days=1)
    while not S.is_trading_day(d):
        d += timedelta(days=1)
    return d.isocalendar()[1] != today.isocalendar()[1]


def weekly_report(today: date) -> str:
    a, b = week_range(today)
    lines = [f"📊 本週實測成績 {a:%m/%d}–{b:%m/%d}"]
    dt = [r for r in _read_csv(DAYTRADE) if a <= date.fromisoformat(r["日期"]) <= b]
    lines += ["", "⚡【當沖】"]
    obs = [r for r in dt if "觀察" in str(r["策略"])]
    dt = [r for r in dt if "觀察" not in str(r["策略"])]
    if obs:
        lines.append(f"👀 觀察中（不計成績）：{_stats([float(r['扣成本報酬']) for r in obs])}")
    if dt:
        rets = [float(r["扣成本報酬"]) for r in dt]
        pnl = sum(float(r["扣成本報酬"]) * dt_size(r["策略"]) for r in dt)
        lines.append(f"全部：{_stats(rets)}｜照建議部位試算 {pnl:+,.0f} 元")
        for k in sorted({r["策略"] for r in dt}):
            rr = [float(r["扣成本報酬"]) for r in dt if r["策略"] == k]
            lines.append(f"  {k}：{_stats(rr)}")
        best = max(dt, key=lambda r: float(r["扣成本報酬"]))
        worst = min(dt, key=lambda r: float(r["扣成本報酬"]))
        lines.append(f"  最好 {best['日期'][5:].replace('-', '/')} {best['代號']} {best['名稱']} {float(best['扣成本報酬']):+.2%}"
                     f"｜最差 {worst['日期'][5:].replace('-', '/')} {worst['代號']} {worst['名稱']} {float(worst['扣成本報酬']):+.2%}")
    else:
        lines.append("本週沒有當沖交易")
    try:
        bt = json.loads((S.ROOT / "daytrade_params.json").read_text(encoding="utf-8")).get("strategies", {})
        for k, v in bt.items():
            t = v.get("test", {})
            if t:
                lines.append(f"  📐 回測對照｜{v.get('label', k)[:18]}…：勝率 {t['win']:.0%}｜每筆 {t['exp']:+.2%}")
    except Exception:  # noqa: BLE001
        pass
    on = [r for r in _read_csv(OVERNIGHT) if a <= date.fromisoformat(r["賣出日"]) <= b]
    lines += ["", "🌙【隔日沖】"]
    if on:
        rets = [float(r["扣成本報酬"]) for r in on]
        lines.append(f"全部：{_stats(rets)}｜每檔 {DT_SIZE / 1e4:g} 萬試算 {sum(rets) * DT_SIZE:+,.0f} 元")
    else:
        lines.append("本週沒有隔日沖交易")
    rb = [r for r in _read_csv(REBOUND) if a <= date.fromisoformat(r["賣出日"]) <= b]
    if rb:
        rets = [float(r["扣成本報酬"]) for r in rb]
        lines += ["", "🔻【超跌搶反彈】", f"本週出場：{_stats(rets)}｜每檔 20 萬試算 {sum(rets) * 200000:+,.0f} 元",
                  "  📐 回測對照：勝率約 35–40%｜每筆 +2.1～2.8%"]
    try:
        t = json.loads((S.ROOT / "overnight_params.json").read_text(encoding="utf-8"))["test"]
        lines.append(f"  📐 回測對照：勝率 {t['win']:.0%}｜每筆 {t['exp']:+.2%}")
    except Exception:  # noqa: BLE001
        pass
    sw = [r for r in _read_csv(SWING) if a <= date.fromisoformat(r["出場日"]) <= b]
    lines += ["", f"📈【波段】（本金 {CAPITAL / 1e4:g} 萬紙上交易，本週已出場）"]
    if sw:
        rets = [float(r["報酬"]) for r in sw]
        pnl = sum(float(r["損益"]) for r in sw)
        lines.append(f"全部：{_stats(rets)}｜已實現 {pnl:+,.0f} 元（{pnl / CAPITAL:+.2%}）")
        for k in sorted({r["模式"] for r in sw}):
            rr = [float(r["報酬"]) for r in sw if r["模式"] == k]
            lines.append(f"  {k}：{_stats(rr)}")
    else:
        lines.append("本週沒有出場的波段交易")
    book = _load_book()
    if book["open"]:
        lines.append(f"持有中 {len(book['open'])} 筆：" + "、".join(
            f"{MODE_NAME.get(q['mode'], q['mode'])} {'/'.join(list(q['long']) + list(q['short']))}" for q in book["open"]))
    try:
        bt = json.loads((S.ROOT / "best_params.json").read_text(encoding="utf-8")).get("test", {})
        for k, t in bt.items():
            lines.append(f"  📐 回測對照｜{k}：勝率 {t['win']:.0%}｜每筆 {t['exp']:+.2%}")
    except Exception:  # noqa: BLE001
        pass
    alls = [r for r in _read_csv(SWING) if date.fromisoformat(r["出場日"]) <= today]
    alld = [r for r in _read_csv(DAYTRADE) if date.fromisoformat(r["日期"]) <= today]
    lines += ["", "【開始實測至今】",
              f"當沖：{_stats([float(r['扣成本報酬']) for r in alld])}",
              f"隔日沖：{_stats([float(r['扣成本報酬']) for r in _read_csv(OVERNIGHT) if date.fromisoformat(r['賣出日']) <= today])}",
              f"超跌搶反彈：{_stats([float(r['扣成本報酬']) for r in _read_csv(REBOUND) if date.fromisoformat(r['賣出日']) <= today])}",
              f"波段：{_stats([float(r['報酬']) for r in alls])}｜已實現 {sum(float(r['損益']) for r in alls):+,.0f} 元",
              "", "實測成績用訊號價格計算，未含實際下單的滑價；樣本少時勝率波動大，至少看 4 週再判斷"]
    return "\n".join(lines)
