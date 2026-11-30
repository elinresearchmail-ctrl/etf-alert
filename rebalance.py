"""事件型策略：指數／ETF 成分股調整通知。

1. 台灣 50（0050／006208 追蹤的富時台灣 50）換股預估
   - 依「市值排名」預估：非成分股排到第 40 名以內 → 預估納入；成分股掉到第 61 名以後 → 預估剔除
   - 另列「觀察名單」：非成分股第 41–50 名、成分股第 51–60 名（離門檻不遠）
   - 市值 = 已發行普通股數（證交所公司基本資料）× 最近收盤價；成分股清單從 006208（同指數）持股抓
2. 事件行事曆：台灣 50、MSCI、高股息 ETF 的換股月份與生效日，事件前提醒

通知時機（每個交易日收盤後跑）：
  - 預估納入／剔除名單有變動 → 馬上通知
  - 每週一 → 週報（預估名單＋觀察名單＋未來 30 天事件）
  - 事件生效日前 5 個交易日內 → 每天提醒

僅為依公開規則的預估，實際以指數公司公告為準；未經回測，不構成投資建議。

  python rebalance.py          # 正常執行（照上面規則決定要不要發）
  python rebalance.py report   # 不管規則，直接發一份完整報告（測試用）
"""
from __future__ import annotations

import calendar
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone

import sector_strategy as S

TPE = timezone(timedelta(hours=8))
STATE = S.ROOT / "rebalance_state.json"
ADD_RANK, DEL_RANK = 40, 61          # 富時台灣 50 換股門檻（納入 ≤40、剔除 ≥61）
WATCH_ADD, WATCH_DEL = 50, 51        # 觀察名單：非成分股 41–50 名、成分股 51–60 名


# ---------------------------------------------------------------- 日期工具
def nth_weekday(y: int, m: int, weekday: int, n: int) -> date:
    """y 年 m 月第 n 個星期幾（weekday：0=一 … 4=五）。"""
    first = date(y, m, 1)
    d = first + timedelta(days=(weekday - first.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def last_business_day(y: int, m: int) -> date:
    d = date(y, m, calendar.monthrange(y, m)[1])
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def events(today: date, days: int = 60) -> list[tuple[date, str, str]]:
    """未來 days 天內的換股事件（生效日為「通常」的日期，實際以公告為準）。"""
    out = []
    for k in range(0, 4):
        y, m = (today.year + (today.month - 1 + k) // 12), (today.month - 1 + k) % 12 + 1
        if m in (3, 6, 9, 12):
            out.append((nth_weekday(y, m, 4, 3), "台灣50（0050／006208）",
                        "季度審核，通常月初公布、第三個星期五收盤後生效"))
        if m in (2, 5, 8, 11):
            out.append((last_business_day(y, m), "MSCI 台灣指數",
                        "季度審核，通常月中公布、月底最後一個交易日收盤生效"))
        if m in (6, 12):
            out.append((nth_weekday(y, m, 4, 3), "0056 元大高股息", "半年調整（通常 6、12 月）"))
        if m in (5, 11):
            out.append((last_business_day(y, m), "00878 國泰永續高股息", "半年調整（通常 5、11 月，跟 MSCI 同步）"))
        if m in (5, 12):
            out.append((nth_weekday(y, m, 4, 3), "00919 群益台灣精選高息", "半年調整（通常 5、12 月）"))
    return sorted(e for e in out if today <= e[0] <= today + timedelta(days=days))


def trading_days_between(a: date, b: date) -> int:
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        if S.is_trading_day(d):
            n += 1
    return n


# ---------------------------------------------------------------- 資料
def market_caps() -> tuple[dict, dict]:
    """上市普通股市值排名。回傳 ({代號: 市值}, {代號: 名稱})。"""
    shares, names = {}, {}
    for r in S._get_json("https://openapi.twse.com.tw/v1/opendata/t187ap03_L"):
        c = str(r.get("公司代號", "")).strip()
        n = S._num(r.get("已發行普通股數或TDR原股發行股數"))
        if re.fullmatch(r"[1-9]\d{3}", c) and n:
            shares[c] = n
            names[c] = str(r.get("公司簡稱", "")).strip()
    _, rows = S.fetch_today_official()
    caps = {c: shares[c] * rows[c]["close"] for c in shares if c in rows and rows[c].get("close")}
    if len(caps) < 300:  # 備援：openapi 收盤行情
        for r in S._get_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"):
            c, px = str(r.get("Code", "")).strip(), S._num(r.get("ClosingPrice"))
            if c in shares and px and c not in caps:
                caps[c] = shares[c] * px
    return caps, names


def moneydj_members(names: dict) -> set:
    """MoneyDJ 0050 全部持股（只有名稱）→ 用證交所公司簡稱對回代號。"""
    html = S._get_text("https://www.moneydj.com/ETF/X/Basic/Basic0007a.xdjhtm?etfid=0050.TW")
    m = re.search(r"(\d{4}/\d{1,2}/\d{1,2})", html)
    moneydj_members.date = m.group(1) if m else ""
    found = set()
    for c, n in names.items():
        if n and re.search(r">\s*" + re.escape(n) + r"\s*<", html):
            found.add(c)
    return found


def tw50_members(names: dict | None = None) -> tuple[set, str]:
    """目前台灣 50 成分股：先自動抓（MoneyDJ 0050 持股 → zdsetf 006208／0050），都失敗才用 repo 裡的 tw50.txt。"""
    if names:
        try:
            codes = moneydj_members(names)
            if 45 <= len(codes) <= 55:
                return codes, f"MoneyDJ 0050 持股 {getattr(moneydj_members, 'date', '')}".strip()
            print("MoneyDJ 對到", len(codes), "檔，不採用")
        except Exception as e:  # noqa: BLE001
            print("MoneyDJ 抓取失敗：", e)
    import urllib.request
    for etf in ("006208", "0050"):
        try:
            req = urllib.request.Request(f"https://zdsetf.com/api/etfs/{etf}/snapshot",
                                         headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "zh-TW"})
            with urllib.request.urlopen(req, timeout=60) as r:
                d = json.loads(r.read().decode("utf-8"))
            hold = d.get("holdings") or d.get("positions") or d.get("stocks") or []
            codes = {str(h.get("stock_code") or h.get("code") or h.get("ticker") or "").strip() for h in hold}
            codes = {c for c in codes if re.fullmatch(r"[1-9]\d{3}", c)}
            if len(codes) >= 45:
                return codes, etf
        except Exception as e:  # noqa: BLE001
            print(etf, "持股抓取失敗：", e)
    f = S.ROOT / "tw50.txt"
    if f.exists():
        codes = set(re.findall(r"^\s*([1-9]\d{3})\b", f.read_text(encoding="utf-8"), re.M))
        if len(codes) >= 45:
            return codes, "tw50.txt（手動清單）"
    return set(), ""


# ---------------------------------------------------------------- 主程式
def analyze():
    caps, names = market_caps()
    members, src = tw50_members(names)
    rank = {c: k for k, (c, _) in enumerate(sorted(caps.items(), key=lambda x: -x[1]), 1)}
    nm = lambda c: f"{c} {names.get(c, '')}".strip()  # noqa: E731
    if not members:
        return {"ok": False, "rank": rank, "nm": nm}
    adds = sorted((c for c in rank if c not in members and rank[c] <= ADD_RANK), key=rank.get)
    dels = sorted((c for c in members if rank.get(c, 999) >= DEL_RANK), key=lambda c: rank.get(c, 999))
    w_add = sorted((c for c in rank if c not in members and ADD_RANK < rank[c] <= WATCH_ADD), key=rank.get)
    w_del = sorted((c for c in members if WATCH_DEL <= rank.get(c, 999) < DEL_RANK), key=lambda c: rank.get(c, 999))
    return {"ok": True, "src": src, "rank": rank, "nm": nm, "adds": adds, "dels": dels,
            "w_add": w_add, "w_del": w_del, "n_members": len(members)}


def build_message(a, today: date, reason: str) -> str:
    rk, nm = a["rank"], a["nm"]
    lines = [f"📅 成分股調整｜{reason}", ""]
    if a["ok"]:
        lines.append(f"【台灣50 換股預估】（市值排名，成分股 {a['n_members']} 檔，來源 {a['src']}）")
        lines.append("🟢 預估納入（非成分股、市值第 40 名內）：")
        lines += [f"  {nm(c)}｜第 {rk[c]} 名" for c in a["adds"]] or ["  無"]
        lines.append("🔴 預估剔除（成分股、市值第 61 名後）：")
        lines += [f"  {nm(c)}｜第 {rk.get(c, '—')} 名" for c in a["dels"]] or ["  無"]
        if a["w_add"] or a["w_del"]:
            lines.append("👀 觀察名單（離門檻不遠）：")
            lines += [f"  ↑ {nm(c)}｜第 {rk[c]} 名（差 {rk[c] - ADD_RANK} 名納入）" for c in a["w_add"]]
            lines += [f"  ↓ {nm(c)}｜第 {rk[c]} 名（差 {DEL_RANK - rk[c]} 名剔除）" for c in a["w_del"]]
        lines.append("ℹ️ 成分股清單若還沒更新到最新一次換股，換股生效後幾天內的預估會暫時不準")
        lines += ["", "💡 常見做法：預估納入的股票，被動基金會在生效日收盤前買進，常提前反映；",
                  "   公布後到生效日前偏多、生效日當天收盤常是賣點。預估剔除反之。"]
    else:
        lines.append("⚠️ 抓不到目前台灣50成分股清單，這次只列市值前 45 名供參考：")
        lines.append("  " + "、".join(nm(c) for c, r in sorted(rk.items(), key=lambda x: x[1])[:45]))
    ev = events(today)
    lines += ["", "【未來 60 天換股事件】（日期為通常的生效日，以公告為準）"]
    for d, name, note in ev:
        left = trading_days_between(today, d)
        lines.append(f"  {d:%m/%d}（約 {left} 個交易日後）{name}｜{note}")
    if not ev:
        lines.append("  無")
    lines += ["", "依公開規則預估，未經回測，實際以指數公司公告為準；不構成投資建議"]
    return "\n".join(lines)


def main():
    force = len(sys.argv) > 1 and sys.argv[1] == "report"
    today = datetime.now(TPE).date()
    if not force and not S.is_trading_day(today):
        print("今天休市，不檢查")
        return
    a = analyze()
    key = {"adds": a.get("adds", []), "dels": a.get("dels", [])}
    old = {}
    if STATE.exists():
        try:
            old = json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    changed = a["ok"] and key != {"adds": old.get("adds", []), "dels": old.get("dels", [])}
    soon = [e for e in events(today, 10) if trading_days_between(today, e[0]) <= 5]
    reason = None
    if force:
        reason = "完整報告"
    elif changed and old:
        reason = "預估名單有變動"
    elif today.weekday() == 0:
        reason = "每週一週報"
    elif soon:
        reason = "、".join(f"{n} {d:%m/%d} 生效" for d, n, _ in soon) + "，生效前提醒"
    elif not old and a["ok"]:
        reason = "第一次執行"
    if reason:
        msg = build_message(a, today, reason)
        print(msg)
        S.send_telegram(msg)
    else:
        print("今天沒有需要通知的事")
    if a["ok"]:
        STATE.write_text(json.dumps({**key, "updated": str(today)}, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
