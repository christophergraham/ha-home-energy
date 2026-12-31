"""Back test of the evening selling rule: sell only what sensor.energy_forecast says is spare after its margin.

    python tools/planner/backtest_selling.py [--from 2026-09-15] [--to 2026-12-30]

Every night starts from the real battery level at 6pm. At 6, 7 and 8pm the rule re-forecasts (knowing only the past),
takes the margin learnt from earlier nights and sells the hour's share of what is spare. The night is then run on the
recorded house and solar. "As happened" is the same battery with what was really exported 6-9pm.
House data (data/planner/): nothing it prints or reads belongs in the repo.
"""
import argparse
import bisect
import datetime as dt
from concurrent.futures import ProcessPoolExecutor

import numpy as np

import backtest_forecast as B
import forecast as F

SHARE = {18: 0.1, 19: 0.2, 20: 0.7}       # of what is spare, per hour (later = better known)
PAID, SHORT, CAP, EFF = 0.12, 0.55, 14.8, 0.95
HOURS = (17, 18, 19, 20, 21)              # start hours whose misses teach the margin


def one(job):
    h, d0, d1 = job
    rows = B.load_rows()
    by, st, out = {r["ts"]: r for r in rows}, B.load_states(), {}
    D = F.Data(rows, {"reserve_soc": 7.0}, B.data("learner_data.json")["solcast"])
    d = d0
    while d <= d1:
        t = dt.datetime.combine(d, dt.time(h))
        r = by.get(t - dt.timedelta(hours=1), {})
        real = None
        if r.get("soc_min") is not None:
            soc = r["soc_min"] if r.get("battery", 0) < 0 else r["soc_max"]
            real = F.replay(D, t, soc)
        if real is not None:
            s = {k: v[bisect.bisect_right(x, t + dt.timedelta(minutes=2)) - 1] for k, (x, v) in st.items() if x and x[0] <= t}
            f = F.forecast(D, t, soc, s or None)
            i = D.idx(t)
            out[d] = {"soc": soc, "miss": f["low_kwh"] - real["low_kwh"], "hours": f["hours"],
                      "house": D.a["house"][i:i + 11 + 24 - h].tolist(), "solar": D.a["solar"][i:i + 11 + 24 - h].tolist(),
                      "sold": [by.get(t + dt.timedelta(hours=k), {}).get("export_kwh") or 0.0 for k in range(3)]}
        d += dt.timedelta(days=1)
    return h, out


def night(R, d, spare_fn):
    """-> (sold kWh, kWh short before the free window)"""
    n = R[18][d]
    cap, lo = 32.24, 0.07 * 32.24
    e, sold, short = n["soc"] / 100 * cap, 0.0, 0.0
    for k, (house, sun) in enumerate(zip(n["house"], n["solar"])):
        h = 18 + k
        if h < 21:
            q = max(0.0, min(spare_fn(h, e, k), (CAP - sold) / EFF, 10.0))
            sold += q * EFF
            e -= q
        e = min(cap, e - (house - sun + 0.24))
        if e < lo:
            short += lo - e
            e = lo
    return sold, short


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="frm", default="2026-09-15")
    ap.add_argument("--to", default="2026-12-30")
    a = ap.parse_args()
    d0, d1 = dt.date.fromisoformat(a.frm), dt.date.fromisoformat(a.to)
    with ProcessPoolExecutor(4) as ex:
        R = dict(ex.map(one, [(h, d0, d1) for h in HOURS]))
    days = sorted(d for d in R[18] if all(d in R[h] for h in (19, 20)))[20:]          # 20 nights to learn from first

    def rule(d, aim):
        def spare(h, e, k):
            low = F.simulate(R[h][d]["hours"], e / 32.24 * 100, dt.datetime.combine(d, dt.time(h)),
                             {"reserve_soc": 7.0})["low_kwh"]
            m = 0.0
            if aim is not None:
                past = [((d - g).days, x, v["miss"]) for x in HOURS for g, v in R[x].items() if g < d]
                m = max(0.0, F.safe_margin(past, h, aim))
            left = sum(v for x, v in SHARE.items() if x >= h)
            return (low - m) * SHARE[h] / left
        return spare

    def show(name, res, nights):
        s, x = np.array([r[0] for r in res]), np.array([r[1] for r in res])
        print("  %-34s sold %5.1f kWh/night on %2d nights | short on %2d (%.1f kWh in all, worst %.1f) | worth $%.2f a month"
              % (name, s.mean(), (s > 0.3).sum(), (x > 0.1).sum(), x.sum(), x.max(),
                 30.4 * (PAID * s.mean() - SHORT * x.mean())))
    old = {d: night(R, d, lambda h, e, k, d=d: R[18][d]["sold"][k] / EFF) for d in days}
    res = {q: {d: night(R, d, rule(d, q)) for d in days} for q in (None, 0.82, 0.9, 0.95, 0.97, 0.99)}
    first = next((d for d in days if old[d][0] > 1), days[0])
    for lab, ds in (("all nights from %s" % days[0], days), ("since selling began, %s" % first, [d for d in days if d >= first]),
                    ("last 30 nights", days[-30:])):
        print("%s: %d nights" % (lab, len(ds)))
        show("no selling", [night(R, d, lambda h, e, k: 0.0) for d in ds], ds)
        show("as happened (old plan + you)", [old[d] for d in ds], ds)
        for q in res:
            show("new, no margin" if q is None else "new, margin aims for %.0f%% short" % (100 - 100 * q), [res[q][d] for d in ds], ds)


if __name__ == "__main__":
    main()
