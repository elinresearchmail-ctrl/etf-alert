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
