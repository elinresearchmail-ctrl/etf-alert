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


# ---------------------------------------------------------------- 全市場弱勢股雷達（空方）
def weak_one(df: pd.DataFrame) -> dict | None:
    """空方指標：創新低／接近新低、跌破5、10日線、空頭排列、月線下彎、價跌量增、20日弱勢。"""
    if df is None or len(df) < 65:
        return None
    c, l, v = df["close"], df["low"], df["volume"]
    C, P = float(c.iloc[-1]), float(c.iloc[-2])
    ma = {n: c.rolling(n).mean() for n in (5, 10, 20, 60)}
    m5, m10, m20, m60 = (float(ma[n].iloc[-1]) for n in (5, 10, 20, 60))
    pm5, pm10, pm20 = float(ma[5].iloc[-2]), float(ma[10].iloc[-2]), float(ma[20].iloc[-2])
    lo_y = float(l.iloc[-251:-1].min())
    lo60 = float(l.iloc[-61:-1].min())
    vr = float(v.iloc[-1] / v.iloc[-6:-1].mean()) if v.iloc[-6:-1].mean() > 0 else 0.0
    r20 = C / float(c.iloc[-21]) - 1
    tags, score = [], 0
    if C <= lo_y:
        tags.append("創一年新低"); score += 3
    elif C <= lo60:
        tags.append("創60日新低"); score += 2
    elif C <= lo60 * 1.03:
        tags.append(f"離60日低 {C / lo60 - 1:+.1%}"); score += 1
    below5, below10 = C < m5, C < m10
    if below5 and below10:
        score += 1
        if not (P < pm5 and P < pm10):
            tags.append("剛跌破5、10日線"); score += 1
        else:
            tags.append("在5、10日線下")
    elif below5:
        tags.append("跌破5日線")
    if C < m20 and P >= pm20:
        tags.append("剛跌破月線"); score += 1
    if C < m5 < m10 < m20 < m60:
        tags.append("空頭排列"); score += 2
    if m20 < float(ma[20].iloc[-6]):
        score += 1  # 月線下彎
    if vr >= 1.5 and C < P:
        tags.append(f"價跌量增{vr:.1f}倍"); score += 1
    if C / P - 1 <= -0.095:
        tags.append("跌停")
    if not (below5 or below10):
        return None
    return {"close": C, "chg": C / P - 1, "r20": r20, "score": score, "tags": tags, "bias": C / m20 - 1}


# ---------------------------------------------------------------- 雷達：整理、文字、表格圖
MIN_RANGE = 0.02  # 近 20 日平均振幅低於 2% 的不列進空方（高鐵、亞泥這類，當沖空賺不到）


def _avg_range(df) -> float:
    try:
        x = df.iloc[-20:]
        return float(((x["high"] - x["low"]) / x["close"].shift(1).fillna(x["close"])).mean())
    except Exception:  # noqa: BLE001
        return 1.0


def _collect(hist: dict, weak: bool, names: dict | None = None):
    fn = weak_one if weak else radar_one
    allrows = []
    names = names or {}
    # 創新板（名稱帶「-創」）一般帳戶不一定能交易，多空都不列
    hist = {c: df for c, df in hist.items() if not str(names.get(c, "")).endswith("-創")}
    if weak:
        import sector_strategy as S
        hist = {c: df for c, df in hist.items() if not S.is_financial(c)}  # 空方避開金融股
        hist = {c: df for c, df in hist.items() if _avg_range(df) >= MIN_RANGE}
    for code, df in hist.items():
        try:
            r = fn(df)
        except Exception:  # noqa: BLE001
            r = None
        if r:
            allrows.append((code, r))
    if not allrows:
        return None
    if weak:
        cut = np.percentile([r["r20"] for _, r in allrows], 20)
        for _, r in allrows:
            if r["r20"] <= cut:
                r["score"] += 1
                r["tags"].append(f"20日弱勢後20%（{r['r20']:+.0%}）")
        # 負乖離大（離月線跌超過 15%）容易急彈：排序時扣 2 分，讓「弱但還沒跌過頭」的排前面
        rank = lambda r: r["score"] - (2 if r["bias"] <= -0.15 else 0)  # noqa: E731
        rows = sorted([x for x in allrows if x[1]["score"] >= 4], key=lambda x: (-rank(x[1]), x[1]["r20"]))
        g1 = [x for x in rows if any("新低" in t or "離60日低" in t for t in x[1]["tags"])]
        g2 = [x for x in rows if x not in g1 and any(t in x[1]["tags"] for t in ("剛跌破5、10日線", "剛跌破月線"))]
        g3 = [x for x in rows if x not in g1 and x not in g2]
        secs = [("📉 創新低／接近新低", g1[:15]), ("🔻 剛破線（5、10日線或月線）", g2[:10]),
                ("🐻 其他弱勢（空頭排列、量增下跌）", g3[:10])]
    else:
        cut = np.percentile([r["r20"] for _, r in allrows], 80)
        for _, r in allrows:
            if r["r20"] >= cut:
                r["score"] += 1
                r["tags"].append(f"20日強度前20%（{r['r20']:+.0%}）")
        rows = sorted([x for x in allrows if x[1]["score"] >= 4], key=lambda x: (-x[1]["score"], -x[1]["r20"]))
        g1 = [x for x in rows if any("新高" in t or "離60日高" in t for t in x[1]["tags"])]
        g2 = [x for x in rows if x not in g1 and "剛站上5、10日線" in x[1]["tags"]]
        g3 = [x for x in rows if x not in g1 and x not in g2]
        secs = [("🏔 創新高／接近新高", g1[:15]), ("🚀 剛站上5、10日線", g2[:10]),
                ("💪 其他強勢（多頭排列、量增）", g3[:10])]
    for _, lst in secs:
        for _, r in lst:
            if weak and r["bias"] <= -0.15:
                r["tags"].append("⚠️負乖離大，留意反彈")
            if not weak and r["bias"] >= 0.2:
                r["tags"].append("⚠️乖離大")
    shown = {c for _, lst in secs for c, _ in lst}
    others = [(c, r) for c, r in sorted(allrows, key=lambda x: x[1]["r20"] if weak else -x[1]["r20"]) if c not in shown]
    return allrows, rows, [x for x in secs if x[1]], others


def _title(weak, day_label, allrows, rows):
    if weak:
        return (f"🧊 全市場弱勢股雷達（空方）{day_label}",
                f"成交值前 {RADAR_N} 大（不含金融股、創新板、平均振幅<2%）：跌破5日或10日線 {len(allrows)} 檔，弱勢分數≥4 的 {len(rows)} 檔")
    return (f"🔭 全市場強勢股雷達 {day_label}",
            f"成交值前 {RADAR_N} 大：站上5日或10日線 {len(allrows)} 檔，強勢分數≥4 的 {len(rows)} 檔")


def _foot(weak):
    if weak:
        return ("★＝在你的強勢股追蹤清單（轉弱要留意）｜分數：創一年新低+3、60日新低+2、接近+1、跌破5/10日線+1、剛跌破+1、"
                "剛跌破月線+1、空頭排列+2、月線下彎+1、價跌量增+1、20日弱勢後20%+1")
    return ("★＝在你的強勢股追蹤清單｜分數：創一年新高+3、60日新高+2、接近+1、站上5/10日線+1、剛站上+1、"
            "多頭排列+2、月線上揚+1、價漲量增+1、20日強度前20%+1")


def _fmt(x):
    return f"{x:.2f}".rstrip("0").rstrip(".")


def _radar_text(hist, names, day_label, watch, weak):
    got = _collect(hist, weak, names)
    if not got:
        return None
    allrows, rows, secs, others = got
    t1, t2 = _title(weak, day_label, allrows, rows)
    lines = [f"{t1}｜{t2}"]
    for name, lst in secs:
        lines += ["", name] + [f"  {'★' if c in watch else ''}{c} {names.get(c, '')} {_fmt(r['close'])}（{r['chg']:+.1%}）"
                               f"｜{r['score']}分｜{'、'.join(r['tags'])}" for c, r in lst]
    lines += ["", _foot(weak), "僅為技術面規則整理，不構成投資建議"]
    return "\n".join(lines)


def radar(hist: dict, names: dict, day_label: str, watch: set) -> str | None:
    return _radar_text(hist, names, day_label, watch, False)


def radar_weak(hist: dict, names: dict, day_label: str, watch: set) -> str | None:
    return _radar_text(hist, names, day_label, watch, True)


def _cjk_font():
    from matplotlib import font_manager as fm
    for f in fm.findSystemFonts():
        n = f.lower()
        if "notosanscjk" in n.replace("-", "").replace("_", "") and "regular" in n:
            return f
    for f in fm.findSystemFonts():
        if "cjk" in f.lower() or "wqy" in f.lower():
            return f
    return None


_EMOJI = {"🏔 ": "", "🚀 ": "", "💪 ": "", "📉 ": "", "🔻 ": "", "🐻 ": "", "⚠️": "!"}


def _clean(t: str) -> str:
    for a, b in _EMOJI.items():
        t = t.replace(a, b)
    return t


def radar_image(hist, names, day_label, watch, weak, path) -> tuple[str, str] | None:
    """畫成表格圖（PNG）。回傳 (圖檔路徑, 說明文字)；沒資料回傳 None。"""
    got = _collect(hist, weak, names)
    if not got:
        return None
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.font_manager import FontProperties
    fp_path = _cjk_font()
    fp = FontProperties(fname=fp_path) if fp_path else FontProperties()
    fb = FontProperties(fname=fp_path, weight="bold") if fp_path else FontProperties(weight="bold")
    allrows, rows, secs, others = got
    t1, t2 = _title(weak, day_label, allrows, rows)
    up, down = "#d62728", "#2ca02c"   # 台股習慣：漲紅跌綠
    head_bg = "#2b3a55" if not weak else "#3d3d3d"
    sec_bg = "#fde9e9" if not weak else "#e6f2e6"
    cols = [("代號", 0.02), ("名稱", 0.10), ("收盤", 0.25), ("漲跌", 0.34), ("分數", 0.42), ("訊號", 0.48)]
    items = []  # ("sec", name) / ("row", code, r)
    for name, lst in secs:
        items.append(("sec", _clean(name)))
        items += [("row", c, r) for c, r in lst]
    n = len(items)
    rh = 0.36
    H = 1.3 + rh * (n + 1) + 0.9
    fig = plt.figure(figsize=(12, H), dpi=130)
    ax = fig.add_axes([0, 0, 1, 1]); ax.set_xlim(0, 1); ax.set_ylim(0, H); ax.axis("off")
    y = H - 0.45
    ax.text(0.02, y, _clean(t1).replace("🔭 ", "").replace("🧊 ", ""), fontproperties=fb, fontsize=17, va="center")
    y -= 0.42
    ax.text(0.02, y, t2, fontproperties=fp, fontsize=11, va="center", color="#555")
    y -= 0.5
    ax.add_patch(plt.Rectangle((0.01, y - rh / 2), 0.98, rh, color=head_bg))
    for t, x in cols:
        ax.text(x, y, t, fontproperties=fb, fontsize=11, va="center", color="white")
    k = 0
    for it in items:
        y -= rh
        if it[0] == "sec":
            ax.add_patch(plt.Rectangle((0.01, y - rh / 2), 0.98, rh, color=sec_bg))
            ax.text(0.02, y, it[1], fontproperties=fb, fontsize=11.5, va="center")
            k = 0
            continue
        _, c, r = it
        if k % 2:
            ax.add_patch(plt.Rectangle((0.01, y - rh / 2), 0.98, rh, color="#f6f6f6"))
        k += 1
        clr = up if r["chg"] > 0 else down if r["chg"] < 0 else "#333"
        tags = _clean("、".join(r["tags"]))
        if len(tags) > 46:
            tags = tags[:45] + "…"
        vals = [("★" if c in watch else "") + c, names.get(c, "")[:6], _fmt(r["close"]), f"{r['chg']:+.1%}", str(r["score"]), tags]
        for (t, x), v in zip(cols, vals):
            ax.text(x, y, v, fontproperties=fb if t == "分數" else fp, fontsize=10.5, va="center",
                    color=clr if t in ("收盤", "漲跌") else ("#c27c00" if v.startswith("★") else "#222"))
    y -= rh + 0.05
    ax.text(0.02, y, _clean(_foot(weak)), fontproperties=fp, fontsize=8.5, va="center", color="#666", wrap=True)
    y -= 0.3
    ax.text(0.02, y, "僅為技術面規則整理，不構成投資建議", fontproperties=fp, fontsize=8.5, va="center", color="#666")
    fig.savefig(path, dpi=130)
    plt.close(fig)
    cap = f"{t1}\n{t2}"
    if others:
        lab = "其他跌破5日或10日線" if weak else "其他站上5日或10日線"
        cap += f"\n\n📋 {lab}（{len(others)} 檔）："
        used = 0
        for c, _ in others:
            item = f"{c}{names.get(c, '')}、"
            if len(cap) + len(item) > 990:  # Telegram 圖片說明上限 1024 字
                cap = cap.rstrip("、") + f"…另外 {len(others) - used} 檔"
                break
            cap += item
            used += 1
        cap = cap.rstrip("、")
    return str(path), cap


# ---------------------------------------------------------------- 空方觀察清單（給隔天盤前、當沖股票池用）
WEAK_FILE = Path(__file__).resolve().parent / "journal" / "weak_watch.json"


def save_weak(hist: dict, names: dict, day_label: str, top: int = 20) -> None:
    """把弱勢分數最高的股票存起來：隔天 08:50 發「今日空方觀察」，盤中也一起盯。"""
    import json
    got = _collect(hist, True, names)
    if not got:
        return
    _, rows, _, _ = got
    out = [{"code": c, "name": names.get(c, ""), "close": round(r["close"], 2), "chg": round(r["chg"], 4),
            "score": r["score"], "tags": r["tags"]} for c, r in rows[:top]]
    WEAK_FILE.parent.mkdir(exist_ok=True)
    WEAK_FILE.write_text(json.dumps({"day": day_label, "picks": out}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"空方觀察清單 {len(out)} 檔已存")


def load_weak() -> dict:
    import json
    try:
        return json.loads(WEAK_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
