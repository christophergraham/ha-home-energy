"""Back test of the house forecast (forecast.py), the same code Home Assistant runs.

    python tools/planner/backtest_forecast.py [--from 2026-09-15] [--to 2026-12-30] [--hours 14,18,21,0,6]
                                              [--set '{"recent_night": 0.5}'] [--seed planner_data.json]

A miss is in kWh at the battery's lowest point before the next free window: the forecast against the same battery run
on the recorded house and solar. Every forecast uses only what was known at that hour, and the safety margin only its own earlier nights. The score
compares versions of the forecast by cost (margin at the cheapest level, 0.82 per kWh short, 0.18 per kWh held back):
lower is better. "Short" is how often the margin that is really used (the `aim`) would have been too small.
Needs data/planner/hours.csv (dataset.py) and learner_data.json (Solcast's forecast for each day, logged 8pm the
evening before - so 2pm and 6pm forecasts use tomorrow's figure a few hours early). ctl_states.json (controllers'
recorded states) is optional.
--seed writes the file the Home Assistant script starts from (Solcast history and past misses). House data: it stays
out of the repo.
"""
import argparse
import bisect
import csv
import datetime as dt
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import common  # noqa: E402
import forecast as F  # noqa: E402

Q = 0.55 / 0.67
STATE_KEYS = {"hot_water_safe_heat_status": "hw_status", "pool_heatpump_user_off": "pool_user_off",
              "pool_heatpump_morning_hold": "pool_morning_hold", "free_cap_pool_paused": "pool_paused"}


def data(name):
    p = os.path.join(common.DATA, "planner", name)
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else None


def load_rows():
    out = []
    with open(os.path.join(common.DATA, "planner", "hours.csv"), encoding="utf-8") as f:
        for r in csv.DictReader(f):
            row = {k: float(v) for k, v in r.items() if k != "ts" and v not in ("", None)}
            row["ts"] = dt.datetime.fromisoformat(r["ts"]).replace(tzinfo=None)
            out.append(row)
    return out


def load_states():
    from zoneinfo import ZoneInfo
    tz, out = ZoneInfo("Australia/Sydney"), {}
    for seq in data("ctl_states.json") or []:
        key = STATE_KEYS.get(seq[0]["entity_id"].split(".")[1])
        if key:
            z = sorted((dt.datetime.fromisoformat(x["last_changed"]).astimezone(tz).replace(tzinfo=None), x["state"])
                       for x in seq)
            out[key] = ([a for a, _ in z], [b for _, b in z])
    return out


def run(job):
    hours, d0, d1, cfg = job
    rows = load_rows()
    D, st = F.Data(rows, cfg, data("learner_data.json")["solcast"]), load_states()
    by, out = {r["ts"]: r for r in rows}, []
    for h in hours:
        d = d0
        while d <= d1:
            t = dt.datetime.combine(d if h >= 11 else d + dt.timedelta(days=1), dt.time(h))
            d += dt.timedelta(days=1)
            last = by.get(t - dt.timedelta(hours=1), {})
            if last.get("soc_min") is None:
                continue
            soc = last["soc_min"] if last.get("battery", 0) < 0 else last["soc_max"]
            real = F.replay(D, t, soc)
            if real is None:
                continue
            now = {}
            for k, (ts, vs) in st.items():
                n = bisect.bisect_right(ts, t + dt.timedelta(minutes=2)) - 1
                if n >= 0 and vs[n] not in ("unavailable", "unknown"):
                    now[k] = vs[n]
            f = F.forecast(D, t, soc, now or None)
            i, H = D.idx(t), len(real["hours"])              # baseline: the average of the last 7 days, repeated
            wk = {c: [np.nanmean([D.a[c][i + k - 24 * n] for n in range(1, 9) if i + k - 24 * n < i][:7])
                      for k in range(H)] for c in ("house", "solar")}
            u = F.simulate([{"ts": t + dt.timedelta(hours=k), "house": wk["house"][k], "solar": wk["solar"][k]}
                            for k in range(H)], soc, t, D.c)
            out.append({"night": F.night_of(t).isoformat(), "h": h, "low": f["low_kwh"], "actual": real["low_kwh"],
                        "usual": u["low_kwh"]})
    return out


def score(rs, key, a, b):
    """(score, short share, mean miss) over nights a..b, margins learnt from every earlier night."""
    miss = [(dt.date.fromisoformat(r["night"]), r[key] - r["actual"]) for r in rs]
    x, aim = [], F.DEFAULTS["aim"]
    for n in range(10, len(rs)):
        if a <= rs[n]["night"] <= b:
            past = [((miss[n][0] - g).days, rs[n]["h"], e) for g, e in miss[:n]]
            x.append((miss[n][1] - F.safe_margin(past, rs[n]["h"], Q, 20.0), abs(miss[n][1]),
                      miss[n][1] > F.safe_margin(past, rs[n]["h"], aim)))
    z = np.array(x)
    return np.mean(np.where(z[:, 0] > 0, Q * z[:, 0], (Q - 1) * z[:, 0])), np.mean(z[:, 2]), np.mean(z[:, 1])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="frm", default="2026-09-15")
    ap.add_argument("--to", default="2026-12-30")
    ap.add_argument("--hours", default="14,18,21,0,6")
    ap.add_argument("--set", default="{}", help="settings to change, as JSON")
    ap.add_argument("--seed", help="write the Home Assistant script's starting data here (runs all 24 hours)")
    a = ap.parse_args()
    hours = list(range(24)) if a.seed else [int(x) for x in a.hours.split(",")]
    nw = max(1, min(4, (os.cpu_count() or 2) // 2, len(hours)))
    d0, d1 = dt.date.fromisoformat(a.frm), dt.date.fromisoformat(a.to)
    with ProcessPoolExecutor(nw) as ex:
        res = [r for part in ex.map(run, [(hours[n::nw], d0, d1, json.loads(a.set)) for n in range(nw)]) for r in part]
    for lab, x, y in (("all", a.frm, a.to), ("to end Oct", a.frm, "2026-10-31"), ("from 15 Nov", "2026-11-15", a.to)):
        print("%-12s start: forecast score, short, average miss | repeat of the last 7 days: score, miss" % lab)
        for h in (14, 18, 21, 0, 6):
            rs = sorted((r for r in res if r["h"] == h), key=lambda r: r["night"])
            if sum(x <= r["night"] <= y for r in rs[10:]) > 5:
                f, u = score(rs, "low", x, y), score(rs, "usual", x, y)
                print("  %02d:00  %.3f  %2.0f%%  %.2f kWh | %.3f  %.2f kWh" % (h, f[0], 100 * f[1], f[2], u[0], u[2]))
    if a.seed:
        sol = data("learner_data.json")["solcast"]
        last = (d1 - dt.timedelta(days=90)).isoformat()
        out = {"solcast": sol, "open": {}, "misses": [[r["night"], r["h"], round(r["low"] - r["actual"], 3)]
                                                       for r in sorted(res, key=lambda r: (r["night"], r["h"])) if r["night"] > last]}
        with open(a.seed, "w", encoding="utf-8", newline="\n") as f:
            json.dump(out, f)
        print("wrote %s: %d days of Solcast, %d misses" % (a.seed, len(sol), len(out["misses"])))


if __name__ == "__main__":
    main()
