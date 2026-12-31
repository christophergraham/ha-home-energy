"""Home energy planner (ha-home-energy) - the single forecast for the house.

Built by tools/build.py from this file and tools/planner/forecast.py (the forecast engine is copied in below,
so Home Assistant runs exactly the code the backtest checks). Edit those two files, not the installed copy.

Every 5 minutes it publishes sensor.energy_forecast:
  state       kWh spare above the reserve at the battery's lowest point before the next free window
              (negative = runs short by that much)
  attributes  low_soc, low_time, need_kwh, runout_time, soc_6pm, free_import_kwh (rest of the next free window),
              free_used_kwh / free_total_kwh (today's free window so far / projected), hours (next 24 h:
              time, house, solar, battery %, grid), updated, error
Settings: the planner: section of /config/energy_monitoring.yaml (capacity_kwh, reserve_soc, loads, ...).
"""
import datetime as dt
import json
import os

# ==== FORECAST ENGINE ====
# (tools/build.py puts tools/planner/forecast.py here)
# ==== END FORECAST ENGINE ====

CONFIG_FILE = "/config/energy_monitoring.yaml"
SENSOR = "sensor.energy_forecast"
UNIT = {"W": 0.001, "kW": 1.0, "MW": 1000.0}


@pyscript_executor
def _read_config():
    import yaml
    with open(CONFIG_FILE, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _settings():
    c = _read_config()
    p = c.get("planner") or {}
    m = dict({"grid": "sensor.sigen_plant_grid_active_power", "solar": "sensor.sigen_plant_pv_power",
              "house": "sensor.sigen_plant_consumed_power", "battery": "sensor.sigen_plant_battery_power",
              "battery_soc": "sensor.sigen_plant_battery_state_of_charge"}, **((c.get("nest_hub") or {}).get("meters") or {}))
    ent = lambda v: v.get("entity") if isinstance(v, dict) else v
    t = ((c.get("nest_hub") or {}).get("tariff") or {})
    sig = {"house": ent(m["house"]), "solar": ent(m["solar"]), "soc": ent(m["battery_soc"]), "grid": ent(m["grid"])}
    for name, e in (p.get("loads") or {}).items():
        sig[name] = ent(e)
    loads = list((p.get("loads") or {}).keys())
    cfg = {"capacity_kwh": float(p.get("capacity_kwh", 32.24)), "reserve_soc": float(p.get("reserve_soc", 10)),
           "free": t.get("free", [11, 14]),
           "controlled": [x for x in loads if not x.startswith("aircon")],
           "aircon": [x for x in loads if x.startswith("aircon")]}
    for k in ("loss_kw", "charge_kw"):
        if k in p:
            cfg[k] = float(p[k])
    sol = p.get("solar_forecast") or {"today": "sensor.solcast_pv_forecast_forecast_today",
                                      "tomorrow": "sensor.solcast_pv_forecast_forecast_tomorrow"}
    return sig, cfg, sol


def _num(entity):
    try:
        return float(state.get(entity))
    except Exception:
        return None


def _unit(entity):
    try:
        return UNIT.get((state.getattr(entity) or {}).get("unit_of_measurement"), 1.0)
    except Exception:
        return 1.0


def _history(sig, now):
    from homeassistant.util import dt as dt_util
    start = now - dt.timedelta(days=15)
    ids = sorted(set(sig.values()))
    resp = service.call("recorder", "get_statistics", return_response=True, statistic_ids=ids,
                        start_time=start.isoformat(), end_time=now.isoformat(), period="hour", types=["mean"])
    stats = (resp or {}).get("statistics", {})
    rows = {}
    for col, e in sig.items():
        f = 1.0 if col == "soc" else _unit(e)
        for x in stats.get(e, []):
            if x.get("mean") is None:
                continue
            ts = dt_util.as_local(dt_util.parse_datetime(x["start"])).replace(tzinfo=None)
            rows.setdefault(ts, {"ts": ts})[col] = x["mean"] * f
    return [rows[k] for k in sorted(rows)]


def _fmt(t):
    if not t:
        return None
    return "%d:%02d%s" % (t.hour % 12 or 12, t.minute, "am" if t.hour < 12 else "pm")


@time_trigger("startup", "cron(*/5 * * * *)")
@service
def energy_forecast_update():
    """Work out the house forecast and publish sensor.energy_forecast."""
    from homeassistant.util import dt as dt_util
    now_aw = dt_util.now()
    now = now_aw.replace(tzinfo=None)
    try:
        sig, cfg, sol = _settings()
        hist = _history(sig, now_aw)
        soc = _num(sig["soc"])
        if soc is None or len(hist) < 24 * 7:
            raise ValueError("not enough data (battery %s, %d hours of history)" % (soc, len(hist)))
        sol_day = {}
        for key, d in (("today", now.date()), ("tomorrow", now.date() + dt.timedelta(days=1))):
            v = _num(sol.get(key)) if sol.get(key) else None
            if v is not None:
                sol_day[d] = v
        live = {"ac_kw": sum((_num(sig[k]) or 0) * _unit(sig[k]) for k in cfg["aircon"]),
                "loads_kw": {k: (_num(sig[k]) or 0) * _unit(sig[k]) for k in cfg["controlled"]}}
        fc = forecast(hist, now, soc, sol_day, live, cfg)
        f0, f1 = cfg["free"]
        used = None
        if f0 <= now.hour < f1:                      # free window running: grid bought since it started
            used = sum(max(0.0, r.get("grid", 0)) for r in hist if r["ts"].date() == now.date() and f0 <= r["ts"].hour < now.hour)
            used += max(0.0, (_num(sig["grid"]) or 0) * _unit(sig["grid"])) * now.minute / 60.0
        attrs = {
            "low_soc": fc["low_soc"], "low_time": _fmt(fc["low_ts"]), "need_kwh": fc["need_kwh"],
            "spare_kwh": fc["spare_kwh"], "runout_time": _fmt(fc["runout_ts"]), "soc_6pm": fc["soc_6pm"],
            "free_import_kwh": fc["free_import_kwh"],
            "free_used_kwh": round(used, 1) if used is not None else None,
            "free_total_kwh": round(used + fc["free_import_kwh"], 1) if used is not None else None,
            "hours": [{"t": h["ts"].strftime("%H:%M"), "house": round(h["house"], 2), "solar": round(h["solar"], 2),
                       "soc": round(h["soc"], 1), "grid": round(h["grid"], 2)} for h in fc["hours"]],
            "reserve_soc": cfg["reserve_soc"], "updated": now_aw.isoformat(), "error": None,
            "unit_of_measurement": "kWh", "friendly_name": "Energy forecast", "icon": "mdi:crystal-ball"}
        state.set(SENSOR, round(fc["spare_kwh"], 1), attrs)
    except Exception as e:
        log.warning("energy forecast: %s" % e)
        state.set(SENSOR, "unavailable", {"error": str(e), "updated": now_aw.isoformat(),
                                          "friendly_name": "Energy forecast", "icon": "mdi:crystal-ball"})
