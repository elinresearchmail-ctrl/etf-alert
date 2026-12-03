"""手動推一次強勢／弱勢股雷達（不跑族群掃描、不動任何紀錄）。
用法：Actions → 強勢弱勢股雷達（手動） → Run workflow，可選 強勢／弱勢／兩個都發。
"""
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import daytrade as D
import sector_strategy as S
import strong_watch as SW

TPE = ZoneInfo("Asia/Taipei")


def main():
    which = os.environ.get("RADAR_WHICH", "both")
    only_owner = os.environ.get("RADAR_ONLY_OWNER", "false").lower() == "true"
    watch = SW.watch_codes()
    uni = sorted(set(D.top_value_codes(SW.RADAR_N)) | watch)
    rh = S.fetch_history(uni, "1y", adjust=False)
    day, official = S.fetch_today_official()
    if day is not None:
        rh = S.merge_today(rh, day, official)
    last = max((df.index[-1] for df in rh.values() if df is not None and len(df)), default=datetime.now(TPE))
    label = f"{last:%m/%d}"
    names = SW.stock_names()
    try:
        SW.save_weak(rh, names, label)
    except Exception as e:  # noqa: BLE001
        print("空方觀察清單儲存失敗：", repr(e))
    kinds = {"strong": [False], "weak": [True]}.get(which, [False, True])
    for weak in kinds:
        sent = False
        try:
            got = SW.radar_image(rh, names, label, watch, weak, f"/tmp/radar_{int(weak)}.png")
            if got:
                sent = S.send_photo(got[0], got[1], only_owner=only_owner)
        except Exception as e:  # noqa: BLE001
            print("表格圖失敗：", repr(e))
        if not sent:
            msg = (SW.radar_weak if weak else SW.radar)(rh, names, label, watch)
            if msg:
                S.send_telegram(msg, only_owner=only_owner)


if __name__ == "__main__":
    main()
