"""Telegram 查詢：在機器人輸入股票代號（例如 2330），回覆這檔目前的狀態。

內容：即時價與漲跌停、5／10／20／60 日線位置與排列、20 日強弱、所屬族群與階段、
台灣 50 成分股／換股預估、今天的當沖紀錄、波段紙上部位。
"""
from __future__ import annotations

import csv
import json
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import sector_strategy as S

TPE = timezone(timedelta(hours=8))
HELP = ("🔎 查詢方式：直接輸入股票代號，例如 2330\n"
        "會回覆：現價、漲跌停、均線位置、族群階段、台灣50換股預估、今天的當沖紀錄、波段持股")


def _quote(code: str) -> dict | None:
    for ex in ("tse", "otc"):
        url = (f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch={ex}_{code}.tw"
               f"&_={int(time.time() * 1000)}")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0",
                                                   "Referer": "https://mis.twse.com.tw/stock/index.jsp"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                arr = json.loads(r.read().decode("utf-8")).get("msgArray") or []
        except Exception as e:  # noqa: BLE001
            print("quote error", e)
            continue
        for m in arr:
            z = S._num(m.get("z")) or S._num(str(m.get("b", "")).split("_")[0]) or S._num(m.get("y"))
            if z:
                return {"name": m.get("n", ""), "price": z, "prev": S._num(m.get("y")), "open": S._num(m.get("o")),
                        "high": S._num(m.get("h")), "low": S._num(m.get("l")), "date": m.get("d"), "time": m.get("t")}
    return None


def _limits(prev: float) -> tuple[float, float]:
    import math
    up, dn = prev * 1.1, prev * 0.9
    return (round(math.floor(round(up / S.tick(up), 6)) * S.tick(up), 2),
            round(math.ceil(round(dn / S.tick(dn), 6)) * S.tick(dn), 2))


def lookup(code: str) -> str:
    code = code.strip().upper()
    sectors = S.load_sectors()
    sec = next((n for n, cs in sectors.items() if code in cs), None)
    q = _quote(code)
    lines = []
    name = (q or {}).get("name", "")
    lines.append(f"📊 {code} {name}".strip())
    if q and q.get("prev"):
        chg = q["price"] / q["prev"] - 1
        up, dn = _limits(q["prev"])
        mark = "（漲停）" if q["price"] >= up else "（跌停）" if q["price"] <= dn else ""
        lines.append(f"現價 {q['price']:g}（{chg:+.2%}）{mark}｜昨收 {q['prev']:g}｜漲停 {up:g}／跌停 {dn:g}"
                     + (f"｜{q['time']}" if q.get("time") else ""))
    else:
        lines.append("⚠️ 查不到即時報價（代號錯了，或不是上市櫃股票）")

    # 均線（日線＋今天的即時價）
    hist = S.fetch_history([code], "1y", adjust=False).get(code)
    if hist is not None and len(hist) > 60:
        close = hist["close"].copy()
        today = datetime.now(TPE).date()
        if q and q.get("date") == today.strftime("%Y%m%d"):
            close.loc[pd_ts(today)] = q["price"]
        cl = float(close.iloc[-1])
        ma = {n: float(close.rolling(n).mean().iloc[-1]) for n in (5, 10, 20, 60)}
        above = [f"{n}日" for n in (5, 10, 20, 60) if cl > ma[n]]
        below = [f"{n}日" for n in (5, 10, 20, 60) if cl <= ma[n]]
        align = "多頭排列 ✅" if ma[5] > ma[10] > ma[20] else "空頭排列 🔻" if ma[5] < ma[10] < ma[20] else "均線糾結"
        lines.append(f"均線：5日 {ma[5]:.2f}｜10日 {ma[10]:.2f}｜20日 {ma[20]:.2f}｜60日 {ma[60]:.2f}")
        lines.append(f"  站上：{'、'.join(above) or '無'}｜跌破：{'、'.join(below) or '無'}｜{align}")
        r20 = cl / float(close.iloc[-21]) - 1
        hi20 = float(close.iloc[-20:].max())
        lines.append(f"20日漲跌 {r20:+.1%}｜距20日高點 {cl / hi20 - 1:+.1%}")
        if cl > ma[5] and cl > ma[10]:
            lines.append("波段規則：✅ 站上 5、10 日線（符合做多的均線條件）")
        elif cl < ma[5] and cl < ma[10]:
            lines.append("波段規則：🔻 跌破 5、10 日線（符合放空的均線條件）")
        else:
            lines.append("波段規則：⏸ 夾在 5、10 日線之間，做多、放空都不符合")
    # 族群
    if sec:
        try:
            members = sectors[sec]
            h = S.fetch_history(members, "1y", adjust=False)
            p = S.build_panel(h)
            i = len(p["close"].index) - 1
            row = next((x for x in S.sector_table(p, {sec: members}, i) if x["sector"] == sec), None)
            if row:
                stage = "起跌" if row["short_stage"] else row["stage"]
                rank = row["rank"].index(code) + 1 if code in row["rank"] else "—"
                lines.append(f"族群：{sec}｜{stage}｜20日 {row['ret20']:+.1%}｜量能 {row['value_ratio']:.1f}x"
                             f"｜這檔在族群裡第 {rank}/{len(row['rank'])} 強（以昨收計）")
        except Exception as e:  # noqa: BLE001
            print("sector error", e)
            lines.append(f"族群：{sec}")
    else:
        lines.append("族群：不在族群清單（sectors.yaml）裡")
    # 台灣 50
    try:
        members = set(re.findall(r"^\s*([1-9]\d{3})\b", (S.ROOT / "tw50.txt").read_text(encoding="utf-8"), re.M))
        st = json.loads((S.ROOT / "rebalance_state.json").read_text(encoding="utf-8")) \
            if (S.ROOT / "rebalance_state.json").exists() else {}
        if code in st.get("adds", []):
            lines.append("台灣50：🟢 預估納入")
        elif code in st.get("dels", []):
            lines.append("台灣50：🔴 預估剔除")
        elif code in members:
            lines.append("台灣50：成分股")
    except Exception:  # noqa: BLE001
        pass
    # 今天的當沖紀錄、波段紙上部位
    today_s = datetime.now(TPE).strftime("%Y-%m-%d")
    f = S.ROOT / "journal" / "daytrade.csv"
    if f.exists():
        with f.open(encoding="utf-8") as fh:
            rows = [r for r in csv.DictReader(fh) if r["代號"] == code]
        if rows:
            last = rows[-1]
            lines.append(f"當沖紀錄：最近 {last['日期'][5:].replace('-', '/')} {last['策略']} {last['方向']} "
                         f"{last['進場價']}→{last['出場價']} {float(last['扣成本報酬']):+.2%}"
                         + (f"（共 {len(rows)} 筆）" if len(rows) > 1 else ""))
    b = S.ROOT / "journal" / "swing_book.json"
    if b.exists():
        try:
            book = json.loads(b.read_text(encoding="utf-8"))
            for pos in book.get("open", []):
                if code in pos["long"] or code in pos["short"]:
                    side = "多" if code in pos["long"] else "空"
                    lines.append(f"波段紙上部位：{side}單 {pos['entry_date'][5:].replace('-', '/')} 進場 @{pos['entry'][code]:g}"
                                 + (f"｜明天開盤出場（{pos['exit_why']}）" if pos.get("exit_why") else ""))
            for sig in book.get("pending", []):
                if code in (sig.get("long") or []) or code == sig.get("short") or code in (sig.get("short") or []):
                    lines.append("波段：今天有進場訊號，明天開盤進場")
        except Exception:  # noqa: BLE001
            pass
    lines.append("僅供參考，不構成投資建議")
    return "\n".join(lines)


def pd_ts(d):
    import pandas as pd
    return pd.Timestamp(d)


if __name__ == "__main__":
    import sys
    print(lookup(sys.argv[1] if len(sys.argv) > 1 else "2330"))
