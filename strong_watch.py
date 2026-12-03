"""強勢股追蹤：strong_watch.yaml 的股票
1) watch_codes()：給當沖盯盤／回測當股票池
2) report()：收盤後的「🔥 強勢股追蹤」——今天轉強、強勢多頭、轉弱
"""
from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parent
FILE = ROOT / "strong_watch.yaml"


def load() -> list[tuple[str, str, str]]:
    """[(族群, 代號, 名稱)]；檔案不在或格式錯就回傳空的。"""
    try:
        raw = yaml.safe_load(FILE.read_text(encoding="utf-8")) or {}
    except Exception as e:  # noqa: BLE001
        print("強勢股清單讀取失敗：", e)
        return []
    out = []
    for g, items in raw.items():
        for it in items or []:
            m = re.match(r"^\s*(\d{4,6})\s*(.*)$", str(it))
            if m:
                out.append((str(g), m.group(1), m.group(2).strip() or m.group(1)))
    return out


def watch_codes() -> set[str]:
    return {c for _, c, _ in load()}


def _state(df: pd.DataFrame, i: int) -> dict:
    c = df["close"]
    m5, m10, m20, m60 = (c.rolling(n).mean().iloc[i] for n in (5, 10, 20, 60))
    C = c.iloc[i]
    return {"c": C, "m5": m5, "m10": m10, "m20": m20, "m60": m60,
            "above510": C > m5 and C > m10, "align": C > m5 > m10 > m20 > m60, "above20": C > m20}


def classify(df: pd.DataFrame) -> dict | None:
    if df is None or len(df) < 65:
        return None
    now, prev = _state(df, -1), _state(df, -2)
    c, v = df["close"], df["volume"]
    chg = c.iloc[-1] / c.iloc[-2] - 1
    r20 = c.iloc[-1] / c.iloc[-21] - 1
    vr = v.iloc[-1] / v.iloc[-6:-1].mean() if v.iloc[-6:-1].mean() > 0 else np.nan
    hi20 = df["high"].iloc[-21:-1].max()
    tags = []
    if now["above510"] and not prev["above510"]:
        tags.append("剛站上5、10日線")
    if now["align"] and not prev["align"]:
        tags.append("轉為多頭排列")
    if c.iloc[-1] > hi20:
        tags.append("突破20日高")
    if vr >= 1.5:
        tags.append(f"量增{vr:.1f}倍")
    if chg >= 0.095:
        tags.append("漲停")
    weak = []
    if prev["c"] > prev["m10"] and now["c"] < now["m10"]:
        weak.append("跌破10日線")
    if prev["above20"] and not now["above20"]:
        weak.append("跌破月線")
    if now["c"] < now["m5"] < now["m10"] < now["m20"] and not (prev["c"] < prev["m5"] < prev["m10"] < prev["m20"]):
        weak.append("轉為空頭排列")  # 只列「今天發生」的，已經弱很久的不重複列
    if now["align"]:
        kind = "strong"
    elif any(t in tags for t in ("剛站上5、10日線", "轉為多頭排列", "突破20日高")) and now["above510"]:
        kind = "turn_up"
    elif weak:
        kind = "weak"
    else:
        kind = "flat"
    if kind == "strong" and any(t in tags for t in ("轉為多頭排列", "突破20日高")):
        kind = "turn_up"
    return {"kind": kind, "close": float(c.iloc[-1]), "chg": float(chg), "r20": float(r20), "tags": tags,
            "weak": weak, "bias": float(now["c"] / now["m20"] - 1)}


def report(hist: dict[str, pd.DataFrame], day_label: str) -> str | None:
    items = load()
    if not items:
        return None
    seen, rows = set(), []
    for g, code, name in items:
        if code in seen:
            continue
        seen.add(code)
        r = classify(hist.get(code))
        if r:
            rows.append((g, code, name, r))
    if not rows:
        return None
    fmt = lambda x: f"{x:.2f}".rstrip("0").rstrip(".")  # noqa: E731
    up = sorted([x for x in rows if x[3]["kind"] == "turn_up"], key=lambda x: -x[3]["chg"])
    strong = sorted([x for x in rows if x[3]["kind"] == "strong"], key=lambda x: -x[3]["r20"])
    weak = [x for x in rows if x[3]["kind"] == "weak"]
    lines = [f"🔥 強勢股追蹤 {day_label}｜{len(rows)} 檔：轉強 {len(up)}、強勢多頭 {len(strong)}、轉弱 {len(weak)}"]
    if up:
        lines += ["", "🚀 今天轉強（波段可留意，隔天開盤不追漲停）"]
        lines += [f"  {c} {n}［{g}］{fmt(r['close'])}（{r['chg']:+.1%}）｜{'、'.join(r['tags'])}" for g, c, n, r in up]
    if strong:
        lines += ["", "💪 強勢多頭（站上5、10、20、60日線且多頭排列，沿5日線操作）"]
        for g, c, n, r in strong:
            warn = "｜⚠️ 離月線 +{:.0%} 乖離大".format(r["bias"]) if r["bias"] >= 0.15 else ""
            lines.append(f"  {c} {n}［{g}］{fmt(r['close'])}｜20日 {r['r20']:+.0%}{warn}")
    if weak:
        lines += ["", "⚠️ 轉弱（手上有的留意出場）"]
        lines += [f"  {c} {n}［{g}］{fmt(r['close'])}（{r['chg']:+.1%}）｜{'、'.join(r['weak'])}" for g, c, n, r in weak]
    lines += ["", "清單在 strong_watch.yaml｜僅為規則整理，不構成投資建議"]
    return "\n".join(lines)


# ---------------------------------------------------------------- 全市場強勢股雷達
RADAR_N = 300   # 掃成交值前幾大
RADAR_SHOW = 25  # 最多列幾檔


def stock_names() -> dict[str, str]:
    import sector_strategy as S
    names = {}
    for url, kc, kn in (("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", "Code", "Name"),
                        ("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
                         "SecuritiesCompanyCode", "CompanyName")):
        try:
            for r in S._get_json(url) or []:
                c, n = str(r.get(kc, "")).strip(), str(r.get(kn, "")).strip()
                if c and n:
                    names[c] = n
        except Exception as e:  # noqa: BLE001
            print("股名抓取失敗：", url, e)
    for _, c, n in load():
        names.setdefault(c, n)
    return names


def radar_one(df: pd.DataFrame) -> dict | None:
    """強勢股指標：創新高／接近新高、站上5、10日線、多頭排列、月線上揚、量增、20日強度。"""
    if df is None or len(df) < 65:
        return None
    c, h, v = df["close"], df["high"], df["volume"]
    C, P = float(c.iloc[-1]), float(c.iloc[-2])
    ma = {n: c.rolling(n).mean() for n in (5, 10, 20, 60)}
    m5, m10, m20, m60 = (float(ma[n].iloc[-1]) for n in (5, 10, 20, 60))
    pm5, pm10 = float(ma[5].iloc[-2]), float(ma[10].iloc[-2])
    hi_y = float(h.iloc[-251:-1].max()) if len(h) > 30 else np.nan  # 前一天為止的一年高點
    hi60 = float(h.iloc[-61:-1].max())
    vr = float(v.iloc[-1] / v.iloc[-6:-1].mean()) if v.iloc[-6:-1].mean() > 0 else 0.0
    r20 = C / float(c.iloc[-21]) - 1
    tags, score = [], 0
    if C >= hi_y:
        tags.append("創一年新高"); score += 3
    elif C >= hi60:
        tags.append("創60日新高"); score += 2
    elif C >= hi60 * 0.97:
        tags.append(f"離60日高 {C / hi60 - 1:+.1%}"); score += 1
    above5, above10 = C > m5, C > m10
    if above5 and above10:
        score += 1
        if not (P > pm5 and P > pm10):
            tags.append("剛站上5、10日線"); score += 1
        else:
            tags.append("站上5、10日線")
    elif above5:
        tags.append("站上5日線")
    if C > m5 > m10 > m20 > m60:
        tags.append("多頭排列"); score += 2
    if m20 > float(ma[20].iloc[-6]):
        score += 1  # 月線上揚
    if vr >= 1.5 and C > P:
        tags.append(f"價漲量增{vr:.1f}倍"); score += 1
    if C / P - 1 >= 0.095:
        tags.append("漲停")
    if not (above5 or above10):
        return None  # 只列站上5日或10日線的
    return {"close": C, "chg": C / P - 1, "r20": r20, "score": score, "tags": tags, "bias": C / m20 - 1}


def radar(hist: dict, names: dict, day_label: str, watch: set) -> str | None:
    rows = []
    for code, df in hist.items():
        try:
            r = radar_one(df)
        except Exception:  # noqa: BLE001
            r = None
        if r:
            rows.append((code, r))
    if not rows:
        return None
    allrows, rows = rows, [x for x in rows if x[1]["score"] >= 4]
    if not rows:
        rows = allrows[:0]
    # 20 日強度排前 20% 的多加 1 分
    cut = np.percentile([r["r20"] for _, r in rows], 80)
    for _, r in rows:
        if r["r20"] >= cut:
            r["score"] += 1
            r["tags"].append(f"20日強度前20%（{r['r20']:+.0%}）")
    rows.sort(key=lambda x: (-x[1]["score"], -x[1]["r20"]))
    fmt = lambda x: f"{x:.2f}".rstrip("0").rstrip(".")  # noqa: E731
    newhi = [x for x in rows if any("新高" in t or "離60日高" in t for t in x[1]["tags"])]
    fresh = [x for x in rows if "剛站上5、10日線" in x[1]["tags"] and x not in newhi]
    lines = [f"🔭 全市場強勢股雷達 {day_label}｜成交值前 {RADAR_N} 大：站上5日或10日線 {len(allrows)} 檔，"
             f"強勢分數≥4 的 {len(rows)} 檔"]

    def line(code, r):
        star = "⭐" if code in watch else ""
        warn = "｜⚠️乖離大" if r["bias"] >= 0.2 else ""
        return (f"  {star}{code} {names.get(code, '')} {fmt(r['close'])}（{r['chg']:+.1%}）"
                f"｜{r['score']}分｜{'、'.join(r['tags'])}{warn}")

    if newhi:
        lines += ["", "🏔 創新高／接近新高"] + [line(c, r) for c, r in newhi[:15]]
    if fresh:
        lines += ["", "🚀 剛站上5、10日線"] + [line(c, r) for c, r in fresh[:10]]
    rest = [x for x in rows if x not in newhi and x not in fresh]
    if rest:
        lines += ["", "💪 其他強勢（多頭排列、量增）"] + [line(c, r) for c, r in rest[:max(0, RADAR_SHOW - 15)]]
    shown = {c for c, _ in newhi[:15] + fresh[:10] + rest[:max(0, RADAR_SHOW - 15)]}
    others = [(c, r) for c, r in sorted(allrows, key=lambda x: -x[1]["r20"]) if c not in shown]
    if others:
        head = f"📋 其他站上5日或10日線（{len(others)} 檔，依20日漲幅）"
        body, size = [], len("\n".join(lines)) + len(head) + 400
        for c, r in others:
            item = f"{c}{names.get(c, '')}{'⭐' if c in watch else ''}"
            if size + len(item) + 1 > 3800:  # Telegram 一則上限 4096 字
                body.append(f"…另外 {len(others) - len(body)} 檔")
                break
            body.append(item)
            size += len(item) + 1
        lines += ["", head, "、".join(body)]
    lines += ["", "⭐＝在你的強勢股追蹤清單｜分數：創一年新高+3、60日新高+2、接近+1、站上5/10日線+1、剛站上+1、"
                  "多頭排列+2、月線上揚+1、價漲量增+1、20日強度前20%+1",
              "僅為技術面規則整理，不構成投資建議"]
    return "\n".join(lines)
