"""Score how the house actually did, from data/planner/hours.csv (tools/planner/dataset.py).

    python tools/planner/score.py [--config house.yaml] [--from 2026-11-01] [--to 2026-12-31]

This is the benchmark any new plan has to beat, plus how good simple forecasts are.

Per day (calendar): grid cost under the tariff (nest_hub.tariff, defaults = GloBird ZeroHero), what was sold in the
super-export window, whether the daily credit was earned, free-window kWh against the cap.
Per night (the evening's selling through to the free window next morning):
  low       lowest battery % before the free window
  spare     kWh still in the battery above the reserve at that low point (could have been sold)
  missed    min(spare, super-export kWh not used): extra that could have been sold with perfect hindsight
  paid      kWh bought at a price between the evening and the free window (ran short, or a load beat the battery)
Forecasts (night 6pm-6am and morning 6-11am house use without the controllable loads): mean absolute error of
"same as yesterday", "average of the last 7" and "same weekday, last 4 weeks", for the new planner to beat.

Writes data/planner/days.csv.
"""
import argparse
import csv
import datetime as dt
import os
import statistics as st
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import common  # noqa: E402
from generate_nest_hub import DEFAULTS  # noqa: E402

CONTROLLED = ("hot_water", "pool_heat_pump", "pool_pump", "chlorinator", "tesla")


def num(r, k):
    v = r.get(k)
    return float(v) if v not in (None, "") else None


def tariff(c):
    t = dict(DEFAULTS["tariff"])
    t.update(((c.get("nest_hub") or {}).get("tariff") or {}))
    return t


def in_h(h, w):
    return w and w[0] <= h < w[1]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    ap.add_argument("--from", dest="frm")
    ap.add_argument("--to")
    a = ap.parse_args()
    c = common.config(a.config)
    p = c.get("planner") or {}
    t = tariff(c)
    cap = float(p.get("capacity_kwh", 32.24))
    rsv = float(p.get("reserve_soc", 10))
    free, peak = t["free"], t["peak"]
    fi, se, cr = t.get("feed_in") or {}, t.get("super_export") or {}, t.get("credit") or {}

    rows = list(csv.DictReader(open(os.path.join(common.DATA, "planner", "hours.csv"), encoding="utf-8")))
    by_day = {}
    for r in rows:
        ts = dt.datetime.fromisoformat(r["ts"])
        r["_h"] = ts.hour
        by_day.setdefault(ts.date(), {})[ts.hour] = r
    days = sorted(by_day)

    out = []
    for i, d in enumerate(days):
        H = by_day[d]
        if len(H) < 22:
            continue
        imp = {h: num(r, "import_kwh") or 0 for h, r in H.items()}
        exp = {h: num(r, "export_kwh") or 0 for h, r in H.items()}
        free_kwh = sum(v for h, v in imp.items() if in_h(h, free))
        peak_kwh = sum(v for h, v in imp.items() if in_h(h, peak))
        sh_kwh = sum(v for h, v in imp.items() if not in_h(h, free) and not in_h(h, peak))
        over = max(0, free_kwh - t["free_cap_kwh"]) if t.get("free_cap_kwh") else 0
        buy = sh_kwh * t["shoulder"] + peak_kwh * t["peak_price"] + over * (t.get("free_over_cap_price") or t["shoulder"])
        fi_kwh = sum(v for h, v in exp.items() if in_h(h, fi.get("hours")))
        se_kwh = sum(v for h, v in exp.items() if in_h(h, se.get("hours")))
        sold = min(se_kwh, se.get("cap_kwh", 0) or 0)
        credit_ok = bool(cr) and all(imp.get(h, 1) <= cr.get("max_import_kwh_per_hour", 0.03) for h in range(*cr["hours"]))
        earn = fi_kwh * fi.get("price", 0) + sold * se.get("price", 0) + (cr.get("amount", 0) if credit_ok else 0)
        row = {"date": d.isoformat(), "supply": t["supply"], "buy": round(buy, 2), "earn": round(earn, 2),
               "net": round(t["supply"] + buy - earn, 2), "paid_kwh": round(sh_kwh + peak_kwh, 2),
               "free_kwh": round(free_kwh, 1), "over_cap_kwh": round(over, 1), "sold_kwh": round(sold, 1),
               "export_kwh": round(sum(exp.values()), 1), "credit": int(credit_ok),
               "soc_6pm": num(H.get(18, {}), "soc"), "soc_9pm": num(H.get(21, {}), "soc")}

        # the night that starts this evening and ends at the next free window
        nx = by_day.get(d + dt.timedelta(days=1))
        if nx and len(nx) >= 11:
            span = [H[h] for h in range(21, 24) if h in H] + [nx[h] for h in range(0, free[0]) if h in nx]
            lows = [num(r, "soc_min") for r in span if num(r, "soc_min") is not None]
            if lows:
                low = min(lows)
                spare = max(0.0, (low - rsv) / 100 * cap)
                row.update({"low": low, "spare_kwh": round(spare, 1),
                            "missed_kwh": round(min(spare, max(0, (se.get("cap_kwh", 0) or 0) - se_kwh)), 1),
                            "paid_night_kwh": round(sum(num(r, "import_kwh") or 0 for r in span), 2)})

        # forecast targets: house use without the controllable loads
        def base(hs, src):
            v = []
            for h in hs:
                r = src.get(h) if src else None
                if not r or num(r, "house") is None:
                    return None
                v.append(num(r, "house") - sum(num(r, k) or 0 for k in CONTROLLED))
            return sum(v)
        night = base(range(18, 24), H)
        if night is not None and nx:
            n2 = base(range(0, 6), nx)
            row["night_base_kwh"] = round(night + n2, 2) if n2 is not None else None
        row["morning_base_kwh"] = base(range(6, free[0]), H)
        if row["morning_base_kwh"] is not None:
            row["morning_base_kwh"] = round(row["morning_base_kwh"], 2)
        out.append(row)

    path = os.path.join(common.DATA, "planner", "days.csv")
    keys = list(dict.fromkeys(k for r in out for k in r))
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(out)

    sel = [r for r in out if (not a.frm or r["date"] >= a.frm) and (not a.to or r["date"] <= a.to)]
    if not sel:
        print("no days in range")
        return

    def s(k):
        return sum(r.get(k) or 0 for r in sel)
    nights = [r for r in sel if r.get("low") is not None]
    sold_n = [r for r in nights if (r.get("sold_kwh") or 0) >= 1]
    short = [r for r in nights if (r.get("paid_night_kwh") or 0) > 0.3 or r["low"] <= rsv + 1]
    print("%s to %s: %d days, %d nights (%d with selling)" % (sel[0]["date"], sel[-1]["date"], len(sel), len(nights), len(sold_n)))
    print("  grid bill        $%.2f  ($%.2f/day: supply %.2f, bought %.2f, earned %.2f)"
          % (s("net"), s("net") / len(sel), s("supply") / len(sel), s("buy") / len(sel), s("earn") / len(sel)))
    print("  paid kWh         %.1f  (%.2f/day)   free kWh %.0f (%.1f/day, over cap %.1f)"
          % (s("paid_kwh"), s("paid_kwh") / len(sel), s("free_kwh"), s("free_kwh") / len(sel), s("over_cap_kwh")))
    print("  sold 6-9pm       %.0f kWh (%.1f per selling night)   credit earned %d of %d days"
          % (s("sold_kwh"), s("sold_kwh") / max(1, len(sold_n)), s("credit"), len(sel)))
    if nights:
        lows = sorted(r["low"] for r in nights)
        print("  morning low      median %.0f%%, lowest %.0f%%, short nights %d (paid %.1f kWh)"
              % (st.median(lows), lows[0], len(short), sum(r.get("paid_night_kwh") or 0 for r in nights)))
        mk = sum(r.get("missed_kwh") or 0 for r in sold_n)
        print("  missed selling   %.0f kWh on selling nights = $%.2f (%.2f/night) with perfect hindsight"
              % (mk, mk * (se.get("price", 0) + fi.get("price", 0)), mk * (se.get("price", 0) + fi.get("price", 0)) / max(1, len(sold_n))))

    # forecast baselines over the selected range (history before it is used for the predictors)
    allr = {r["date"]: r for r in out}
    for key, label in (("night_base_kwh", "night 6pm-6am"), ("morning_base_kwh", "morning 6-11am")):
        errs = {"yesterday": [], "last 7 avg": [], "weekday 4 wk": []}
        actual = []
        for r in sel:
            y = r.get(key)
            if y is None:
                continue
            d = dt.date.fromisoformat(r["date"])
            prev = [allr.get((d - dt.timedelta(days=k)).isoformat(), {}).get(key) for k in range(1, 8)]
            wk = [allr.get((d - dt.timedelta(days=7 * k)).isoformat(), {}).get(key) for k in range(1, 5)]
            if prev[0] is not None:
                errs["yesterday"].append(abs(prev[0] - y))
            p7 = [v for v in prev if v is not None]
            if len(p7) >= 4:
                errs["last 7 avg"].append(abs(st.mean(p7) - y))
            w4 = [v for v in wk if v is not None]
            if len(w4) >= 2:
                errs["weekday 4 wk"].append(abs(st.mean(w4) - y))
            actual.append(y)
        if actual:
            print("  forecast %-14s actual avg %.1f kWh; mean error: %s" % (
                label, st.mean(actual), ", ".join("%s %.2f" % (k, st.mean(v)) for k, v in errs.items() if v)))
    print("written", path)


if __name__ == "__main__":
    main()
