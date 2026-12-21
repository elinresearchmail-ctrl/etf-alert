"""每日收盤掃描：族群強弱、階段變化、隔天的進場訊號，推到 Telegram（只發給你自己）。

歷史日線用 Yahoo 原始價（算均線用），當天那根一律用證交所／櫃買中心官方收盤資料覆蓋；
官方今天的資料還沒出來就不發訊號，只提醒。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import numpy as np

import paper
import os

import sector_strategy as S

TPE = timezone(timedelta(hours=8))


def load_names() -> dict[str, str]:
    names = {}
    for line in (S.ROOT / "sectors.yaml").read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*-\s*(\w+)\s*#\s*(.+)", line)
        if m:
            names[m.group(1)] = m.group(2).strip()
    return names


DONE = S.ROOT / "journal" / "scan_done.txt"   # 今天掃描發過了（排程補跑時不重發）


def main():
    if not S.is_trading_day(datetime.now(TPE)):
        print("今天休市，不掃描")
        return
    today0 = str(datetime.now(TPE).date())
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and DONE.exists() and DONE.read_text().strip() == today0:
        print("今天已經掃描發過了，不重發")
        return
    sectors = S.load_sectors()
    tuned = S.load_best_params()
    names = load_names()
    nm = lambda c: f"{c} {names.get(c, '')}".strip()  # noqa: E731
    codes = sorted({c for cs in sectors.values() for c in cs})
    today = datetime.now(TPE).date()

    day, official = S.fetch_today_official()
    hist = S.fetch_history(codes, "1y", adjust=False)
    if day is not None and day.date() == today:
        hist = S.merge_today(hist, day, official)
    p = S.build_panel(hist)
    i = len(p["close"].index) - 1
    last = p["close"].index[i].date()

    lines = [f"🧭 族群強弱掃描 {last:%m/%d}（收盤）"]
    if last != today or day is None or day.date() != today:
        lines.append(f"⚠️ 官方今日收盤資料還沒出來（最新 {last:%m/%d}），以下訊號僅供參考")

    cache = S.precompute(p, sectors)
    table = S.sector_table(p, sectors, i, cache)
    disp = lambda s: "起跌" if s["short_stage"] else s["stage"]  # noqa: E731
    prev = {s["sector"]: disp(s) for s in S.sector_table(p, sectors, i - 1, cache)}
    icon = {"起漲": "🚀", "分化": "🔀", "退潮": "🧊", "整理": "⏸"}
    lines += ["", "【族群排行】20日報酬｜量能｜站上月線｜階段"]
    show = table if len(table) <= 10 else table[:5] + table[-5:]
    for k, s in enumerate(show):
        if len(table) > 10 and k == 5:
            lines.append("⋯")
        hot = "🔥" if s["value_ratio"] >= S.PARAMS["VALUE_RATIO"] else ""
        chg = f"（原{prev[s['sector']]}）" if prev.get(s["sector"]) not in (None, disp(s)) else ""
        st = disp(s)
        who = f"最弱 {nm(s['rank'][-1])}" if s["short_stage"] else f"龍頭 {nm(s['rank'][0])}"
        lines.append(f"{'📉' if s['short_stage'] else icon[s['stage']]} {s['sector']} {s['ret20']:+.1%}｜{s['value_ratio']:.1f}x{hot}｜"
                     f"{s['breadth']:.0%}｜{st}{chg}｜{who}")

    warn = [s for s in table if s["stage"] == "退潮" and prev.get(s["sector"]) in ("起漲", "分化")]
    cover = [s for s in table if s["stage"] == "起漲" and prev.get(s["sector"]) == "起跌"]
    if warn:
        lines += ["", "【出場警示】龍頭今天跌破 20 日線"]
        lines += [f"🧊 {s['sector']}：{nm(s['rank'][0])} 收 {p['close'].iloc[i][s['rank'][0]]:.2f}，"
                  f"月線 {p['ma20'].iloc[i][s['rank'][0]]:.2f}" for s in warn]

    if cover:
        lines += ["", "【空單回補警示】族群轉強（7成以上站回月線）"]
        lines += [f"🚀 {s['sector']}：空單考慮回補" for s in cover]

    sigs = S.entry_signals(p, sectors, i, table=table)
    lines += ["", "【明天開盤的進場訊號】"]
    if not sigs:
        lines.append("今天沒有符合條件的訊號")
    for sig in sigs:
        size = S.size_position(p, sig, i, 1.0)
        if sig["mode"] == "空頭":
            lines.append(f"🐻 {sig['sector']}｜放空最弱股")
            for c in sig["short"]:
                cl = p["close"].iloc[i][c]
                ma = S.PARAMS["SHORT_EXIT_MA"]
                lines.append(f"  空 {nm(c)} 收 {cl:.2f}｜部位約總資金 {size['short'][c]:.0%}"
                             f"｜停損 {S.to_tick(cl * (1 + S.stop_pct(p, c, i, 'SHORT_STOP')), False):g} 或站回{ma[2:]}日線 {p[ma].iloc[i][c]:.2f}")
            lines.append("  ⚠️ 融券平盤以下不得放空：開盤低於今天收盤就不要追空")
        elif sig["mode"] == "拉回":
            c = sig["long"][0]
            cl = p["close"].iloc[i][c]
            ex = ("回到前高 " + f"{S.to_tick(sig['target'], False):g} 停利，跌破月線 {p['ma20'].iloc[i][c]:.2f} 出場"
                  if S.PARAMS["PULL_EXIT"] == "high" else
                  f"跌破{S.PARAMS['PULL_EXIT'][2:]}日線 {p[S.PARAMS['PULL_EXIT']].iloc[i][c]:.2f} 出場")
            lines.append(f"🔁 {sig['sector']}｜強勢股拉回")
            lines.append(f"  多 {nm(c)} 收 {cl:.2f}｜部位約總資金 {size['long'][c]:.0%}"
                         f"｜停損 {S.to_tick(cl * (1 - S.stop_pct(p, c, i, 'PULL_STOP')), True):g}｜{ex}")
        elif sig["mode"] == "多頭":
            lines.append(f"🚀 {sig['sector']}｜一起做多")
            for c in sig["long"]:
                cl = p["close"].iloc[i][c]
                lines.append(f"  多 {nm(c)} 收 {cl:.2f}｜部位約總資金 {size['long'][c]:.0%}"
                             f"｜停損 {S.to_tick(cl * (1 - S.stop_pct(p, c, i, 'LONG_STOP')), True):g} 或跌破{S.PARAMS['LONG_EXIT_MA'][2:]}日線 {p[S.PARAMS['LONG_EXIT_MA']].iloc[i][c]:.2f}")
        else:
            s, w = sig["long"][0], sig["short"]
            lines.append(f"🔀 {sig['sector']}｜多強空弱（近60日相關 {sig['corr']:.2f}）")
            lines.append(f"  多 {nm(s)} 收 {p['close'].iloc[i][s]:.2f}｜部位約總資金 {size['long'][s]:.0%}")
            lines.append(f"  空 {nm(w)} 收 {p['close'].iloc[i][w]:.2f}｜部位約總資金 {size['short'][w]:.0%}")
            ratio = S.ratio_series(p, s, w)
            lines.append(f"  比值 {ratio.iloc[i]:.3f} 創20日新高｜跌破20日均 {ratio.iloc[i - 19:i + 1].mean():.3f} 出場")
    if tuned:
        lines += ["", f"📌 使用策略篩選選出的策略：{'、'.join(S.PARAMS['MODES'])}"]
    lines += ["", f"規則：賺10%後改用5日線移動停利；{S.PARAMS['TIME_STOP_DAYS']}個交易日沒賺到"
                  f"{S.PARAMS['TIME_STOP_MIN']:.0%}就出場；空單連2天漲停就回補",
              "僅為策略規則的機械式篩選，不構成投資建議"]
    S.send_telegram("\n".join(lines))

    # ---- 實測成績：紙上交易更新＋今日報告（週最後一個交易日加發週報）
    official_ok = day is not None and day.date() == today and last == today
    events = []
    if official_ok:
        try:
            events = paper.update(p, sectors, i, sigs, cache, nm)
        except Exception as e:  # noqa: BLE001
            print("紙上交易更新失敗：", repr(e))
    try:
        S.send_telegram(paper.daily_report(today, events, p, i, nm, official_ok))
        if paper.last_trading_day_of_week(today):
            S.send_telegram(paper.weekly_report(today))
    except Exception as e:  # noqa: BLE001
        print("實測報告失敗：", repr(e))

    # ---- 強勢股追蹤（strong_watch.yaml）
    try:
        import strong_watch as SW
        wcodes = sorted(SW.watch_codes())
        if wcodes:
            wh = S.fetch_history(wcodes, "1y", adjust=False)
            if day is not None and day.date() == today:
                wh = S.merge_today(wh, day, official)
            msg = SW.report(wh, f"{last:%m/%d}")
            if msg:
                S.send_telegram(msg, only_owner=True)
    except Exception as e:  # noqa: BLE001
        print("強勢股追蹤失敗：", repr(e))

    # ---- 全市場強勢股雷達（成交值前 300 大）
    try:
        import daytrade as D
        import strong_watch as SW
        watch = SW.watch_codes()
        uni = sorted((set(D.top_value_codes(SW.RADAR_N)) | watch))
        rh = S.fetch_history(uni, "1y", adjust=False)
        if day is not None and day.date() == today:
            rh = S.merge_today(rh, day, official)
        names = SW.stock_names()
        try:
            SW.save_weak(rh, names, f"{last:%m/%d}")
        except Exception as e:  # noqa: BLE001
            print("空方觀察清單儲存失敗：", repr(e))
        for weak in (False, True):  # 先強勢、再弱勢（空方）；表格圖失敗就改發文字
            sent = False
            try:
                got = SW.radar_image(rh, names, f"{last:%m/%d}", watch, weak, f"/tmp/radar_{int(weak)}.png")
                if got:
                    sent = S.send_photo(got[0], got[1], only_owner=False)
            except Exception as e:  # noqa: BLE001
                print("雷達表格圖失敗：", repr(e))
            if not sent:
                msg = (SW.radar_weak if weak else SW.radar)(rh, names, f"{last:%m/%d}", watch)
                if msg:
                    S.send_telegram(msg, only_owner=False)
    except Exception as e:  # noqa: BLE001
        print("強勢股雷達失敗：", repr(e))
    # ---- RSI 過低提醒（搶反彈前兆）
    rsi_rows, rsi_names = [], {}
    try:
        import rebound as RB
        rsi_rows, rsi_names = RB.oversold_rows(rh), names
        msg = RB.oversold_report(rh, names, f"{last:%m/%d}", rows=rsi_rows)
        if msg:
            S.send_telegram(msg, only_owner=False)
    except Exception as e:  # noqa: BLE001
        print("RSI 過低提醒失敗：", repr(e))
    # ---- 收盤漲停榜（最早漲停排前面、帶族群、區分一字鎖／鎖死沒開／打開又鎖回）
    lu = None
    try:
        import limitup as LU
        lu = LU.collect(f"{today:%m/%d}")
        if lu:
            S.send_telegram(LU.text(lu), only_owner=False)
    except Exception as e:  # noqa: BLE001
        print("漲停榜失敗：", repr(e))
    DONE.parent.mkdir(exist_ok=True)
    DONE.write_text(today0)


if __name__ == "__main__":
    main()
