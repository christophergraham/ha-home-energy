"""Backtest the planner forecast (tools/planner/forecast.py) on data/planner/hours.csv.

    python tools/planner/backtest_forecast.py [--from 2026-11-01] [--to 2026-12-30] [--learner breakdowns.json]

Each forecast is made at the start of an hour from history up to then (and the day-ahead solar forecast known by
then: data/planner/learner_data.json "solcast", saved at 8pm the evening before), and compared with what happened:
  morning low   lowest battery % before 11am, forecast at 9pm, midnight, 3am, 6am, 8am, 10am (no selling or free
                charging in between, so the real battery % is the truth)
  6pm battery   battery % at 6pm, forecast at 2pm
  free window   grid kWh from the forecast hour to 2pm, forecast at 10am-1pm
  6pm need      battery kWh needed from 6pm to the morning low (house - solar + inverter overhead, as it happened),
                against the current learner's figure that evening if --learner is given
"""
import argparse
import csv
import datetime as dt
import json
import os
import statistics as st
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import common  # noqa: E402
import forecast as F  # noqa: E402


def load(cfg):
    rows = []
    for r in csv.DictReader(open(os.path.join(common.DATA, "planner", "hours.csv"), encoding="utf-8")):
        d = {"ts": dt.datetime.fromisoformat(r["ts"]).replace(tzinfo=None)}
        for k, v in r.items():
            if k != "ts" and v not in ("", None):
                d[k] = float(v)
        rows.append(d)
    return rows


def q(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, max(0, int(round(p * (len(v) - 1)))))] if v else float("nan")


def summary(label, pairs, unit, danger_sign=-1):
    """pairs = [(forecast, actual)]. danger: forecast higher than actual for battery % (too optimistic)."""
    if not pairs:
        print("  %-34s no data" % label)
        return
    e = [f - a for f, a in pairs]
    opt = [x * -danger_sign for x in e]          # positive = optimistic (dangerous)
    print("  %-34s n=%3d  MAE %5.2f %s  bias %+5.2f  optimistic by >5%s on %2d  (90%% of misses within %+.1f)"
          % (label, len(e), st.mean(abs(x) for x in e), unit, st.mean(e), unit, sum(1 for x in opt if x > 5),
             q(opt, 0.9)))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    ap.add_argument("--from", dest="frm", default="2026-11-01")
    ap.add_argument("--to", default="2026-12-30")
    ap.add_argument("--learner", help="json {date: {night, aircon, morning, factor, buffer}} from the plan breakdowns")
    a = ap.parse_args()
    c = common.config(a.config)
    pc = dict((c.get("planner") or {}))
    cfg = {"capacity_kwh": pc.get("capacity_kwh", 32.24), "reserve_soc": pc.get("reserve_soc", 7)}
    rows = load(c)
    by = {r["ts"]: r for r in rows}
    sol = {}
    lp = os.path.join(common.DATA, "planner", "learner_data.json")
    if os.path.exists(lp):
        for d, v in json.load(open(lp)).get("solcast", {}).items():
            sol[dt.date.fromisoformat(d)] = v["p50"]
    learner = json.load(open(a.learner)) if a.learner else {}
    d0, d1 = dt.date.fromisoformat(a.frm), dt.date.fromisoformat(a.to)

    def soc_at(t):
        """battery % at t: the end of the hour before (its min if it was discharging, its max if charging).
        Live, the planner reads the real battery % instead."""
        x = by.get(t - dt.timedelta(hours=1))
        if not x or "soc_min" not in x:
            return None
        return x["soc_min"] if x.get("battery", 0) < 0 else x["soc_max"]

    def run(t):
        hist = [r for r in rows if t - dt.timedelta(days=15) <= r["ts"] < t]
        known = {d: v for d, v in sol.items() if dt.datetime.combine(d - dt.timedelta(days=1), dt.time(20)) <= t}
        s = soc_at(t)
        return (F.forecast(hist, t, s, known, None, cfg), s) if s is not None else (None, None)

    res = {"low": {}, "soc6": [], "free": {}, "need": [], "need_l": []}
    d = d0
    while d <= d1:
        nx = d + dt.timedelta(days=1)
        # morning low (decisions on the evening of d and the morning of d+1)
        for t in [dt.datetime.combine(d, dt.time(21))] + [dt.datetime.combine(nx, dt.time(h)) for h in (0, 3, 6, 8, 10)]:
            fc, s = run(t)
            span = [by.get(t + dt.timedelta(hours=k)) for k in range(0, (dt.datetime.combine(nx, dt.time(11)) - t).seconds // 3600)]
            if fc is None or None in span or any("soc_min" not in r for r in span):
                continue
            actual = min([s] + [r["soc_min"] for r in span])
            res["low"].setdefault(t.hour, []).append((fc["low_soc"], actual))
        # 6pm battery from 2pm
        t = dt.datetime.combine(d, dt.time(14))
        fc, s = run(t)
        a6 = soc_at(dt.datetime.combine(d, dt.time(18)))
        if fc and a6 is not None:
            p6 = [h["soc"] for h in fc["hours"] if h["ts"].hour == 17][0]
            res["soc6"].append((p6, a6))
        # free window grid kWh
        for h in (10, 11, 12, 13):
            t = dt.datetime.combine(d, dt.time(h))
            fc, s = run(t)
            span = [by.get(dt.datetime.combine(d, dt.time(k))) for k in range(max(h, 11), 14)]
            if fc and None not in span and all("import_kwh" in r for r in span):
                res["free"].setdefault(h, []).append((fc["free_import_kwh"], sum(r["import_kwh"] for r in span)))
        # 6pm need: battery kWh from 6pm to the morning low, as it happened (house - solar + overhead)
        t = dt.datetime.combine(d, dt.time(18))
        fc, s = run(t)
        span = [by.get(t + dt.timedelta(hours=k)) for k in range(0, 17)]
        if fc and None not in span and all("house" in r and "solar" in r for r in span):
            run_, need = 0.0, 0.0
            for r in span:
                run_ += r["house"] - r["solar"] + F.DEFAULTS["loss_kw"]
                need = max(need, run_)
            res["need"].append((fc["need_kwh"], need))
            L = learner.get(d.isoformat())
            if L:
                res["need_l"].append(((L["night"] + L.get("aircon", 0) + L["morning"]) * L.get("factor", 1.25), need, fc["need_kwh"]))
        d = nx

    print("forecast backtest %s .. %s" % (a.frm, a.to))
    print("morning low battery % (forecast too high = optimistic):")
    for h in (21, 0, 3, 6, 8, 10):
        summary("from %02d:00" % h, res["low"].get(h, []), "%")
    print("battery % at 6pm:")
    summary("from 14:00", res["soc6"], "%")
    print("free window grid kWh to 2pm (forecast too low = optimistic):")
    for h in (10, 11, 12, 13):
        summary("from %02d:00" % h, res["free"].get(h, []), "kWh", danger_sign=-1 * -1)
    print("battery kWh needed from 6pm to the morning low (forecast too low = optimistic):")
    summary("new forecast", res["need"], "kWh", danger_sign=1)
    if res["need_l"]:
        summary("current learner (same nights)", [(l, n) for l, n, _ in res["need_l"]], "kWh", danger_sign=1)
        summary("new forecast (same nights)", [(f, n) for _, n, f in res["need_l"]], "kWh", danger_sign=1)


if __name__ == "__main__":
    main()
