# Changelog

The detector was built and tested live over a few days in November 2026. Each step was a response to a real
mistake in the house. See docs/LEARNINGS.md for why.


## 2027-01-02: a shaded morning no longer marks the whole day's solar down
- `forecast.py` scaled the rest of today's solar by how the morning had gone, measured against an unshaded forecast. Over 121 days
  that made every hour's solar forecast worse or no better (rest of day at 8am: average miss 15.2 kWh with it, 7.8 without), so it
  is gone. The battery's low point and the selling back test are unchanged in the afternoon and evening, better from 8 to 10am.

## 2027-01-01: the light knows what is already running
- Nest Hub: a load with a `power:` sensor shows in blue with a turning-arrows icon while it runs and is no longer one of the choices. What its run still
  needs is kept back from the others. Each gets a `binary_sensor.<name>_running` (on over 5 W, off after 10 quiet minutes).

## 2026-12-31: a better forecast engine, replacing the first one
- `tools/planner/forecast.py` rewritten; the first engine is gone. Each part was chosen by swapping it alone in a back
  test (15 Sep-30 Dec): people = the recent profile blended with similar days; loads = the house's own rules, past run
  sizes and what their controllers say (`planner: states:`); aircon = past days at the same level; solar = Solcast
  corrected by its record here, using tomorrow's forecast from 2pm on.
- Average miss in the battery needed, first engine -> this one: 2pm 6.9 -> 5.1 kWh, 6pm 2.6 -> 2.1, 9pm 1.7 -> 1.5,
  midnight 1.2 -> 1.2, 6am 0.7 -> 0.7.
- Misses are now measured at the battery's real low point (`replay()`), where a full battery stores no more solar.
  Before, 2pm forecasts were credited with solar that couldn't be stored: the real 2pm miss is 2.8 kWh, not 5.1 (6pm on
  is unchanged). Forecasts made inside the free window now look at the coming night, not at the battery level now.
- `night_use_kwh`: everyday house use (people and aircon) from 9pm to the free window. The tank, pool and car are left
  out: they only run on spare energy, so they are the planner's choice, not something to forecast.
- `sensor.night_use_forecast` (locked at 9pm), `night_use_last_forecast`, `night_use_actual` and `night_use_miss` show
  how that forecast performs, night by night, with history.
- The Nest Hub light (GO / CAUTION / STOP) uses this forecast outside 6am-2pm. It had its own estimate, which left out the
  inverter's own use and said GO while the selling plan said nothing was spare.
- Tested and not used: plug data. Knowing tonight's dryer, washing machine and dishwasher use would cut the 6pm miss
  2.05 -> 1.72, but the plugs' past use doesn't predict it (five methods, no gain).
- `home_pen` (off): similar days can also match on people home (`planner: extra: people_home`). To be back tested with
  `--set '{"home_pen": 0.3}'` once there are a few weeks of data.
- `planner: sessions`: loads switched on by hand that then run for hours (a dehydrator: 11 h). While one is on, the rest
  of its run is in the forecast at this run's own average draw. `sessions_status` can name a sensor that knows when it began.
- `sell_floor_soc`: the battery level that keeps tonight's need, margin and reserve, for whatever sells the rest.
  `tools/planner/backtest_selling.py` tests that rule night by night.
- `window_rest`: what the house still draws before the free window ends, for whatever steers the charging in it. Over two
  weeks of 5-minute data it missed by about half as much as carrying the 5-minute average on to the end of the window.
- `sensor.hub_battery_outlook` (6-11am run-out, `close`) answers from the forecast too; its own simulation is the fallback.
  90 mornings: the forecast missed by 0.65 kWh at 6am and 0.31 at 9am, with one false "close" from 6am to 10am.
- A network dropout no longer blanks the forecast: the last good one stands for up to 20 minutes and it retries every minute.
- A safety margin learnt every day from its own misses, set by `planner: nights_short_pct` (default 3). The sensor's
  state is now what can be spared after that margin.
- Installed as `pyscript/modules/home_energy_forecast.py` (needs numpy, included in Home Assistant). The script reads
  its history once and then only new hours, instead of 15 days every 5 minutes.
- Lessons: swap one part at a time, like for like; check that an input really reaches the model before concluding it
  makes no difference.

## 2026-12-31: one forecast for the house (sensor.energy_forecast)
- `tools/planner/forecast.py`: house use (recent-days profile by hour, scaled live by how today is going; aircon
  carried on while running; loads running now carried on for 2 hours), solar (day forecast x recent shape, scaled
  by how today is tracking) and the battery hour by hour for 24 hours under the standing rules (self-consumption,
  free-window charging, inverter overhead `loss_kw` 0.24 kW measured from the data). Gives the morning low,
  spare kWh, run-out time, battery at 6pm and the free window's grid kWh.
- `tools/planner/backtest_forecast.py`: Nov-Dec 2026, each forecast from what was known at that hour. Morning low
  within 2.4% (6am), 3.9% (midnight), 5.9% (9pm); battery at 6pm within 4.4% from 2pm; free window within 2.7 kWh
  from noon. Need from 6pm: 3.1 kWh average error vs 3.9 for the old learner on the same 28 nights (less
  over-forecast, same safety). Free window from noon/1pm: 1.9 kWh vs 3.6 for the old projection.
- `pyscript/home_energy_planner.py` (installed when the config has a `planner:` section; tools/build.py copies the
  engine in, so HA runs the backtested code) publishes `sensor.energy_forecast` every 5 minutes.

## 2026-12-31: planner groundwork - history dataset and scoreboard
- `tools/planner/dataset.py` builds `data/planner/hours.csv` (git-ignored): one row per hour from HA's long-term
  statistics - house, solar, battery, grid, battery %, grid import/export kWh, outdoor temperature, each load in
  the new `planner:` config section (`loads:`, `extra:`). A year of history in about a minute.
- `tools/planner/score.py` scores what actually happened under the tariff (`nest_hub.tariff`): daily grid bill,
  super-export kWh, daily credit, free-window kWh against the cap, morning battery low, short nights, and the
  selling missed with perfect hindsight; plus how far off simple night/morning forecasts are. This is the
  benchmark the planner has to beat before it controls anything.

## 2026-12-31: grid line ignores the battery's balancing wobble
- The Hub's grid line (`sensor.hub_grid`) flickered "Buying 0.3 kW" / "Selling 0.3 kW" while the battery was
  holding the grid at zero: it lags load changes by a second or two and the phases offset each other (one phase
  buying 0.34 kW while another sells 0.31 kW nets to zero on the meter). While the battery is between 10% and 99%
  it now only says Buying/Selling past 0.5 kW and shows "Balanced" in between ("Idle" under 0.05 kW). Full or
  nearly empty, when the battery can't balance, the old 0.05 kW threshold applies.
- Repo renamed from energy_monitoring to ha-home-energy (file names inside Home Assistant are unchanged).

## 2026-12-31: realistic morning run-out time

- The Nest Hub's morning run-out time (6am to the free window) is now simulated in 5-minute steps by
  `sensor.hub_battery_outlook`, updated every minute. It uses the house's recent base load, the new
  `nest_hub.morning_loads` (pool pump, heat pump ... from their usual start) and the Solcast forecast scaled to
  how today's solar is tracking. Before, it spread the planner's morning kWh evenly, which on 31 Dec said
  "runs out 8:40am" when the battery was lasting to about 10:45-11.
- New attributes on `sensor.hub_battery_outlook`: `spare_kwh`, `close`, `base_kw`, `solar_ratio`.
- The light says STOP whenever less than `nest_hub.stop_margin_kwh` (default 2 kWh: the worst miss in a backtest of 11 mornings was
  2.6 kWh at 8am and 1.0 kWh at 10:25). Only a quarter of spare morning solar (`morning_surplus_share`) counts
  as charging: solar-soaking loads such as an early hot water run take the rest would be left at the free
  window, not only when the battery runs out ("Only 0.3 kWh spare by 11am"), and shows no ticks then.

## 2026-12-30: smaller database
- The 9 phase sensors were 39% of the recorder's 102 million state rows a month (~2 rows a second each): rounded
  to 1 W from a 2 s meter, nearly every reading was a new value.
- Every power sensor the generator makes is now rounded to `power_step_w` (default 10 W; the detector ignores
  steps under 60 W). Phase X load, Phase X untracked, House untracked power and Battery and inverter losses are now
  trigger-based templates worked out every `display_update_seconds` (default 15 s) and at start-up.
- Phase X unmetered stays live: it now works out the phase load itself rather than reading Phase X load, which is
  on the timer. Same values as before to within 5 W (checked against live states).
- `grid_buying_unseen_by_sigen` (grid_check.yaml) rounded to 10 W as well.
- Phase X unmetered was still ~1.1 rows a second for a meter that reads every 2-3 s: the template re-rendered after
  each of the 4 meter readings arrived one by one, so two of every three values were half-updated (old grid phase,
  new house reading) and gone within 0.5 s - and the detector's pulse and fast-step watchers saw them too. It is now
  a trigger-based template worked out when the house reading (the last to arrive in 98% of polls) or a plug on
  that phase updates (`unmetered_trigger`), holds its value until it moves 10 W (`unmetered_deadband_w`) or a
  minute passes, and a nightly recorder.purge_entities keeps 10 days of it (`unmetered_keep_days`).
- Replay of 23-30 Dec through the engine (5 s ticks): 83-90% fewer rows; phase kWh identical (within 0.1%); devices
  shift as the half-updated readings go - kettle +10%, downstairs fridge +10%, oven -7%, toaster +5%, most others
  within 3%. A 20 W deadband cut 90-96% but moved the kettle/toaster/oven 16-22%, so the default is 10 W.

## 2026-12-28: plug fallback measures the device from the phase
- The fallback used the size of the step the device switched on with, so a heat pump that ramped up after its
  Sonoff dropped off left 150-200 W in Phase A untracked (noon-2pm 26 Dec: fallback 2921 W flat, phase rising to
  4.9 kW), and a plug flapping on and off faster than the engine confirms a step left the whole 1.5-3 kW untracked
  (11:10-11:35 26 Dec).
- Now, while the plug reports, the detector keeps the median of the last minute of "everything else on the phase"
  (unmetered reading minus detected devices and unexplained loads). While it's offline the device is the reading
  minus that background and whatever else the engine has running, every tick, capped at 1.5x its highest running
  watts. With no switch-on put down to it, it must reach 30% of its running watts to count (so the background
  moving isn't a phantom device). Restarted while offline with no background yet: the old step method.
- New attributes on sensor.<plug>_fallback: `background_w`, `measured_from` (phase / step).
- Simulated (stubbed harness): follows a 2750 -> 2930 W ramp, holds through offline/online/offline flapping, 0 when
  the device stops, ignores a 120 W background rise; one 5 s tick capped at 1.5x when a kettle switched on before the
  engine confirmed it.

## 2026-12-28: type labels, Type column, running dot, blank phase card
- Type labels renamed: "heater-type" -> **resistive**, "motor-type" -> **motor** (electronic and mixed unchanged).
  The old name misled: a power factor near 1 also means an inverter drive with power-factor correction, so a
  variable-speed pool pump, a microwave or a laundry pump showed as "heater-type". Display only; `kind()` is
  recomputed on every update and never stored or compared.
- Devices view: a phase table could render blank in the dashboard. The frontend renders markdown templates in
  strict mode, and a detected device without `on_since` / `longer_than_usual` raised an error on first render.
  Both are now read with `.get()`.
- Devices view: new **Type** column (the detector's measured type for detected devices; plug-metered devices
  show -), and a green dot beside anything drawing 10 W or more.

## 2026-12-26: big steps that the fast readings confirm are taken at once
- A dehydrator (745 W, ~70 s bursts every ~4 min) was named ~12-15 s after each burst started and shown for
  ~12-15 s after it ended, because a step needed three 5 s ticks (median of 3, then 2 agreeing). Meanwhile its
  watts showed as Phase B untracked (and as negative untracked after each burst).
- Now the fast pulse watcher (every reading, 1-2 s apart) hands a jump of 250 W+ to the engine once it has held
  steady for 3 s or more, and the next tick takes it (engine: `Phase.fastok`, `Phase._fits`). Only for a step that
  means something on its own: a known device's level switching on, or something shown as on switching off.
- Replay of 26 Dec 07:00-18:45, old vs new: readings and devices more than 300 W apart for 83 -> 24 Wh on the
  dehydrator's evening, 832 -> 486 Wh on phase B all day, 198 -> 123 Wh on A, 104 -> 67 Wh on C, with the same
  devices named. Two simpler versions were rejected on that replay: two agreeing fast readings let switching
  transients through (31 one-tick "unknowns" on phase C), and without the "means something" rule a few-second dip
  in the heat pump's draw became an "unexplained drop" and a made-up 2-hour pool pump run.
- The replay tools feed no fast readings and are unchanged.

## 2026-12-26: plug fallback - a device keeps its name when its plug drops off WiFi
- **`fallback: true`** on a plug (optional **`fallback_watts`**): the pool heat pump's Sonoff went "unavailable"
  while the heat pump kept running, so its 2.9 kW landed in phase A as an "unknown, heater-type" load and
  House untracked jumped by 2.9 kW. While a fallback plug is offline the detector now puts the matching unexplained
  load on its phase (within 30% of its last running watts, starting around or after the plug dropped, and any
  later one as the device cycles) down to the device. It shows as `sensor.<plug>_fallback`, "<name> (plug offline)",
  with `detected: true`, so Phase X untracked takes it off, and the House untracked template subtracts it too.
  It reads 0 W while the plug is reporting, so nothing is counted twice.
- Those runs are left out of "Unrecognised loads on" and never become discovery candidates (new engine hook
  `Library.claimed`; nothing changes when no plug has `fallback`).

## 2026-12-26: free kWh over the daily cap priced from the bill; weather falls back to the forecast
- **`tariff.free_over_cap_price`** (new, default 0.31): free-window kWh over `free_cap_kwh` were counted at the
  shoulder price (55c). GloBird's bill for 25 Dec 2026 (54.96 kWh in 11am-2pm, $1.81 usage) puts the overflow at
  about 31c, so "Cost today" was ~$1 high on a day over the cap. Leave the key out to keep the shoulder price.
- **Bill check** (`bill_check.yaml`): the meter estimate counts the overflow at 31c too.
- **Nest Hub weather tile**: when the outdoor temperature sensor is offline it shows the weather entity's
  temperature in grey (and leaves out the warming/cooling trend) instead of "offline".

## 2026-12-22: the Nest light counts solar still to come
- While the battery is charging, the light counts half the current charge rate still to come: until free
  power starts in the morning, and until 5pm in the afternoon (as live-price mode already did). A sunny
  morning with a low battery no longer shows CAUTION when the battery will be well up by 11am.

## 2026-12-21 (late): the Nest light counts battery losses on the appliances too
- **Fix:** the spare battery was compared with the appliances' kWh at face value, while the house's own
  overnight use already had the 0.8 charge/discharge allowance. Spare now counts in appliance kWh, so GO
  was about 20% too generous before.
- **GO means all the loads fit together** (it was: the biggest one fits, while saying "all of these").
  CAUTION when only some fit; the ✓/✗ list still marks each load on its own.
- `install.py`: an update that changes only views no longer fails creating its backup.

## 2026-12-21 (night): other inverters, live prices (Amber), a new-house checklist
- **Nest Hub screen with other meters:** `nest_hub.meters:` names the screen's grid, solar, house and battery
  readings, each with a `sign` and `unit` (W or kW), the battery level and capacity (a sensor or a number)
  and the grid energy totals. The generator converts them, so a Huawei-style "positive = exporting" grid or
  a meter in W shows correctly. `doctor.py` checks they exist, are in the stated unit, and add up.
- **Live-price tariffs:** `nest_hub.tariff: {type: live}` for Amber and similar. GO when the price is at
  or below `cheap_below`; the battery only has to last until the forecast's next cheap interval (counting
  half the current solar charging until 4pm); the price dot shows the actual price; alerts for price
  spikes and for exporting costing money; cost today from each 5 minutes' kWh × that 5 minutes' price.
  Tested against a live Amber feed.
- **docs/NEW_HOUSE.md:** setting it up on a different house, step by step, with what's general and what was
  specific to the original house.
- The Nest screen's need for a home battery is now stated up front.
- Fixed: "lasts to 11am" and the free-hours test in paid kWh were written in rather than taken from the
  tariff.
- README title in plain words; NILM explained below it.

## 2026-12-21 (evening): your house in the config only; installer and checker
- **Split:** everything per-house now lives in `config/energy_monitoring.yaml` (git-ignored): a global
  `rename:` applied to every installed file and view, `notify:`, `nest_hub.extra_alerts` (your own alert
  lines), and `install:` (where Home Assistant's config is, which packages and views). The repo's packages,
  dashboards and templates are shared code and example output, so `git pull` no longer clashes with your
  changes.
- **`tools/install.py`:** builds everything from the config and installs it. Dry run by default; backs up
  whatever it replaces; records what it wrote and refuses to overwrite a file or dashboard view edited in Home
  Assistant since (unless `--force`); asks Home Assistant to check the configuration and puts everything back
  if it's invalid; reloads, or says when a restart is needed.
- **`tools/doctor.py`:** checks a setup without changing anything: config, every entity exists and is in W/kW,
  how often the per-phase meters update, whether the grid / solar / battery / house signs add up, each plug's
  phase from history (`--plugs`), whether the installed files and the running detector match the repo, and
  the Nest Hub prerequisites.
- **`tools/build.py`:** the build both use; `--examples` refreshes the repo's example output. The generators
  now write to `build/` by default, never to the repo's files.
- **Checks on every push** now include a full install round trip into an empty folder (install, nothing to
  do the second time, refuse a hand edit, back up and overwrite with `--force`).

## 2026-12-21 (later): configurable Nest Hub screen, checks on every push
- **Nest Hub screen from the config:** a `nest_hub:` section (loads, tariff hours and prices, super export,
  daily credit, entity renames) and `tools/generate_nest_hub.py`, which fills `templates/` to produce the
  view and the sensors package. Defaults reproduce the previous screen exactly.
- **What the screen needed but wasn't shipped:** `weather_forecast.yaml` (daily forecast sensor) and
  `bill_check_alert.yaml` (bill-mismatch alert).
- **Night view properly dark:** black backgrounds and 60% brightness (the cards' own colours had overridden
  the night theme).
- **Devices page:** shows when each detected device came on, and ⚠ when it's running longer than usual.
- **Example library:** a long-running pool pump.
- **Install notes:** what's needed, and the two routes (by hand, with Claude), in the README and
  docs/NEST_HUB.md.
- **Notifications:** the phone to tell when a watched mystery device switches on is a config setting
  (`notify:`, default `notify.notify`), not written into the detector.
- **docs/INTEGRATIONS.md:** every integration the project reads from, what it gives, whether it's needed,
  and how to install and set it up, by hand and with Claude.
- **`tests/check_repo.py` on every push** (GitHub Actions): everything compiles, generated files match their
  generators, the engine detects a simulated kettle, YAML parses.

## 2026-12-21: detector fixes, bill check trickle, Nest Hub screen
- **Detector v37–v41** (below): fake pulses from lagging plugs, run-length gating, a guard that the devices
  shown always add up to the phase, long-running devices (pool pump).
- **Bill check:** the meter estimate includes the small "trickle" the retailer's meter records while the
  house isn't exporting in paid hours. About 5.6 W of steady draw plus about 0.5% of the power flowing
  between phases (Σ|phase| − |Σphase|)/2, from 5-minute statistics. Back-tested leave-one-out; the mismatch
  threshold is 15c.
- **Google Nest Hub screen** (new, docs/NEST_HUB.md): traffic light for running the washer, dryer and
  dishwasher (STOP only when the battery will run out), solar, battery and grid with the price you pay or
  are paid, alerts, "offline" in place of dead sensors, and a dimmed night view. `tools/setup_nest_hub.py`
  adds the views.

## 2026-11-29: reusable base
- One config file (`config/energy_monitoring.yaml`) drives the detector, the generated Energy-dashboard
  package (`tools/generate.py`), the Energy dashboard layout (`tools/setup_energy_dashboard.py`) and the
  history tools. Any number of phases is supported (single-phase: `phases: [a]`).
- Tools take dates and config instead of hard-coded values: `backfill/fetch_phases.py`, `fetch_days.py`,
  `replay.py`, `rewrite.py`, `replay/story.py`, `replay/regression.py`.
- Docs: install steps, meters (docs/METERS.md), Energy dashboard setup, licence, diagrams.

## Detector history
| Version | Change | Why |
|---|---|---|
| v1–v20 | Greedy step matcher, history scan, Find a device, Devices page | First working version; the history scan and Find let you name devices yourself |
| v21–v28 | Group devices (toaster + air fryer), recency bonus, 10% settle, refit, dmax caps, fast "unknown now" publishing | Air fryer misread as toaster, microwave, coffee machine; background briefly absorbing devices |
| v29 | **Sequence decoder (beam search)**: 10 hypotheses, everything must add up | "Background takes the air fryer, then it reappears": greedy matching was too fragile |
| v30 | Thermostat rhythm, run-length plausibility, variable-power devices (microwave defrost), combined events, settled-reading reconciliation | Microwave defrost during air frying confused it; devices stuck on or dropped early |
| v31 | Fast pulse path on raw readings (2–12 s bursts) | Defrost pulses and quick runs were invisible at 5 s |
| v32 | Compressor surge for fridges and freezers | Downstairs fridge cycles landing in background |
| v33–v34 | **Fingerprint classifier** (kNN) + "Check recent detections" + taught examples | Rules alone couldn't learn your devices; one-tap answers become training data |
| v35 | Burst + light devices (garage door); steady-burst test to reject sensor glitches | Garage door motor runs are a single meter reading; the light confirms them |
| v36 | Reads `/config/energy_monitoring.yaml`; any number of phases | Reusable for other homes |
| v37 | **Pulse veto**: a short pulse is ignored when a smart plug on the same phase changed by about its size at the same moment (plugs polled every 5 s) | A dryer cycling 90 ↔ 480 W, with its plug reading lagging, was read as microwave pulses |
| v38 | **Run-length gating** for short, regular appliances: past their usual run length the load is handed to another device with the same watts, or becomes an unknown | A 2,164 W sandwich maker on for minutes was shown as the hot water dispenser |
| v39 | Background floor (never below 30 W in one step) and a costly "drift" option that takes an unexplained drop off unknowns and background, never off a running device | Running devices silently switched off to explain a drop |
| v40 | **Adds-up guard** outside the engine: if the devices shown differ from the phase reading for 45 s, log why and force a reconcile | The page showed a kettle on at 2.3 kW while the phase read 460 W |
| v41 | **Long-running devices** (`long: true`, e.g. a pool pump): no 4-hour cap, and stopping early in a run is costly, so a similar-sized load switching off isn't taken for the pump | A variable-speed pool pump (780–920 W, 6 h runs) was dropped after about an hour. Replay: 185 → 342 of 360 minutes tracked |
