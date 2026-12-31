"""Build the planner's history dataset: one row per hour from Home Assistant's long-term statistics.

    python tools/planner/dataset.py [--config house.yaml] [--days 365]

Reads HA_URL / HA_TOKEN from the environment (see tools/ha.py). Writes data/planner/hours.csv (git-ignored).

Columns (power in kW, hourly means unless noted; empty = no data that hour):
  ts            local hour start (ISO, with offset)
  house solar battery grid        meters (battery + = charging, grid + = buying)
  soc soc_min soc_max             battery %
  import_kwh export_kwh           grid energy in the hour (from energy totals if configured, else from grid power)
  temp                            outdoor temperature
  <load>                          each planner load's power (kW)
  <extra>                         planner.extra values as recorded

Signals come from the config: nest_hub.meters (grid, solar, house, battery, battery_soc) and the optional
planner: section:

planner:
  temperature: sensor.outdoor_temp
  import_energy: sensor.grid_import_total      # cumulative kWh/MWh totals (optional)
  export_energy: sensor.grid_export_total
  loads:                                         # big or controllable loads, by name
    hot_water: sensor.hot_water_power
    pool_heat_pump: sensor.pool_heat_pump_power
  extra:                                         # other hourly means, unconverted
    people_home: sensor.people_home
"""
import argparse
import csv
import datetime as dt
import os
import sys
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import common  # noqa: E402
import ha  # noqa: E402

UNIT_KW = {"W": 0.001, "kW": 1.0, "MW": 1000.0}
UNIT_KWH = {"Wh": 0.001, "kWh": 1.0, "MWh": 1000.0}


def entity(v):
    return v.get("entity") if isinstance(v, dict) else v


def signals(c):
    """(column, entity, kind, sign) for everything the dataset reads."""
    nh = c.get("nest_hub") or {}
    m = dict({"grid": "sensor.sigen_plant_grid_active_power", "solar": "sensor.sigen_plant_pv_power",
              "house": "sensor.sigen_plant_consumed_power", "battery": "sensor.sigen_plant_battery_power",
              "battery_soc": "sensor.sigen_plant_battery_state_of_charge"}, **(nh.get("meters") or {}))
    p = c.get("planner") or {}
    out = []
    for col in ("house", "solar", "battery", "grid"):
        v = m.get(col)
        if v:
            out.append((col, entity(v), "power", (v.get("sign", 1) if isinstance(v, dict) else 1)))
    out.append(("soc", entity(m["battery_soc"]), "soc", 1))
    if p.get("temperature"):
        out.append(("temp", p["temperature"], "temp", 1))
    for name, e in (p.get("loads") or {}).items():
        out.append((name, entity(e), "power", 1))
    for name, e in (p.get("extra") or {}).items():     # other numbers kept as they are (people home, pool temp...)
        out.append((name, entity(e), "raw", 1))
    for col in ("import_energy", "export_energy"):
        if p.get(col):
            out.append((col.replace("_energy", "_kwh"), p[col], "energy", 1))
    return out


def units():
    u = {}
    for typ in ("mean", "sum"):
        for s in ha.call({"type": "recorder/list_statistic_ids", "statistic_type": typ})["result"]:
            u[s["statistic_id"]] = s.get("statistics_unit_of_measurement")
    return u


def fetch(ids, start, end):
    """Hourly statistics in 30-day chunks: {id: {hour_start_ms: row}}."""
    out = {i: {} for i in ids}
    t = start
    while t < end:
        t2 = min(end, t + dt.timedelta(days=30))
        r = ha.call({"type": "recorder/statistics_during_period", "start_time": t.isoformat(),
                     "end_time": t2.isoformat(), "statistic_ids": ids, "period": "hour",
                     "types": ["mean", "min", "max", "sum"]})["result"]
        for i, rows in r.items():
            for row in rows:
                out[i][row["start"]] = row
        t = t2
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    ap.add_argument("--days", type=int, default=365)
    a = ap.parse_args()
    c = common.config(a.config)
    tz = ZoneInfo(c.get("timezone", "UTC"))
    sig = signals(c)
    u = units()
    missing = [e for _, e, _, _ in sig if e not in u]
    if missing:
        print("no long-term statistics for:", ", ".join(missing))
    sig = [s for s in sig if s[1] in u]
    end = dt.datetime.now(tz).replace(minute=0, second=0, microsecond=0)
    start = end - dt.timedelta(days=a.days)
    data = fetch(sorted({e for _, e, _, _ in sig}), start, end)

    hours = sorted({k for d in data.values() for k in d})
    cols = ["ts"] + [s[0] for s in sig if s[2] != "energy"]
    cols[cols.index("soc") + 1:cols.index("soc") + 1] = ["soc_min", "soc_max"]
    cols += ["import_kwh", "export_kwh"]
    prev = {}
    rows = []
    for h in hours:
        r = {"ts": dt.datetime.fromtimestamp(h / 1000, tz).isoformat()}
        for col, e, kind, sign in sig:
            x = data[e].get(h)
            if kind == "energy":
                s = x.get("sum") if x else None
                f = UNIT_KWH.get(u[e], 1.0)
                if s is not None and e in prev and prev[e][0] == h - 3600000:
                    d = (s - prev[e][1]) * f
                    r[col] = round(d, 3) if 0 <= d < 100 else ""
                if s is not None:
                    prev[e] = (h, s)
                continue
            if not x or x.get("mean") is None:
                continue
            f = UNIT_KW.get(u[e], 1.0) if kind == "power" else 1.0
            r[col] = round(x["mean"] * f * sign, 3)
            if kind == "soc":
                r["soc_min"] = round(x["min"], 1) if x.get("min") is not None else ""
                r["soc_max"] = round(x["max"], 1) if x.get("max") is not None else ""
        g = r.get("grid")
        if g not in (None, "") and "import_kwh" not in r:
            r["import_kwh"] = round(max(0, g), 3)
        if g not in (None, "") and "export_kwh" not in r:
            r["export_kwh"] = round(max(0, -g), 3)
        rows.append(r)

    out = os.path.join(common.DATA, "planner")
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, "hours.csv")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    have = {col: sum(1 for r in rows if r.get(col) not in (None, "")) for col in cols[1:]}
    print("%d hours %s -> %s, written to %s" % (len(rows), rows[0]["ts"][:10] if rows else "-",
                                              rows[-1]["ts"][:16] if rows else "-", path))
    for col, n in have.items():
        print("  %-16s %5d hours" % (col, n))


if __name__ == "__main__":
    main()
