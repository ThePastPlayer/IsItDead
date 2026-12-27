"""Regression scenarios using HA's real state machine and entity registry."""
import importlib.util
import sys
from pathlib import Path
from datetime import datetime, timezone, timedelta

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components"))

from is_it_dead.health import assess, deadline, number, timestamp
from is_it_dead import IsItDeadManager
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, device_registry as dr
from unittest.mock import AsyncMock, Mock

NOW = datetime(2026, 9, 27, tzinfo=timezone.utc).timestamp()


def row(**changes):
    return {
        "entity_id": "sensor.temperature", "physical": True, "valid": True,
        "unavailable": False, "last": NOW - 60, "timeout": 3600, **changes,
    }


def test_unavailable_never_counts_as_recent_activity():
    r = assess([row(valid=False, unavailable=True, last=NOW)], NOW, NOW - 1000, 1, True)
    assert r["health_status"] == "dead"
    assert r["active_entities"] == []


def test_startup_grace_and_confirmation():
    rows = [row(valid=False, unavailable=True)]
    assert assess(rows, NOW, NOW - 10, 1, True)["health_status"] == "learning"
    assert assess(rows, NOW, NOW - 1000, 1)["health_status"] == "suspected"


def test_quiet_door_has_no_inferred_deadline():
    assert assess([row(last=NOW - 999999, timeout=None)], NOW, NOW-1000, 1, True)["health_status"] == "learning"


def test_metadata_cannot_keep_physical_device_alive():
    r = assess([row(last=NOW-10000), row(physical=False)], NOW, NOW-1000, 1, True)
    assert r["health_status"] == "dead"


def test_healthy_sibling_prevents_dead_device():
    r = assess([row(last=NOW-10000), row()], NOW, NOW-1000, 1, True)
    assert r["health_status"] == "alive"


def test_connection_reports_are_distinct_from_silence():
    link = row(entity_id="binary_sensor.online", connectivity=True, state="off")
    result = assess([link], NOW, NOW-1000, 1)
    assert (result["health_status"], result["reason"]) == ("suspected", "connection_offline")
    assert result["active_entities"] == []
    assert assess([link], NOW, NOW-1000, 1, True)["health_status"] == "dead"
    assert assess([link], NOW, NOW, 1, True)["health_status"] == "learning"
    assert assess([dict(link, valid=False)], NOW, NOW-1000, 1, True)["health_status"] == "learning"


def test_an_offline_link_with_fresh_measurements_does_not_confirm_failure():
    link = row(entity_id="binary_sensor.online", connectivity=True, state="off")
    result = assess([link, row()], NOW, NOW-1000, 1, True)
    assert result["health_status"] == "suspected"
    assert result["reason"] == "conflicting_reports"
    assert result["candidate"] is None
    assert result["active_entities"] == ["sensor.temperature"]
    second = dict(link, entity_id="binary_sensor.wifi", state="on")
    assert assess([link, second], NOW, NOW-1000, 1, True)["health_status"] == "alive"


def test_manual_timeout_is_not_multiplied_or_clipped():
    assert deadline({}, .5, 1, 168, 3, 7, NOW) == 1800


def test_learning_is_per_entity_and_uses_upper_tail():
    info = {"intervals": [100]*48 + [3600]*2, "learning_started": NOW-8*86400}
    assert deadline(info, None, 1, 168, 3, 7, NOW) == 3600
    info["learning_started"] = NOW-86400
    assert deadline(info, None, 1, 168, 3, 7, NOW) is None


def test_known_slow_reports_are_not_clipped_to_false_deadline():
    info = {"intervals": [10*86400]*10, "learning_started": NOW-100*86400}
    assert deadline(info, None, 1, 168, 3, 7, NOW) >= 15*86400


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", None, "unknown"])
def test_invalid_numbers(value):
    assert number(value) is None


def test_timestamps_reject_future_naive_and_accept_milliseconds():
    assert timestamp(NOW+100, NOW) is None
    assert timestamp("2026-09-26T12:00:00", NOW) is None
    assert timestamp((NOW-10)*1000, NOW) == NOW-10


@pytest.fixture
async def manager(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = Mock(options={}, data={}, entry_id="test")
    manager = IsItDeadManager(hass, entry)
    manager.learned_data = {"entities": {}}
    hass.config_entries = Mock(async_wait_initialized=AsyncMock())
    hass.config_entries.async_get_entry.return_value = Mock(disabled_by=None, domain="test", entry_id="test", title="Test", pref_disable_new_entities=False)
    hass.data[dr.DATA_REGISTRY] = dr.DeviceRegistry(hass)
    await dr.async_get(hass).async_load()
    await er.async_get(hass).async_load()
    yield manager
    if manager._unsub_state_change:
        manager._unsub_state_change()
    await hass.async_stop(force=True)


def add_device(manager, suffix="one"):
    hass = manager.hass
    device = dr.async_get(hass).async_get_or_create(config_entry_id="test", identifiers={("test", suffix)})
    registry = er.async_get(hass)
    battery = registry.async_get_or_create("sensor", "test", "bat-"+suffix, device_id=device.id, original_device_class="battery")
    temp = registry.async_get_or_create("sensor", "test", "temp-"+suffix, device_id=device.id, original_device_class="temperature")
    hass.states.async_set(battery.entity_id, "15", {"device_class": "battery", "unit_of_measurement": "%"})
    hass.states.async_set(temp.entity_id, "20", {"device_class": "temperature"})
    return device, battery, temp


@pytest.mark.asyncio
async def test_replacement_dates_are_not_heartbeats(manager):
    device, _, temp = add_device(manager)
    manager.hass.states.async_set(temp.entity_id, "2030-11-06", {"device_class": "date"})
    manager.custom_timeouts[temp.entity_id] = 1
    manager.learned_data["entities"][temp.entity_id] = {"last_report_ts": NOW-86400}
    manager._rebuild_device_map()
    rows = manager._evidence(device.id)
    assert not next(r for r in rows if r["entity_id"] == temp.entity_id)["physical"]
    assert assess(rows, NOW, NOW-1000, 1, True)["candidate"] is None


@pytest.mark.asyncio
async def test_dynamic_discovery_unchanged_reports_and_low_battery(manager):
    device, battery, temp = add_device(manager)
    manager._rebuild_device_map()
    manager._refresh_tracking()
    manager.hass.states.async_set(temp.entity_id, "20", {"device_class": "temperature"})
    assert "last_report_ts" in manager.learned_data["entities"][temp.entity_id]
    assert manager.battery_warning(device.id)
    other, _, new_temp = add_device(manager, "two")
    manager._rebuild_device_map()
    manager._refresh_tracking()
    manager.hass.states.async_set(new_temp.entity_id, "20", {"device_class": "temperature"})
    assert new_temp.entity_id in manager.learned_data["entities"]
    manager.hass.states.async_remove(new_temp.entity_id)
    manager._rebuild_device_map()
    assert new_temp.entity_id in manager.get_entities_for_device(other.id)


@pytest.mark.asyncio
async def test_unavailable_does_not_overwrite_last_good_report(manager):
    device, _, temp = add_device(manager)
    manager._rebuild_device_map(); manager._refresh_tracking()
    manager.hass.states.async_set(temp.entity_id, "21")
    previous = manager.learned_data["entities"][temp.entity_id]["last_report_ts"]
    manager.hass.states.async_set(temp.entity_id, "unavailable")
    assert manager.learned_data["entities"][temp.entity_id]["last_report_ts"] == previous


@pytest.mark.asyncio
@pytest.mark.parametrize("value, attrs", [
    (None, {}),
    ("unknown", {}),
    ("21", {"restored": True}),
    ("unavailable", {"restored": True}),
])
async def test_missing_evidence_cannot_confirm_unavailability(manager, value, attrs):
    device, _, temp = add_device(manager)
    manager._startup -= 10000
    states = manager.hass.states
    if value is None:
        states.async_remove(temp.entity_id)
    else:
        states.async_set(temp.entity_id, value, attrs)
    manager._rebuild_device_map()
    manager._refresh_health()
    assert manager.evaluate_device_health(device.id)["candidate"] is None
    manager.zigbee.sources[device.id] = {
        "available": True, "last_seen": datetime.now(timezone.utc).timestamp() - 10,
    }
    manager._pending[device.id] = ("unavailable", manager._startup)
    manager._refresh_health()
    health = manager.evaluate_device_health(device.id)
    assert health["health_status"] == "learning"
    assert health["active_entities"] == []
    assert health["last_activity"] is not None
    assert device.id not in manager._pending


@pytest.mark.asyncio
async def test_explicit_unavailability_requires_continuous_confirmation(manager):
    device, _, temp = add_device(manager)
    manager._startup -= 10000
    manager._rebuild_device_map()
    manager._refresh_tracking()
    states = manager.hass.states
    states.async_set(temp.entity_id, "unavailable")
    manager._refresh_health()
    assert manager.evaluate_device_health(device.id)["candidate"] == "unavailable"
    states.async_set(temp.entity_id, "22")
    manager._refresh_health()
    assert manager.evaluate_device_health(device.id)["health_status"] == "alive"
    assert device.id not in manager._pending
    states.async_set(temp.entity_id, "unavailable")
    manager._refresh_health()
    assert manager.evaluate_device_health(device.id)["health_status"] == "suspected"
    manager._pending[device.id] = ("unavailable", manager._startup)
    manager._refresh_health()
    assert manager.evaluate_device_health(device.id)["health_status"] == "dead"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, hours", [("manual", 0.5), ("learned", 3), ("default", 168)])
async def test_shared_last_seen_uses_established_deadline(manager, mode, hours):
    device, _, temp = add_device(manager)
    other = er.async_get(manager.hass).async_get_or_create("sensor", "test", "humidity", device_id=device.id)
    manager.hass.states.async_set(other.entity_id, "50")
    manager._rebuild_device_map()
    manager._startup -= 10000
    now = datetime.now(timezone.utc).timestamp()
    manager.zigbee.sources[device.id] = {"last_seen": now - 86400}
    if mode == "manual":
        manager.custom_timeouts[temp.entity_id] = hours
    elif mode == "learned":
        manager.learned_data["entities"][temp.entity_id] = {
            "learning_started": now - 8 * 86400, "intervals": [3600] * 8,
        }
    manager._refresh_health()
    health = manager.evaluate_device_health(device.id)
    assert manager.get_timeout_for_device(device.id) == hours * 3600
    if mode == "default":
        assert health["health_status"] == "alive"
        return
    assert health["candidate"] == "heartbeat_overdue"
    assert health["active_entities"] == []
    manager._pending[device.id] = ("heartbeat_overdue", manager._startup)
    manager._refresh_health()
    assert manager.evaluate_device_health(device.id)["health_status"] == "dead"
    manager.zigbee.sources[device.id]["last_seen"] = now
    manager._refresh_health()
    assert manager.evaluate_device_health(device.id)["reason"] == "recent_zigbee_report"


@pytest.mark.asyncio
async def test_independent_report_keeps_sibling_with_expired_timeout_online(manager):
    device, _, temp = add_device(manager)
    other = er.async_get(manager.hass).async_get_or_create("sensor", "test", "humidity", device_id=device.id)
    manager._rebuild_device_map()
    manager._refresh_tracking()
    manager._startup -= 10000
    manager.custom_timeouts[temp.entity_id] = 1
    manager.learned_data["entities"][temp.entity_id] = {"last_report_ts": manager._startup}
    manager.hass.states.async_set(other.entity_id, "50")
    manager._refresh_health()
    health = manager.evaluate_device_health(device.id)
    assert health["health_status"] == "alive"
    assert health["active_entities"] == [other.entity_id]
    assert health["silent_entities"] == [temp.entity_id]


@pytest.mark.asyncio
async def test_battery_only_device_uses_device_class_for_coverage(manager):
    device, battery, temp = add_device(manager)
    manager.excluded_entities = [temp.entity_id]
    manager._rebuild_device_map()
    manager._startup -= 10000
    manager.zigbee.sources[device.id] = {"last_seen": datetime.now(timezone.utc).timestamp() - 10}
    manager._refresh_health()
    assert manager.evaluate_device_health(device.id)["active_entities"] == [battery.entity_id]


@pytest.mark.asyncio
async def test_explicit_last_seen_beats_cached_state_write(manager):
    device, _, temp = add_device(manager)
    manager._rebuild_device_map(); manager._refresh_tracking()
    old = (datetime.now(timezone.utc)-timedelta(days=10)).isoformat()
    manager.hass.states.async_set(temp.entity_id, "20", {"last_seen": old})
    rows = manager._evidence(device.id)
    temp_row = next(r for r in rows if r["entity_id"] == temp.entity_id)
    assert temp_row["source"] == "last_seen"
    assert temp_row["last"] == datetime.fromisoformat(old).timestamp()


@pytest.mark.asyncio
async def test_restored_state_and_voltage_are_not_fresh_battery_evidence(manager):
    device, battery, temp = add_device(manager)
    manager._rebuild_device_map(); manager._refresh_tracking()
    manager.hass.states.async_set(temp.entity_id, "21", {"restored": True})
    assert temp.entity_id not in manager.learned_data["entities"]
    manager.hass.states.async_set(battery.entity_id, "3.0", {"device_class": "battery", "unit_of_measurement": "V"})
    assert manager.get_battery_info_for_device(device.id)[1] is None
    assert not manager.battery_warning(device.id)


@pytest.mark.asyncio
async def test_restored_battery_is_display_only(manager):
    device, battery, temp = add_device(manager)
    manager._rebuild_device_map()
    manager._refresh_tracking()
    attrs = {"device_class": "battery", "unit_of_measurement": "%"}
    manager.hass.states.async_set(battery.entity_id, "10", {**attrs, "restored": True})
    manager.hass.states.async_set(temp.entity_id, "22")
    assert manager.get_battery_info_for_device(device.id) == (battery.entity_id, 10)
    assert not manager.battery_warning(device.id)
    assert device.id not in manager.learned_data.get("battery_tracking", {})
    manager.hass.states.async_set(battery.entity_id, "10", attrs)
    assert manager.battery_warning(device.id)
    assert manager.learned_data["battery_tracking"][device.id]["history"][-1]["val"] == 10


@pytest.mark.asyncio
async def test_restored_low_battery_flag_cannot_raise_alert(manager):
    device, battery, _ = add_device(manager)
    manager.hass.states.async_set(battery.entity_id, "unknown")
    flag = er.async_get(manager.hass).async_get_or_create("binary_sensor", "test", "low", device_id=device.id)
    manager.hass.states.async_set(flag.entity_id, "on", {"device_class": "battery", "restored": True})
    assert not manager.battery_warning(device.id)
    manager.hass.states.async_set(flag.entity_id, "on", {"device_class": "battery"})
    assert manager.battery_warning(device.id)


@pytest.mark.asyncio
async def test_low_signal_requires_persistence_and_fresh_data(manager):
    device, _, _ = add_device(manager)
    ent = er.async_get(manager.hass).async_get_or_create("sensor", "test", "rssi", device_id=device.id)
    manager._rebuild_device_map(); manager._refresh_tracking()
    manager.hass.states.async_set(ent.entity_id, "-95", {"unit_of_measurement": "dBm"})
    assert manager.network_info(device.id)[0]["weak"]
    assert not manager.network_warning(device.id)
    first_report = manager.network_info(device.id)[0]["reported_at"]
    manager._signal_pending[device.id] = (datetime.now(timezone.utc).timestamp()-1000, first_report)
    assert not manager.network_warning(device.id)  # One old sample is not persistence.
    manager.hass.states.async_set(ent.entity_id, "-96", {"unit_of_measurement": "dBm"})
    assert manager.network_warning(device.id)
    manager.hass.states.async_set(ent.entity_id, "-97", {"unit_of_measurement": "dBm", "restored": True})
    assert not manager.network_info(device.id)[0]["fresh"]
    assert not manager.network_warning(device.id)
    manager.hass.states.async_set(ent.entity_id, "-97", {"unit_of_measurement": "dBm"})
    assert manager.network_warning(device.id)
    manager.learned_data["entities"][ent.entity_id]["last_report_ts"] = "2020-01-01T00:00:00+00:00"
    assert not manager.network_info(device.id)[0]["weak"]


@pytest.mark.asyncio
async def test_low_battery_aggregate_and_snooze(manager):
    from is_it_dead.binary_sensor import IsItDeadAlert, IsItDeadDeviceSensor
    device, _, _ = add_device(manager)
    manager._rebuild_device_map(); manager._refresh_health()
    aggregate = IsItDeadAlert(manager)
    sensor = IsItDeadDeviceSensor(manager, device.id)
    from homeassistant.helpers import area_registry as ar
    await ar.async_get(manager.hass).async_load()
    area = ar.async_get(manager.hass).async_create("Living room")
    dr.async_get(manager.hass).async_update_device(device.id, area_id=area.id)
    assert manager.get_monitored_devices()[device.id]["area_name"] == "Living room"
    assert aggregate.is_on and sensor.is_on
    assert aggregate.extra_state_attributes["alert_device_ids"] == [device.id]
    until = (datetime.now(timezone.utc)+timedelta(days=1)).isoformat()
    first, second = manager.get_entities_for_device(device.id)
    manager.learned_data["snoozed"] = {first: until}
    assert sensor.extra_state_attributes["snooze_until"] is None
    assert sensor.is_on and aggregate.is_on
    manager.learned_data["snoozed"][second] = (datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()
    assert sensor.extra_state_attributes["snooze_until"] == manager.learned_data["snoozed"][second]
    assert not aggregate.is_on and not sensor.is_on


@pytest.mark.asyncio
async def test_removal_clears_only_the_retired_monitor_and_alert(manager):
    from homeassistant.helpers import area_registry as ar
    from is_it_dead.binary_sensor import async_setup_entry

    hass = manager.hass
    await ar.async_get(hass).async_load()
    retired, battery, temp = add_device(manager)
    other, other_battery, _ = add_device(manager, "two")
    hass.states.async_set(other_battery.entity_id, "95", {"device_class": "battery"})
    manager._rebuild_device_map()
    manager._refresh_health()
    manager._refresh_tracking()
    manager._pending[retired.id] = ("unavailable", NOW)
    manager._signal_pending[retired.id] = (NOW, NOW)
    hass.data["is_it_dead"] = {"test": manager}
    entities = []
    await async_setup_entry(hass, manager.config_entry, entities.extend)
    alert = entities[0]
    alert.async_write_ha_state = Mock()
    assert alert.extra_state_attributes["alert_device_ids"] == [retired.id]
    registry = er.async_get(hass)
    monitors = {
        device.id: registry.async_get_or_create(
            "binary_sensor", "is_it_dead", f"is_it_dead_device_{device.id}",
            config_entry=manager.config_entry,
        ).entity_id
        for device in [retired, other]
    }

    dr.async_get(hass).async_remove_device(retired.id)
    await hass.async_block_till_done()
    assert not alert.is_on
    assert not alert.extra_state_attributes["alert_device_ids"]
    assert registry.async_get(monitors[retired.id]) is None
    assert registry.async_get(monitors[other.id]) is not None
    assert set(manager.get_monitored_devices()) == {other.id}
    assert not {battery.entity_id, temp.entity_id} & manager._tracked_ids
    assert other_battery.entity_id in manager._tracked_ids
    assert retired.id not in manager._pending
    assert retired.id not in manager._signal_pending
    assert retired.id not in manager._health_cache
    alert.async_write_ha_state.assert_called()


def test_supported_core_setup_apis():
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.components.panel_custom import async_register_panel
    import inspect
    assert hasattr(ConfigEntry, "add_update_listener")
    assert inspect.iscoroutinefunction(async_register_panel)


@pytest.mark.asyncio
async def test_native_offline_overrides_cached_values_and_bridge_fault_is_separate(manager):
    import time
    device, _, temp = add_device(manager)
    manager._rebuild_device_map()
    manager._startup = time.time()-10000
    manager.zigbee.sources[device.id] = {"backend":"zigbee2mqtt", "base":"z", "available":False, "last_seen":time.time()-100}
    manager.zigbee._bridge["z"] = "online"
    manager._refresh_health()
    assert manager.evaluate_device_health(device.id)["candidate"] == "unavailable"
    manager._pending[device.id] = ("unavailable", time.time()-10000)
    manager._refresh_health()
    assert manager.evaluate_device_health(device.id)["health_status"] == "dead"
    manager.zigbee._bridge["z"] = "offline"
    manager._refresh_health()
    assert manager.evaluate_device_health(device.id)["reason"] == "zigbee_bridge_offline"
    assert manager.evaluate_device_health(device.id)["health_status"] == "suspected"


@pytest.mark.asyncio
async def test_mqtt_republish_is_not_a_new_radio_packet(manager):
    import time
    device, _, _ = add_device(manager)
    z = manager.zigbee
    z.receive(device.id, "report", '{"temperature":20}', False)
    assert "last_seen" not in z.snapshot(device.id)
    old = time.time()-10000
    import json
    z.receive(device.id, "report", json.dumps({"last_seen":old}), True)
    z.receive(device.id, "report", json.dumps({"last_seen":old-50}), False)
    assert z.snapshot(device.id)["last_seen"] == old


@pytest.mark.asyncio
async def test_probe_without_supported_read_never_marks_device_dead(manager):
    device, _, _ = add_device(manager)
    manager._rebuild_device_map()
    manager.zigbee.sources[device.id] = {"backend":"zigbee2mqtt", "topic":"z/sensor", "base":"z"}
    assert (await manager.zigbee.probe(device.id))["status"] == "no_supported_read"
    assert (await manager.zigbee.probe(device.id))["status"] == "cooldown"
    assert "available" not in manager.zigbee.sources[device.id]


def test_discovery_topics_do_not_assume_default_base():
    from is_it_dead.zigbee import discover_topics
    info = {"entities":[{"discovery_data":{"payload":{"origin":{"name":"Zigbee2MQTT"}, "state_topic":"house/zigbee/door", "availability":[{"topic":"house/zigbee/bridge/state"}]}}}]}
    assert discover_topics(info) == ("house/zigbee/door", "house/zigbee")
    assert discover_topics({"entities":[]}) is None
