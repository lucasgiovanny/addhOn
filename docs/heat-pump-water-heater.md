# Heat pump water heater (`HW`)

Everything below is ground-truthed on a real **Haier HP250M7C-F9** (250 L), from four
diagnostics dumps taken between 2026-07-26 and 2026-08-25. Where a claim rests on a
single observation it says so.

## The one thing to know: `settings` is pinned to one operation

The appliance exposes exactly two commands, and they are not equal.

| Command | What it can do |
|---|---|
| `startProgram` | `program` (auto / eco / elec / vac), `tempSel`, `onOffStatus`, `machMode` |
| `settings` | everything else — **but only for one operation at a time** |

`settings` is split into two categories, and only the first is useful: `setParameters`
holds the 43 parameters above, `setConfig` holds `httpEndpoint` and `mqttEndpoint`
(cloud plumbing). So there is no second operation hiding behind the category selector —
confirmed on the 2026-08-25 dump.

`startProgram` is split into one category **per program** (`auto` / `eco` / `elec` /
`vac`), and this is load-bearing: the program travels as the command's `programName`,
derived from the active category, **not** as a payload parameter. The appliance's own
accepted commands read `{machMode, onOffStatus, tempSel}` next to
`programName: "PROGRAMS.HW.AUTO"`. Two consequences, both fixed in v5.23.1:

- every setpoint or power write re-asserts the program the appliance *reports*, so the
  envelope can never tell a unit running `eco` to start `auto`;
- the command loader now recovers the active category from `programName` when the
  payload names none, instead of leaving the schema's first category selected.

`settings` declares `operationName` as a **mandatory `fixed` parameter offering a single
value** — `grSetVacDate` on every capture, a month apart — and `command.send()` transmits
the whole parameter group, so every write reaches the appliance under that label. The
cloud accepts it either way, so a dropped write never looks like an error.

**What actually decides is the `mandatory` flag, not the operation name.** Six live data
points, without exception:

| parameter | `mandatory` | result |
|---|---|---|
| `vacStartDate` / `vacEndDate` | 1 | written OK (v5.19.0) |
| `opp1EcoStartTime1` / `EndTime1` | 1 | written OK — 11:00-16:00, 2026-08-25 |
| `tempSel` | 0 | dropped (v5.10.0, live-verified) |
| `onOffStatus` | 0 | dropped (v5.22.0, live-verified) |
| `sterilizationTime` | 0 | dropped (probed twice, 2026-08-25) |

A pinned settings command writes its **mandatory group**. On this appliance that group is
exactly the schedule subsystem — the holiday window, the off-peak windows of both period
groups, their day mask, the quiet windows and the daily power timer — and none of the
temperature, boost, quiet or anti-legionella toggles, which are the ones that never
worked. Overriding `operationName` changed nothing in either direction: the name is a red
herring.

That is why:

- the **target temperature** is written through `startProgram` (fixed in v5.10.0 after
  the setpoint kept reverting on the next poll);
- **power** is written through `startProgram` too (fixed in v5.22.0 — before that `off`
  did nothing at all, and `onOffStatus` stayed `1` across four dumps). **Confirmed live**
  on 2026-08-25: a `startProgram` carrying `onOffStatus: "0"` was accepted and the
  appliance reported itself off;
- the **vacation window** works, because it *is* the pinned operation;
- the **off-peak and quiet windows are writable** as `time` entities (v5.26.0), because
  they are mandatory;
- the remaining `settings` toggles and setpoints (boost, silent, child lock,
  anti-legionella enable/temperature, the PV/SG/HC setpoints) are all mandatory 0: they
  **read** correctly but refuse to write, with a clear error. Change those in the hOn app.

Upstream (issue #113, v5.26.0 betas) rebuilt how the official app itself sends these: a
SPARSE body named `setParameters`, carrying only the changed key, with no backfilled
mandatory group and no `operationName`. That shape has not been tried on this appliance
yet, so it ships behind the **experimental** option: with it on, an HW whose settings
boost is gated out gets upstream's app-shaped **Boost** switch (refused, like the app,
when the heater is off, on holiday, or already at the target), and boost is switched
off automatically once the water reaches the target, as the app's dashboard does. If the
appliance ignores the write, the debug log records the undelivered command.

The **State** sensor (`heat_pump_state`, also from upstream) is the app's own status line
— off / working / keeping warm / sterilizing / scheduled / error / remote control off —
derived from power, mode, the two temperatures, the anti-legionella cycle, errors and the
eco windows.

One more consequence, fixed in v5.26.0: because a command sends its whole parameter
group, a write also re-sends the fields it is not changing. The cloud mistypes three of
them — `timingPowerOn` / `timingPowerOff` as `range[0,1]` and `opp1EcoDays` as
`range[0,40]`, while the appliance reports `"00:00"` and `"7F"` — so the parameter could
never hold its own value and every settings write sent `0` instead, wiping a timer or a
day mask set in the app. Those three are now transmitted at the appliance's own reading.

If your appliance reports a different `operationName`, or none, the integration does not
gate anything: an operation it has not ground-truthed is never treated as blocking.

## Running the appliance on solar

Three ways, best first.

### 1. The appliance's own schedule — now editable from Home Assistant

Set *Heating window start* and *end* to your solar hours and the appliance does the
rest: no cloud round-trip at run time, no automation, and it keeps working when Home
Assistant is down. This is the best of the three.

There is deliberately **one** heating window (the appliance carries nine slots across
two groups; the job — "heat during my solar / cheap-tariff hours" — needs one, and the
rest stays writable via `addhon.send_command`). A slot with both ends at the same time
is unused — that is how the appliance spells an empty slot.

**The window WORKS from Home Assistant since v5.30.0.** It took two empirical keys,
each found by experiment after four wrong theories:

1. **Period group 2** — `opp2EcoStartTime1` / `opp2EcoEndTime1`. A window set on the
   appliance's own panel ("Programação horária", 09:00–18:00) landed there in the next
   capture, with nothing else changing. Group 1, which v5.26–v5.28 wrote to, belongs to
   the inactive off-peak tariff feature.
2. **`operationName: grSetEcoTime`** — the settings command executes the operation
   *named in the payload*; the schema's pinned value is only a default. Found by the
   echo-resistant probe on 2026-08-26, and differentially proven: three other candidate
   names sent the very same field first and every one was discarded, `grSetEcoTime`
   moved it persistently.

Every window write now carries `operationName: grSetEcoTime`; every vacation write
re-names `grSetVacDate` (one write mutates the command's stored operation, so the next
write of the other kind must name its own). The known-operation table lives in
`hon_commands.SETTINGS_PARAM_OPERATIONS` — each entry either live-verified or the
schema's own pin — and the write gate follows it: a parameter with no known operation
cannot be written, because there is nothing to name. `addhon.probe_settings_operation`
is how new names are found; obvious next targets are the sterilization hour
(`grSetSterilization*` failed — try other spellings) and the panel's per-day schedule
variant (not yet mapped; one panel experiment plus a capture diff away).

**v5.28 trim.** The v5.22 mirrors of the rest of the schedule subsystem (daily power
timer, group 2, quiet windows, day mask, off-peak dry-contact tuning) and the
settings-backed controls whose writes the pinned command swallows (boost, silent, child
lock, anti-legionella toggle/temperature, the PV/SG/HC setpoints) were **removed** —
dead controls and never-changing mirrors were clutter. What remains on the schedule
side: the heating window, the proven anti-legionella hour, and `powerSupplySource`
(disabled) as the diagnostic pointer. Everything removed returns the day a capture
shows it alive.

Two parts stay read-only, and not for want of trying: the daily power timer and the day
mask are mandatory too, but the cloud declares them as numeric ranges while the appliance
reports a clock reading and a hex mask, so a time cannot be assigned to those parameters
at all. Set those two in the hOn app; everything else is here.

### 1b. The appliance's own schedule (details)

The unit has a full scheduler that nothing in Home Assistant could see before v5.22.0:

Entities are listed by their displayed name; the entity id follows your Home Assistant
language, so look them up on the device page rather than typing them from here.

| What | Attributes | Entities |
|---|---|---|
| Daily power timer | `timingOnOffStatus`, `timingPowerOn`, `timingPowerOff` | *Timer*, *Timer switch-on*, *Timer switch-off* |
| Off-peak / "cheap energy" windows — up to **3 per group, 2 groups** | `opp{1,2}Eco{Start,End}Time{1,2,3}`, `opp1EcoDays` | *Off-peak windows 1* / *2*, *Off-peak days* |
| Quiet windows — up to 2 | `silent{Start,End}Time{1,2}` | *Silent windows* |
| Anti-legionella | `sterilizationTime`, `sterilizationInterval` | *Anti-legionella time*, *Anti-legionella interval* |

Some of these register disabled by default (the second window group, the day mask, the
quiet windows, the interval); enable them from the entity registry if you use them.

Set the off-peak windows in the hOn app to your solar hours and the appliance does the
rest — no cloud round-trip, no automation, and it keeps working when Home Assistant is
down. The integration mirrors the configuration read-only, for the reason above.

**Why read-only, and what would change it.** Nothing about the Home Assistant side stops
these from being editable — a time picker per window is a small amount of code. What
stops it is that the write would not reach the appliance: it would arrive labelled
`grSetVacDate` and be dropped. The moment the `operationName` the app uses for a given
group is known, that group becomes writable.

That name cannot be read anywhere. Five captures spanning a month confirm it: the command
definition always advertises `grSetVacDate` (it did not budge when the anti-legionella
hour was changed from the app and reached the appliance), the shadow mirrors the same
value, and the command history records **program starts only** — five entries, every one
a `startProgram`. So the remaining route is to try candidates, which is what
`addhon.send_command` is for (see below).

`opp1EcoDays` is reported as a hex bitmask (`7F` = all seven days) and is exposed
**raw**: only the all-days value has ever been observed, so which bit is which weekday
is not knowable from the evidence and is not guessed.

### 2. The photovoltaic / off-peak dry contact

The appliance has a hardware input with its own setpoints — this is the proper
solar-priority mechanism:

| Attribute | Meaning | Entity |
|---|---|---|
| `offpeakSignalSwitch` | is the input enabled at all | *Off-peak input* |
| `offpeakSignalCurrentStatus` | is the contact closed right now | *Off-peak signal* |
| `offpeakSignalNcNo` | normally-closed / normally-open | — |
| `offpeakSignalHeatMode`, `offpeakSignalHeatStrategy` | how it heats while the signal is on | *Off-peak heating mode* / *strategy* (the HP250M7C-F9 does not report the strategy in its shadow, so that one does not appear on this model) |
| `powerSupplySource` | which auxiliary source is selected | *Power supply source* |
| `tempSelPv` / `tempSelSg` / `tempSelHc` | the target used in PV / smart-grid / heater+compressor mode | *Target temperature (PV mode)* / *(smart grid)* / *(heater + compressor)* |

All of these register disabled by default.

Wire a relay from the inverter (or from Home Assistant) to the input, enable it in the
app, and the tank charges to `tempSelPv` only while there is surplus. The value
semantics of the mode/strategy numbers are **not** ground-truthed — every capture reads
the factory default — so they are exposed as raw figures rather than labelled options.

### 3. A Home Assistant automation on the setpoint

The `water_heater` entity writes through `startProgram`, the one channel proven to work
on this appliance. Drive the **setpoint**, not `off`: the tank is a thermal battery, and
a low setpoint fails safe (lukewarm water) where a failed `off` fails cold and skips the
anti-legionella cycle.

```yaml
automation:
  - alias: Water heater - solar charge
    triggers:
      - trigger: numeric_state
        entity_id: sensor.solar_surplus_power
        above: 800
        for: "00:10:00"
    conditions:
      - condition: sun
        after: sunrise
        before: sunset
    actions:
      - action: water_heater.set_operation_mode
        target: { entity_id: water_heater.your_device }
        data: { operation_mode: eco }        # eco = heat pump only
      - action: water_heater.set_temperature
        target: { entity_id: water_heater.your_device }
        data: { temperature: 62 }

  - alias: Water heater - off sun
    triggers:
      - trigger: numeric_state
        entity_id: sensor.solar_surplus_power
        below: 200
        for: "00:20:00"
      - trigger: sun
        event: sunset
        offset: "-00:30:00"
    actions:
      - action: water_heater.set_temperature
        target: { entity_id: water_heater.your_device }
        data: { temperature: 42 }
```

Operation modes in Home Assistant are `heat_pump` (the device's `auto`), `eco`,
`electric` (`elec`), `vac` and `off`. Prefer `eco` even in full sun: the compressor puts
3-4x more energy into the tank per kWh drawn than the resistance does. Every
`set_temperature` re-sends `startProgram`, so debounce the triggers (as above) instead of
following surplus minute by minute.

## How much hot water is left

### The appliance's gauge is the temperature, re-encoded

`remainingWaterLevel` is a **0..12** counter, not a percentage: the unit reports 12 while
the app shows 100%. *Hot water level* converts it (12 → 100%, 11 → 91.7%, …).

It is not a measurement. Six days of a live HP250M7C-F9 (2026-08-31 → 2026-09-06, **134
polled samples, 134 matches, no exception**) show the appliance deriving it from two
readings it already publishes:

```
remainingWaterLevel = min(12, ceil(12 × temp / tempSel))
```

The setpoint moved three times inside that window (62.8 → 65 → 62.8) and **carried the
switching threshold with it** — the gauge stepped down at `temp/tempSel` = 0.908 and back
up at 0.924, at 57 °C under one setpoint and 59 °C under another — which is what rules out
any fixed-temperature explanation. `round` and `floor` both miss that boundary; only
`ceil` fits.

Two consequences:

- the gauge carries **no information the water temperature does not already carry**. It is
  not tank stratification, not a litre count, not a draw-off model;
- one step is a twelfth **of the setpoint**, so a tank in normal service never leaves the
  top two steps. Over those six days the entity reported exactly two values: 100% and
  91.7%.

It stays exposed and enabled anyway — it is the figure the official app shows, and
matching the app is worth an entity. It is simply not the reading that answers *how much
hot water have I got left*.

### *Hot water at 40 °C* — the reading that does answer it

A derived sensor (**litres**), from the tank's own two facts plus one setting:

```
litres at 40 °C = productVolume × (temp − mains) / (40 − mains)
```

40 °C is how storage tanks are rated everywhere else (EN 16147 measures a heat pump water
heater's usable output as the litres of 40 °C water it delivers in one draw) and is about
what a hot shower runs at, so the number reads as *litres of shower left*.

#### It reads higher than the tank holds. That is the answer, not a bug

A 250 L tank at 60 °C reports **450 L**, and the first thing anyone says is *"impossible,
mine is 250 L"*. Work the mix:

```
250 L at 60 °C  +  200 L of mains at 15 °C  =  450 L at 40 °C
      (250 × 60 + 200 × 15) / 450 = 40.0 °C
```

450 is what the shower gets, and it is what the question *is there another shower in
there?* is actually asking. Capping it at the tank volume would answer a different
question — one the tank temperature already answers on its own.

This is why the reference temperature sits in the **entity name**: "Usable hot water:
450 L" invites the tank reading, "Hot water at 40 °C: 450 L" cannot (renamed in v6.1.1,
after exactly that report). The figure only exceeds the tank volume while the tank is
above 40 °C — below it the sensor reads 0, because water under 40 °C cannot be blended up
to 40 °C at all.

It moves with **every degree**: `volume / (40 − mains)` litres per °C, so 10 L/°C at 15 °C
mains and 17 L/°C at 25 °C.

| | *Hot water level* | *Hot water at 40 °C* |
|---|---|---|
| Source | the appliance's own gauge | derived from volume + temperature |
| Resolution | 12 steps of the setpoint | continuous |
| Observed over 6 days | 2 distinct values | 12 distinct values |
| Unit | % | litres at 40 °C |
| Ceiling | 100% | none while the tank is above 40 °C |

**Set your mains temperature.** *Settings → Devices & services → addhOn → Configure →
Mains water temperature*, in °C. It is the one input the appliance cannot report, it is
per account (a household has one incoming main), and it shifts with the season. The
default is 15 °C, deliberately on the low side: understating the mains understates the
litres, so an unconfigured install errs towards running out rather than towards a promise
the tank cannot keep. **Warmer mains raise the figure**, which is counter-intuitive until
you see why — less cold water is needed to reach 40 °C, so the same tank stretches
further. The sensor reads the setting live: no reload, the new figure lands on the next
poll.

**Checking the number.** All four inputs ship as attributes — `tank_temperature`,
`cold_inlet_temperature`, `mixed_temperature`, `tank_volume` — precisely so the sum can be
closed by hand rather than believed. Three of them would not be enough to do that.

**The caveat, stated plainly.** The formula assumes a **fully mixed tank**, and a real one
stratifies: as you draw, cold water enters the bottom and the outlet temperature falls, so
you never get the whole tank at its measured temperature. The single `temp` probe reads
the layer it sits in. The estimate is therefore at its most generous exactly when the tank
has just been drawn down — treat it as a planning figure, not a meter. No fudge factor is
applied: the honest formula with its assumption stated beats a correction factor nothing
in the evidence supports.

The sensor exists only where the appliance reports **both** `productVolume` and `temp`. A
model that does not publish its own volume gets no entity rather than a figure resting on
a guessed tank.

## Energy counters

The counters are `;`-separated period series, not scalars:

| Series | Slots | Index |
|---|---|---|
| `energyConsumptionDay*`, `accumulatedHeatDay` | 7 | `weekDay - 1` (ISO: Mon = 1 … Sun = 7) |
| `energyConsumptionMonth*`, `accumulatedHeatMonth` | 12 | calendar month of the device's own `date` |
| `energyConsumptionYear*`, `accumulatedHeatYear` | 5 | last element = current year |

`Cp` is the compressor, `Ec` the electric backup heater. *Total energy used* sums both
across the whole Year window and is the one to point the Energy dashboard at.

The invariant the month/year sensors rest on — the 12 month slots sum to the Year
series' last element — holds on every capture (2026-08-25: Cp 45, Ec 11, heat 314).

The daily sensors are **disabled by default**: the counters are whole kWh device-side
and this appliance burns about 1 kWh a day, so a daily electricity slot only ever reads
0, 1 or 2. The daily *heat output* carries more detail and is worth enabling.

`accumulatedHeat*` deliberately has **no** energy device class. Against the electricity
counters it implies a COP of 5-6 (August: 147 against 29 kWh), which is above the range
a heat pump water heater is specified for, so either the counter is not kWh or the
integer-truncated inputs understate consumption. Until that is settled it is not offered
to the Energy dashboard, where adding it would inflate the household total.

## The holiday window

The one part of the `settings` command that *is* writable, because it is the operation
the command is pinned to. Two `date` entities plus a button:

| Entity | What it does |
|---|---|
| *Vacation start* / *Vacation end* | the two halves of the window |
| *Clear vacation window* (button) | cancels it |

The appliance spells "no window" as **2000-01-01 on both halves** — that is what the
captures show once a window is cleared from the app, with `machMode` back on the normal
program. So:

- both dates report **no value** when they hold the sentinel, rather than a holiday in
  the year 2000;
- setting one half of a window that does not exist yet writes **both**, as a one-day
  window you then stretch. Without that the two entities dead-lock each other: the
  ordering guard refuses a start later than the (unset) end, so a window could only ever
  be started from its end date;
- the button writes the sentinel to both halves in one command, which is how the app
  cancels it. Home Assistant has no "empty" input for a `date` entity, so without the
  button the only way to cancel from Home Assistant would be to type 2000-01-01 by hand.

The window is scheduled BY DATES and is distinct from the `vac` program, which the
`water_heater` entity's away toggle starts immediately. The two compose: inside a
scheduled window the appliance runs the vac program by itself, which is why the entity
reports `vac` while the configured program stays put.

## Trying an operation name

Two services, both diagnostic and both deliberately ungated — the only places in the
integration that are. Everything else refuses a write the appliance would swallow; these
exist precisely to make that write and see what happens.

### `addhon.probe_settings_operation` — the automated sweep

A diagnostic service that sends **one raw command to one appliance**, deliberately
ungated — the one place in the integration that is. Everything else refuses a write the
appliance would swallow; this exists precisely to make that write and see what happens.

Give it a parameter and a value it does not currently hold. It sends each candidate
operation name in turn, waits for the appliance to apply and the shadow to catch up,
reads the parameter back, and stops at the first one that moved it. The result arrives as
a notification.

```yaml
action: addhon.probe_settings_operation
target:
  device_id: <your water heater>
data:
  parameter: sterilizationTime
  value: "07:00"
```

The candidate ladder is derived from the parameter name, most likely first:

| Rung | `vacStartDate` | `timingPowerOn` |
|---|---|---|
| the whole name | `grSetVacStartDate` | `grSetTimingPowerOn` |
| first + last word | **`grSetVacDate`** | `grSetTimingOn` |
| prefixes, longest first | `grSetVacStart`, `grSetVac` | `grSetTimingPower`, `grSetTiming` |

The second rung is what produces `grSetVacDate`, the one operation name ever confirmed —
which is the only evidence the pattern rests on, so pass your own list with `operations:`
when you have a better idea.

The probe refuses to start when the parameter is not mirrored in the shadow (the result
could not be observed) or already holds the target value (every candidate would look like
a hit).

### `addhon.send_command` — one candidate, by hand

```yaml
action: addhon.send_command
target:
  device_id: <your water heater>
data:
  command: settings
  parameters:
    operationName: grSetSterilization   # the candidate under test
    sterilizationTime: "12:00"
```

A wrong name is the same no-op the appliance already performs today, so the cost of a
miss is nothing. Parameter values still go through the engine's own setters, so a range
or enum parameter rejects an out-of-schema value exactly as it would from an entity.

**Every name that works belongs in `SETTINGS_OPERATION_PARAMS` in `hon_commands.py`**,
mapped to the parameters it carries. That is what turns the matching controls from
read-only sensors into real entities.

## Reporting a new model

`custom_components/addhon`'s diagnostics dump is the input for everything above.

Two sections exist specifically to answer the one question still open — **which other
operations does `settings` accept?**

- `command_categories` (v5.22.0): the command categories the active one hides. On this
  appliance it answered one question and closed it — `settings`' hidden `setConfig`
  category is only cloud endpoints, so the other operations are not there.
- `command_history` (v5.23.0): the envelopes actually **sent** to the appliance, with a
  `source` field saying whether each came from the hOn app or from this integration.
- `command_payload` (v5.25.0): every top-level key the commands endpoint returned and
  what became of it — `command`, `additional_data` or `unparsed`. It answers a question
  none of the others can: whether the appliance advertises a command this integration
  never sees.

On the HP250M7C-F9 both came back negative, which is itself the finding: the hidden
`setConfig` category holds only cloud endpoints, and the history records **program starts
only** (five `startProgram` entries, no `settings` command from the app even after one
was demonstrably performed). The operation names are not readable — they have to be
tried, with `addhon.send_command` above.

On another model either section may well answer directly, which is why both are dumped.
