"""The planner's single forecast: house use, solar and the battery for the next 24 hours, hour by hour.

Plain Python (no numpy) so the same code runs offline (backtest_forecast.py) and in Home Assistant (pyscript).

Inputs (all hourly, kW means, oldest first, the last complete hour last):
  hist      list of dicts {ts (datetime, hour start), house, solar, soc, <loads...>} - at least 14 days
  now       datetime of the forecast (any minute; hours before now.hour are history)
  soc_now   battery % now
  sol_day   {date: kWh} day-ahead solar forecasts (Solcast p50) - today and tomorrow if known
  live      optional {ac_kw, loads_kw: {name: kW}} power right now
Settings (cfg): capacity_kwh, reserve_soc, loss_kw, free [11, 14], charge_kw, controlled (load names), aircon

Output: dict with
  hours: [{ts, house, solar, net, soc, grid}]  for the next 24 hours, under the house's standing rules
         (self-consumption; grid charging in the free window at charge_kw to 100%; no selling)
  low_soc, low_ts      lowest battery % before the next free window starts
  need_kwh             kWh the battery has to supply from now to that low point (incl. inverter overhead)
  spare_kwh            battery kWh above the reserve at that low point (negative = runs short by that much)
  runout_ts            when it would reach the reserve before the free window (None if it doesn't)
  free_import_kwh      grid kWh in the next free window (house + battery charging - solar)
  soc_6pm              battery % at the next 6pm
"""
import datetime as dt

DEFAULTS = {"capacity_kwh": 32.24, "reserve_soc": 7.0, "loss_kw": 0.24, "free": [11, 14], "charge_kw": 9.5,
            "controlled": ["hot_water", "pool_heat_pump", "pool_pump", "chlorinator", "tesla"],
            "aircon": ["aircon_up", "aircon_down"], "days": 14, "half_life_days": 4.0,
            "live_hours": 4, "live_weight": 0.6, "live_decay": 0.7, "ac_decay": 0.8, "solar_days": 7}


def _v(r, k):
    x = r.get(k)
    return x if isinstance(x, (int, float)) else None


def profiles(hist, now, c):
    """Exponentially weighted hour-of-day profiles over the last `days` days (before today):
    base (house without controlled loads and aircon), aircon, each controlled load, and the solar shape."""
    keys = ["base", "ac"] + list(c["controlled"])
    acc = {k: [[0.0, 0.0] for _ in range(24)] for k in keys}
    sol = [[0.0, 0.0] for _ in range(24)]
    today = now.date()
    for r in hist:
        age = (today - r["ts"].date()).days
        if age < 1 or age > c["days"]:
            continue
        h = r["ts"].hour
        w = 0.5 ** ((age - 1) / c["half_life_days"])
        house = _v(r, "house")
        if house is not None:
            ctl = sum(_v(r, k) or 0 for k in c["controlled"])
            ac = sum(_v(r, k) or 0 for k in c["aircon"])
            for k, val in (("base", house - ctl - ac), ("ac", ac)):
                acc[k][h][0] += w * val
                acc[k][h][1] += w
            for k in c["controlled"]:
                acc[k][h][0] += w * (_v(r, k) or 0)
                acc[k][h][1] += w
        s = _v(r, "solar")
        if s is not None and age <= c["solar_days"]:
            sol[h][0] += s
            sol[h][1] += 1
    prof = {k: [(a / b if b else 0.0) for a, b in acc[k]] for k in keys}
    shape = [(a / b if b else 0.0) for a, b in sol]
    tot = sum(shape)
    prof["solar_shape"] = [x / tot for x in shape] if tot > 0 else [0.0] * 24
    return prof


def forecast(hist, now, soc_now, sol_day=None, live=None, cfg=None):
    c = dict(DEFAULTS, **(cfg or {}))
    sol_day = sol_day or {}
    live = live or {}
    prof = profiles(hist, now, c)
    by = {r["ts"]: r for r in hist}
    h0 = now.replace(minute=0, second=0, microsecond=0)

    # live scale: how today's base use compares with the profile over the last few complete hours
    act = exp = 0.0
    for k in range(1, c["live_hours"] + 1):
        r = by.get(h0 - dt.timedelta(hours=k))
        if not r or _v(r, "house") is None:
            continue
        base = r["house"] - sum(_v(r, x) or 0 for x in c["controlled"]) - sum(_v(r, x) or 0 for x in c["aircon"])
        act += base
        exp += prof["base"][r["ts"].hour]
    ratio = min(1.8, max(0.6, act / exp)) if exp > 0.3 else 1.0

    last = by.get(h0 - dt.timedelta(hours=1), {})
    ac_now = live.get("ac_kw")
    if ac_now is None:
        ac_now = sum(_v(last, x) or 0 for x in c["aircon"])
    loads_now = live.get("loads_kw") or {k: _v(last, k) or 0 for k in c["controlled"]}

    # solar: day total x shape; today scaled by how the day is tracking so far
    def day_total(d):
        p = sol_day.get(d)
        return p if p is not None else None
    sofar_act = sofar_exp = 0.0
    td = day_total(now.date())
    for k in range(0, now.hour):
        r = by.get(h0.replace(hour=k))
        if r and _v(r, "solar") is not None and td:
            sofar_act += r["solar"]
            sofar_exp += td * prof["solar_shape"][k]
    track = min(1.5, max(0.3, sofar_act / sofar_exp)) if sofar_exp > 2 else 1.0

    hours = []
    for k in range(0, 24):
        t = h0 + dt.timedelta(hours=k)
        h = t.hour
        s_live = 1 + (ratio - 1) * c["live_weight"] * (c["live_decay"] ** k)
        base = prof["base"][h] * s_live
        ac = ac_now * (c["ac_decay"] ** (k + 1)) if ac_now > 0.3 else prof["ac"][h]
        ctl = 0.0
        for name in c["controlled"]:
            now_kw = loads_now.get(name) or 0
            # a load running now carries on for the next 2 hours, then its usual pattern
            ctl += now_kw if (now_kw > 0.5 and k < 2) else prof[name][h]
        house = base + ac + ctl
        dtot = day_total(t.date())
        if dtot is None:
            dtot = sum(_v(r, "solar") or 0 for r in hist if r["ts"].date() == (t.date() - dt.timedelta(days=1))) or 0
        sol = dtot * prof["solar_shape"][h] * (track if t.date() == now.date() else 1.0)
        hours.append({"ts": t, "house": house, "solar": sol})
    if now.minute:                       # the current hour is partly gone
        hours[0]["frac"] = 1 - now.minute / 60.0
    return simulate(hours, soc_now, now, c)


def simulate(hours, soc_now, now, cfg=None):
    """Battery under the standing rules: self-consumption, free-window grid charging, no selling."""
    c = dict(DEFAULTS, **(cfg or {}))
    cap, rsv = c["capacity_kwh"], c["reserve_soc"]
    e = soc_now / 100 * cap
    lo_e = rsv / 100 * cap
    out = []
    low = (soc_now, now)
    need = 0.0
    run = 0.0
    runout = None
    free_imp = 0.0
    soc6 = None
    before_free = True
    free_done = False                 # only the next free window counts towards free_import_kwh
    for x in hours:
        t, frac = x["ts"], x.get("frac", 1.0)
        h = t.hour
        in_free = c["free"][0] <= h < c["free"][1]
        if in_free:
            before_free = False
        elif not before_free:
            free_done = True
        net = (x["house"] - x["solar"]) * frac
        grid = 0.0
        if in_free:
            ch = max(0.0, min(c["charge_kw"] * frac, cap - e))   # grid-first charging to 100%
            e += ch
            grid = net + ch + c["loss_kw"] * frac                # house + charging + overhead - solar
            if not free_done:
                free_imp += max(0.0, grid)
        else:
            draw = net + c["loss_kw"] * frac          # what the battery must supply (negative = charging)
            if draw > 0:
                take = min(draw, max(0.0, e - lo_e))
                e -= take
                grid = draw - take
                if before_free:
                    run += draw
                    need = max(need, run)
                    if grid > 0 and runout is None:
                        runout = t
            else:
                e = min(cap, e - draw)
                if before_free:
                    run += draw                                  # solar surplus refills what was drawn
        soc = e / cap * 100
        if before_free and soc < low[0]:
            low = (soc, t)
        if h == 18 and soc6 is None and t > now:
            soc6 = soc
        out.append({"ts": t, "house": round(x["house"], 3), "solar": round(x["solar"], 3), "net": round(net, 3),
                    "soc": round(soc, 2), "grid": round(grid, 3)})
    spare = (low[0] - rsv) / 100 * cap if runout is None else -sum(o["grid"] for o in out if o["ts"] < _free_start(now, c))
    return {"hours": out, "low_soc": round(low[0], 1), "low_ts": low[1], "need_kwh": round(need, 2),
            "spare_kwh": round(spare, 2), "runout_ts": runout, "free_import_kwh": round(free_imp, 2),
            "soc_6pm": round(soc6, 1) if soc6 is not None else None}


def _free_start(now, c):
    s = now.replace(hour=c["free"][0], minute=0, second=0, microsecond=0)
    return s if now < s else s + dt.timedelta(days=1)
