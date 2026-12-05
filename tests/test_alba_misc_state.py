"""Tests for AlbaBaseClient misc-state parsing: water heater, error codes, labels.

No BLE hardware required: a fake Ble20 client returns raw little-endian values per DpId.
Values are taken from a real AquaClean Alba (fw RS48.0 TS89), December 2026.

Run: python tests/test_alba_misc_state.py
"""
import asyncio
import logging
import os
import struct
import sys

_repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _repo_root not in sys.path:
    sys.path.insert(0, _repo_root)

for _name, _value in (("SILLY", 4), ("TRACE", 5)):
    logging.addLevelName(_value, _name)
    setattr(logging, _name, _value)
    setattr(logging.Logger, _name.lower(),
            lambda self, msg, *a, _v=_value, **kw: self.log(_v, msg, *a, **kw))

from aquaclean_console_app.aquaclean_core.Clients.AlbaBaseClient import (  # noqa: E402
    AlbaBaseClient,
    alba_error_codes,
)
from aquaclean_console_app.bluetooth_le.LE.dp_ids import DpId  # noqa: E402


class _FakeBle20:
    """Returns uint32 LE payloads for known DpIds; raises OSError otherwise (like the device)."""

    def __init__(self, values: dict[int, int]):
        self._values = values

    async def read(self, dp_id: int, instance: int = 0) -> bytes:
        if dp_id not in self._values:
            raise OSError(f"DpId {dp_id} not available")
        return struct.pack("<I", self._values[dp_id])


def _client(values: dict[int, int]) -> AlbaBaseClient:
    client = AlbaBaseClient.__new__(AlbaBaseClient)
    client._ble20 = _FakeBle20(values)
    return client


def test_error_codes_format():
    # The Geberit Home App showed "02FC03" while DP 764 read 0x08.
    assert alba_error_codes(764, 0x08) == ["02FC03"]
    assert alba_error_codes(820, 0x04) == ["033402"]
    assert alba_error_codes(764, 0x09) == ["02FC00", "02FC03"]
    assert alba_error_codes(764, 0) == []
    assert alba_error_codes(764, None) == []


def test_fast_misc_water_heater_and_labels():
    seated_heating = {
        int(DpId.DP_STOR_WTR_HEATER_TEMPERATURE_VALUE): 0x0195,   # 40.5 degC
        int(DpId.DP_STOR_WTR_HEATER_DUTY_CYCLE): 0x64,            # 100 %
        int(DpId.DP_STOR_WTR_HEATER_TEMPERATURE): 9,              # heating
        int(DpId.DP_STOR_WTR_HEATER_TEMPERATURE_SETPOINT): 5,     # user level 5
        int(DpId.DP_DESCALING_STATUS): 1,                         # user seated
    }
    result = asyncio.run(_client(seated_heating).get_misc_state_fast_async())
    assert result["water_heater_temperature_c"] == 40.5
    assert result["water_heater_duty_cycle_pct"] == 100
    assert result["water_heater_state_raw"] == 9
    assert result["water_heater_setpoint_level"] == 5
    assert result["descaling_status_raw"] == 1
    assert result["descaling_status"] == "Disabled"
    # DpIds the fake does not know come back as None, not an exception.
    assert result["active_intensity"] is None


def test_full_misc_error_bitmask():
    values = {
        int(DpId.DP_WATER_HEATER_ERROR_STATUS): 0x08,
        int(DpId.DP_MAINTENANCE_REQUEST_STATUS): 0x04,
        int(DpId.DP_POWER_SUPPLY_ERROR_STATUS): 0,
        int(DpId.DP_DESCALING_STATUS): 4,
    }
    result = asyncio.run(_client(values).get_misc_state_async())
    assert result["error_water_heater"] is True
    assert result["error_water_heater_raw"] == 0x08
    assert result["error_maintenance_request_raw"] == 0x04
    assert result["error_power_supply"] is False
    assert result["error_water_pump"] is None  # DpId not readable → None
    assert result["error_codes"] == ["02FC03", "033402"]
    assert result["descaling_status"] == "Flushing"
    assert result["water_heater_temperature_c"] is None


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"FAIL {name}: {exc!r}")
    sys.exit(1 if failed else 0)
