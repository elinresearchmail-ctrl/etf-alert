"""策略篩選：一次測試多種策略組合，多方、空方各留下勝率最高、而且真的有賺的那一組。

做法（避免「只是剛好適合過去」的假象）：
  1. 抓近 3 年股價，前 2/3 當「訓練期」、後 1/3 當「驗證期」
  2. 每種組合都在訓練期回測，篩掉交易太少或平均每筆虧錢的
  3. 剩下的依「勝率」排序，同勝率看平均每筆報酬
  4. 由高到低，第一個在驗證期「也有賺」的組合才被採用，存成 best_params.json
     每日掃描（scan.py）會自動改用這組設定
  5. 沒有任何組合通過驗證期 → 不採用，維持原本設定，並在報告裡說明
"""
from __future__ import annotations

import copy
import itertools
import json
import os
from datetime import datetime, timedelta, timezone

import numpy as np

import backtest as B
import sector_strategy as S

MIN_TRADES_TRAIN = int(os.environ.get("MIN_TRADES_TRAIN", "15"))
MIN_TRADES_TEST = int(os.environ.get("MIN_TRADES_TEST", "15"))
MIN_EXP = float(os.environ.get("MIN_EXP", "0.002"))  # 每筆扣成本後至少賺 0.2%（留給滑價），訓練、驗證都要
MIN_WIN = float(os.environ.get("MIN_WIN", "0.33"))  # 勝率低於 33% 的組合直接淘汰（訓練、驗證都要過）

LONG_GRID = {
    "MODES": [["多頭"], ["配對"], ["多頭", "配對"]],
    "LEADER_ONLY": [False, True],
    "LONG_STOP": [0.03, 0.045, "atr1.5", "atr2"],  # 停損上限 4.5%
    "LONG_EXIT_MA": ["ma10", "ma20"],
    "VALUE_RATIO": [1.0, 1.3],
    "SPLIT_NEAR_HIGH": [1.0, 0.97],
    "MA_ALIGN": [False, True],          # 都要站上 5、10 日線；True 再加 5 日線 > 10 日線
    "TIME_STOP_DAYS": [5, 7, 10],       # 幾個交易日沒賺到 3% 就出場（時間成本：越短越快換股）
}
SHORT_GRID = {
    "MODES": [["空頭"]],
    "SHORT_WEAKEST_ONLY": [False, True],
    "SHORT_STOP": [0.03, 0.045, "atr1.5", "atr2"],
    "SHORT_EXIT_MA": ["ma10", "ma20"],
    "VALUE_RATIO_SHORT": [1.0, 1.3],
    "BREADTH_DOWN": [0.3, 0.5],
    "MA_ALIGN_SHORT": [False, True],    # 都要跌破 5、10 日線；True 再加 5 日線 < 10 日線
}
PULL_GRID = {
    "MODES": [["拉回"]],
    "PULL_DEPTH": [0.05, 0.08],
    "PULL_TOUCH": ["ma10", "ma20"],
    "PULL_EXIT": ["high", "ma10", "ma20"],
    "PULL_STOP": [0.03, 0.045, "atr1.5"],
    "PULL_ALIGN": [False, True],
}


def variants(grid):
    seen = set()
    keys = list(grid)
    for combo in itertools.product(*grid.values()):
        v = dict(zip(keys, combo))
        if v["MODES"] == ["配對"]:  # 只做配對時，做多相關的設定沒有作用
            v.update(LEADER_ONLY=False, LONG_STOP=0.045, LONG_EXIT_MA="ma10")
        if v["MODES"] == ["多頭"]:  # 只做多時，分化期設定沒有作用
            v["SPLIT_NEAR_HIGH"] = 1.0
        k = json.dumps(v, ensure_ascii=False, sort_keys=True)
        if k not in seen:
            seen.add(k)
            yield v


def stats(trades, curve):
    if trades.empty:
        return {"n": 0, "win": 0.0, "exp": 0.0, "payoff": 0.0, "pnl": 0.0, "dd": 0.0}
    r = trades["報酬率"]
    w, l = r[r > 0], r[r <= 0]
    avg_w, avg_l = (w.mean() if len(w) else 0.0), (-l.mean() if len(l) else 0.0)
    return {"n": int(len(r)), "win": float(len(w) / len(r)), "exp": float(r.mean()),
            "payoff": float(avg_w / avg_l) if avg_l else 9.99, "pnl": float(trades["損益"].sum()),
            "dd": float((curve / curve.cummax() - 1).min()) if len(curve) else 0.0}


def stop_txt(x):
    return f"停損{x[3:]}倍ATR(≤4.5%)" if isinstance(x, str) else f"停損{x:.1%}"


def label(v):
    mode = "+".join(v["MODES"])
    bits = [mode]
    if "拉回" in v["MODES"]:
        return "｜".join(["強勢股拉回", f"回檔≥{v['PULL_DEPTH']:.0%}", f"碰{v['PULL_TOUCH'][2:]}日線",
                         "多頭排列" if v["PULL_ALIGN"] else "站上月線",
                         "回前高停利" if v["PULL_EXIT"] == "high" else f"破{v['PULL_EXIT'][2:]}日線出",
                         stop_txt(v["PULL_STOP"]), "再站上5、10日線進場"])
    if "空頭" in v["MODES"]:
        return "｜".join(bits + ["只空最弱" if v["SHORT_WEAKEST_ONLY"] else "空最弱兩檔", stop_txt(v["SHORT_STOP"]),
                                 f"站回{v['SHORT_EXIT_MA'][2:]}日線補", f"{1 - v['BREADTH_DOWN']:.0%}跌破月線",
                                 f"量能{v['VALUE_RATIO_SHORT']}x",
                                 "破5、10日線＋空頭排列" if v.get("MA_ALIGN_SHORT") else "破5、10日線"])
    if "多頭" in v["MODES"]:
        bits += ["只買龍頭" if v["LEADER_ONLY"] else "龍頭+次強", stop_txt(v["LONG_STOP"]), f"破{v['LONG_EXIT_MA'][2:]}日線出"]
    if "配對" in v["MODES"]:
        bits.append("離新高3%內" if v["SPLIT_NEAR_HIGH"] < 1 else "龍頭創新高")
    bits.append(f"量能{v['VALUE_RATIO']}x")
    bits.append("站上5、10日線＋多頭排列" if v.get("MA_ALIGN") else "站上5、10日線")
    if v.get("TIME_STOP_DAYS"):
        bits.append(f"{v['TIME_STOP_DAYS']}天沒賺3%出場")
    return "｜".join(bits)


def fmt(s):
    return f"{s['n']}筆 勝率{s['win']:.0%} 每筆{s['exp']:+.2%} 盈虧比{s['payoff']:.2f}"


def main():
    sectors = S.load_sectors()
    codes = sorted({c for cs in sectors.values() for c in cs})
    hist = S.fetch_history(codes, os.environ.get("PERIOD", "3y"))
    p = S.build_panel(hist)
    n = len(p["close"].index)
    split = 61 + (n - 61) * 2 // 3
    dates = p["close"].index
    base = copy.deepcopy(S.PARAMS)

    def evaluate(grid, side):
        res = []
        vs = list(variants(grid))
        for k, v in enumerate(vs, 1):
            S.PARAMS.clear()
            S.PARAMS.update(base, **v)
            cache = S.precompute(p, sectors)
            tr_t, cv_t = B.run(p, sectors, 61, split, cache)
            tr_v, cv_v = B.run(p, sectors, split, n, cache)
            res.append({"side": side, "v": v, "train": stats(tr_t, cv_t), "test": stats(tr_v, cv_v)})
            print(f"[{side} {k}/{len(vs)}] {label(v)}  訓練 {fmt(res[-1]['train'])}  驗證 {fmt(res[-1]['test'])}")
        S.PARAMS.clear()
        S.PARAMS.update(base)
        return res

    def pick(res):
        ok = [r for r in res if r["train"]["n"] >= MIN_TRADES_TRAIN and r["train"]["exp"] >= MIN_EXP
              and r["train"]["win"] >= MIN_WIN]
        simple = lambda v: sum(bool(v.get(k)) for k in ("MA_ALIGN", "MA_ALIGN_SHORT", "PULL_ALIGN"))  # noqa: E731
        ok.sort(key=lambda r: (-int(r["train"]["win"] * 20), -round(r["train"]["exp"], 4), simple(r["v"])))  # 勝率差 5% 內比報酬
        chosen = next((r for r in ok if r["test"]["n"] >= MIN_TRADES_TEST and r["test"]["exp"] >= MIN_EXP
                       and r["test"]["win"] >= MIN_WIN), None)
        return ok, chosen

    print(f"訓練期 {dates[61]:%Y/%m/%d}–{dates[split - 1]:%Y/%m/%d}，驗證期 {dates[split]:%Y/%m/%d}–{dates[-1]:%Y/%m/%d}")
    results = evaluate(LONG_GRID, "多方") + evaluate(PULL_GRID, "拉回") + evaluate(SHORT_GRID, "空方")
    total = len(results)
    lines = [f"🧪 多空策略篩選（{total} 種組合）",
             f"訓練期 {dates[61]:%Y/%m/%d}–{dates[split - 1]:%Y/%m/%d}｜驗證期 {dates[split]:%Y/%m/%d}–{dates[-1]:%Y/%m/%d}",
             f"門檻：訓練期至少 {MIN_TRADES_TRAIN} 筆、驗證期至少 {MIN_TRADES_TEST} 筆；兩段每筆都要賺 ≥{MIN_EXP:.1%}（留給滑價）",
             f"勝率門檻：訓練期、驗證期勝率都要 ≥{MIN_WIN:.0%}，低於的組合直接淘汰",
             "已模擬：開盤漲停買不到、平盤下不得放空、跌停賣不掉"]
    final = {}
    chosen_any = {}
    for side, icon in (("多方", "🐂"), ("拉回", "🔁"), ("空方", "🐻")):
        ok, chosen = pick([r for r in results if r["side"] == side])
        lines += ["", f"{icon}【{side}｜訓練期勝率前 5 名】（✅＝驗證期也有賺、勝率也 ≥{MIN_WIN:.0%}）"]
        if not ok:
            lines.append(f"❌ 沒有組合在訓練期同時「交易夠多」「平均有賺」「勝率 ≥{MIN_WIN:.0%}」")
        shown, seen = [], set()
        for r in ok:  # 成績完全一樣的組合只列一個
            sig = (r["train"]["n"], round(r["train"]["exp"], 5), r["test"]["n"], round(r["test"]["exp"], 5))
            if sig not in seen:
                seen.add(sig)
                shown.append(r)
            if len(shown) >= 5:
                break
        for r in shown:
            good = r["test"]["n"] >= MIN_TRADES_TEST and r["test"]["exp"] >= MIN_EXP and r["test"]["win"] >= MIN_WIN
            lines += [f"{'✅' if good else '❌'} {label(r['v'])}",
                      f"   訓練 {fmt(r['train'])}", f"   驗證 {fmt(r['test'])}｜最大回撤 {r['test']['dd']:.1%}"]
        if chosen:
            lines += [f"🏆 {side}採用：{label(chosen['v'])}",
                      f"   訓練期 {fmt(chosen['train'])}",
                      f"   驗證期 {fmt(chosen['test'])}，損益 {chosen['test']['pnl']:+,.0f} 元"]
            chosen_any[side] = chosen
            final.update({k: v for k, v in chosen["v"].items() if k != "MODES"})
        else:
            lines.append(f"⚠️ {side}沒有組合通過驗證期，每日掃描不發{side}訊號")
    lines.append("")
    if chosen_any:
        final["MODES"] = [m for r in chosen_any.values() for m in r["v"]["MODES"]]
        out = {"updated": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M"),
               "label": "／".join(label(r["v"]) for r in chosen_any.values()), "params": final,
               "train": {k: r["train"] for k, r in chosen_any.items()},
               "test": {k: r["test"] for k, r in chosen_any.items()}}
        (S.ROOT / "best_params.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        lines.append("✅ 每日掃描從下一次起只發「採用」的策略訊號")
    else:
        lines.append("⚠️ 多空都沒有組合通過驗證期，不更換設定（勝率高但驗證期虧錢＝很可能只是剛好適合過去）")
    lines += ["", "提醒：勝率高不等於會賺錢，要同時看每筆平均報酬和盈虧比；回測未計入滑價與融券配額不足"]
    msg = "\n".join(lines)
    print(msg)
    S.send_telegram(msg)
    (S.ROOT / "results").mkdir(exist_ok=True)
    (S.ROOT / "results" / "optimize.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
