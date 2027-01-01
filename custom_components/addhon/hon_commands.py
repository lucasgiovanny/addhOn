# Copyright (C) 2026 tis24dev
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared helpers to send hOn commands to the controls (Tier 3).

Generalizes the pattern already used by button.py (sending a command while
applying parameter overrides) and by ac_command.async_send_settings (set on the
write command), making it neutral with respect to the command name. The Tier 3
controls (number, switch/select/button for fridge/oven/...) reuse it without
duplicating lookup, rollback and execution on the client's dedicated loop.

Gating principle (see memory/repo): every control is CAPABILITY-GATED, i.e. it is
created only if the device ACTUALLY exposes the command + parameter (the client runtime
schema), with the candidate superset seeded from the app mapping. This way it is
validated where we have the real dump, broad for the other models, and safe
everywhere (a missing parameter does not generate an entity).
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from contextlib import asynccontextmanager
from decimal import Decimal
from functools import wraps
import logging
import threading

from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .param_rollback import restore_params, snapshot_params

_LOGGER = logging.getLogger(__name__)

# the hOn commands from which the "set" controls (number/switch/select-mode) read
# and write the free parameters. The client names the command after the device's
# top-level key: "settings" is the AC's and the real fridge's one (the active
# category exposes setParameters); "setParameters" as a fallback for other models.
SETTINGS_COMMANDS: tuple[str, ...] = ("settings", "setParameters")

# `HonCommand.categories` returns `{"_": self}` for a command that has no categories at
# all (commands.py), so a caller walking categories sees this placeholder alongside real
# program codes. It is not a program name and must never reach a user-facing state.
SYNTHETIC_CATEGORY = "_"


def get_commands(appliance) -> dict:
    """Command dictionary of the device, or {} if absent/invalid."""
    commands = getattr(appliance, "commands", None)
    return commands if isinstance(commands, dict) else {}


def get_command(appliance, name: str):
    """Command `name`, or None."""
    return get_commands(appliance).get(name)


# id(appliance) -> [lock, sends holding or awaiting it]. An entry lives only while a
# send uses it, and that send holds the appliance, so the id cannot be reused meanwhile.
_PROGRAM_TURNS: dict[int, list] = {}


def in_program_turn(appliance) -> Callable:
    """Decorate a send coroutine function: one at a time per appliance (PR #162 review).

    A programme start writes its values on the live category, awaits the cloud and puts
    them back. A second start entering during that await read the first one's values as
    the category's own and put THOSE back last: Eco off sent the louvres Eco pins, and
    the category kept `ecoMode` 1 for every later start. An AC stop answered after a
    newer start marked the unit off; the AC `settings` group, sent whole, carried the
    power state from before the start or the stop still in flight and undid it. The wait
    runs on the client's loop, inside the caller's own command watchdog, as the
    dispatcher's per-appliance lock does.
    """
    def decorate(send: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        @wraps(send)
        async def _in_turn() -> None:
            key = id(appliance)
            turn = _PROGRAM_TURNS.setdefault(key, [asyncio.Lock(), 0])
            turn[1] += 1
            try:
                async with turn[0]:
                    await send()
            finally:
                turn[1] -= 1
                if not turn[1]:
                    _PROGRAM_TURNS.pop(key, None)

        return _in_turn

    return decorate


class _ActionTurn:
    """The place in line of one appliance's actions, on Home Assistant's loop."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.owner: asyncio.Task | None = None
        self.users = 0
        self.job: asyncio.Future | None = None

    async def run(self, hass, send: Callable[[], None]) -> None:
        """Run `send` in the executor. Cancelled once it started, it goes on as `job`.

        Cancelled before a worker took it, it is never sent, as a plain executor job:
        the worker and the cancellation both reach for `claim`, and only the first has it.
        """
        claim = threading.Lock()

        def _send_if_first() -> None:
            if claim.acquire(blocking=False):
                send()

        self.job = asyncio.ensure_future(hass.async_add_executor_job(_send_if_first))
        # Read here, the error of a send whose action was cancelled is not logged as
        # never retrieved; `shield` would log it too, from Python 3.14.
        self.job.add_done_callback(lambda job: job.cancelled() or job.exception())
        try:
            await asyncio.wait({self.job})
        except asyncio.CancelledError:
            claim.acquire(blocking=False)
            raise
        self.job.result()

    async def previous_answered(self) -> None:
        """Wait for the send a cancelled action left running, whatever its outcome."""
        if self.job is not None:
            await asyncio.wait({self.job})
            self.job = None


# id(appliance) -> its line, kept only while an action or its send uses it, as above.
_ACTION_TURNS: dict[int, _ActionTurn] = {}


@asynccontextmanager
async def action_turn(appliance) -> AsyncIterator[_ActionTurn]:
    """Hold this appliance's place in line, in the order Home Assistant asked.

    For an action that picks its command from the current state (Eco's programme, a
    setpoint with a mode): the choice and the send are one step, so the state read is
    the one the previous action left and no later action goes out in between (PR #162
    review). The senders take it too, and the task already holding it passes through;
    a task started inside the turn must not take it, it would wait for its parent.

    An action cancelled while its send is in flight (a script restarted) leaves at once,
    and the next one waits for that send before it reads anything.
    """
    key, task = id(appliance), asyncio.current_task()
    turn = _ACTION_TURNS.setdefault(key, _ActionTurn())
    if task is not None and turn.owner is task:
        yield turn
        return

    def _leave(_job: asyncio.Future | None = None) -> None:
        turn.users -= 1
        if not turn.users:
            _ACTION_TURNS.pop(key, None)

    turn.users += 1
    try:
        async with turn.lock:
            await turn.previous_answered()
            turn.owner = task
            try:
                yield turn
            finally:
                turn.owner = None
                if turn.job is not None and not turn.job.done():
                    # Cancelled: the line stays until the send is answered.
                    turn.users += 1
                    turn.job.add_done_callback(_leave)
    finally:
        _leave()


def command_param(appliance, command_name: str, param_name: str):
    """Parameter `param_name` of command `command_name`, or None if absent."""
    command = get_command(appliance, command_name)
    params = getattr(command, "parameters", None) if command is not None else None
    if isinstance(params, dict):
        return params.get(param_name)
    return None


def find_settings_param(
    appliance, param_name: str, command_names: Sequence[str] = SETTINGS_COMMANDS
):
    """Search for `param_name` among the `command_names` commands (in order).

    Returns (command_name, param) of the first match, or None. It is the
    capability-gate of the controls that write to a settings/setParameters command.
    """
    for name in command_names:
        param = command_param(appliance, name, param_name)
        if param is not None:
            return name, param
    return None


# The parameter through which a settings-style command declares WHICH device operation
# it performs. Where it exists the command is a SINGLE-OPERATION envelope: `command.send()`
# transmits the whole parameter group, but the appliance acts only on the fields that
# belong to `operationName` and silently drops everything else in the same payload.
SETTINGS_OPERATION_PARAM = "operationName"

# HOW THE SETTINGS COMMAND REALLY WORKS -- settled on 2026-08-26 by the operation
# probe, after three revisions each killed by a live experiment:
#
# The command is a SINGLE-OPERATION envelope, and it executes THE OPERATION NAMED IN
# THE PAYLOAD. The "pinned" operationName the schema advertises is only a default (the
# fixed value the cloud last stored), not a limit: sending operationName=grSetEcoTime
# moved opp2EcoEndTime1 PERSISTENTLY -- differentially proven, because three other
# candidate names sent the very same field first and every one was discarded. Fields
# outside the named operation are dropped by the appliance; mandatory ones echo in the
# cloud shadow for about a minute first (the artifact that fooled the v5.26 theory),
# non-mandatory ones do not even echo.
#
# So a write through a pinned settings command needs the parameter's OPERATION sent
# with it, and the table below records the operations that are KNOWN -- each one either
# live-verified or the schema's own pin. A parameter with no known operation cannot be
# written (there is nothing to name), which is what the gate below enforces. The hunt
# for more names is addhon.probe_settings_operation.
SETTINGS_PARAM_OPERATIONS: dict[str, str] = {
    # The schema's own pin; the app schedules holiday by dates through it (v5.19).
    "vacStartDate": "grSetVacDate",
    "vacEndDate": "grSetVacDate",
    # Probed 2026-08-26: moved opp2EcoEndTime1 and survived re-reads while three other
    # names were discarded. The heating window ("Programacao horaria") lives in period
    # group 2 -- see time.py.
    "opp2EcoStartTime1": "grSetEcoTime",
    "opp2EcoEndTime1": "grSetEcoTime",
}


def with_operation(appliance, command_name: str, params: dict) -> dict:
    """`params` plus the operationName that EXECUTES this write, where one is known.

    Only for a pinned settings command (a free-write command has no operation
    envelope, and naming one would send a parameter the command does not have). The
    operation is attached when every parameter in `params` agrees on it -- a write
    mixing two operations is a caller bug and goes out un-named rather than half-named.

    Attaching explicitly ALSO repairs the command state: writing one operation mutates
    the command's operationName parameter, so without this the NEXT write of a
    different operation would inherit the wrong name and be silently discarded.
    """
    if settings_operation(appliance, command_name) is None:
        return params
    operations = {SETTINGS_PARAM_OPERATIONS.get(name) for name in params}
    operations.discard(None)
    if len(operations) == 1:
        return {SETTINGS_OPERATION_PARAM: next(iter(operations)), **params}
    return params


def settings_operation(appliance, command_name: str = "settings") -> str | None:
    """The operation `command_name` is PINNED to, or None when it is a free write.

    Pinned means `operationName` exists AND offers exactly one value (typology "fixed",
    or an enum with a single member). Ground truth: on a real HP250M7C-F9 the `settings`
    command carries `operationName` fixed to "grSetVacDate", identical across four
    diagnostics dumps a month apart -- it is the cloud's command definition, not a
    leftover of the last app action.

    Returns None when the parameter is absent or offers a choice, so an appliance whose
    settings command is a genuine multi-parameter write (the air conditioner, the wine
    cooler) is never gated by this.
    """
    param = command_param(appliance, command_name, SETTINGS_OPERATION_PARAM)
    if param is None:
        return None
    if len(param_values(param)) > 1:
        return None
    value = getattr(param, "value", None)
    text = "" if value is None else str(value).strip()
    return text or None


# Prefix every observed settings operation uses ("grSetVacDate" is the one confirmed
# name). The probe service builds its candidate ladder from it.
SETTINGS_OPERATION_PREFIX = "grSet"


def _camel_words(name: str) -> list[str]:
    """`name` split into its camelCase words, each capitalised.

    "vacStartDate" -> ["Vac", "Start", "Date"]; "opp1EcoStartTime1" keeps its digits
    attached to the word they follow.
    """
    words: list[str] = []
    current = ""
    for char in name:
        if char.isupper() and current and not current[-1].isdigit():
            words.append(current)
            current = char
        else:
            current += char
    if current:
        words.append(current)
    return [word[:1].upper() + word[1:] for word in words if word]


def settings_operation_candidates(parameter: str) -> list[str]:
    """Operation names worth TRYING for `parameter`, most likely first.

    There is no way to read the operation a settings parameter belongs to: the cloud
    advertises only the one the command is currently pinned to, the shadow mirrors that
    same value, and the command history records program starts only (five captures of a
    real HP250M7C-F9 agree). So the names are guessed from the one confirmed example and
    tried against the appliance -- see the probe service.

    The ladder, in order:
      1. the whole parameter name  -- vacStartDate -> grSetVacStartDate
      2. its first and last words  -- vacStartDate -> grSetVacDate  (the confirmed one)
      3. its prefixes, longest first -- timingPowerOn -> grSetTimingPower, grSetTiming

    Deduplicated, order preserved. A caller with better information passes its own list.
    """
    words = _camel_words(parameter)
    if not words:
        return []
    candidates = ["".join([SETTINGS_OPERATION_PREFIX, *words])]
    if len(words) > 2:
        candidates.append(SETTINGS_OPERATION_PREFIX + words[0] + words[-1])
    for length in range(len(words) - 1, 0, -1):
        candidates.append("".join([SETTINGS_OPERATION_PREFIX, *words[:length]]))
    seen: set[str] = set()
    ordered: list[str] = []
    for candidate in candidates:
        if candidate not in seen:
            seen.add(candidate)
            ordered.append(candidate)
    return ordered


def settings_write_blocked(
    appliance, param_name: str, command_name: str = "settings"
) -> str | None:
    """The operation that would SWALLOW a write of `param_name`, or None.

    The capability gate for every settings-backed control. On a pinned settings command
    a write only lands when sent with the parameter's own operation (see the table
    above); a parameter whose operation is UNKNOWN cannot be written -- there is
    nothing to name -- and a control that reports success while the appliance ignores
    it is worse than no control.

    Returns None (not blocked) when the command is a free write, or when the
    parameter's operation is known (the write path attaches it via with_operation).
    """
    operation = settings_operation(appliance, command_name)
    if operation is None:
        return None
    if param_name in SETTINGS_PARAM_OPERATIONS:
        return None
    return operation


def program_code_for_fixed_value(
    appliance,
    param_name: str,
    value,
    *,
    codes: Collection[str] | None = None,
) -> str | None:
    """Program code whose `param_name` is PINNED to `value`, or None.

    Some device settings are not free values but a program's signature: the fridge My
    Zone drawer has no writable mode of its own, and each of its programs instead pins
    `tempSelZ3` to one fixed number. Reading that number back out of the shadow says
    which program is running -- so this is a lookup, not a guess.

    It is what the official app does, and in the same order: `getMyZoneMappedMode` calls
    `getModeNameFromCommands` FIRST and only falls back to a static value table for
    numbers no program explains (apk/analysis/issue93-ref-unmapped-values.md section 4.4).

    Deliberately restricted to FIXED parameters. A range or an enum member merely ALLOWS
    a value; only `typology: "fixed"` means "this program is the reason the value is what
    it is", so a free setpoint that happens to sit on a program's number is never
    mistaken for that program running. `HonParameterFixed` is duck-typed through
    `.typology` rather than imported, like every other reader in this module.

    Returns the CATEGORY key, which the loader has already reduced to the same slug the
    program select offers (`PROGRAMS.REF.ZERO_FRESH` -> `zero_fresh`), so callers can
    compare it against the select's options without a second translation.

    `codes` NARROWS the walk to a caller-supplied set of program codes, and it is a
    correction rather than an optimisation. The unrestricted walk answers with the FIRST
    category that pins the number, and "a program pins this value" is not the same claim
    as "this program is the reason the value is what it is" once several programs pin the
    same parameter. On damigioanna's HDPW5620CNPK (apk/dump/ref_10136/commands.json)
    five DOWNLOAD presets pin `tempSelZ3` to 2, 2, 5, 5 and 5, so an unrestricted lookup
    calls the My Zone drawer `iot_extra_cold` at 2 and `iot_daily_use` at 5 -- a
    whole-appliance preset reported as the state of one drawer. A caller that knows which
    programs OWN the parameter passes them (`ref_programs.my_zone_code_for_value` passes
    the drawer's); a caller with a parameter only one program can pin passes nothing and
    gets exactly today's behaviour.
    """
    if value is None:
        return None
    command = get_command(appliance, "startProgram")
    categories = getattr(command, "categories", None) if command is not None else None
    if not isinstance(categories, dict):
        return None
    allowed = None if codes is None else {str(code) for code in codes}
    wanted = str(value).strip()
    for code, category in categories.items():
        if allowed is not None and str(code) not in allowed:
            continue
        # Not a program: a category-less command reports itself under `SYNTHETIC_CATEGORY`,
        # and its own parameters would otherwise be answered as if a program had pinned
        # them. Returning that placeholder would put a bare "_" in front of the user.
        if str(code) == SYNTHETIC_CATEGORY:
            continue
        params = getattr(category, "parameters", None)
        param = params.get(param_name) if isinstance(params, dict) else None
        if param is None or str(getattr(param, "typology", "")) != "fixed":
            continue
        if str(getattr(param, "value", "")).strip() == wanted:
            return str(code)
    return None


def param_values(param) -> list[str]:
    """Allowed values (strings) of an enum parameter, or [] if not enumerated."""
    values = getattr(param, "values", None)
    if isinstance(values, (list, tuple)):
        return [str(v) for v in values]
    return []


def param_range(param) -> tuple[float, float, float] | None:
    """(min, max, step) of a range parameter, or None if it is not a range.

    Duck-typing on min/max/step (HonParameterRange exposes them). step returns 1.0
    if the parameter reports it as 0 (no declared increment)."""
    if not all(hasattr(param, attr) for attr in ("min", "max", "step")):
        return None
    try:
        lo = float(param.min)
        hi = float(param.max)
        step = float(param.step) or 1.0
    except (TypeError, ValueError):
        return None
    if hi < lo:
        return None
    if step <= 0:  # non-positive increment: inconsistent range for a numeric control
        return None
    return lo, hi, step


def snap_to_range(
    value: float, rng: tuple[float, float, float] | None, param=None
) -> float:
    """`value` clamped into [min, max] AND snapped onto the parameter's min/step grid.

    Home Assistant's temperature controls do NOT enforce the step: the more-info dial
    seeds itself from the entity state and adds/subtracts the step to it, so a device
    that reports an OFF-GRID setpoint in its cloud shadow (a real HP250M7C-F9 reported
    tempSel 59.2 on a range[35,75,1]) makes every +/- press produce an off-grid request
    (60.2, 61.2, ...). The engine's range setter rightly rejects those, and the user only
    sees "Allowed: min 35 max 75 step 1 But was: 60.2" -- the setpoint never moves.

    So the write path snaps: the user asked for the neighbouring setpoint, and the nearest
    grid point IS that setpoint. Snapping lives HERE, on the way out of the entity, never
    in the setter: every write path relies on the setter's ValueError to trigger the
    parameter rollback (see async_send_command), so the setter must keep rejecting.

    `param` is the resolved runtime parameter, when the caller has it: a HonParameterRange
    carries `snap_to_grid`, the SAME grid math (epsilon, floored top index) the engine
    validates with, so acceptance and snapping cannot disagree. It is called on the
    already-clamped value because it rejects (by contract) anything out of [min, max].
    A parameter without it -- a duck-typed range -- takes the arithmetic path below.

    `rng` MUST be the range the DEVICE declares (param_range), never a UI fallback: with
    no declared grid there is nothing to snap to, and rounding onto a guessed one would
    destroy a value the device would have accepted (a half degree on a plain, unvalidated
    parameter). `None` therefore returns the value unchanged.
    """
    wanted = float(value)
    if rng is None:
        return wanted
    lo, hi, step = rng
    clamped = min(max(wanted, lo), hi)
    snapper = getattr(param, "snap_to_grid", None)
    if callable(snapper):
        try:
            return _clean_grid_value(float(snapper(clamped)), lo, step)
        except (TypeError, ValueError):
            pass  # duck-typed parameter or stale bounds: fall through to the arithmetic
    if step <= 0:  # no grid to snap to (malformed increment): clamping is all we can do
        return clamped
    # Mirrors HonParameterRange.snap_to_grid: nearest index, top index FLOORED so the
    # snapped value can never exceed max, same magnitude-scaled epsilon capped to step/4.
    eps = min(1e-9 * max(1.0, abs(lo), abs(hi), abs(step)), step / 4)
    max_index = max(0, int((hi - lo + eps) / step))
    index = min(max_index, max(0, round((clamped - lo) / step)))
    return _clean_grid_value(min(hi, lo + index * step), lo, step)


def _clean_grid_value(value: float, lo: float, step: float) -> float:
    """Grid point rounded to its OWN precision, killing `lo + n*step` float drift.

    A grid point carries at most max(decimals(lo), decimals(step)) decimals, so rounding
    there is exact -- it never collapses two distinct points. Without it the serialized
    string can read "16.299999999999999", which the setter still accepts (its epsilon
    tolerates the drift) but which reaches the cloud verbatim.
    """
    ndigits = max(_decimals(lo), _decimals(step))
    return round(value, ndigits)


def _decimals(number: float) -> int:
    """Fractional-digit count of a float (0.1 -> 1, 1.0 -> 0), via its shortest repr."""
    try:
        exponent = Decimal(str(float(number))).normalize().as_tuple().exponent
    except (ArithmeticError, TypeError, ValueError):
        return 0
    return -exponent if isinstance(exponent, int) and exponent < 0 else 0


def _shadow_value(appliance, name: str):
    """The appliance's OWN reading for `name`, or None when it does not report one.

    Reads the same place `HonAppliance.sync_params_to_command` does, so the two agree on
    what the appliance is saying.
    """
    attributes = getattr(appliance, "attributes", None)
    if not isinstance(attributes, dict):
        return None
    reported = attributes.get("parameters")
    if not isinstance(reported, dict):
        return None
    value = reported.get(name)
    value = getattr(value, "value", value)
    if value is None or value == "":
        return None
    return value


def _param_accepts(param, raw) -> bool:
    """Whether `param` can hold `raw` at all, judged from its declared shape."""
    if param_range(param) is not None:
        try:
            float(str(raw).replace(",", "."))
        except (TypeError, ValueError):
            return False
        return True
    values = param_values(param)
    if len(values) > 1:  # a real enumeration; a "fixed" param reports its single value
        return str(raw) in values
    return True


def shadow_overrides(command, appliance, requested) -> dict[str, str]:
    """Parameters whose declared type CANNOT hold the value the appliance reports.

    A command sends its whole parameter group, so every send re-writes the parameters it
    is not there to change. That is normally harmless -- they were synced from the
    appliance at load. It is NOT harmless where the CLOUD SCHEMA IS WRONG ABOUT THE TYPE:
    the HP250M7C-F9 declares `timingPowerOn` and `timingPowerOff` (its daily power timer)
    as range[0,1] and `opp1EcoDays` (the off-peak day mask) as range[0,40], while the
    appliance reports them as "00:00" and "7F". The sync cannot adopt those values, the
    parameter keeps its schema default of 0, and every settings write sends that 0 --
    silently wiping a timer or a day mask the user set in the app. Live-observed on
    2026-08-25: writing an off-peak window took both timer times from "00:00" to a value
    that is no longer a clock reading at all.

    So those parameters are transmitted at the appliance's own value instead. Narrow on
    purpose: only where the parameter demonstrably cannot hold the reading, and never for
    one the caller is explicitly writing. Everything else keeps the command's value, and
    that matters -- a shadow can report an OFF-GRID number for a range setpoint, and
    sending it raw would get the whole command rejected (see sync_params_to_command).
    """
    parameters = getattr(command, "parameters", None)
    if not isinstance(parameters, dict):
        return {}
    overrides: dict[str, str] = {}
    for name, param in parameters.items():
        if name in requested:
            continue
        raw = _shadow_value(appliance, name)
        if raw is None or _param_accepts(param, raw):
            continue
        overrides[name] = str(raw)
    return overrides


async def async_send_command(
    hass,
    client,
    appliance,
    command_name: str,
    params: dict,
    *,
    pre_send: Callable[[dict], None] | None = None,
    payload_overrides: dict[str, str] | None = None,
    in_turn: bool = False,
) -> None:
    """Apply `params` (name->value) to command `command_name` and send it on
    the client's dedicated loop, with rollback if an assignment fails.

    `pre_send(command_params)`: optional hook run BEFORE applying the requested
    parameters (the AC uses it to sanitize windDirection*). The requested values
    win anyway over whatever pre_send has set.

    `payload_overrides`: values injected into the TRANSMITTED payload without going
    through the parameter setters. For parameters whose cloud schema cannot hold the
    value the appliance actually uses (the HP250M7C-F9 declares its day mask as a
    numeric range while the appliance wants "7F"): assigning through the setter would
    raise, so the value rides in the payload directly. They win over the automatic
    shadow_overrides; a requested parameter is never overridden.

    `in_turn`: go out in this appliance's line (`action_turn`), so the group is read
    after the previous command's answer, not while it is in flight.
    """
    if not appliance or not client:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="appliance_or_client_unavailable",
        )

    def _do_send():
        async def _inner():
            command = get_command(appliance, command_name)
            if command is None:
                raise RuntimeError(
                    f"Command '{command_name}' not found on the device"
                )
            command_params = getattr(command, "parameters", {})
            if not isinstance(command_params, dict):
                command_params = {}
            missing = [key for key in params if key not in command_params]
            if missing:
                raise RuntimeError(
                    f"Parameter(s) not found in command {command_name}: "
                    + ", ".join(missing)
                )
            # Snapshot of the complete internal state of EVERY parameter BEFORE pre_send.
            # Assigning a trigger parameter fires the rules, which mutate the siblings
            # (value AND values/min/max); on a pre_send or send() failure we restore the
            # full pre-mutation state via the shared param_rollback helper (copies
            # __dict__ directly, so rules are not re-fired and values/min/max come back).
            snapshots = snapshot_params(command_params)
            try:
                if pre_send is not None:
                    pre_send(command_params)
                for key, value in params.items():
                    command_params[key].value = value
                    _LOGGER.debug("Command %s: '%s' = %s", command_name, key, value)
                overrides = shadow_overrides(command, appliance, set(params))
                for name, value in (payload_overrides or {}).items():
                    if name not in params:
                        overrides[name] = str(value)
                if overrides:
                    # Send the group explicitly, with the appliance's own values for the
                    # parameters its schema mistypes. send_parameters (not send_exact)
                    # keeps the optimistic shadow sync that send() would have done.
                    payload = dict(
                        getattr(command, "parameter_groups", {}).get("parameters", {})
                    )
                    payload.update(overrides)
                    _LOGGER.debug(
                        "Command %s: preserving %s from the appliance's own reading",
                        command_name,
                        sorted(overrides),
                    )
                    await command.send_parameters(payload)
                else:
                    await command.send()
            except Exception:
                restore_params(command_params, snapshots)
                raise
            _LOGGER.debug(
                "Command %s: send completed (params=%s)", command_name, list(params)
            )

        send = in_program_turn(appliance)(_inner) if in_turn else _inner
        client.run_command_sync(send())

    if not in_turn:
        await hass.async_add_executor_job(_do_send)
        return
    async with action_turn(appliance) as turn:
        await turn.run(hass, _do_send)
