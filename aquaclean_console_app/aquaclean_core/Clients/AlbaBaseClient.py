"""Adapter: maps AquaCleanBaseClient-style API calls to Ble20 wire operations.

Provides the same method signatures as AquaCleanBaseClient so that action
functions in main.py (_fetch_state, _fetch_identification, …) work unchanged
against an Alba device.  Methods that have no Alba equivalent raise
BLEPeripheralTimeoutError so the caller's existing try/except handles them.
"""
import datetime
import struct
import logging
from typing import Optional

from aquaclean_console_app.aquaclean_core.Api.CallClasses.Dtos.SystemParameterList import SystemParameterList
from aquaclean_console_app.aquaclean_core.Api.CallClasses.Dtos.DeviceIdentification import DeviceIdentification
from aquaclean_console_app.aquaclean_core.Clients.AquaCleanBaseClient import BLEPeripheralTimeoutError
from aquaclean_console_app.aquaclean_core.DeviceNameUtil import get_full_name
from aquaclean_console_app.bluetooth_le.LE.dp_ids import DpId

logger = logging.getLogger(__name__)

# DP 585 DESCALING_STATUS labels, per docs/developer/alba-dpid-reference.md (DpId.cs).
# Observed on a real Alba (fw RS48.0 TS89): 1 is reported while a user is seated
# (descaling is disabled during a user session), 4 during the rinse phase.
_DESCALING_STATUS_LABELS = {0: "Error", 1: "Disabled", 2: "Ready", 3: "Descaling", 4: "Flushing"}

# Error/status DpIds that are bitmasks, keyed by the result-field prefix.
_ERROR_DPIDS: dict[str, DpId] = {
    "error_power_supply":        DpId.DP_POWER_SUPPLY_ERROR_STATUS,
    "error_water_heater":        DpId.DP_WATER_HEATER_ERROR_STATUS,
    "error_level_control":       DpId.DP_LEVEL_CONTROL_ERROR_STATUS,
    "error_user_detection":      DpId.DP_USER_DETECTION_ERROR_STATUS,
    "error_water_pump":          DpId.DP_WATER_PUMP_ERROR_STATUS,
    "error_spray_arm_drive":     DpId.DP_SPRAY_ARM_DRIVE_ERROR_STATUS,
    "error_maintenance_request": DpId.DP_MAINTENANCE_REQUEST_STATUS,
    "error_descaling":           DpId.DP_DESCALING_ERROR_STATUS,
}


def alba_error_codes(dp_id: int, value: Optional[int]) -> list[str]:
    """Return Geberit-Home-App-style error codes for a bitmask error DpId.

    The app shows an error as 4 hex digits DpId + 2 hex digits bit index, e.g.
    "02FC03" = DpId 764 (WATER_HEATER_ERROR_STATUS), bit 3 (raw value 0x08).
    Observed on a real Alba: the app showed "Fejl 02FC03" while DP 764 read 0x08.
    """
    if not value:
        return []
    return [f"{int(dp_id):04X}{bit:02X}" for bit in range(32) if value & (1 << bit)]

# Ble20 DpId → SPL data_array index mapping.
# Mirrors the index expectations in _fetch_state / _state_changed_timer_elapsed:
#   index 0 = IsUserSitting       (DP_USER_DETECTION_STATUS = 607)
#   index 1 = IsDryerRunning      (no dryer on Alba → 0)
#   index 2 = IsLadyShowerRunning (DP_LADY_SHOWER_STATUS = 872)
#   index 3 = IsAnalShowerRunning (DP_ANAL_SHOWER_STATUS  = 564)
#   index 4 = descaling state     (no equivalent → 0)
#   index 5 = descaling min       (no equivalent → 0)
#   index 6 = last error code     (no equivalent → 0)
#   index 7 = service state       (no equivalent → 0)
# Mera Comfort profile setting ID → Alba stored DpId
# (from docs/developer/mera-comfort-alba-mapping.md)
_PROFILE_SETTING_DPID: dict[int, DpId] = {
    1: DpId.DP_STORED_ANAL_SPRAY_ARM_OSCILLATION,  # range 0–1
    2: DpId.DP_STORED_ANAL_SPRAY_INTENSITY,         # range 0–4
    4: DpId.DP_STORED_ANAL_SPRAY_ARM_POSITION,      # range 0–4
    6: DpId.DP_STORED_SHOWER_WATER_TEMPERATURE,     # range 0–5
}

_SPL_DPID: list[Optional[DpId]] = [
    DpId.DP_USER_DETECTION_STATUS,    # 0  — DpId 607; readable on all known Alba devices
    None,                              # 1  dryer — no equivalent
    DpId.DP_LADY_SHOWER_STATUS,        # 2
    DpId.DP_ANAL_SHOWER_STATUS,        # 3
    None,                              # 4  descaling state
    None,                              # 5  descaling min
    None,                              # 6  last error
    None,                              # 7  service state
]


class AlbaBaseClient:
    """AquaCleanBaseClient-compatible adapter for Ble20/Alba devices.

    Instantiated by AlbaClient.  Not used directly.
    """

    def __init__(self, connector, ble20):
        self.bluetooth_le_connector = connector
        self._ble20 = ble20
        self._inv: dict = {}   # set by AlbaClient.post_connect() after inventory

    async def disconnect(self):
        await self.bluetooth_le_connector.disconnect()

    async def get_system_parameter_list_async(self, params: list) -> SystemParameterList:
        """Poll Ble20 state DpIds; return as a SystemParameterList."""
        state = await self._ble20.poll_state()

        def _u32(dp_id: Optional[DpId]) -> int:
            if dp_id is None:
                return 0
            raw = state.get(int(dp_id))
            if not raw:
                return 0
            if len(raw) >= 4:
                return struct.unpack_from('<I', raw)[0]
            return raw[0]

        all_data = [0] * 12
        for idx, dp_id in enumerate(_SPL_DPID):
            all_data[idx] = _u32(dp_id)
        # Ble20 shower status enums: 0=Error, 1=Disabled, 2=Ready, >=3=active
        # Normalize to 0/1 so callers' != 0 checks work correctly.
        all_data[2] = 1 if all_data[2] >= 3 else 0  # LADY_SHOWER_STATUS
        all_data[3] = 1 if all_data[3] >= 3 else 0  # ANAL_SHOWER_STATUS
        # Mirror Mera Comfort behaviour: when a short params list is given,
        # data_array[i] = value at params[i].  Full-range calls (e.g. [0..7])
        # are a no-op since params[i] == i for every index.
        if params and len(params) < len(all_data):
            data = [all_data[p] if p < len(all_data) else 0 for p in params]
            data += [0] * (12 - len(data))
        else:
            data = all_data
        return SystemParameterList(a=0, data_array=data)

    async def get_device_identification_async(self, profile_id: int = 0) -> DeviceIdentification:
        di = await self._ble20.get_device_identification(self._inv)
        logger.debug(
            f"Ble20: identification — series={di.device_series} variant={di.device_variant}"
            f" model={di.device_model} name={di.name!r}"
            f" fw_rs={di.fw_rs_version} sap={di.device_sap_number}"
            f" product_sap={di.sales_product_sap_number}"
            f" product_serial={di.sales_product_serial_number}"
        )
        sap    = di.sales_product_sap_number    or ""
        serial = di.sales_product_serial_number or ""
        if di.device_series is not None and di.device_variant is not None:
            description = get_full_name(di.device_series, di.device_variant)
        else:
            description = di.name or "Geberit AquaClean Alba"
        ts = di.device_production_date
        prod_date = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d") if ts else ""
        return DeviceIdentification(
            sap_number      = sap,
            serial_number   = serial,
            production_date = prod_date,
            description     = description,
        )

    async def get_device_initial_operation_date(self) -> str:
        return ""

    async def get_soc_application_versions_async(self):
        return None

    async def get_firmware_version_list_async(self, payload=None):
        """Read firmware version from Ble20 DpIds DP_FW_RS_VERSION and DP_FW_TS_VERSION."""
        try:
            raw_rs = await self._ble20.read(int(DpId.DP_FW_RS_VERSION))
            raw_ts = await self._ble20.read(int(DpId.DP_FW_TS_VERSION))
            rs = struct.unpack_from('<I', raw_rs)[0] if len(raw_rs) >= 4 else (raw_rs[0] if raw_rs else 0)
            ts = struct.unpack_from('<I', raw_ts)[0] if len(raw_ts) >= 4 else (raw_ts[0] if raw_ts else 0)
            return {"main": f"RS{rs}.0 TS{ts}", "components": {}}
        except Exception:
            return None

    async def get_stored_profile_settings_async(self) -> dict:
        ps = {}
        for sid, dp_id in _PROFILE_SETTING_DPID.items():
            try:
                raw = await self._ble20.read(int(dp_id))
                ps[sid] = struct.unpack_from('<I', raw)[0] if len(raw) >= 4 else (raw[0] if raw else 0)
            except Exception:
                ps[sid] = 0
        return ps

    async def set_stored_profile_setting_async(self, setting_id: int, value: int) -> None:
        dp_id = _PROFILE_SETTING_DPID.get(setting_id)
        if dp_id is None:
            raise BLEPeripheralTimeoutError(f"Profile setting ID {setting_id} not supported on Alba")
        await self._ble20.write(int(dp_id), bytes([value & 0xFF]))

    async def get_stored_common_settings_async(self) -> dict:
        return {}

    async def get_node_list_async(self):
        return None

    async def get_misc_state_async(self) -> dict:
        """Read all 'misc' DpIds in one BLE session; return as a plain dict."""
        import datetime as _dt

        async def _u32(dp_id: DpId) -> Optional[int]:
            try:
                raw = await self._ble20.read(int(dp_id))
                if not raw:
                    return None
                if len(raw) >= 4:
                    return struct.unpack_from('<I', raw)[0]
                return raw[0]
            except Exception:
                return None

        async def _bool(dp_id: DpId) -> Optional[bool]:
            v = await _u32(dp_id)
            return None if v is None else bool(v)

        async def _ts(dp_id: DpId) -> Optional[str]:
            v = await _u32(dp_id)
            if v is None or v == 0:
                return None
            try:
                return _dt.datetime.fromtimestamp(v, _dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            except Exception:
                return str(v)

        _SPRAY_ARM_CLEANING_STATUS_LABELS = {
            0: "Error", 1: "Disabled", 2: "Ready",
            3: "Arm Extending", 4: "Cleaning", 5: "Arm Retracting",
        }
        _PRODUCT_REGISTRATION_LABELS = {0: "None", 1: "Basic", 2: "Full"}
        _SPRAY_ARM_CLEANING_STATUS_RAW = await _u32(DpId.DP_SPRAY_ARM_CLEANING_STATUS)

        result: dict = {}
        # Active shower parameters
        result["active_intensity"]    = await _u32(DpId.DP_ACTIVE_ANAL_SPRAY_INTENSITY_STATUS)
        result["active_position"]     = await _u32(DpId.DP_ACTIVE_ANAL_SPRAY_ARM_POSITION_STATUS)
        result["active_temperature"]  = await _u32(DpId.DP_ACTIVE_SHOWER_WATER_TEMPERATURE_STATUS)
        result["active_oscillation"]  = await _bool(DpId.DP_ACTIVE_ANAL_SPRAY_ARM_OSCILLATION_STATUS)
        # Spray arm
        sac = _SPRAY_ARM_CLEANING_STATUS_RAW
        result["spray_arm_cleaning_status_raw"] = sac
        result["spray_arm_cleaning_status"]     = _SPRAY_ARM_CLEANING_STATUS_LABELS.get(sac, str(sac)) if sac is not None else None
        # Descaling
        ds_raw = await _u32(DpId.DP_DESCALING_STATUS)
        result["descaling_status_raw"]    = ds_raw
        result["descaling_status"]        = _DESCALING_STATUS_LABELS.get(ds_raw, str(ds_raw)) if ds_raw is not None else None
        result["days_until_next_descaling"]       = await _u32(DpId.DP_DAYS_UNTIL_NEXT_DESCALING)
        result["descaling_cycles"]                = await _u32(DpId.DP_DESCALING_CYCLES)
        result["credits_until_next_descaling"]    = await _u32(DpId.DP_CREDITS_UNTIL_NEXT_DESCALING)
        result["descaling_device_lock_remaining_days"]   = await _u32(DpId.DP_DESCALING_DEVICE_LOCK_REMAINING_DAYS)
        result["descaling_device_relock_remaining_cycles"] = await _u32(DpId.DP_DESCALING_DEVICE_RELOCK_REMAINING_CYCLES)
        desc_lock_raw = await _u32(DpId.DP_DESCALING_DEVICE_LOCK_STATUS)
        result["descaling_device_lock_status_raw"] = desc_lock_raw
        result["descaling_device_lock_status"]     = {0: "Unlocked", 1: "Pre-locked", 2: "Locked"}.get(desc_lock_raw, str(desc_lock_raw)) if desc_lock_raw is not None else None
        result["unaccounted_shower_cycles"]       = await _u32(DpId.DP_UNACCOUNTED_SHOWER_CYCLES)
        result["timestamp_last_descaling"]        = await _ts(DpId.DP_TIMESTAMP_OF_LAST_DESCALING)
        result["timestamp_last_descaling_request"] = await _ts(DpId.DP_TIMESTAMP_OF_LAST_DESCALING_REQUEST)
        # User presence
        result["user_detection_status"] = await _bool(DpId.DP_USER_DETECTION_STATUS)
        # Time / uptime
        rtc_raw = await _u32(DpId.DP_RTC_TIME)
        if rtc_raw and rtc_raw > 0:
            try:
                result["rtc_time"] = _dt.datetime.fromtimestamp(rtc_raw, _dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            except Exception:
                result["rtc_time"] = str(rtc_raw)
        else:
            result["rtc_time"] = None
        op_total = await _u32(DpId.DP_OPERATION_TIME_TOTAL)
        op_up    = await _u32(DpId.DP_OPERATION_TIME_SINCE_POWER_UP)
        result["operation_time_total_s"]        = op_total
        result["operation_time_since_power_up_s"] = op_up
        # Errors (0 = OK). The DpIds are bitmasks: keep the raw value next to the
        # bool, plus app-style codes (e.g. "02FC03") for all active bits.
        error_codes: list[str] = []
        for key, dp_id in _ERROR_DPIDS.items():
            raw = await _u32(dp_id)
            result[key] = None if raw is None else bool(raw)
            result[f"{key}_raw"] = raw
            error_codes += alba_error_codes(dp_id, raw)
        result["error_codes"] = error_codes
        # Storage water heater
        result.update(await self._read_water_heater(_u32))
        # Modes
        result["demo_mode"]     = await _bool(DpId.DP_DEMO_MODE)
        result["showroom_mode"] = await _bool(DpId.DP_SHOWROOM_MODE)
        result["dry_run_mode"]  = await _bool(DpId.DP_DRY_RUN_MODE)
        prod_reg_raw = await _u32(DpId.DP_PRODUCT_REGISTRATION_LEVEL)
        result["product_registration_level_raw"] = prod_reg_raw
        result["product_registration_level"]     = _PRODUCT_REGISTRATION_LABELS.get(prod_reg_raw, str(prod_reg_raw)) if prod_reg_raw is not None else None
        # Firmware / hardware versions
        result["fw_rs_version"] = await _u32(DpId.DP_FW_RS_VERSION)
        result["fw_ts_version"] = await _u32(DpId.DP_FW_TS_VERSION)
        result["hw_rs_version"] = await _u32(DpId.DP_HW_RS_VERSION)
        result["mcu_version"]   = await _u32(DpId.DP_MCU_VERSION)
        # Pairing secret (diagnostic — hex-encoded bytes)
        try:
            raw_secret = await self._ble20.read(int(DpId.DP_PAIRING_SECRET))
            result["pairing_secret_hex"] = raw_secret.hex() if raw_secret else None
        except Exception:
            result["pairing_secret_hex"] = None
        return result

    async def get_misc_state_fast_async(self) -> dict:
        """Read only the 13 fast-changing misc DpIds (~2.6 s, 13 BLE reads).

        Returns a subset of get_misc_state_async() keys.  Caller must merge
        this result with a cached full misc dict so all expected keys are present.
        Fields covered: active shower params, spray arm status, descaling status,
        days until descaling, unaccounted shower cycles, user detection status,
        storage water heater (temperature, duty cycle, state, setpoint).
        """
        async def _u32(dp_id: DpId) -> Optional[int]:
            try:
                raw = await self._ble20.read(int(dp_id))
                if not raw:
                    return None
                return struct.unpack_from('<I', raw)[0] if len(raw) >= 4 else raw[0]
            except Exception:
                return None

        _SPRAY_LABELS = {0: "Error", 1: "Disabled", 2: "Ready",
                         3: "Arm Extending", 4: "Cleaning", 5: "Arm Retracting"}
        result: dict = {}
        result["active_intensity"]   = await _u32(DpId.DP_ACTIVE_ANAL_SPRAY_INTENSITY_STATUS)
        result["active_position"]    = await _u32(DpId.DP_ACTIVE_ANAL_SPRAY_ARM_POSITION_STATUS)
        result["active_temperature"] = await _u32(DpId.DP_ACTIVE_SHOWER_WATER_TEMPERATURE_STATUS)
        osc = await _u32(DpId.DP_ACTIVE_ANAL_SPRAY_ARM_OSCILLATION_STATUS)
        result["active_oscillation"] = None if osc is None else bool(osc)
        sac = await _u32(DpId.DP_SPRAY_ARM_CLEANING_STATUS)
        result["spray_arm_cleaning_status_raw"] = sac
        result["spray_arm_cleaning_status"] = _SPRAY_LABELS.get(sac, str(sac)) if sac is not None else None
        ds = await _u32(DpId.DP_DESCALING_STATUS)
        result["descaling_status_raw"] = ds
        result["descaling_status"] = _DESCALING_STATUS_LABELS.get(ds, str(ds)) if ds is not None else None
        result["days_until_next_descaling"] = await _u32(DpId.DP_DAYS_UNTIL_NEXT_DESCALING)
        result["unaccounted_shower_cycles"] = await _u32(DpId.DP_UNACCOUNTED_SHOWER_CYCLES)
        ud = await _u32(DpId.DP_USER_DETECTION_STATUS)
        result["user_detection_status"] = None if ud is None else bool(ud)
        result.update(await self._read_water_heater(_u32))
        return result

    @staticmethod
    async def _read_water_heater(u32) -> dict:
        """Read the storage-water-heater DpIds (4 BLE reads).

        Observed on a real Alba (fw RS48.0 TS89), cross-checked against heat-up runs:
          739 STOR_WTR_HEATER_TEMPERATURE_VALUE: uint32, 0.1 degC (0x0195 = 40.5 degC).
              The heater only runs while a user is seated (or during descaling);
              otherwise the tank drifts to room temperature.
          741 STOR_WTR_HEATER_DUTY_CYCLE: percent (100 while heating up, ~1-5 holding)
          738 STOR_WTR_HEATER_TEMPERATURE: a state, not a temperature: 0 off,
              9 heating up, otherwise the setpoint level reached and held
              (4 at water temperature level 4, 5 at level 5, 7 during descaling)
          801 STOR_WTR_HEATER_TEMPERATURE_SETPOINT: level, equals the active water
              temperature level (0-5) while seated, 7 during descaling, 0 idle
        """
        temp = await u32(DpId.DP_STOR_WTR_HEATER_TEMPERATURE_VALUE)
        return {
            "water_heater_temperature_c": None if temp is None else round(temp / 10, 1),
            "water_heater_duty_cycle_pct": await u32(DpId.DP_STOR_WTR_HEATER_DUTY_CYCLE),
            "water_heater_state_raw": await u32(DpId.DP_STOR_WTR_HEATER_TEMPERATURE),
            "water_heater_setpoint_level": await u32(DpId.DP_STOR_WTR_HEATER_TEMPERATURE_SETPOINT),
        }

    async def get_instanced_stats_async(self) -> dict:
        """Read all instanced DpIds: progress indicators, version strings, statistics counters."""

        async def _u32i(dp_id: DpId, instance: int) -> Optional[int]:
            try:
                raw = await self._ble20.read(int(dp_id), instance)
                if not raw:
                    return None
                if len(raw) >= 4:
                    return struct.unpack_from('<I', raw)[0]
                return raw[0]
            except Exception:
                return None

        result: dict = {}

        # Progress DpIds — 4 instances: 0=MaxTotal, 1=ElapsedTotal, 2=MaxStep, 3=ElapsedStep
        for dp_id, key in [
            (DpId.DP_ANAL_SHOWER_PROGRESS,        "anal_shower_progress"),
            (DpId.DP_SPRAY_ARM_CLEANING_PROGRESS, "spray_arm_cleaning_progress"),
            (DpId.DP_DESCALING_PROGRESS,          "descaling_progress"),
        ]:
            max_total     = await _u32i(dp_id, 0)
            elapsed_total = await _u32i(dp_id, 1)
            max_step      = await _u32i(dp_id, 2)
            elapsed_step  = await _u32i(dp_id, 3)
            pct = round(elapsed_total / max_total * 100, 1) if max_total else None
            result[key] = {
                "max_total":     max_total,
                "elapsed_total": elapsed_total,
                "max_step":      max_step,
                "elapsed_step":  elapsed_step,
                "pct":           pct,
            }

        # Version DpIds
        async def _version(dp_id: DpId, n_instances: int) -> Optional[str]:
            parts = [await _u32i(dp_id, i) for i in range(n_instances)]
            if all(p is None for p in parts):
                return None
            return ".".join(str(p or 0) for p in parts)

        result["fus_version"]            = await _version(DpId.DP_FUS_VERSION, 3)
        result["geberit_loader_version"] = await _version(DpId.DP_GEBERIT_LOADER_VERSION, 2)
        result["wireless_stack_version"] = await _version(DpId.DP_WIRELESS_STACK_VERSION, 3)

        # Statistics counters — instances: 2=UseWithFlush, 31-36=AquaClean-specific
        _STAT_INSTANCES: dict[int, str] = {
            2:  "use_with_flush",
            31: "aquaclean_usages",
            32: "aquaclean_anal_showers",
            33: "aquaclean_lady_showers",
            34: "aquaclean_dryings",
            35: "aquaclean_descalings",
            36: "aquaclean_spray_arm_cleanings",
        }
        for dp_id, key in [
            (DpId.DP_STATISTIC_COUNTER_SINCE_POWER_UP, "stats_since_power_up"),
            (DpId.DP_STATISTIC_COUNTER_SINCE_RESET,    "stats_since_reset"),
            (DpId.DP_STATISTIC_COUNTER_TOTAL,          "stats_total"),
        ]:
            result[key] = {name: await _u32i(dp_id, inst) for inst, name in _STAT_INSTANCES.items()}

        return result

    async def write_dp_async(self, dp_id: int, value: int) -> None:
        """Write a value to a DpId.
        Enum/boolean DpIds (values 0-255) require 1 byte; uint32 DpIds (e.g. Unix
        timestamps for DP_SET_RTC_TIME) require 4 bytes little-endian.
        """
        data = struct.pack('<I', value) if value > 255 else bytes([value & 0xFF])
        await self._ble20.write(dp_id, data)

    # ── Not implemented on Alba — raise so callers fall back gracefully ───────

    async def get_filter_status_async(self):
        raise BLEPeripheralTimeoutError("GetFilterStatus not supported on Alba")

    async def get_statistics_descale_async(self):
        raise BLEPeripheralTimeoutError("GetStatisticsDescale not supported on Alba")

    async def SetCommandAsync(self, command):
        raise BLEPeripheralTimeoutError(f"SetCommand (code {command}) not supported on Alba")
