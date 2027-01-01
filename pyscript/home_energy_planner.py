"""Home energy planner (ha-home-energy) - the single forecast for the house.

The forecast itself is tools/planner/forecast.py, installed as pyscript/modules/home_energy_forecast.py and loaded
here as ordinary Python, so Home Assistant runs exactly the code the back test checks.

Every 5 minutes it publishes sensor.energy_forecast:
  state       kWh the battery can spare tonight: what is left at its lowest point before the next free window, above
              the reserve, after the safety margin (negative = expected to fall short of that)
  attributes  expected_spare_kwh (without the margin), margin_kwh, need_kwh (the most the battery has to give
              before the next free window),
              low_soc, low_time, runout_time,
              sell_floor_soc (the battery level that keeps tonight's need, margin and reserve: what is above it can be sold;
              none while there is no margin yet), soc_6pm, free_import_kwh (rest of the next free window),
              window_rest (inside the free window: kWh still to be drawn, without battery charging: other, tesla, hot_water),
              night_use_kwh (everyday house use 9pm to the free window, without tank, pool and car), night_used_kwh (of that, so far), night_solar_kwh,
              free_used_kwh / free_total_kwh (today's free window so far / projected), need_parts (kWh to the next free
              window by part), hours (next 24 h: time, house, solar, battery %, grid), updated, error
The margin is learnt: at the first run of each hour the forecast is noted, and once the night is over it is compared
with the low point the same battery would really have reached (a full battery stores no more solar). That and each evening's Solcast forecast are kept in DATA_FILE.

How the 9pm-to-free-window forecast performs (each can be clicked for its history):
  sensor.night_use_forecast       tonight's everyday use; moves during the day, locked at 9pm until the free window
  sensor.night_use_last_forecast  the 9pm forecast for the last finished night
  sensor.night_use_actual         what that night really used
  sensor.night_use_miss           forecast - used (+ = forecast too high); average_miss_7 / _30 in its attributes

Inputs missing for a moment: the last good forecast stays, with its `updated` time and the reason in `error`, for up to
20 minutes; then the sensor is unavailable. It tries again every minute until it works.

Settings: the planner: section of /config/energy_monitoring.yaml (capacity_kwh, reserve_soc, nights_short_pct, loads, temperature,
states: what the loads' own controllers say, sessions: hours a load runs once it is switched on, sessions_status: a sensor
whose `sessions` attribute says when each of those runs began).
"""
import datetime as dt

CONFIG_FILE = "/config/energy_monitoring.yaml"
ENGINE_FILE = "/config/pyscript/modules/home_energy_forecast.py"
DATA_FILE = "/config/pyscript/home_energy_planner_data.json"
SENSOR = "sensor.energy_forecast"
UNIT = {"W": 0.001, "kW": 1.0, "MW": 1000.0}
BAD = (None, "", "unavailable", "unknown")
HISTORY_DAYS = 125
KEEP_MINUTES = 20    # inputs missing (a network dropout): the last good forecast stands this long
LAST = {}            # that forecast: state, attributes, when
ROWS = {}            # hour start (local) -> {signal: hourly mean}; filled once, then only new hours are fetched


@pyscript_executor
def _read_config():
    import yaml
    with open(CONFIG_FILE, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@pyscript_executor
def _work(rows, cfg, now, soc, states, sol_live, sol_log):
    """Forecast, margin and bookkeeping in plain Python. -> dict for the sensor"""
    import datetime as dt
    import importlib.util
    import json
    import os
    import sys
    key, mt = "home_energy_forecast_engine", os.path.getmtime(ENGINE_FILE)
    F = sys.modules.get(key)
    if F is None or getattr(F, "_mtime", None) != mt:
        spec = importlib.util.spec_from_file_location(key, ENGINE_FILE)
        F = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(F)
        F._mtime = mt
        sys.modules[key] = F
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            store = json.load(f)
    except FileNotFoundError:
        store = {}
    sol, misses, opened = store.setdefault("solcast", {}), store.setdefault("misses", []), store.setdefault("open", {})
    changed = False
    for day, v in sol_log.items():               # tomorrow's forecast, kept once each evening
        if day not in sol:
            sol[day] = v
            changed = True
    D = F.Data(rows, cfg, dict(sol_live, **sol))
    fc = F.forecast(D, now, soc, states or None)
    tonight = F.night_of(now, D.c)
    # nights that are over: what was needed, against what was forecast at each hour
    for k in list(opened):
        t = dt.datetime.fromisoformat(k)
        night = F.night_of(t, D.c)
        if night >= tonight:
            continue
        real = F.replay(D, t, opened[k][1]) if isinstance(opened[k], list) else None
        if real is not None:
            misses.append([night.isoformat(), t.hour, round(opened.pop(k)[0] - real["low_kwh"], 3)])
            changed = True
        elif (tonight - night).days > 3:
            opened.pop(k)
            changed = True
    if now.minute < 10 and not [k for k in opened if k[:13] == now.isoformat()[:13]]:
        opened[now.isoformat()] = [fc["low_kwh"], soc]
        changed = True
    m = F.safe_margin([((tonight - dt.date.fromisoformat(d)).days, h, e) for d, h, e in misses
                       if d < tonight.isoformat()], now.hour, D.c["aim"])
    # 9pm-to-free-window use: the forecast is locked at 9pm and checked once the night is over
    nights, live = store.setdefault("nights", {}), F.night_use(D, now, fc)
    if now.hour == 21 and tonight.isoformat() not in nights:
        nights[tonight.isoformat()] = {"f": live["total"]}
        changed = True
    for k, v in nights.items():
        if "a" not in v and k < tonight.isoformat() and (now.hour, now.minute) >= (int(D.c["free"][0]), 7):
            a = F.night_actual(D, dt.date.fromisoformat(k))
            if a is not None:
                v["a"] = a
                changed = True
    if changed:
        store["nights"] = {k: nights[k] for k in sorted(nights)[-400:]}
        old = (tonight - dt.timedelta(days=90)).isoformat()
        store["misses"] = [x for x in misses if x[0] > old]
        old = (tonight - dt.timedelta(days=150)).isoformat()
        store["solcast"] = {d: v for d, v in sol.items() if d > old}
        with open(DATA_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(store, f)
        os.replace(DATA_FILE + ".tmp", DATA_FILE)
    done = [(k, v["f"], v["a"]) for k, v in sorted(nights.items()) if "a" in v]
    avg = lambda n: round(sum(abs(f - a) for _, f, a in done[-n:]) / len(done[-n:]), 2) if done else None
    fc["night"] = dict(live, locked=nights.get(tonight.isoformat(), {}).get("f"), last=done[-1] if done else None,
                       avg7=avg(7), avg30=avg(30), nights=[list(x) for x in done[-60:]])
    n = (int(D.c["free"][0]) - now.hour) % 24 or 24
    fc["window_rest"] = F.window_rest(fc, now, D.c)
    fc["need_parts"] = {k: round(sum(v[:n]), 1) for k, v in fc.pop("parts").items()}
    fc["margin_kwh"] = None if m is None else round(m, 2)
    return fc


def _settings():
    c = _read_config()
    p = c.get("planner") or {}
    nh = c.get("nest_hub") or {}
    m = dict({"grid": "sensor.sigen_plant_grid_active_power", "solar": "sensor.sigen_plant_pv_power",
              "house": "sensor.sigen_plant_consumed_power",
              "battery_soc": "sensor.sigen_plant_battery_state_of_charge"}, **(nh.get("meters") or {}))
    ent = lambda v: v.get("entity") if isinstance(v, dict) else v
    power = {"house": ent(m["house"]), "solar": ent(m["solar"]), "grid": ent(m["grid"])}
    loads = p.get("loads") or {}
    for name, e in loads.items():
        power[name] = ent(e)
    cfg = {"capacity_kwh": float(p.get("capacity_kwh", 32.24)), "reserve_soc": float(p.get("reserve_soc", 10)),
           "free": list((nh.get("tariff") or {}).get("free", [11, 14])),
           "devices": [x for x in loads if not x.startswith("aircon")],
           "aircon": [x for x in loads if x.startswith("aircon")]}
    for k in ("loss_kw", "charge_kw", "home_pen"):
        if k in p:
            cfg[k] = float(p[k])
    if "sessions" in p:
        cfg["sessions"] = {k: float(v) for k, v in (p["sessions"] or {}).items() if k in loads}
    if "nights_short_pct" in p:                  # how often the margin may prove too small
        cfg["aim"] = 1 - float(p["nights_short_pct"]) / 100.0
    sol = p.get("solar_forecast") or {"today": "sensor.solcast_pv_forecast_forecast_today",
                                      "tomorrow": "sensor.solcast_pv_forecast_forecast_tomorrow"}
    extra = {"temp": p.get("temperature"), "people_home": (p.get("extra") or {}).get("people_home")}
    return power, {k: v for k, v in extra.items() if v}, ent(m["battery_soc"]), cfg, sol, p.get("states") or {}, p.get("sessions_status")


def _sessions(entity, names):
    """{"start_<load>": local start time, or "" when it is off}, from the sensor that follows long runs."""
    from homeassistant.util import dt as dt_util
    try:
        s = (state.getattr(entity) or {}).get("sessions")
    except Exception:
        s = None
    out = {}
    if not isinstance(s, dict):
        return out
    for name in names:
        for slug, v in s.items():
            if slug == name or slug.startswith(name + "_"):
                t = dt_util.parse_datetime(str(v.get("start"))) if v.get("active") else None
                out["start_" + name] = dt_util.as_local(t).replace(tzinfo=None).isoformat() if t else ""
    return out


def _num(entity):
    try:
        return float(state.get(entity))
    except Exception:
        return None


def _kw(entity):
    v = _num(entity)
    if v is None:
        return None
    return v * UNIT.get((state.getattr(entity) or {}).get("unit_of_measurement"), 1.0)


def _fetch(power, temp, start, end):          # temp: {column: entity} of the other hourly means
    """Hourly means into ROWS (power in kW)."""
    from homeassistant.util import dt as dt_util
    sig = dict(power)
    sig.update(temp)
    resp = service.call("recorder", "get_statistics", return_response=True, statistic_ids=sorted(set(sig.values())),
                        start_time=start.isoformat(), end_time=end.isoformat(), period="hour", types=["mean"],
                        units={"power": "kW"})
    stats = (resp or {}).get("statistics", {})
    for col, e in sig.items():
        for x in stats.get(e, []):
            if x.get("mean") is not None:
                ts = dt_util.as_local(dt_util.parse_datetime(x["start"])).replace(tzinfo=None)
                ROWS.setdefault(ts, {"ts": ts})[col] = x["mean"]


def _history(power, temp, now_aw):
    now = now_aw.replace(tzinfo=None)
    last = now.replace(minute=0, second=0, microsecond=0) - dt.timedelta(hours=1)
    now_aw = now_aw.replace(minute=0, second=0)           # whole hours, so none is lost between chunks
    if len(ROWS) < 24 * 7:
        for d in range(HISTORY_DAYS, 0, -25):
            _fetch(power, temp, now_aw - dt.timedelta(days=d), now_aw - dt.timedelta(days=max(0, d - 25)))
    elif (ROWS.get(last) or {}).get("house") is None:
        _fetch(power, temp, now_aw - dt.timedelta(days=3), now_aw)
    old = now - dt.timedelta(days=HISTORY_DAYS + 1)
    for t in [t for t in ROWS if t < old]:
        ROWS.pop(t)
    rows = dict(ROWS)
    if (rows.get(last) or {}).get("house") is None:       # the hour just ended isn't in the statistics yet
        r = {"ts": last}
        for col, e in power.items():
            r[col] = _kw(e)
        rows[last] = r
    return [rows[k] for k in sorted(rows)]


def _solcast(entity):
    """{"p50", "p10", "det": [[h, m, p50 kW, p10 kW], ...]} of a Solcast day sensor (6-10:30am detail)."""
    p50 = _num(entity)
    if p50 is None:
        return None
    a = state.getattr(entity) or {}
    det = []
    for x in a.get("detailedForecast") or []:
        ps = str(x.get("period_start", ""))
        if len(ps) >= 16 and 6 <= int(ps[11:13]) < 11:
            det.append([int(ps[11:13]), int(ps[14:16]), x.get("pv_estimate"), x.get("pv_estimate10")])
    return {"p50": p50, "p10": a.get("estimate10"), "det": det}


def _fmt(t):
    if not t:
        return None
    return "%d:%02d%s" % (t.hour % 12 or 12, t.minute, "am" if t.hour < 12 else "pm")


def _publish_night(n):
    base = {"unit_of_measurement": "kWh", "state_class": "measurement"}
    state.set("sensor.night_use_forecast", n["locked"] if n["locked"] is not None else n["total"], dict(
        base, friendly_name="Tonight's use, 9pm-11am (forecast)", icon="mdi:weather-night",
        locked_at_9pm=n["locked"] is not None, used_so_far_kwh=n["used"], latest_estimate_kwh=n["total"]))
    if n["last"]:
        night, f, a = n["last"]
        state.set("sensor.night_use_last_forecast", f, dict(
            base, friendly_name="Last night forecast", icon="mdi:crystal-ball", night=night))
        state.set("sensor.night_use_actual", a, dict(
            base, friendly_name="Last night used", icon="mdi:home-lightning-bolt", night=night,
            nights=n["nights"]))                      # [[night, forecast, used], ...] for a chart
        state.set("sensor.night_use_miss", round(f - a, 1), dict(
            base, friendly_name="Last night miss", icon="mdi:target", night=night, average_miss_7=n["avg7"],
            average_miss_30=n["avg30"]))


@time_trigger("cron(* * * * *)")
def energy_forecast_retry():
    """After a failed run: again each minute instead of waiting for the next five."""
    try:
        failed = state.get(SENSOR) in BAD or (state.getattr(SENSOR) or {}).get("error")
    except Exception:
        return
    if failed:
        energy_forecast_update()


@time_trigger("startup", "cron(2-57/5 * * * *)")
@service
def energy_forecast_update():
    """Work out the house forecast and publish sensor.energy_forecast."""
    task.unique("energy_forecast_update", kill_me=True)
    from homeassistant.util import dt as dt_util
    now_aw = dt_util.now().replace(microsecond=0)
    now = now_aw.replace(tzinfo=None)
    try:
        power, temp, soc_ent, cfg, sol, st_ent, ses_ent = _settings()
        rows = _history(power, temp, now_aw)
        soc = _num(soc_ent)
        if soc is None or len(rows) < 24 * 7:
            raise ValueError("not enough data (battery %s, %d hours of history)" % (soc, len(rows)))
        live, keep = {}, {}
        for key, d in (("today", now.date()), ("tomorrow", now.date() + dt.timedelta(days=1))):
            v = _solcast(sol[key]) if sol.get(key) else None
            if v:
                live[d.isoformat()] = v
                if key == "tomorrow" and now.hour >= 20:
                    keep[d.isoformat()] = v
        states = {}
        for k, e in st_ent.items():
            try:
                v = state.get(e)
            except Exception:
                v = None
            if v not in BAD:
                states[k] = str(v)
        if ses_ent and cfg.get("sessions"):
            states.update(_sessions(ses_ent, list(cfg["sessions"])))
        fc = _work(rows, cfg, now, soc, states, live, keep)
        f0, f1 = cfg["free"]
        used = None
        if f0 <= now.hour < f1:                      # free window running: grid bought since it started
            used = 0.0
            for r in rows:
                if r["ts"].date() == now.date() and f0 <= r["ts"].hour < now.hour:
                    used += max(0.0, r.get("grid") or 0.0)
            used += max(0.0, _kw(power["grid"]) or 0.0) * now.minute / 60.0
        hours = []
        for h in fc["hours"]:
            hours.append({"t": h["ts"].strftime("%H:%M"), "house": round(h["house"], 2), "solar": round(h["solar"], 2),
                          "soc": round(h["soc"], 1), "grid": round(h["grid"], 2)})
        spare = fc["spare_kwh"] - (fc["margin_kwh"] or 0.0)
        floor = None
        if fc["margin_kwh"] is not None:
            floor = round(min(100.0, max(cfg["reserve_soc"], soc - spare / cfg["capacity_kwh"] * 100)), 1)
        attrs = {
            "sell_floor_soc": floor,
            "expected_spare_kwh": fc["spare_kwh"], "margin_kwh": fc["margin_kwh"], "need_kwh": fc["need_kwh"],
            "low_soc": fc["low_soc"], "low_time": _fmt(fc["low_ts"]), "runout_time": _fmt(fc["runout_ts"]),
            "soc_6pm": fc["soc_6pm"], "free_import_kwh": fc["free_import_kwh"],
            "free_used_kwh": round(used, 1) if used is not None else None,
            "free_total_kwh": round(used + fc["free_import_kwh"], 1) if used is not None else None,
            "window_rest": fc["window_rest"],
            "night_use_kwh": fc["night"]["total"], "night_used_kwh": fc["night"]["used"],
            "night_solar_kwh": fc["night"]["solar"],
            "need_parts": fc["need_parts"], "hours": hours, "reserve_soc": cfg["reserve_soc"],
            "updated": now_aw.isoformat(), "error": None,
            "unit_of_measurement": "kWh", "friendly_name": "Energy forecast", "icon": "mdi:crystal-ball"}
        state.set(SENSOR, round(spare, 1), attrs)
        LAST.update({"state": round(spare, 1), "attrs": attrs, "at": now_aw})
        _publish_night(fc["night"])
    except Exception as e:
        log.warning("energy forecast: %s" % e)
        if LAST and (now_aw - LAST["at"]).total_seconds() < KEEP_MINUTES * 60:
            state.set(SENSOR, LAST["state"], dict(LAST["attrs"], error=str(e)))     # `updated` still says how old it is
            return
        state.set(SENSOR, "unavailable", {"error": str(e), "updated": now_aw.isoformat(),
                                          "friendly_name": "Energy forecast", "icon": "mdi:crystal-ball"})
