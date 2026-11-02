# Copyright (C) 2026 tis24dev
# SPDX-License-Identifier: AGPL-3.0-or-later

"""HW (heat pump water heater) per-type appliance logic.

Shares WH's `active` derivation and adds shadow normalization: right after a
reconnect the HP250M7C-F9 publishes its full parameter set with every setpoint in
degrees Fahrenheit (tempSel 131 for 55 C, tempSelPv 167 for 75 C) while `tempUnit`
still reads 0, then republishes `tempSel` in Celsius minutes later. The other
setpoints are not republished, so they would stay in Fahrenheit until they change.
"""
from __future__ import annotations

from typing import Any

from . import wh

# Every HW setpoint is declared within 35..75 C; 35 C is 95 F, so above this it is F.
_FAHRENHEIT_ABOVE = 90.0

_SETPOINT_KEYS: tuple[str, ...] = (
    "tempSel",
    "tempSelPv",
    "tempSelHc",
    "tempSelSg",
    "pvTempSel",
    "hcTempSel",
    "sgTempSel",
    "sterilizationTempSel",
)


def celsius_setpoint(raw: Any) -> str | None:
    """The Celsius string for a Fahrenheit setpoint reading, or None when it is not one."""
    try:
        value = float(str(raw).replace(",", "."))
    except (TypeError, ValueError):
        return None
    if value <= _FAHRENHEIT_ABOVE:
        return None
    celsius = round((value - 32) / 1.8, 1)
    return str(int(celsius)) if celsius.is_integer() else str(celsius)


class Appliance(wh.Appliance):
    def normalize_parameters(self, params: dict[str, Any]) -> None:
        for key in _SETPOINT_KEYS:
            attr = params.get(key)
            if attr is None or not hasattr(attr, "value"):
                continue
            celsius = celsius_setpoint(attr.value)
            if celsius is not None:
                attr.value = celsius
