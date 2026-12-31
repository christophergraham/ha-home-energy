"""The house forecast: how much battery the house needs from now to the next free window.

One engine, run by Home Assistant (pyscript/home_energy_planner.py loads this file) and by backtest_forecast.py.
Needs numpy, which Home Assistant includes.

Each of the next 24 hours is the sum of
  people    the house less every measured device: the last 14 days by hour of day scaled by how today's last 4 hours
            compare, blended with what the 15 most similar days did next (recent profile 50%, 75% for night forecasts)
  devices   the controlled loads: the hours the house's own rules let them run, what they did on recent days from the
            same state, how much energy past runs took, and what their controllers say now (states)
  aircon    what past days did next from the same time of day and aircon level; in the daytime blended with "running
            now fades out"
  solar     Solcast's day total, corrected by how forecasts have turned out and by how today is tracking; mornings by
            this roof's measured shape
and is run through a battery simulation (no selling). safe_margin() is what to hold on top, learnt from the
forecaster's own past misses so that the battery lasts on `aim` of nights (97%). Cost alone would say 82% (a kWh
short costs ~55c, one held back ~12c), but the house would then run short one night in five.
"""
import datetime as dt
import math

import numpy as np

DEFAULTS = {
    "capacity_kwh": 32.24, "reserve_soc": 7.0, "loss_kw": 0.24, "free": [11, 14], "charge_kw": 9.5,
    "aim": 0.97,                                               # share of nights forecast + margin should last
    "devices": ["hot_water", "pool_heat_pump", "pool_pump", "chlorinator", "tesla", "dehydrator", "dehumidifier"],
    "sessions": {"dehydrator": 11, "dehumidifier": 11},        # once on, runs this many hours
    "aircon": ["aircon_up", "aircon_down"],
    "allowed": {"hot_water": [7, 18], "tesla": [11, 17]},      # hours the automations let a load run
    # people
    "days": 14, "half_life_days": 4.0, "live_hours": 4, "live_weight": 0.6, "live_decay": 0.7,
    "recent_day": 0.5, "recent_night": 0.75, "lookback": 120, "match_h": 6, "k": 15, "daytype_pen": 0.35,
    "age_pen": 0.15, "temp_pen": 0.04, "home_pen": 0.0, "shift_keep": 0.5, "shift_half_h": 3.0,
    # home_pen: how much similar days must also match on people home (column people_home); 0 = off, not yet tested
    # devices
    "idle_hours": 3, "dev_days": 28, "dev_half_life": 5.0, "dev_on_kw": 0.3, "dev_idle_kw": 0.1, "dev_shrink": 1.0,
    "carry_h": 2, "hw_kw": 4.2, "session_kw": 0.35,
    # aircon
    "ac_days": 45, "ac_half_life": 14.0, "ac_state_kw": 0.4, "ac_decay": 0.8, "ac_fade": 0.5,
    # solar
    "solar_days": 30, "solar_known_from": 14,
}
DAYTYPE = {0: 0, 1: 0, 2: 0, 3: 0, 4: 1, 5: 2, 6: 3}       # Mon-Thu, Fri, Sat, Sun
MORNING = (6, 11)                                          # hours of Solcast's half-hour detail that are used


class Data:
    """Hourly history as aligned arrays (NaN = missing). rows: [{"ts": local hour start, "house": kW, ...}]"""

    def __init__(self, rows, cfg=None, solcast=None):
        self.c = dict(DEFAULTS, **(cfg or {}))
        rows = sorted(rows, key=lambda r: r["ts"])
        self.t0 = rows[0]["ts"]
        self.n = self.idx(rows[-1]["ts"]) + 1
        self.devices = [d for d in self.c["devices"] if any(r.get(d) is not None for r in rows)]
        ac = [d for d in self.c["aircon"] if any(r.get(d) is not None for r in rows)]
        self.a = {k: np.full(self.n, np.nan) for k in ["house", "solar", "temp", "people_home"] + self.devices + ac}
        for r in rows:
            i = self.idx(r["ts"])
            for k in self.a:
                if isinstance(r.get(k), (int, float)):
                    self.a[k][i] = r[k]
        self.a["ac"] = sum([np.nan_to_num(self.a[d]) for d in ac], np.zeros(self.n))
        self.a["base"] = self.a["house"] - self.a["ac"] - sum([np.nan_to_num(self.a[d]) for d in self.devices], np.zeros(self.n))
        self.hours = [(self.t0.hour + i) % 24 for i in range(self.n + 1)]
        self.sol = {}
        for day, v in (solcast or {}).items():
            if v.get("p50") is None:
                continue
            h50, have = np.zeros(24), np.zeros(24, dtype=bool)
            for row in v.get("det") or []:
                if MORNING[0] <= int(row[0]) < MORNING[1]:
                    h50[int(row[0])] += row[2] / 2.0
                    have[int(row[0])] = True
            self.sol[dt.date.fromisoformat(day)] = {"p50": v["p50"], "p10": v.get("p10"), "h50": h50, "have": have}

    def ts(self, i):
        return self.t0 + dt.timedelta(hours=int(i))

    def idx(self, t):
        return int((t - self.t0).total_seconds() // 3600)


def is_night(h):
    return h >= 21 or h < 11


# ---------------------------------------------------------------- people
def recent_profile(D, x, i, c):
    """Recency-weighted average by hour of day over the last `days` whole days."""
    day0 = i - D.hours[i]
    num, den = np.zeros(24), np.zeros(24)
    for d in range(1, int(c["days"]) + 1):
        j = day0 - 24 * d
        if j < 0:
            break
        w = 0.5 ** ((d - 1) / c["half_life_days"])
        seg = x[j:j + 24]
        ok = ~np.isnan(seg)
        num[ok] += w * seg[ok]
        den[ok] += w
    return np.where(den > 0, num / np.maximum(den, 1e-9), 0.0)


def people_recent(D, i, c, H):
    b = D.a["base"]
    prof = recent_profile(D, b, i, c)
    act = exp = 0.0
    for j in range(i - int(c["live_hours"]), i):
        if j >= 0 and not np.isnan(b[j]):
            act += b[j]
            exp += prof[D.hours[j]]
    ratio = min(1.8, max(0.6, act / exp)) if exp > 0.3 else 1.0
    return np.array([prof[(D.hours[i] + k) % 24] * (1 + (ratio - 1) * c["live_weight"] * c["live_decay"] ** k)
                     for k in range(H)])


def people_similar(D, i, c, H):
    """What the k most similar days did next: alike over the last match_h hours, same kind of day, recent, similar
    temperature; each shifted part-way to today's level."""
    b, T, m = D.a["base"], D.a["temp"], c["match_h"]
    rec = b[i - m:i]
    if np.isnan(rec).any():
        rec = np.where(np.isnan(rec), 1.0 if np.isnan(rec).all() else np.nanmean(rec), rec)
    kind = DAYTYPE[D.ts(i).weekday()]
    P = D.a["people_home"]
    home = (lambda j: float(np.nanmean(P[j - 2:j])) if not np.isnan(P[j - 2:j]).all() else None)
    here = home(i) if c["home_pen"] else None
    cands = []
    for d in range(1, c["lookback"] + 1):
        j = i - 24 * d
        if j - m < 0:
            break
        pr, fut = b[j - m:j], b[j:j + H]
        if np.isnan(pr).any() or np.isnan(fut).sum() > 2:
            continue
        fut = np.where(np.isnan(fut), np.nanmean(fut), fut)
        dist = math.sqrt(float(np.mean((rec - pr) ** 2))) / (float(np.mean(rec)) + 0.3) + c["age_pen"] * d / 30.0
        k2 = DAYTYPE[D.ts(j).weekday()]
        if k2 != kind:
            dist += c["daytype_pen"] * (0.5 if {k2, kind} <= {1, 2} else 1.0)
        if not (np.isnan(T[i - 1]) or np.isnan(T[j - 1])):
            dist += c["temp_pen"] * abs(T[i - 1] - T[j - 1])
        if here is not None:
            then = home(j)
            dist += c["home_pen"] * (1.0 if then is None else abs(here - then))
        cands.append((dist, fut, float(np.mean(rec) - np.mean(pr))))
    if not cands:
        return np.full(H, float(np.mean(rec)))
    cands.sort(key=lambda x: x[0])
    top = cands[:c["k"]]
    sig = max(1e-3, float(np.median([x[0] for x in top])))
    decay = 0.5 ** (np.arange(H) / c["shift_half_h"])
    w = np.array([math.exp(-(x[0] / sig) ** 2) for x in top])
    s = np.array([np.maximum(0.1, f + c["shift_keep"] * gap * decay) for _, f, gap in top])
    return (w[:, None] * s).sum(axis=0) / w.sum()


def people(D, i, c, H):
    m = c["recent_night"] if is_night(D.hours[i]) else c["recent_day"]
    return m * people_recent(D, i, c, H) + (1 - m) * people_similar(D, i, c, H)


# ---------------------------------------------------------------- devices
def device_state(x, i, c):
    """0 running, 1 stopped within idle_hours, 2 idle longer (or no data)."""
    if not np.isnan(x[i - 1]) and x[i - 1] > c["dev_on_kw"]:
        return 0
    return 2 if np.all(np.nan_to_num(x[i - int(c["idle_hours"]):i]) < c["dev_idle_kw"]) else 1


def device_recent(D, i, name, c, H):
    """What it did next on recent days, mostly those that started in the same state. Idle for idle_hours = switched
    off, or its thermostat is satisfied: off until the free window."""
    x = D.a[name]
    s = device_state(x, i, c)
    fc, wc, fu, wu = [], [], [], []
    for d in range(1, c["dev_days"] + 1):
        j = i - 24 * d
        if j - int(c["idle_hours"]) < 0:
            break
        fut = x[j:j + H]
        if np.isnan(fut).all():
            continue
        w = 0.5 ** ((d - 1) / c["dev_half_life"])
        fu.append(np.nan_to_num(fut))
        wu.append(w)
        if device_state(x, j, c) == s:
            fc.append(np.nan_to_num(fut))
            wc.append(w)
    if not fu:
        return np.zeros(H), s
    e = np.average(fu, axis=0, weights=wu)
    if fc:
        k = len(fc) / (len(fc) + c["dev_shrink"])
        e = k * np.average(fc, axis=0, weights=wc) + (1 - k) * e
    elif s == 2:
        e = e * 0.15
    e = np.array(e, dtype=float)
    if s == 2:
        e[:(int(c["free"][0]) - D.hours[i]) % 24] = 0.0
    return e, s


def run_left(x, i, on, days=60):
    """kWh the run going at hour i usually still takes: the median over past runs that got at least this far.
    None if fewer than 3 did."""
    sofar, j = 0.0, i - 1
    while j >= 0 and not np.isnan(x[j]) and x[j] > on:
        sofar += x[j]
        j -= 1
    runs, e = [], 0.0
    for k in range(max(0, j + 1 - 24 * days), j + 1):
        if not np.isnan(x[k]) and x[k] > on:
            e += x[k]
        elif e > 0:
            runs.append(e)
            e = 0.0
    left = [r - sofar for r in runs if r > sofar]
    return float(np.median(left)) if len(left) >= 3 else None


def fill(out, start, kw, kwh):
    k = start
    while kwh > 1e-6 and k < len(out):
        add = min(kw, kwh)
        out[k] = max(out[k], add)
        kwh -= add
        k += 1
    return out


def from_states(D, i, name, c, out, st):
    """What the device's controller says, or None when it says nothing useful.
    st: hw_status (text), pool_user_off / pool_morning_hold / pool_paused (on/off)"""
    h0, x, on = D.hours[i], D.a[name], c["dev_on_kw"]
    free, end = (int(c["free"][0]) - h0) % 24, (int(c["free"][1]) - h0) % 24
    if name == "hot_water":
        hs = st.get("hw_status") or ""
        kw = float(np.nan_to_num(x[i - 1]))
        kw = kw if kw > on else c["hw_kw"]
        left = run_left(x, i, on)
        left = kw * c["carry_h"] if left is None else left
        evening_or_morning = h0 >= 18 or h0 < c["free"][0]
        if hs.startswith("Waiting until"):                       # a run held over the peak carries on at 9:01pm
            out[:] = 0.0
            return fill(out, (21 - h0) % 24, kw, left)
        if hs.startswith(("Done", "Stopped")):
            if evening_or_morning:
                out[:free] = 0.0
            return out                                           # afternoon: may reheat on spare solar
        if evening_or_morning and hs in ("Heating", "Cooling the Shelly", "Waiting for the Shelly to reconnect"):
            out[:free] = 0.0
            return fill(out, 21 - h0 if 18 <= h0 < 21 else 0, kw, left)
    if name == "pool_heat_pump":
        if st.get("pool_user_off") == "on":
            out[:] = 0.0                                         # you switched it off: off until you switch it on
            return out
        if st.get("pool_morning_hold") == "on":
            out[:free] = 0.0
            return out
        if st.get("pool_paused") == "on":
            out[:end] = 0.0
            return out
    return None


def session(D, i, name, c, H, st):
    """A load that is switched on by hand and then runs for hours (its element cycling): the rest of its usual run at
    this run's average draw. Past its usual hours it gets one more hour at a time. Off: nothing, nobody can know.
    st["start_<name>"]: when this run began, if something keeps track of it; else worked out from the hourly history.
    An empty value means that something says it is off now."""
    x, on, out, run = D.a[name], 0.02, np.zeros(H), []
    j = i - 1
    while j >= 0 and not np.isnan(x[j]) and x[j] > on:
        run.append(float(x[j]))
        j -= 1
    start = (st or {}).get("start_" + name)
    if start == "":
        return out
    if start:
        gone = (D.ts(i) - dt.datetime.fromisoformat(start)).total_seconds() / 3600.0
    elif run:
        gone = len(run) - 0.5                                    # it began somewhere in its first hour
    else:
        return out
    full = run[:-1] if len(run) > 1 else run                     # without the partly used first hour
    kw = float(np.mean(full)) if full else c["session_kw"]
    left = max(1.0, c["sessions"][name] - max(0.0, gone))
    for k in range(H):
        out[k] = kw * min(1.0, max(0.0, left - k))
    return out


def device(D, i, name, c, H, st):
    if name in c["sessions"]:
        return session(D, i, name, c, H, st)
    x, on, h0 = D.a[name], c["dev_on_kw"], D.hours[i]
    out, s = device_recent(D, i, name, c, H)
    hrs = c["allowed"].get(name)
    if hrs:
        for k in range(H):
            if not hrs[0] <= (h0 + k) % 24 < hrs[1]:
                out[k] = 0.0
    r = from_states(D, i, name, c, out.copy(), st) if st else None
    if r is not None:
        return r
    if not hrs:
        return out
    kw, left, start = float(np.nan_to_num(x[i - 1])), 0.0, 0
    evening = name == "hot_water" and 18 <= h0 < 21              # the tank never heats 6-9pm
    if s == 0:                                                   # running: what a run like this usually still takes
        left = run_left(x, i, on)
        start = 21 - h0 if evening else 0
        if left is None:
            left = kw * c["carry_h"] if start == 0 and not hrs[0] <= h0 < hrs[1] else 0.0
    elif evening:                                                # still heating at 6pm: finishes after 9pm
        j = i - (h0 - 18)
        if j >= 1 and not np.isnan(x[j - 1]) and x[j - 1] > on:
            left, kw, start = run_left(x, j, on) or 0.0, float(x[j - 1]), 21 - h0
    if left > 0 and kw > on:
        fill(out, start, kw, left)
    if name == "hot_water" and s != 0:                           # morning heating only uses spare solar
        for k in range(H):
            if hrs[0] <= (h0 + k) % 24 < c["free"][0]:
                out[k] = 0.0
    return out


def aircon(D, i, c, H):
    """What past days did next from the same time of day, weighted by how alike the aircon level was and how recent."""
    ac = D.a["ac"]
    now_kw = float(ac[i - 1])
    num, den = np.zeros(H), 0.0
    for d in range(1, int(c["ac_days"]) + 1):
        j = i - 24 * d
        if j - 1 < 0:
            break
        w = 0.5 ** ((d - 1) / c["ac_half_life"]) * math.exp(-((now_kw - ac[j - 1]) / c["ac_state_kw"]) ** 2)
        num += w * ac[j:j + H]
        den += w
    e = num / den if den > 1e-9 else np.zeros(H)
    if is_night(D.hours[i]):
        return e
    if now_kw > 0.3:
        fade = now_kw * c["ac_decay"] ** np.arange(1, H + 1)
    else:
        p = recent_profile(D, ac, i, c)
        fade = np.array([p[(D.hours[i] + k) % 24] for k in range(H)])
    return (1 - c["ac_fade"]) * e + c["ac_fade"] * fade


# ---------------------------------------------------------------- solar
def solar(D, i, c, H):
    s, now, day0 = D.a["solar"], D.ts(i), i - D.hours[i]

    def day(d):                                                  # actual hours of the day d days ago
        seg = s[day0 - 24 * d: day0 - 24 * d + 24] if day0 - 24 * d >= 0 else s[:0]
        return seg if len(seg) == 24 and not np.isnan(seg).any() else None

    def doubt(f):
        return f["p10"] / f["p50"] if f and f.get("p10") is not None and f["p50"] > 1 else 0.5
    week = [x for x in (day(d) for d in range(1, 8)) if x is not None]
    shape = np.sum(week, axis=0) / len(week) if week else np.zeros(24)
    share = shape / shape.sum() if shape.sum() > 0 else shape
    ratio, sp = [], []
    for d in range(1, c["solar_days"] + 1):
        f, seg = D.sol.get((now - dt.timedelta(days=d)).date()), day(d)
        if f and f["p50"] > 5 and seg is not None:
            ratio.append(float(seg.sum()) / f["p50"])
            sp.append(doubt(f))
    ratio, sp = np.array(ratio), np.array(sp)

    def usual(f):                                                # actual / forecast on days about as uncertain
        if len(ratio) < 8:
            return 1.0
        w = np.exp(-((sp - doubt(f)) / 0.15) ** 2) + 0.05
        o = np.argsort(ratio)
        return float(ratio[o][min(len(o) - 1, int(np.searchsorted(np.cumsum(w[o]) / w.sum(), 0.5)))])

    def rest(f):                                                 # hours outside Solcast's morning detail
        sh = np.where(f["have"], 0.0, shape)
        return max(0.0, f["p50"] - float(f["h50"].sum())) * sh / sh.sum() if sh.sum() > 0 else np.zeros(24)

    def hourly(f):
        if not f["have"].any() or np.where(f["have"], 0.0, shape).sum() <= 0:
            return f["p50"] * share
        return np.where(f["have"], f["p50"] * share, rest(f)) if shape.sum() > 0 else f["h50"]
    today = D.sol.get(now.date())
    track = None
    if today:
        due = float((np.where(today["have"], today["h50"], 0.0) + rest(today))[:D.hours[i]].sum())
        if due > 2:
            track = min(1.5, max(0.3, float(np.nansum(s[day0:i])) / due))
    out, memo = np.zeros(H), {}
    for k in range(H):
        t = now + dt.timedelta(hours=k)
        f = D.sol.get(t.date())
        if f and dt.datetime.combine(t.date() - dt.timedelta(days=1), dt.time(c["solar_known_from"])) <= now:
            if t.date() not in memo:
                memo[t.date()] = hourly(f) * (track if t.date() == now.date() and track is not None else usual(f))
            out[k] = memo[t.date()][t.hour]
        else:                                                    # no forecast for that day: as yesterday
            j = day0 - 24 + t.hour
            out[k] = float(np.nan_to_num(s[j])) if j >= 0 else 0.0
    return out


# ---------------------------------------------------------------- forecast
def forecast(D, now, soc_now, states=None):
    """Forecast from `now` (history D up to the last complete hour). -> simulate()'s result plus "parts" (kW)."""
    c, H = D.c, 24
    h0 = now.replace(minute=0, second=0, microsecond=0)
    i = D.idx(h0)
    p = {"people": people(D, i, c, H), "aircon": aircon(D, i, c, H)}
    for name in D.devices:
        p[name] = device(D, i, name, c, H, states)
    sun = solar(D, i, c, H)
    house = sum(p.values())
    hours = [{"ts": h0 + dt.timedelta(hours=k), "house": float(house[k]), "solar": float(sun[k])} for k in range(H)]
    if now > h0:                                                 # the current hour is partly gone
        hours[0]["frac"] = 1 - (now - h0).total_seconds() / 3600.0
    out = simulate(hours, soc_now, now, c)
    out["parts"] = {k: [round(float(x), 2) for x in v] for k, v in p.items()}
    return out


def window_rest(fc, now, c=DEFAULTS, live=("tesla", "hot_water")):
    """Inside the free window: kWh still to be drawn before it ends, not counting battery charging. {"other": the house
    less solar without the `live` loads (whatever steers the window reads those itself; can be negative), and one entry
    per live load}. None outside the window."""
    f0, f1 = c["free"]
    if not f0 <= now.hour < f1:
        return None
    n = int(f1) - now.hour
    w = [1 - now.minute / 60.0] + [1.0] * (n - 1)
    kwh = lambda v: sum(a * b for a, b in zip(v, w))
    out = {k: round(kwh(fc["parts"][k]), 2) for k in live if k in fc["parts"]}
    out["other"] = round(kwh([x["house"] - x["solar"] + c["loss_kw"] for x in fc["hours"]]) - sum(out.values()), 2)
    return out


def everyday(D):
    """Hourly house use that isn't a controlled load: people, aircon and hand-started runs."""
    return D.a["base"] + D.a["ac"] + sum([np.nan_to_num(D.a[k]) for k in D.c["sessions"] if k in D.a], np.zeros(D.n))


def night_use(D, now, fc, start=21):
    """Everyday house use (people, aircon, a dehydrator run) from 9pm to the next free window, kWh: {"total", "used" (so far),
    "solar"}. The tank, pool and car are left out: they only run on spare energy, so they are the planner's choice,
    not something to forecast. From 9pm on, the hours already gone are the measured ones."""
    end = _free_start(now, D.c)
    t0 = end.replace(hour=start) - dt.timedelta(days=1)
    h0 = now.replace(minute=0, second=0, microsecond=0)
    i0, i, e = D.idx(t0), D.idx(h0), D.idx(end)
    use = sum(np.array(v) for k, v in fc["parts"].items() if k in ("people", "aircon") or k in D.c["sessions"])
    real = everyday(D)
    sun = np.array([x["solar"] for x in fc["hours"]])
    gone, todo = slice(max(0, i0), max(0, i0, i)), slice(max(0, i0 - i), e - i)
    used = float(np.nansum(real[gone]))
    so_far = used + (float(use[0]) * (now - h0).total_seconds() / 3600.0 if i >= i0 else 0.0)
    return {"total": round(used + float(use[todo].sum()), 1), "used": round(so_far, 1),
            "solar": round(float(np.nansum(D.a["solar"][gone])) + float(sun[todo].sum()), 1)}


def night_actual(D, night, start=21):
    """What night_use() was forecasting, as measured: everyday use from 9pm on `night` to the next free window, kWh.
    None until every hour is in."""
    i = D.idx(dt.datetime.combine(night, dt.time(start)))
    e = i + (int(D.c["free"][0]) - start) % 24
    x = everyday(D)[max(0, i):e]
    return None if i < 0 or e > D.n or np.isnan(x).any() else round(float(x.sum()), 1)


def night_of(t, c=DEFAULTS):
    """The night a forecast belongs to: the date on which its free window ended."""
    return t.date() if t.hour >= c["free"][0] else t.date() - dt.timedelta(days=1)


def replay(D, t, soc):
    """What really happened from t to the next free window, had nothing been sold: simulate()'s result with the
    recorded house and solar, from battery level soc. None if any hour is missing. The forecaster's miss is
    forecast low_kwh - replay low_kwh (+ = the battery got lower than forecast)."""
    h0 = t.replace(minute=0, second=0, microsecond=0)
    i = D.idx(h0)
    e = i + ((int(D.c["free"][0]) - h0.hour) % 24 or 24)
    if i < 0 or e > D.n or np.isnan(D.a["house"][i:e] + D.a["solar"][i:e]).any():
        return None
    hours = [{"ts": D.ts(k), "house": float(D.a["house"][k]), "solar": float(D.a["solar"][k])} for k in range(i, e)]
    hours[0]["frac"] = 1 - (t - h0).total_seconds() / 3600.0
    return simulate(hours, soc, t, D.c)


def safe_margin(misses, hour, q=DEFAULTS["aim"], half_life=200.0, width=1.5):
    """kWh to hold on top of the forecast made at `hour`, learnt from the forecaster's own past misses.
    misses: (nights ago >= 1, start hour, forecast low_kwh - what replay() gave). Recent nights and nearby start hours count
    most. 11am-1pm forecasts (free charge still to come) and 2pm-10am ones never inform each other."""
    pos = (hour - 11) % 24
    v, w = [], []
    for ago, h, e in misses:
        p = (h - 11) % 24
        if abs(p - pos) <= 3 and (p < 3) == (pos < 3):
            v.append(e); w.append(math.exp(-((p - pos) / width) ** 2) * 0.5 ** (ago / half_life))
    if len(v) < 8:
        return None
    v, w = np.array(v), np.array(w)
    o = np.argsort(v); cum = np.cumsum(w[o])
    return float(v[o][min(len(v) - 1, int(np.searchsorted(cum, q * cum[-1])))])


def simulate(hours, soc_now, now, cfg=None):
    """Battery under the standing rules: self-consumption, free-window grid charging, no selling. A full battery
    stores nothing more. The night looked at runs to the next free window; started inside a free window, from its end.
    low_kwh   the lowest point above the reserve, carrying on below it if it runs out (negative = short)
    need_kwh  the most the battery has to give from its fullest point on"""
    c = dict(DEFAULTS, **(cfg or {}))
    cap, lo_e = c["capacity_kwh"], c["reserve_soc"] / 100 * c["capacity_kwh"]
    f0, f1 = c["free"]
    end = _free_start(now, c)
    e = v = soc_now / 100 * cap                                  # v: the same battery without a floor
    begun = not f0 <= now.hour < f1                              # the night has started (free charging is over)
    low, low_v, top, need = (soc_now, now), v, v, 0.0
    out, runout, free_imp, soc6, short = [], None, 0.0, None, 0.0
    window = None                                                # date of the free window counted in free_import_kwh
    for x in hours:
        t, frac = x["ts"], x.get("frac", 1.0)
        in_free, night = f0 <= t.hour < f1, t < end
        net = (x["house"] - x["solar"]) * frac
        grid = 0.0
        if in_free:
            ch = max(0.0, min(c["charge_kw"] * frac, cap - e))   # grid-first charging to 100%
            e += ch
            v = min(cap, v + c["charge_kw"] * frac)
            grid = net + ch + c["loss_kw"] * frac                # house + charging + overhead - solar
            window = window or t.date()
            if t.date() == window:
                free_imp += max(0.0, grid)
        else:
            if night and not begun:
                begun, low, low_v, top, v = True, (e / cap * 100, t), e, e, e
            draw = net + c["loss_kw"] * frac                     # what the battery must supply (negative = charging)
            v = min(cap, v - draw)
            if draw > 0:
                take = min(draw, max(0.0, e - lo_e))
                e -= take
                grid = draw - take
                if night and grid > 1e-9:
                    short += grid
                    runout = runout or t
            else:
                e = min(cap, e - draw)
            if night:
                low_v, top = min(low_v, v), max(top, v)
                need = max(need, top - v)
        soc = e / cap * 100
        if night and begun and soc < low[0]:
            low = (soc, t)
        if t.hour == 18 and soc6 is None and t > now:
            soc6 = soc
        out.append({"ts": t, "house": round(x["house"], 3), "solar": round(x["solar"], 3), "net": round(net, 3),
                    "soc": round(soc, 2), "grid": round(grid, 3)})
    spare = -short if runout else (low[0] - c["reserve_soc"]) / 100 * cap
    return {"hours": out, "low_soc": round(low[0], 1), "low_ts": low[1], "need_kwh": round(need, 2),
            "low_kwh": round(low_v - lo_e, 3), "spare_kwh": round(spare, 2), "runout_ts": runout,
            "free_import_kwh": round(free_imp, 2), "soc_6pm": round(soc6, 1) if soc6 is not None else None}


def _free_start(now, c):
    s = now.replace(hour=c["free"][0], minute=0, second=0, microsecond=0)
    return s if now < s else s + dt.timedelta(days=1)
