"""Regression tests for the HACS coordinator (requires Home Assistant)."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.config_entries import ConfigEntry, current_entry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import frame
from homeassistant.helpers.update_coordinator import UpdateFailed

from aquaclean_console_app import FirmwareUpdateService
from custom_components.geberit_aquaclean import coordinator as coordinator_module
from custom_components.geberit_aquaclean.const import DOMAIN
from custom_components.geberit_aquaclean.coordinator import (
    _get_proxy_lock,
    AquaCleanCoordinator,
)


@pytest.fixture
async def coordinator(tmp_path, monkeypatch):
    entry = ConfigEntry(
        domain=DOMAIN,
        title="AquaClean",
        version=1,
        minor_version=1,
        source="user",
        data={
            "device_id": "00:00:00:00:00:01",
            "device_type": "mera_comfort",
            "esphome_host": "proxy.test",
        },
        options={},
        discovery_keys={},
        subentries_data=[],
        unique_id=None,
    )
    # The integration is imported directly here, outside HA's component loader.
    monkeypatch.setattr(frame, "report_usage", Mock())
    token = current_entry.set(entry)
    try:
        coordinator = AquaCleanCoordinator(HomeAssistant(str(tmp_path)), entry)
    finally:
        current_entry.reset(token)
    connector = Mock(
        is_variant_a=False,
        esphome_proxy_name="Proxy",
        device_name="Mera Comfort",
        esphome_wifi_rssi=None,
        esphome_free_heap=None,
        esphome_max_free_block=None,
        ble_dis_info=None,
        rssi=None,
    )
    connector.disconnect_ble_only = AsyncMock()
    client = Mock()
    client.connect_ble_only = AsyncMock()
    client.reset_filter_counter = AsyncMock()
    client.toggle_lid_position = AsyncMock()
    client.base_client = Mock(
        get_device_identification_async=AsyncMock(return_value=SimpleNamespace(
            sap_number="SAP", serial_number="serial", production_date="date",
            description="AquaClean Mera Comfort",
        )),
        get_device_initial_operation_date=AsyncMock(return_value="initial date"),
        get_system_parameter_list_async=AsyncMock(
            return_value=SimpleNamespace(data_array=[0] * 10),
        ),
        get_statistics_descale_async=AsyncMock(return_value=SimpleNamespace(
            days_until_next_descale=35, days_until_shower_restricted=40,
            shower_cycles_until_confirmation=15, number_of_descale_cycles=2,
            date_time_at_last_descale=0, unposted_shower_cycles=3,
        )),
        get_soc_application_versions_async=AsyncMock(return_value={}),
        get_firmware_version_list_async=AsyncMock(return_value={"main": "RS30.0 TS206"}),
        get_filter_status_async=AsyncMock(return_value={"days_until_filter_change": 22}),
        get_stored_profile_settings_async=AsyncMock(return_value={0: 2}),
        get_stored_common_settings_async=AsyncMock(return_value={0: 4}),
    )
    monkeypatch.setattr(coordinator, "_get_esphome_connector", lambda: connector)
    monkeypatch.setattr(coordinator, "_ensure_esphome_client", lambda _: client)
    monkeypatch.setattr(
        FirmwareUpdateService,
        "check_firmware_update",
        AsyncMock(side_effect=lambda version: {"device_version": version}),
    )
    yield coordinator, connector, client


async def test_mera_live_reads_and_diagnostics_cadence(coordinator, monkeypatch):
    now = Mock(return_value=1000.0)
    monkeypatch.setattr(coordinator_module, "time", SimpleNamespace(
        monotonic=now, perf_counter=time.perf_counter,
    ))
    poller, _, client = coordinator
    base = client.base_client
    initial = await poller._async_update_data()
    base.get_system_parameter_list_async.return_value.data_array[0] = 1
    base.get_filter_status_async.return_value = {"days_until_filter_change": 21}

    for elapsed in (30, 180, 299):
        now.return_value = 1000.0 + elapsed
        warm = await poller._async_update_data()
        assert warm.keys() == initial.keys()
        assert warm["is_user_sitting"] is True
        assert warm["filter_days_remaining"] == 22
        assert warm["ps_odour_extraction"] == 2

    assert base.get_system_parameter_list_async.await_count == 4
    base.get_device_identification_async.assert_awaited_once()
    base.get_filter_status_async.assert_awaited_once()
    now.return_value = 1300.0
    slow = await poller._async_update_data()
    assert slow["filter_days_remaining"] == 21
    assert base.get_filter_status_async.await_count == 2
    FirmwareUpdateService.check_firmware_update.assert_awaited_once()


async def test_failed_slow_poll_retries_without_replacing_diagnostics(coordinator):
    poller, connector, client = coordinator
    base = client.base_client
    await poller._async_update_data()
    poller._mera_diagnostics_due = 0.0
    base.get_filter_status_async.side_effect = TimeoutError
    with pytest.raises(UpdateFailed):
        await poller._async_update_data()
    assert poller._mera_diagnostics["filter_days_remaining"] == 22
    assert poller._mera_diagnostics_due == 0.0
    assert connector.disconnect_ble_only.await_count == 2

    base.get_filter_status_async.side_effect = None
    base.get_filter_status_async.return_value = {"days_until_filter_change": 21}
    assert (await poller._async_update_data())["filter_days_remaining"] == 21


async def test_filter_reset_refreshes_diagnostics_on_next_poll(coordinator):
    poller, _, client = coordinator
    await poller._async_update_data()
    client.base_client.get_filter_status_async.return_value = {"days_until_filter_change": 180}

    await poller.async_execute_command("reset_filter_counter")
    client.reset_filter_counter.assert_awaited_once()
    assert (await poller._async_update_data())["filter_days_remaining"] == 180


async def test_firmware_network_wait_releases_both_locks_and_ble(
    coordinator, monkeypatch,
):
    poller, connector, client = coordinator
    checking = asyncio.Event()
    release_check = asyncio.Event()

    async def check_firmware(version):
        checking.set()
        await release_check.wait()
        return {"device_version": version, "cloud_version": "new", "update_available": True}

    monkeypatch.setattr(FirmwareUpdateService, "check_firmware_update", check_firmware)
    pending = asyncio.create_task(poller._async_update_data())
    try:
        await asyncio.wait_for(checking.wait(), timeout=1)
        connector.disconnect_ble_only.assert_awaited_once()
        assert not poller._ble_lock.locked()
        assert not _get_proxy_lock("proxy.test").locked()
        await asyncio.wait_for(poller.async_execute_command("toggle_lid"), timeout=1)
        client.toggle_lid_position.assert_awaited_once()
    finally:
        release_check.set()
        result = await pending

    assert result["firmware_update_available"] is True
    assert result["cloud_firmware_version"] == "new"
