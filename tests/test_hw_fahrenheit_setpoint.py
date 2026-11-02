# Copyright (C) 2026 tis24dev
# SPDX-License-Identifier: AGPL-3.0-or-later

"""HW setpoints published in Fahrenheit are stored in Celsius.

Live HP250M7C-F9, 2026-11-02: six seconds after reconnecting the appliance published
its full parameter set with tempSel 131, tempSelPv 167, tempSelHc/tempSelSg/
sterilizationTempSel 149 (55/75/65 C) and tempUnit still 0. The water heater showed a
131 C target until tempSel was republished in Celsius two minutes later.
"""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _golden import install_stubs  # noqa: E402

install_stubs()

from custom_components.addhon.client import factory  # noqa: E402
from custom_components.addhon.client.engine.appliances import hw, registry, wh  # noqa: E402
from custom_components.addhon.client.engine.attributes import HonAttribute  # noqa: E402

NaRoot = factory._native_engine_appliance_cls()

_INFO = {
    "applianceTypeName": "HW", "applianceModelId": "1",
    "macAddress": "11-22-33-44-55-66", "modelName": "HP250M7C-F9", "brand": "haier",
    "nickName": "Water heater", "code": "ABC123", "serialNumber": "0123456789",
}


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _shadow(values: dict[str, str]) -> dict:
    return {
        "shadow": {"parameters": {k: {"parNewVal": v} for k, v in values.items()}},
        "lastConnEvent": {"category": "CONNECTED"},
    }


class _Api:
    def __init__(self) -> None:
        self.payloads: list[dict] = []

    async def load_attributes(self, appliance):
        return self.payloads.pop(0)


class CelsiusSetpointTest(unittest.TestCase):
    def test_fahrenheit_readings_convert(self) -> None:
        self.assertEqual(hw.celsius_setpoint("131"), "55")
        self.assertEqual(hw.celsius_setpoint(167.0), "75")
        self.assertEqual(hw.celsius_setpoint("149"), "65")
        self.assertEqual(hw.celsius_setpoint("95"), "35")
        self.assertEqual(hw.celsius_setpoint("132"), "55.6")

    def test_celsius_and_garbage_pass_through(self) -> None:
        for raw in ("55", 75.0, "35", "90", "", None, "abc"):
            self.assertIsNone(hw.celsius_setpoint(raw), raw)


class NormalizeParametersTest(unittest.TestCase):
    def test_only_setpoints_are_converted(self) -> None:
        params = {
            k: HonAttribute({"parNewVal": v})
            for k, v in {
                "tempSel": "131", "tempSelPv": "167", "tempSelHc": "149",
                "tempSelSg": "149", "sterilizationTempSel": "149",
                "temp": "131", "tempUnit": "0", "accumulatedHeatMonth": "167;196",
            }.items()
        }
        hw.Appliance(object()).normalize_parameters(params)
        self.assertEqual(params["tempSel"].value, 55)
        self.assertEqual(params["tempSelPv"].value, 75)
        self.assertEqual(params["tempSelHc"].value, 65)
        self.assertEqual(params["tempSelSg"].value, 65)
        self.assertEqual(params["sterilizationTempSel"].value, 65)
        self.assertEqual(params["temp"].value, 131)
        self.assertEqual(params["tempUnit"].value, 0)
        self.assertEqual(params["accumulatedHeatMonth"].value, "167;196")

    def test_hw_is_registered_and_keeps_wh_derivation(self) -> None:
        class Parent:
            appliance_type = "HW"
            connection = True
            settings: dict = {}

        extra = registry.get_extra(Parent())
        self.assertIsInstance(extra, hw.Appliance)
        self.assertIsInstance(extra, wh.Appliance)
        data = extra.attributes({"parameters": {"onOffStatus": HonAttribute({"parNewVal": "1"})}})
        self.assertTrue(data["active"])


class ReconnectReportTest(unittest.TestCase):
    def test_reconnect_report_in_fahrenheit_keeps_celsius_target(self) -> None:
        api = _Api()
        app = NaRoot(api, json.loads(json.dumps(_INFO)), zone=0)
        api.payloads = [
            _shadow({"tempSel": "55", "tempSelPv": "75", "temp": "65", "tempUnit": "0"}),
            _shadow({"tempSel": "131", "tempSelPv": "167", "tempUnit": "0"}),
        ]
        _run(app.load_attributes())
        _run(app.load_attributes())
        params = app.attributes["parameters"]
        self.assertEqual(params["tempSel"].value, 55)
        self.assertEqual(params["tempSelPv"].value, 75)
        self.assertEqual(params["temp"].value, 65)


if __name__ == "__main__":
    unittest.main()
