"""Integration tests for the glue against Home Keeper's real test fake.

These exercise the full contract — event in → Home Keeper service call → task state
— using ``home_keeper.testing.async_setup_fake_home_keeper`` (the real model/event
code), plus a stub ``battery_notes.set_battery_replaced`` service to observe two-way
sync. They need a real HA test environment (pytest-homeassistant-custom-component).
"""

from __future__ import annotations

import asyncio

import pytest
import voluptuous as vol

# A plain import, never a skip. Home Keeper's fake imports Home Assistant, and a
# Python too old for the Home Assistant the fake needs makes pip resolve an older
# Home Assistant that raises ImportError here. A skip made that look like a
# deliberate exclusion, and this lane reported green while it ran nothing.
from home_keeper import SET_TASK_CONSUMABLE_SCHEMA
from home_keeper import const as hk_const
from home_keeper import recurrence as hk_recurrence
from home_keeper.testing import async_setup_fake_home_keeper as _setup_plain_fake
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant, SupportsResponse
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.home_keeper_battery_notes.const import (
    BN_DOMAIN,
    BN_EVENT_INCREASED,
    BN_EVENT_NOT_REPORTED,
    BN_EVENT_REPLACED,
    BN_EVENT_THRESHOLD,
    BN_FIELD_DAYS_LAST_REPORTED,
    BN_SERVICE_CHECK_LAST_REPORTED,
    BN_SERVICE_SET_REPLACED,
    DOMAIN,
    HK_DOMAIN,
    OPT_CHARGE_NAME_TEMPLATE,
    OPT_CLEAR_ON_RECOVERY,
    OPT_NOT_REPORTED_DAYS,
    OPT_RECHARGEABLE_MODE,
    OPT_SKIP_RECHARGEABLE,
    OPT_STOCK_APPLIANCE_NAME,
    OPT_STOCK_ENABLED,
    OPT_TREAT_NOT_REPORTED,
)

DEVICE = "dev_front_door"

# Home Keeper 0.35.0 and later keeps the links of a task in a ``source["parts"]``
# list. An older one keeps 1 link in ``source["part"]``. This file runs against both
# (``HK_REF`` in ci/test-integration.sh).
HK_HAS_LINK_LIST = hasattr(hk_const, "TASK_SOURCE_PARTS")


def _links(task: dict) -> list[dict]:
    """The consumable links of *task*, in the shape this Home Keeper stores."""
    source = task.get("source") or {}
    if HK_HAS_LINK_LIST:
        assert "part" not in source
        return source.get("parts", [])
    assert "parts" not in source
    return [source["part"]] if "part" in source else []


async def async_setup_fake_home_keeper(hass: HomeAssistant):
    """Home Keeper's fake, plus 2 things the real Home Keeper has and it does not.

    The real Home Keeper has ``skip_task``. It sends the task to its next occurrence
    (a triggered task goes dormant), keeps the task's ``completions`` as they are, and
    draws nothing off a part. This stand-in does the same with the real
    ``recurrence.skip_occurrence``, so the glue is tested against that behaviour.

    The fake accepts each field on each service. ``set_task_consumable`` gets the real
    schema here, because an older Home Keeper refuses the ``parts`` field. Each
    accepted call is recorded in ``hk.link_calls``.
    """
    hk = await _setup_plain_fake(hass)
    hk.link_calls = []

    async def _set_task_consumable(call) -> None:
        hk.link_calls.append(dict(call.data))
        await hk._set_task_consumable(call)

    hass.services.async_register(
        HK_DOMAIN,
        "set_task_consumable",
        _set_task_consumable,
        SET_TASK_CONSUMABLE_SCHEMA,
    )

    async def _skip_task(call) -> None:
        task = hk.tasks[call.data["task_id"]]
        hk.tasks[task["id"]] = hk_recurrence.skip_occurrence(
            dict(task), now=dt_util.now()
        )

    hass.services.async_register(HK_DOMAIN, "skip_task", _skip_task)
    return hk


# What a stock pass reads for the device that ``_fire_typed_low`` reports.
FRONT_DOOR_SNAPSHOT = {
    DEVICE: {
        "name": "Front door sensor",
        "battery_type": "AAA",
        "battery_quantity": 2,
        "rechargeable": False,
    }
}


async def _setup_glue(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _stub_set_replaced(hass: HomeAssistant) -> list[dict]:
    """Register a stub Battery Notes set_battery_replaced and capture its calls."""
    calls: list[dict] = []

    async def _handler(call):
        calls.append(dict(call.data))

    hass.services.async_register(BN_DOMAIN, BN_SERVICE_SET_REPLACED, _handler)
    return calls


async def _fire_threshold(hass: HomeAssistant, *, low: bool) -> None:
    hass.bus.async_fire(
        BN_EVENT_THRESHOLD,
        {"device_id": DEVICE, "device_name": "Front door sensor", "battery_low": low},
    )
    await hass.async_block_till_done()


def _make_bn_low_sensor(hass: HomeAssistant, *, unique: str, state: str) -> str:
    """Register a Battery Notes battery-low binary sensor in *state*; return device_id."""
    bn_entry = MockConfigEntry(domain=BN_DOMAIN, data={})
    bn_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=bn_entry.entry_id,
        identifiers={(BN_DOMAIN, unique)},
        name=f"{unique} sensor",
    )
    ent = er.async_get(hass).async_get_or_create(
        "binary_sensor", BN_DOMAIN, f"{unique}_low",
        device_id=device.id, original_device_class="battery",
    )
    hass.states.async_set(ent.entity_id, state)
    return device.id


async def test_low_creates_armed_task(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    await _fire_threshold(hass, low=True)

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task is not None
    assert task["recurrence_type"] == "triggered"
    assert task["next_due"]  # armed / due-now


async def test_low_with_battery_type_sets_task_chip(hass: HomeAssistant) -> None:
    # With stock off the task has no part link, so it carries our own chip.
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={OPT_STOCK_ENABLED: False})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.bus.async_fire(
        BN_EVENT_THRESHOLD,
        {
            "device_id": DEVICE,
            "device_name": "Motion sensor",
            "battery_low": True,
            "battery_type": "AAA",
            "battery_quantity": 2,
        },
    )
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task is not None
    assert task.get("task_chips") == [{"label": "2× AAA", "icon": "mdi:battery"}]


async def test_low_without_battery_type_has_no_chip(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    await _fire_threshold(hass, low=True)  # no battery_type in event

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task is not None
    assert task.get("task_chips") == []


async def test_replaced_clears_to_dormant(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    await _fire_threshold(hass, low=True)

    hass.bus.async_fire(BN_EVENT_REPLACED, {"device_id": DEVICE})
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task is not None
    assert task["next_due"] is None        # dormant
    assert len(task["completions"]) == 1   # the replacement is recorded


async def test_low_again_rearms_same_task_keeping_history(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    await _fire_threshold(hass, low=True)
    hass.bus.async_fire(BN_EVENT_REPLACED, {"device_id": DEVICE})
    await hass.async_block_till_done()
    first_id = hk.get_task_by_source(DOMAIN, device_id=DEVICE)["id"]

    await _fire_threshold(hass, low=True)  # low again

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task["id"] == first_id          # same task, not a duplicate
    assert task["next_due"]                # re-armed
    assert len(task["completions"]) == 1   # prior replacement preserved


async def test_recovery_clears_when_enabled(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    await _fire_threshold(hass, low=True)

    await _fire_threshold(hass, low=False)  # level recovered on its own

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task["next_due"] is None


async def test_two_way_completion_pushes_set_replaced_without_looping(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    calls = _stub_set_replaced(hass)
    await _setup_glue(hass)
    await _fire_threshold(hass, low=True)
    task_id = hk.get_task_by_source(DOMAIN, device_id=DEVICE)["id"]

    # User checks the task off in Home Keeper (origin=None).
    hk.fire_user_completion(task_id)
    await hass.async_block_till_done()

    # We mirrored it to Battery Notes exactly once (no loop) and didn't re-complete.
    assert calls == [{"device_id": DEVICE}]
    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert len(task["completions"]) == 1  # only the user's completion, no echo


async def test_duplicate_low_events_do_not_create_duplicate_tasks(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    await _fire_threshold(hass, low=True)
    await _fire_threshold(hass, low=True)  # Battery Notes re-fires

    ours = [t for t in hk.tasks.values() if (t.get("source") or {}).get(DOMAIN)]
    assert len(ours) == 1


async def test_no_home_keeper_is_a_safe_noop(hass: HomeAssistant) -> None:
    # Home Keeper absent (no fake): setup + events must not raise.
    await async_setup_component(hass, "homeassistant", {})
    await _setup_glue(hass)
    await _fire_threshold(hass, low=True)  # no service to call → guarded no-op


async def test_concurrent_low_events_do_not_duplicate(hass: HomeAssistant) -> None:
    # Two low events fired back-to-back WITHOUT blocking between them: the lock must
    # serialize the list→create span so they don't both create a task. (Distinct from
    # test_duplicate_low_events_*, which blocks between events.)
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    payload = {"device_id": DEVICE, "device_name": "Front door", "battery_low": True}
    hass.bus.async_fire(BN_EVENT_THRESHOLD, dict(payload))
    hass.bus.async_fire(BN_EVENT_THRESHOLD, dict(payload))
    await hass.async_block_till_done()

    ours = [t for t in hk.tasks.values() if (t.get("source") or {}).get(DOMAIN)]
    assert len(ours) == 1


async def test_reconcile_skips_clear_when_recovery_disabled(hass: HomeAssistant) -> None:
    # With clear_on_recovery off, a startup reconcile must NOT clear an armed task even
    # for a device whose battery affirmatively recovered (low sensor reads "off").
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_CLEAR_ON_RECOVERY: False}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    device_id = _make_bn_low_sensor(hass, unique="recovered", state="off")
    hass.bus.async_fire(
        BN_EVENT_THRESHOLD,
        {"device_id": device_id, "device_name": "x", "battery_low": True},
    )
    await hass.async_block_till_done()
    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"]  # armed

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"]  # still armed


async def test_reconcile_clears_on_affirmative_recovery(hass: HomeAssistant) -> None:
    # A device whose low sensor reads "off" (reporting, not low) clears the armed task.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    device_id = _make_bn_low_sensor(hass, unique="backok", state="off")
    hass.bus.async_fire(
        BN_EVENT_THRESHOLD,
        {"device_id": device_id, "device_name": "x", "battery_low": True},
    )
    await hass.async_block_till_done()
    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"]  # armed

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"] is None  # cleared


async def test_reconcile_keeps_armed_task_for_silent_device(hass: HomeAssistant) -> None:
    # A device that's gone dark (low sensor "unknown", neither low nor recovered) must
    # keep its armed task — clearing it would record a phantom replacement.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    device_id = _make_bn_low_sensor(hass, unique="dead", state="unknown")
    hass.bus.async_fire(
        BN_EVENT_THRESHOLD,
        {"device_id": device_id, "device_name": "x", "battery_low": True},
    )
    await hass.async_block_till_done()
    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"]  # armed

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"]  # still armed


async def test_reconcile_reads_battery_attributes_into_notes(hass: HomeAssistant) -> None:
    # A reconcile-created task should pick up battery_type/quantity from the Battery
    # Notes low sensor's attributes, matching a live-event-created task's notes.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)

    bn_entry = MockConfigEntry(domain=BN_DOMAIN, data={})
    bn_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=bn_entry.entry_id,
        identifiers={(BN_DOMAIN, "remote1")},
        name="Hall remote",
    )
    ent = er.async_get(hass).async_get_or_create(
        "binary_sensor", BN_DOMAIN, "remote1_low",
        device_id=device.id, original_device_class="battery",
    )
    hass.states.async_set(
        ent.entity_id, "on", {"battery_type": "CR2032", "battery_quantity": 1}
    )

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=device.id)
    assert task is not None and task["next_due"]  # created + armed
    assert "CR2032" in task["notes"]
    # The task is linked to the CR2032 part, so Home Keeper's part chip shows the
    # type and ours is cleared.
    assert [link["quantity"] for link in _links(task)] == [1]
    assert task.get("task_chips") == []


async def test_rechargeable_low_creates_no_task(hass: HomeAssistant) -> None:
    # Default (skip on): a rechargeable going low means "charge it", not "replace it",
    # so no replace-battery task is created.
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    hass.bus.async_fire(
        BN_EVENT_THRESHOLD,
        {
            "device_id": DEVICE,
            "device_name": "Fold7",
            "battery_low": True,
            "battery_type": "Rechargeable",
        },
    )
    await hass.async_block_till_done()

    assert hk.get_task_by_source(DOMAIN, device_id=DEVICE) is None


async def test_rechargeable_low_creates_a_charge_task(hass: HomeAssistant) -> None:
    # "charge": a rechargeable going low is a charge chore, with its own wording,
    # chip icon and completion prompt.
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_RECHARGEABLE_MODE: "charge"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.bus.async_fire(
        BN_EVENT_THRESHOLD,
        {
            "device_id": DEVICE,
            "device_name": "Bedroom valve",
            "battery_low": True,
            "battery_type": "Rechargeable",
            "battery_quantity": 1,
        },
    )
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task is not None and task["next_due"]  # created + armed
    assert task["name"] == "Charge battery: Bedroom valve"
    assert task["source"][DOMAIN]["kind"] == "charge"
    assert task["task_chips"] == [
        {"label": "1× Rechargeable", "icon": "mdi:battery-charging"}
    ]
    assert task["managed_by"]["completion_prompt"] == "Mark battery as charged?"


async def test_rechargeable_low_creates_replace_task_in_replace_mode(
    hass: HomeAssistant,
) -> None:
    # Opt-out: a user who tracks rechargeable replacements by hand still gets one.
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_RECHARGEABLE_MODE: "replace"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.bus.async_fire(
        BN_EVENT_THRESHOLD,
        {
            "device_id": DEVICE,
            "device_name": "Fold7",
            "battery_low": True,
            "battery_type": "Rechargeable",
        },
    )
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task is not None
    assert task["name"] == "Replace battery: Fold7"


async def test_legacy_skip_rechargeable_off_now_means_charge(
    hass: HomeAssistant,
) -> None:
    # An entry saved before rechargeable_mode existed carries only the old boolean.
    # Off meant "a low rechargeable is a task" — which is a charge task now.
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_SKIP_RECHARGEABLE: False}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.bus.async_fire(
        BN_EVENT_THRESHOLD,
        {
            "device_id": DEVICE,
            "device_name": "Bedroom valve",
            "battery_low": True,
            "battery_type": "Rechargeable",
        },
    )
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task is not None
    assert task["name"] == "Charge battery: Bedroom valve"


async def test_charge_completion_is_not_mirrored_to_battery_notes(
    hass: HomeAssistant,
) -> None:
    # Charging isn't replacing. Mirroring it would stamp a replacement date on the
    # device that never happened, falsifying Battery Notes' own history.
    hk = await async_setup_fake_home_keeper(hass)
    calls = _stub_set_replaced(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_RECHARGEABLE_MODE: "charge"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.bus.async_fire(
        BN_EVENT_THRESHOLD,
        {
            "device_id": DEVICE,
            "device_name": "Bedroom valve",
            "battery_low": True,
            "battery_type": "Rechargeable",
        },
    )
    await hass.async_block_till_done()
    task_id = hk.get_task_by_source(DOMAIN, device_id=DEVICE)["id"]

    hk.fire_user_completion(task_id)  # user checks the charge task off
    await hass.async_block_till_done()

    assert calls == []
    # Home Keeper still recorded it: the charge log is the point of the cycle.
    assert len(hk.get_task_by_source(DOMAIN, device_id=DEVICE)["completions"]) == 1


async def test_reconcile_converts_a_legacy_replace_task_to_a_charge_task(
    hass: HomeAssistant,
) -> None:
    # Switching to "charge" with the rechargeable currently low converts its task.
    # The name is locked and Home Keeper strips locked fields from update_task, so the
    # conversion is a delete + create — the old id is gone, the new task is armed.
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_RECHARGEABLE_MODE: "charge"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    bn_entry = MockConfigEntry(domain=BN_DOMAIN, data={})
    bn_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=bn_entry.entry_id,
        identifiers={(BN_DOMAIN, "valve")},
        name="Bedroom valve",
    )
    ent = er.async_get(hass).async_get_or_create(
        "binary_sensor", BN_DOMAIN, "valve_low",
        device_id=device.id, original_device_class="battery",
    )
    hass.states.async_set(
        ent.entity_id, "on", {"battery_type": "Rechargeable", "battery_quantity": 1}
    )
    hk.tasks["t_valve"] = {
        "id": "t_valve",
        "name": "Replace battery: Bedroom valve",
        "recurrence_type": "triggered",
        "next_due": None,
        "device_id": device.id,
        "source": {DOMAIN: {"device_id": device.id}},  # no kind — a legacy task
        "completions": [],
    }

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    assert "t_valve" not in hk.tasks
    task = hk.get_task_by_source(DOMAIN, device_id=device.id)
    assert task is not None and task["next_due"]  # recreated, armed
    assert task["name"] == "Charge battery: Bedroom valve"
    assert task["source"][DOMAIN]["kind"] == "charge"
    ours = [t for t in hk.tasks.values() if (t.get("source") or {}).get(DOMAIN)]
    assert len(ours) == 1  # converted, not duplicated


async def test_reconcile_removes_existing_rechargeable_task(hass: HomeAssistant) -> None:
    # An upgrade (or enabling the option) retires a stale replace-battery task for a
    # rechargeable device — even one that has since recovered (sensor "off"), which the
    # recovery path alone would only mark dormant, not remove.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)  # default: skip_rechargeable on

    bn_entry = MockConfigEntry(domain=BN_DOMAIN, data={})
    bn_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=bn_entry.entry_id,
        identifiers={(BN_DOMAIN, "fold7")},
        name="Fold7",
    )
    ent = er.async_get(hass).async_get_or_create(
        "binary_sensor", BN_DOMAIN, "fold7_low",
        device_id=device.id, original_device_class="battery",
    )
    # Recovered (sensor "off") but still carrying the rechargeable battery type.
    hass.states.async_set(
        ent.entity_id, "off", {"battery_type": "Rechargeable", "battery_quantity": 1}
    )
    hk.tasks["t_fold7"] = {
        "id": "t_fold7",
        "name": "Replace battery: Fold7",
        "recurrence_type": "triggered",
        "next_due": None,
        "device_id": device.id,
        "source": {DOMAIN: {"device_id": device.id}},
        "completions": [],
    }

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    assert hk.get_task_by_source(DOMAIN, device_id=device.id) is None


async def test_not_reported_arms_task_when_enabled(hass: HomeAssistant) -> None:
    # A battery that's stopped reporting (suspected dead) arms a task when opted in,
    # with notes that explain why rather than looking like a normal low battery.
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_TREAT_NOT_REPORTED: True}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.bus.async_fire(
        BN_EVENT_NOT_REPORTED,
        {"device_id": DEVICE, "device_name": "Attic sensor", "battery_last_reported_days": 9},
    )
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task is not None and task["next_due"]  # armed
    assert "not reporting for 9 days" in task["notes"]


async def test_not_reported_ignored_when_disabled(hass: HomeAssistant) -> None:
    # Default (opt-in off): a not-reported event must not create any task.
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    hass.bus.async_fire(
        BN_EVENT_NOT_REPORTED,
        {"device_id": DEVICE, "device_name": "Attic sensor", "battery_last_reported_days": 9},
    )
    await hass.async_block_till_done()

    assert hk.get_task_by_source(DOMAIN, device_id=DEVICE) is None


async def test_startup_drives_check_last_reported_when_enabled(hass: HomeAssistant) -> None:
    # When opted in, the glue asks Battery Notes to check for stale batteries on
    # startup, passing the configured day threshold.
    await async_setup_fake_home_keeper(hass)
    calls: list[dict] = []

    async def _handler(call):
        calls.append(dict(call.data))

    hass.services.async_register(BN_DOMAIN, BN_SERVICE_CHECK_LAST_REPORTED, _handler)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={OPT_TREAT_NOT_REPORTED: True, OPT_NOT_REPORTED_DAYS: 5},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert calls and calls[0][BN_FIELD_DAYS_LAST_REPORTED] == 5


async def test_startup_does_not_check_when_disabled(hass: HomeAssistant) -> None:
    # Default off: the glue must not call Battery Notes' check action.
    await async_setup_fake_home_keeper(hass)
    calls: list[dict] = []

    async def _handler(call):
        calls.append(dict(call.data))

    hass.services.async_register(BN_DOMAIN, BN_SERVICE_CHECK_LAST_REPORTED, _handler)
    await _setup_glue(hass)

    assert calls == []


async def test_remove_entry_deletes_only_our_tasks(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    await _fire_threshold(hass, low=True)
    ours_id = hk.get_task_by_source(DOMAIN, device_id=DEVICE)["id"]
    hk.tasks["foreign"] = {"id": "foreign", "source": {"other": {"x": 1}}, "next_due": None}

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert ours_id not in hk.tasks      # our task cleaned up on removal
    assert "foreign" in hk.tasks        # someone else's task untouched


async def test_remove_entry_tolerates_list_tasks_error(hass: HomeAssistant) -> None:
    await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)

    async def _boom(call):
        raise RuntimeError("list_tasks exploded")

    # Override the fake's list_tasks with one that raises; removal must not propagate.
    hass.services.async_register(
        HK_DOMAIN, "list_tasks", _boom, supports_response=SupportsResponse.ONLY
    )
    await hass.config_entries.async_remove(entry.entry_id)  # must not raise
    await hass.async_block_till_done()


async def test_options_flow_offers_the_rechargeable_modes(hass: HomeAssistant) -> None:
    # The options form renders and round-trips. Worth asserting directly: a schema
    # this rich is only otherwise exercised by a user opening the Configure dialog.
    await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    defaults = {
        key.schema: key.default() for key in result["data_schema"].schema if key.default
    }
    assert defaults[OPT_RECHARGEABLE_MODE] == "skip"  # untouched entry → the default
    assert defaults[OPT_CHARGE_NAME_TEMPLATE] == "Charge battery: {device_name}"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={**defaults, OPT_RECHARGEABLE_MODE: "charge"},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[OPT_RECHARGEABLE_MODE] == "charge"
    assert entry.runtime_data._rechargeable_mode == "charge"


async def test_options_flow_opens_on_the_migrated_legacy_mode(
    hass: HomeAssistant,
) -> None:
    # An entry still carrying the old boolean must open on the mode it's actually
    # getting, not on the default — otherwise saving anything silently changes it.
    await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_SKIP_RECHARGEABLE: False}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)

    default = next(
        key.default()
        for key in result["data_schema"].schema
        if key.schema == OPT_RECHARGEABLE_MODE
    )
    assert default == "charge"

def _make_bn_battery_device(
    hass: HomeAssistant,
    *,
    unique: str,
    low: str,
    attributes: dict | None = None,
    level: str | None = None,
) -> str:
    """Register a full Battery Notes device: low binary sensor + level sensor.

    Mirrors how Battery Notes really splits a battery across two entities — the
    battery-low binary sensor carries type/quantity, the "battery plus" sensor carries
    the charge level. Returns the device id.
    """
    bn_entry = MockConfigEntry(domain=BN_DOMAIN, data={})
    bn_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=bn_entry.entry_id,
        identifiers={(BN_DOMAIN, unique)},
        name=f"{unique} device",
    )
    low_ent = er.async_get(hass).async_get_or_create(
        "binary_sensor", BN_DOMAIN, f"{unique}_low",
        device_id=device.id, original_device_class="battery",
    )
    hass.states.async_set(low_ent.entity_id, low, attributes or {})
    if level is not None:
        level_ent = er.async_get(hass).async_get_or_create(
            "sensor", BN_DOMAIN, f"{unique}_battery_plus",
            device_id=device.id, original_device_class="battery",
        )
        hass.states.async_set(level_ent.entity_id, level)
    return device.id


async def test_reconcile_reads_the_level_from_the_battery_plus_sensor(
    hass: HomeAssistant,
) -> None:
    # Battery Notes splits the battery across two entities: type/quantity sit on the
    # battery-low binary sensor, but the *level* only exists on the "battery plus"
    # sensor. Read only the first and a reconcile-created task silently loses the
    # "was at N%" note that a task created from a live event records — which every
    # rechargeable-mode switch now goes through.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)

    device_id = _make_bn_battery_device(
        hass, unique="valve2", low="on",
        attributes={"battery_type": "AA", "battery_quantity": 2}, level="17",
    )

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=device_id)
    assert task is not None
    assert task["notes"] == "2× AA · was at 17%"


async def test_reconcile_omits_an_unavailable_battery_level(
    hass: HomeAssistant,
) -> None:
    # An unknown/unavailable level sensor must not leak "was at unavailable%" into the
    # notes — the rest of the description still stands on its own.
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_RECHARGEABLE_MODE: "charge"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    device_id = _make_bn_battery_device(
        hass, unique="valve3", low="on",
        attributes={"battery_type": "Rechargeable", "battery_quantity": 1},
        level="unavailable",
    )

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=device_id)
    assert task is not None
    assert task["notes"] == "1× Rechargeable"


async def test_unload_after_start_does_not_double_remove_the_listener(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    # Setting up before HA has started registers a one-shot homeassistant_started
    # listener, which Home Assistant removes itself once it fires. Handing its canceller
    # straight to async_on_unload made the next unload — the first options change after
    # a restart — remove it a second time, logging an error with a traceback.
    await async_setup_fake_home_keeper(hass)
    hass.set_state(CoreState.not_running)
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    glue = entry.runtime_data
    assert glue._cancel_started is not None  # waiting for HA to finish starting

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert glue._cancel_started is None  # fired, so HA already removed it

    caplog.clear()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert "Unable to remove unknown job listener" not in caplog.text


async def test_unload_before_start_still_removes_the_listener(
    hass: HomeAssistant,
) -> None:
    # The other half of the contract: unloading while HA is still starting must
    # actually cancel the listener, so no reconcile runs for an entry that is gone.
    await async_setup_fake_home_keeper(hass)
    hass.set_state(CoreState.not_running)
    before = hass.bus.async_listeners().get(EVENT_HOMEASSISTANT_STARTED, 0)
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    glue = entry.runtime_data
    assert hass.bus.async_listeners()[EVENT_HOMEASSISTANT_STARTED] == before + 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert glue._cancel_started is None
    assert hass.bus.async_listeners().get(EVENT_HOMEASSISTANT_STARTED, 0) == before


async def test_reconcile_ignores_a_non_numeric_battery_level(
    hass: HomeAssistant,
) -> None:
    # unknown/unavailable is not the only thing that isn't a level: an upstream can put
    # any placeholder in a sensor state. Anything that doesn't parse as a finite number
    # is no level at all, or the task reads "was at --%".
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)

    device_id = _make_bn_battery_device(
        hass, unique="valve4", low="on",
        attributes={"battery_type": "AA", "battery_quantity": 2}, level="--",
    )

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["notes"] == "2× AA"


async def test_reconcile_takes_the_lowest_of_two_level_sensors(
    hass: HomeAssistant,
) -> None:
    # A device with two battery notes carries two "battery plus" sensors. Report the
    # lowest — the one a low-battery task is about — rather than whichever the entity
    # registry happened to yield last, which would differ run to run.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)

    device_id = _make_bn_battery_device(
        hass, unique="valve5", low="on",
        attributes={"battery_type": "AA", "battery_quantity": 2}, level="9",
    )
    # Registered second, so "whichever came last" would answer 40 — the healthy pack.
    second = er.async_get(hass).async_get_or_create(
        "sensor", BN_DOMAIN, "valve5_second_battery_plus",
        device_id=device_id, original_device_class="battery",
    )
    hass.states.async_set(second.entity_id, "40")

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["notes"] == (
        "2× AA · was at 9%"
    )


async def test_reconcile_ignores_a_level_sensor_with_no_low_sensor(
    hass: HomeAssistant,
) -> None:
    # Widening the walk past the binary_sensor guard must not make a level sensor a
    # signal in its own right: only the battery-low sensor says a battery needs
    # attention, so a device with just a level raises nothing.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)

    bn_entry = MockConfigEntry(domain=BN_DOMAIN, data={})
    bn_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=bn_entry.entry_id,
        identifiers={(BN_DOMAIN, "orphan")},
        name="Orphan device",
    )
    ent = er.async_get(hass).async_get_or_create(
        "sensor", BN_DOMAIN, "orphan_battery_plus",
        device_id=device.id, original_device_class="battery",
    )
    hass.states.async_set(ent.entity_id, "3")

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    assert hk.get_task_by_source(DOMAIN, device_id=device.id) is None


async def test_reconcile_is_idempotent(hass: HomeAssistant) -> None:
    # Reconcile runs on every start and every options change, so a second pass over
    # unchanged state must be a no-op — not a second task, and not a re-arm that
    # rewrites next_due on a task already armed.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)

    device_id = _make_bn_battery_device(
        hass, unique="valve6", low="on",
        attributes={"battery_type": "AA", "battery_quantity": 2}, level="12",
    )

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()
    first = dict(hk.get_task_by_source(DOMAIN, device_id=device_id))

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    ours = [t for t in hk.tasks.values() if (t.get("source") or {}).get(DOMAIN)]
    assert len(ours) == 1
    assert ours[0]["id"] == first["id"]
    assert ours[0]["next_due"] == first["next_due"]
    assert ours[0]["notes"] == first["notes"]


# ── battery stock ────────────────────────────────────────────────────────────
async def _fire_typed_low(
    hass: HomeAssistant,
    *,
    device_id: str = DEVICE,
    device_name: str = "Front door sensor",
    battery_type: str = "AAA",
    battery_quantity: int = 2,
) -> None:
    hass.bus.async_fire(
        BN_EVENT_THRESHOLD,
        {
            "device_id": device_id,
            "device_name": device_name,
            "battery_low": True,
            "battery_type": battery_type,
            "battery_quantity": battery_quantity,
            "battery_level": 8,
        },
    )
    await hass.async_block_till_done()


def _stock_asset(hk):
    return hk.get_asset_by_source(DOMAIN, role="battery_stock")


async def _set_stock(hass: HomeAssistant, asset: dict, part: dict, count: float) -> None:
    """Count the spares the way a user does, through the appliance's own service."""
    await hass.services.async_call(
        HK_DOMAIN,
        "update_asset",
        {
            "asset_id": asset["id"],
            "parts": [{"id": part["id"], "name": part["name"], "stock": count}],
        },
        blocking=True,
    )
    await hass.async_block_till_done()


async def test_low_battery_creates_the_managed_appliance(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    await _fire_typed_low(hass)

    asset = _stock_asset(hk)
    assert asset is not None
    assert asset["name"] == "Batteries"
    assert asset["kind"] == "virtual"
    assert asset["managed_by"]["integration"] == DOMAIN
    assert asset["managed_by"]["locked_fields"] == ["name", "parts"]
    part = hk.part_named(asset["id"], "AAA")
    assert part is not None
    assert part["type"] == "consumable"
    assert part["notes"] == "Used by 1 device · 2 installed — Front door sensor (2)"


async def test_a_new_battery_type_arrives_untracked(hass: HomeAssistant) -> None:
    # A part nobody has counted tracks no stock, so Home Keeper opens no buy task
    # for a drawer the household has never looked in.
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    await _fire_typed_low(hass)

    asset = _stock_asset(hk)
    assert hk.part_named(asset["id"], "AAA")["stock"] is None


async def test_the_replace_task_is_linked_to_the_battery_type(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    await _fire_typed_low(hass)

    asset = _stock_asset(hk)
    part = hk.part_named(asset["id"], "AAA")
    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    (link,) = _links(task)
    assert link["asset_id"] == asset["id"]
    assert link["part_id"] == part["id"]
    assert link["quantity"] == 2


async def test_a_linked_task_carries_no_chip_of_ours(hass: HomeAssistant) -> None:
    # Home Keeper's part chip names the type and opens the part, so a second chip
    # from us would say the same thing twice.
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    await _fire_typed_low(hass)

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert len(_links(task)) == 1
    assert task.get("task_chips") == []


async def test_a_task_that_loses_its_link_gets_our_chip_back(
    hass: HomeAssistant,
) -> None:
    # The device is known only from its event, so a reload forgets it and the stock
    # pass drops the link. The task must not end with no chip at all.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    await _fire_typed_low(hass)
    assert hk.get_task_by_source(DOMAIN, device_id=DEVICE).get("task_chips") == []

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert _links(task) == []
    assert task.get("task_chips") == [{"label": "2× AAA", "icon": "mdi:battery"}]


async def test_turning_stock_off_leaves_the_link_and_no_second_chip(
    hass: HomeAssistant,
) -> None:
    # The stock pass stops, so nothing unlinks the task, and Home Keeper's part
    # chip stays the only chip. The reconcile must not add ours beside it.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    await _fire_typed_low(hass)

    hass.config_entries.async_update_entry(entry, options={OPT_STOCK_ENABLED: False})
    await hass.async_block_till_done()
    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert len(_links(task)) == 1
    assert task.get("task_chips") == []


async def test_completing_the_task_takes_the_batteries_off_the_count(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    await _fire_typed_low(hass)
    asset = _stock_asset(hk)
    part = hk.part_named(asset["id"], "AAA")
    await _set_stock(hass, asset, part, 4)

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    hk.fire_user_completion(task["id"])
    await hass.async_block_till_done()

    assert hk.part_named(asset["id"], "AAA")["stock"] == 2


async def test_a_second_device_of_one_type_joins_the_usage_note(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    await _fire_typed_low(hass)
    await _fire_typed_low(
        hass, device_id="dev_hall", device_name="Hall remote", battery_quantity=2
    )

    asset = _stock_asset(hk)
    assert hk.part_named(asset["id"], "AAA")["notes"] == (
        "Used by 2 devices · 4 installed — Front door sensor (2), Hall remote (2)"
    )


async def test_a_counted_type_survives_its_last_device(hass: HomeAssistant) -> None:
    # The spares are in the drawer whatever Battery Notes reports, so the part stays
    # and only its usage line changes.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    device_id = _make_bn_battery_device(
        hass, unique="drawer1", low="on",
        attributes={"battery_type": "AAA", "battery_quantity": 2},
    )
    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()
    asset = _stock_asset(hk)
    await _set_stock(hass, asset, hk.part_named(asset["id"], "AAA"), 4)

    # The device leaves Battery Notes: its battery sensor goes with it.
    registry = er.async_get(hass)
    for entity in list(registry.entities.values()):
        if entity.device_id == device_id:
            hass.states.async_remove(entity.entity_id)
            registry.async_remove(entity.entity_id)
    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    part = hk.part_named(asset["id"], "AAA")
    assert part is not None
    assert part["stock"] == 4
    assert part["notes"] == "Not used by any device"


async def test_a_charge_task_is_never_linked(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_RECHARGEABLE_MODE: "charge"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await _fire_typed_low(
        hass,
        device_id="dev_lock",
        device_name="Hallway lock",
        battery_type="Rechargeable",
        battery_quantity=1,
    )

    task = hk.get_task_by_source(DOMAIN, device_id="dev_lock")
    assert task["source"][DOMAIN]["kind"] == "charge"
    assert _links(task) == []
    asset = _stock_asset(hk)
    assert asset is None or asset["parts"] == []


async def test_stock_disabled_keeps_home_keeper_untouched(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={OPT_STOCK_ENABLED: False})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await _fire_typed_low(hass)

    assert hk.assets == {}
    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert _links(task) == []


async def test_a_failing_stock_read_leaves_the_task_flow_intact(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A Home Keeper that refuses ``list_assets`` must not break the task the event
    created. The stock pass is skipped with a warning and the task stands."""
    from homeassistant.exceptions import HomeAssistantError

    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    async def _refuse(call):
        raise HomeAssistantError("appliances unavailable")

    hass.services.async_remove(HK_DOMAIN, "list_assets")
    hass.services.async_register(
        HK_DOMAIN, "list_assets", _refuse, supports_response=SupportsResponse.ONLY
    )

    await _fire_typed_low(hass)

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task is not None and task["next_due"] is not None
    assert _links(task) == []
    # The appliance from the startup pass stands, but no part was written for the
    # type the event reported.
    assert all(not asset.get("parts") for asset in hk.assets.values())
    assert "Battery stock pass skipped" in caplog.text


async def test_the_appliance_name_follows_the_option(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_STOCK_APPLIANCE_NAME: "Battery drawer"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await _fire_typed_low(hass)

    assert _stock_asset(hk)["name"] == "Battery drawer"


async def test_the_default_appliance_name_follows_the_language(
    hass: HomeAssistant,
) -> None:
    hass.config.language = "de"
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    await _fire_typed_low(hass)

    assert _stock_asset(hk)["name"] == "Batterien"


async def test_a_language_without_a_translation_keeps_the_english_name(
    hass: HomeAssistant,
) -> None:
    hass.config.language = "xx"
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    await _fire_typed_low(hass)

    assert _stock_asset(hk)["name"] == "Batteries"


async def test_a_name_typed_in_the_options_beats_the_language(
    hass: HomeAssistant,
) -> None:
    hass.config.language = "de"
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_STOCK_APPLIANCE_NAME: "Battery drawer"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await _fire_typed_low(hass)

    assert _stock_asset(hk)["name"] == "Battery drawer"


async def test_the_english_name_saved_by_the_form_counts_as_no_name(
    hass: HomeAssistant,
) -> None:
    # The options form used to pre-fill "Batteries", so saving it stored the default.
    hass.config.language = "de"
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_STOCK_APPLIANCE_NAME: "Batteries"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await _fire_typed_low(hass)

    assert _stock_asset(hk)["name"] == "Batterien"


async def test_a_second_pass_writes_nothing(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    await _fire_typed_low(hass)
    asset = dict(_stock_asset(hk))
    task = dict(hk.get_task_by_source(DOMAIN, device_id=DEVICE))
    hk.link_calls.clear()

    await entry.runtime_data._reconcile_stock(FRONT_DOOR_SNAPSHOT)
    await hass.async_block_till_done()

    assert _stock_asset(hk) == asset
    assert hk.get_task_by_source(DOMAIN, device_id=DEVICE) == task
    assert hk.link_calls == []


# ── links the user adds to a battery task ────────────────────────────────────
needs_link_list = pytest.mark.skipif(
    not HK_HAS_LINK_LIST, reason="a task takes 1 link before Home Keeper 0.35.0"
)


async def _add_user_links(hass: HomeAssistant, hk, *links: dict) -> None:
    """Add links beside the ones the task has, as the Home Keeper panel does."""
    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    await hass.services.async_call(
        HK_DOMAIN,
        "set_task_consumable",
        {"task_id": task["id"], "parts": [*_links(task), *links]},
        blocking=True,
    )
    await hass.async_block_till_done()
    hk.link_calls.clear()


async def _user_part(hass: HomeAssistant, hk) -> dict:
    """A link to a part on an appliance that the user owns."""
    await hass.services.async_call(
        HK_DOMAIN,
        "add_asset",
        {"name": "Tools", "parts": [{"name": "Gasket", "type": "consumable"}]},
        blocking=True,
    )
    (asset,) = [a for a in hk.assets.values() if a["name"] == "Tools"]
    return {"asset_id": asset["id"], "part_id": asset["parts"][0]["id"], "quantity": 3}


@needs_link_list
async def test_a_reconcile_keeps_a_link_the_user_added(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    await _fire_typed_low(hass)
    theirs = await _user_part(hass, hk)
    await _add_user_links(hass, hk, theirs)
    before = _links(hk.get_task_by_source(DOMAIN, device_id=DEVICE))
    assert len(before) == 2

    await entry.runtime_data._reconcile_stock(FRONT_DOOR_SNAPSHOT)

    assert _links(hk.get_task_by_source(DOMAIN, device_id=DEVICE)) == before
    assert hk.link_calls == []


@needs_link_list
async def test_a_new_quantity_keeps_a_link_the_user_added(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    await _fire_typed_low(hass)
    theirs = await _user_part(hass, hk)
    await _add_user_links(hass, hk, theirs)

    await entry.runtime_data._reconcile_stock(
        {DEVICE: {**FRONT_DOOR_SNAPSHOT[DEVICE], "battery_quantity": 4}}
    )

    ours, other = _links(hk.get_task_by_source(DOMAIN, device_id=DEVICE))
    assert ours["quantity"] == 4
    assert other == theirs


@needs_link_list
async def test_an_unlink_keeps_a_link_the_user_added(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    await _fire_typed_low(hass)
    theirs = await _user_part(hass, hk)
    await _add_user_links(hass, hk, theirs)

    # No snapshot holds the device, so our link goes.
    for _ in range(2):
        await entry.runtime_data._reconcile_stock({})

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert _links(task) == [theirs]
    assert task["task_chips"] == [{"label": "2× AAA", "icon": "mdi:battery"}]


async def test_a_link_the_user_put_in_place_of_ours_stays(hass: HomeAssistant) -> None:
    # The user replaces every link on the task. A Home Keeper before 0.35.0 has only the
    # 1-link fields for this. A later one takes the ``parts`` list.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    await _fire_typed_low(hass)
    theirs = await _user_part(hass, hk)
    task_id = hk.get_task_by_source(DOMAIN, device_id=DEVICE)["id"]
    fields = {"parts": [theirs]} if HK_HAS_LINK_LIST else theirs
    await hass.services.async_call(
        HK_DOMAIN, "set_task_consumable", {"task_id": task_id, **fields}, blocking=True
    )

    await entry.runtime_data._reconcile_stock(FRONT_DOOR_SNAPSHOT)

    links = _links(hk.tasks[task_id])
    kept = [link for link in links if link["asset_id"] == theirs["asset_id"]]
    assert [(link["part_id"], link["quantity"]) for link in kept] == [
        (theirs["part_id"], 3)
    ]
    # A task with a list has room for our link too.
    assert len(links) == (2 if HK_HAS_LINK_LIST else 1)


@needs_link_list
async def test_a_link_write_uses_the_list_form(hass: HomeAssistant) -> None:
    # The 1-link fields log a deprecation warning since Home Keeper 0.35.0.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    await _fire_typed_low(hass)
    await entry.runtime_data._reconcile_stock({})  # unlinks

    assert len(hk.link_calls) == 2
    assert all(set(call) == {"task_id", "parts"} for call in hk.link_calls)
    assert hk.link_calls[-1]["parts"] == []


@needs_link_list
async def test_a_refused_list_never_drops_a_link_the_user_added(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    # The 1-link fields cannot carry 2 links, so the glue must not fall back to them.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    await _fire_typed_low(hass)
    await _add_user_links(hass, hk, await _user_part(hass, hk))
    before = _links(hk.get_task_by_source(DOMAIN, device_id=DEVICE))

    async def _refuse_list(call):
        if "parts" in call.data:
            raise vol.Invalid("extra keys not allowed")
        await hk._set_task_consumable(call)

    hass.services.async_register(HK_DOMAIN, "set_task_consumable", _refuse_list)
    await entry.runtime_data._reconcile_stock(
        {DEVICE: {**FRONT_DOOR_SNAPSHOT[DEVICE], "battery_quantity": 4}}
    )

    assert _links(hk.get_task_by_source(DOMAIN, device_id=DEVICE)) == before
    assert "home_keeper" in caplog.text and "extra keys not allowed" in caplog.text


@pytest.mark.skipif(
    HK_HAS_LINK_LIST, reason="Home Keeper 0.35.0 and later takes the parts list"
)
async def test_an_older_home_keeper_gets_the_one_link_fields(
    hass: HomeAssistant,
) -> None:
    # The real schema of the older Home Keeper refuses ``parts`` with ``vol.Invalid``,
    # before its handler runs. The glue then sends the 1-link fields.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    with pytest.raises(vol.Invalid, match="extra keys not allowed"):
        await hass.services.async_call(
            HK_DOMAIN,
            "set_task_consumable",
            {"task_id": "any", "parts": []},
            blocking=True,
        )
    assert hk.link_calls == []

    await _fire_typed_low(hass)
    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    (link,) = _links(task)
    await entry.runtime_data._reconcile_stock({})  # unlinks

    assert hk.link_calls == [
        {
            "task_id": task["id"],
            "asset_id": link["asset_id"],
            "part_id": link["part_id"],
            "quantity": 2,
        },
        {"task_id": task["id"], "asset_id": None, "part_id": None},
    ]
    assert _links(hk.tasks[task["id"]]) == []


async def test_a_refused_link_is_logged_and_keeps_the_chip(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    from homeassistant.exceptions import HomeAssistantError

    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)

    async def _refuse(call):
        raise HomeAssistantError("no link today")

    hass.services.async_register(HK_DOMAIN, "set_task_consumable", _refuse)

    await _fire_typed_low(hass)

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert _links(task) == []
    assert task["task_chips"] == [{"label": "2× AAA", "icon": "mdi:battery"}]
    assert "home_keeper.set_task_consumable failed: no link today" in caplog.text


async def test_removal_hands_a_counted_appliance_back(hass: HomeAssistant) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    await _fire_typed_low(hass)
    asset = _stock_asset(hk)
    await _set_stock(hass, asset, hk.part_named(asset["id"], "AAA"), 4)

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    kept = hk.assets[asset["id"]]
    assert kept["managed_by"] is None
    assert hk.part_named(asset["id"], "AAA")["stock"] == 4


# ── a battery that flaps around the threshold ────────────────────────────────
async def test_flapping_sensor_adds_no_completion_and_uses_no_stock(
    hass: HomeAssistant,
) -> None:
    # A coin cell at the threshold turns the low sensor on and off all day (#36).
    # Each "off" is a recovery with no new battery. It must not record a replacement
    # and must not take a cell off the count.
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    await _fire_typed_low(hass, battery_type="CR2032", battery_quantity=1)
    asset = _stock_asset(hk)
    part = hk.part_named(asset["id"], "CR2032")
    await _set_stock(hass, asset, part, 5)

    for _ in range(4):
        await _fire_threshold(hass, low=False)
        task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
        assert task["next_due"] is None  # the task still goes dormant
        await _fire_typed_low(hass, battery_type="CR2032", battery_quantity=1)
        assert hk.get_task_by_source(DOMAIN, device_id=DEVICE)["next_due"]  # armed

    await _fire_threshold(hass, low=False)

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task["next_due"] is None
    assert task.get("completions", []) == []
    assert task.get("last_completed") is None
    assert hk.part_named(asset["id"], "CR2032")["stock"] == 5
    ours = [t for t in hk.tasks.values() if (t.get("source") or {}).get(DOMAIN)]
    assert len(ours) == 1


async def test_replacement_after_flapping_still_records_and_uses_stock(
    hass: HomeAssistant,
) -> None:
    # A real replacement keeps its behaviour: one completion, one cell off the count.
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    await _fire_typed_low(hass, battery_type="CR2032", battery_quantity=1)
    asset = _stock_asset(hk)
    part = hk.part_named(asset["id"], "CR2032")
    await _set_stock(hass, asset, part, 5)
    await _fire_threshold(hass, low=False)  # flap: no completion
    await _fire_typed_low(hass, battery_type="CR2032", battery_quantity=1)

    hass.bus.async_fire(BN_EVENT_REPLACED, {"device_id": DEVICE})
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task["next_due"] is None
    assert len(task["completions"]) == 1
    assert hk.part_named(asset["id"], "CR2032")["stock"] == 4


async def test_reconcile_recovery_records_no_completion(hass: HomeAssistant) -> None:
    # The startup reconcile clears a task whose sensor reads "off". Like a live
    # recovery, it is not a replacement.
    hk = await async_setup_fake_home_keeper(hass)
    entry = await _setup_glue(hass)
    device_id = _make_bn_low_sensor(hass, unique="flapper", state="off")
    hass.bus.async_fire(
        BN_EVENT_THRESHOLD,
        {"device_id": device_id, "device_name": "x", "battery_low": True},
    )
    await hass.async_block_till_done()

    await entry.runtime_data._reconcile()
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=device_id)
    assert task["next_due"] is None
    assert task.get("completions", []) == []


# ── event order: the recovery comes before the replaced event ────────────────
async def _typed_low_with_stock(hass: HomeAssistant, hk, count: float = 5):
    await _fire_typed_low(hass, battery_type="CR2032", battery_quantity=1)
    asset = _stock_asset(hk)
    await _set_stock(hass, asset, hk.part_named(asset["id"], "CR2032"), count)
    return asset


async def _fire_replaced(hass: HomeAssistant) -> None:
    hass.bus.async_fire(BN_EVENT_REPLACED, {"device_id": DEVICE})
    await hass.async_block_till_done()


def _assert_one_replacement(hk, asset, *, stock: float) -> None:
    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task["next_due"] is None
    assert len(task["completions"]) == 1
    # One record in a list since Home Keeper 0.35.0, the bare record before.
    drawn = task["completions"][0]["stock_drawn"]
    if HK_HAS_LINK_LIST:
        (drawn,) = drawn
    assert drawn["quantity"] == 1
    assert task["last_completed"] == task["completions"][0]["ts"]
    assert hk.part_named(asset["id"], "CR2032")["stock"] == stock


async def test_recovery_then_replaced_records_one_replacement(
    hass: HomeAssistant,
) -> None:
    # The user swaps the cell. The new level arrives first and the low sensor turns
    # off. The user presses "Battery replaced" later.
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    asset = await _typed_low_with_stock(hass, hk)

    await _fire_threshold(hass, low=False)
    await _fire_replaced(hass)

    _assert_one_replacement(hk, asset, stock=4)


async def test_replaced_then_recovery_records_one_replacement(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    asset = await _typed_low_with_stock(hass, hk)

    await _fire_replaced(hass)
    await _fire_threshold(hass, low=False)

    _assert_one_replacement(hk, asset, stock=4)


async def test_flapping_then_replaced_records_one_replacement(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    asset = await _typed_low_with_stock(hass, hk)

    for _ in range(3):
        await _fire_threshold(hass, low=False)
        await _fire_typed_low(hass, battery_type="CR2032", battery_quantity=1)
    await _fire_threshold(hass, low=False)
    await _fire_replaced(hass)

    _assert_one_replacement(hk, asset, stock=4)


async def test_replaced_after_a_user_completion_does_not_record_twice(
    hass: HomeAssistant,
) -> None:
    # Recovery, then the user checks the task off in Home Keeper. Home Keeper's
    # completion is mirrored to Battery Notes, which fires its replaced event. That
    # event must not add a second completion.
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    asset = await _typed_low_with_stock(hass, hk)
    await _fire_threshold(hass, low=False)
    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    await hass.services.async_call(
        HK_DOMAIN, "complete_task", {"task_id": task["id"]}, blocking=True
    )
    await hass.async_block_till_done()

    await _fire_replaced(hass)

    _assert_one_replacement(hk, asset, stock=4)


async def test_replaced_on_a_healthy_dormant_task_records_nothing(
    hass: HomeAssistant,
) -> None:
    # A task that never had a recovery waiting is not touched by a replaced event
    # that finds it dormant. This is the behaviour before this fix too.
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    await _fire_typed_low(hass, battery_type="CR2032", battery_quantity=1)
    await _fire_replaced(hass)  # completes the armed task: 1 completion
    await _fire_replaced(hass)  # dormant, completion is the latest entry

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert len(task["completions"]) == 1


async def _fire_increased(
    hass: HomeAssistant, *, level: float, previous: float, low_threshold: float = 15
) -> None:
    hass.bus.async_fire(
        BN_EVENT_INCREASED,
        {
            "device_id": DEVICE,
            "battery_level": level,
            "previous_battery_level": previous,
            "battery_low_threshold": low_threshold,
        },
    )
    await hass.async_block_till_done()


async def test_level_jump_from_low_records_one_replacement(
    hass: HomeAssistant,
) -> None:
    # Battery Notes fires the threshold event, then the increased event, for one
    # new level. The jump past the increase threshold shows a new cell.
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    asset = await _typed_low_with_stock(hass, hk)

    await _fire_threshold(hass, low=False)
    await _fire_increased(hass, level=95, previous=10)

    _assert_one_replacement(hk, asset, stock=4)


async def test_level_jump_without_a_low_battery_records_nothing(
    hass: HomeAssistant,
) -> None:
    # A rise from a healthy level, and the 100/0 pair Battery Notes sends for a
    # sensor with no level, are not proof of a new cell.
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    await _typed_low_with_stock(hass, hk)
    await _fire_threshold(hass, low=False)  # recovery with a skip waiting

    await _fire_increased(hass, level=90, previous=60)
    await _fire_increased(hass, level=100, previous=0)

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task.get("completions", []) == []


async def test_recovery_then_jump_then_replaced_records_one_replacement(
    hass: HomeAssistant,
) -> None:
    # The full real order: the low sensor turns off, the level jump follows, and the
    # user presses the button last. Only one of the three may record.
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    asset = await _typed_low_with_stock(hass, hk)

    await _fire_threshold(hass, low=False)
    await _fire_increased(hass, level=95, previous=10)
    await _fire_replaced(hass)

    _assert_one_replacement(hk, asset, stock=4)


async def test_jump_then_recovery_then_replaced_records_one_replacement(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    asset = await _typed_low_with_stock(hass, hk)

    await _fire_increased(hass, level=95, previous=10)
    await _fire_threshold(hass, low=False)
    await _fire_replaced(hass)

    _assert_one_replacement(hk, asset, stock=4)


# ── a charge task: the recovery IS the charge ────────────────────────────────
async def test_charge_task_recovery_records_a_charge_and_no_stock_use(
    hass: HomeAssistant,
) -> None:
    # A rechargeable in "charge" mode arms on every drain and clears on every charge.
    # Each charge is a completion on the one task. It is not a replacement, so it
    # draws nothing off the stock count.
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_RECHARGEABLE_MODE: "charge"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    for cycle in (1, 2):
        await _fire_typed_low(hass, battery_type="Rechargeable", battery_quantity=1)
        assert hk.get_task_by_source(DOMAIN, device_id=DEVICE)["next_due"]
        await _fire_threshold(hass, low=False)
        task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
        assert task["next_due"] is None
        assert len(task["completions"]) == cycle
        assert not task.get("skips")
        assert all("stock_drawn" not in c for c in task["completions"])


async def test_replace_task_recovery_still_records_a_skip_only(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    await _fire_typed_low(hass, battery_type="CR2032", battery_quantity=1)

    await _fire_threshold(hass, low=False)

    task = hk.get_task_by_source(DOMAIN, device_id=DEVICE)
    assert task["next_due"] is None
    assert task.get("completions", []) == []
    assert len(task["skips"]) == 1


# ── a threshold change moves the sensor without a Battery Notes event ──────────
# Battery Notes fires its threshold event only when a new battery reading crosses the
# threshold. A user who raises the threshold above the current level reloads the
# entry: the low sensor turns on, but no event follows. The glue must watch the
# sensor itself, or no task opens until the next restart.


async def test_low_sensor_turning_on_opens_a_task_without_an_event(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    hass.set_state(CoreState.running)
    device_id = _make_bn_battery_device(
        hass, unique="thresh", low="off",
        attributes={"battery_type": "AA", "battery_quantity": 2}, level="60",
    )
    low_id = next(
        e.entity_id
        for e in er.async_get(hass).entities.values()
        if e.platform == BN_DOMAIN
        and e.domain == "binary_sensor"
        and e.device_id == device_id
    )
    assert hk.get_task_by_source(DOMAIN, device_id=device_id) is None

    # The user raises the threshold: the sensor goes off -> on. No event is fired.
    hass.states.async_set(
        low_id, "on", {"battery_type": "AA", "battery_quantity": 2}
    )
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=device_id)
    assert task is not None
    assert task["next_due"]  # born armed
    assert task["notes"] == "2× AA · was at 60%"


async def test_low_sensor_turning_off_clears_the_task_without_an_event(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    hass.set_state(CoreState.running)
    device_id = _make_bn_battery_device(hass, unique="thresh2", low="on")
    low_id = next(
        e.entity_id
        for e in er.async_get(hass).entities.values()
        if e.platform == BN_DOMAIN
        and e.domain == "binary_sensor"
        and e.device_id == device_id
    )
    hass.states.async_set(low_id, "off")  # off -> ... first make the task exist
    hass.states.async_set(low_id, "on")
    await hass.async_block_till_done()
    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"]

    hass.states.async_set(low_id, "off")
    await hass.async_block_till_done()

    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"] is None


async def test_low_sensor_going_unavailable_changes_nothing(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    hass.set_state(CoreState.running)
    device_id = _make_bn_battery_device(hass, unique="thresh3", low="off")
    low_id = next(
        e.entity_id
        for e in er.async_get(hass).entities.values()
        if e.platform == BN_DOMAIN
        and e.domain == "binary_sensor"
        and e.device_id == device_id
    )
    hass.states.async_set(low_id, "unavailable")
    await hass.async_block_till_done()
    assert hk.get_task_by_source(DOMAIN, device_id=device_id) is None


def _low_sensor_id(hass: HomeAssistant, device_id: str) -> str:
    return next(
        e.entity_id
        for e in er.async_get(hass).entities.values()
        if e.platform == BN_DOMAIN
        and e.domain == "binary_sensor"
        and e.device_id == device_id
    )


async def test_low_sensor_turning_on_rearms_a_dormant_task(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    hass.set_state(CoreState.running)
    device_id = _make_bn_battery_device(hass, unique="thresh4", low="off")
    low_id = _low_sensor_id(hass, device_id)
    hass.states.async_set(low_id, "on")
    await hass.async_block_till_done()
    first = hk.get_task_by_source(DOMAIN, device_id=device_id)
    assert first["next_due"]
    hass.states.async_set(low_id, "off")  # the task goes dormant
    await hass.async_block_till_done()
    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"] is None

    hass.states.async_set(low_id, "on")
    await hass.async_block_till_done()

    ours = [t for t in hk.tasks.values() if (t.get("source") or {}).get(DOMAIN)]
    assert len(ours) == 1  # no second task
    again = hk.get_task_by_source(DOMAIN, device_id=device_id)
    assert again["id"] == first["id"]  # the same task, armed again
    assert again["next_due"]


async def test_low_sensor_turning_off_keeps_the_task_when_recovery_is_off(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_CLEAR_ON_RECOVERY: False}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.set_state(CoreState.running)
    device_id = _make_bn_battery_device(hass, unique="thresh5", low="off")
    low_id = _low_sensor_id(hass, device_id)
    hass.states.async_set(low_id, "on")
    await hass.async_block_till_done()
    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"]

    hass.states.async_set(low_id, "off")
    await hass.async_block_till_done()

    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"]  # still armed


# ── a threshold change that flips the low sensor, with the recovery rules ───────
async def test_threshold_flip_off_skips_a_replace_task_and_keeps_the_stock(
    hass: HomeAssistant,
) -> None:
    # A raised threshold turns the low sensor on. A lowered threshold turns it off
    # again. No cell went in, so the flip off must not record a replacement or take a
    # cell off the count (#36). A flip on opens the task as before.
    hk = await async_setup_fake_home_keeper(hass)
    await _setup_glue(hass)
    hass.set_state(CoreState.running)
    attrs = {"battery_type": "CR2032", "battery_quantity": 1}
    device_id = _make_bn_battery_device(
        hass, unique="flip1", low="off", attributes=attrs, level="30"
    )
    low_id = _low_sensor_id(hass, device_id)

    hass.states.async_set(low_id, "on", attrs)  # flip on: no event, no task yet
    await hass.async_block_till_done()
    task = hk.get_task_by_source(DOMAIN, device_id=device_id)
    assert task is not None and task["next_due"]  # opened
    asset = _stock_asset(hk)
    await _set_stock(hass, asset, hk.part_named(asset["id"], "CR2032"), 5)

    for _ in range(2):
        hass.states.async_set(low_id, "off", attrs)  # flip off
        await hass.async_block_till_done()
        task = hk.get_task_by_source(DOMAIN, device_id=device_id)
        assert task["next_due"] is None
        hass.states.async_set(low_id, "on", attrs)  # flip on again
        await hass.async_block_till_done()
        assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"]
    hass.states.async_set(low_id, "off", attrs)
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=device_id)
    assert task["next_due"] is None
    assert task.get("completions", []) == []
    assert len(task["skips"]) == 3
    assert hk.part_named(asset["id"], "CR2032")["stock"] == 5


async def test_threshold_flip_off_keeps_the_completion_of_a_charge_task(
    hass: HomeAssistant,
) -> None:
    # In "Charge it" mode the recovery is the charge, so a flip off records it.
    hk = await async_setup_fake_home_keeper(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={OPT_RECHARGEABLE_MODE: "charge"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.set_state(CoreState.running)
    attrs = {"battery_type": "Rechargeable", "battery_quantity": 1}
    device_id = _make_bn_battery_device(
        hass, unique="flip2", low="off", attributes=attrs, level="30"
    )
    low_id = _low_sensor_id(hass, device_id)

    hass.states.async_set(low_id, "on", attrs)
    await hass.async_block_till_done()
    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"]
    hass.states.async_set(low_id, "off", attrs)
    await hass.async_block_till_done()

    task = hk.get_task_by_source(DOMAIN, device_id=device_id)
    assert task["next_due"] is None
    assert len(task["completions"]) == 1
    assert not task.get("skips")
    assert "stock_drawn" not in task["completions"][0]


# ── a Home Keeper that is not loaded ─────────────────────────────────────────
def _refuse_while_not_loaded(hass: HomeAssistant, hk, hk_entry) -> None:
    """Make ``list_tasks`` fail as Home Keeper 0.35.0 does while it reloads."""
    from homeassistant.exceptions import HomeAssistantError

    async def _list_tasks(call):
        if hk_entry.state is not ConfigEntryState.LOADED:
            raise HomeAssistantError(
                "Home Keeper isn't loaded right now",
                translation_domain=HK_DOMAIN,
                translation_key="integration_not_loaded",
            )
        return await hk._list_tasks(call)

    hass.services.async_register(
        HK_DOMAIN, "list_tasks", _list_tasks, supports_response=SupportsResponse.ONLY
    )


async def _let_tasks_run() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


async def test_a_low_battery_during_a_home_keeper_reload_is_not_lost(
    hass: HomeAssistant,
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    hk_entry = MockConfigEntry(domain=HK_DOMAIN, state=ConfigEntryState.LOADED)
    hk_entry.add_to_hass(hass)
    _refuse_while_not_loaded(hass, hk, hk_entry)
    await _setup_glue(hass)

    hk_entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    hass.bus.async_fire(
        BN_EVENT_THRESHOLD,
        {"device_id": DEVICE, "device_name": "Front door sensor", "battery_low": True},
    )
    await _let_tasks_run()
    assert hk.get_task_by_source(DOMAIN, device_id=DEVICE) is None
    hk_entry.mock_state(hass, ConfigEntryState.LOADED)
    await hass.async_block_till_done()

    assert hk.get_task_by_source(DOMAIN, device_id=DEVICE)["next_due"]


async def test_the_register_request_reconciles_after_home_keeper_is_loaded(
    hass: HomeAssistant,
) -> None:
    # Home Keeper asks for the registration at the end of its setup, a moment before
    # its entry is loaded.
    hk = await async_setup_fake_home_keeper(hass)
    hk_entry = MockConfigEntry(domain=HK_DOMAIN, state=ConfigEntryState.LOADED)
    hk_entry.add_to_hass(hass)
    _refuse_while_not_loaded(hass, hk, hk_entry)
    await _setup_glue(hass)
    device_id = _make_bn_low_sensor(hass, unique="missed", state="on")

    hk_entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    hass.bus.async_fire("home_keeper_register_companions")
    await _let_tasks_run()
    hk_entry.mock_state(hass, ConfigEntryState.LOADED)
    await hass.async_block_till_done()

    assert hk.get_task_by_source(DOMAIN, device_id=device_id)["next_due"]


@pytest.mark.parametrize(
    "entry_args",
    [
        {"disabled_by": ConfigEntryDisabler.USER},
        {"state": ConfigEntryState.SETUP_ERROR},
    ],
)
async def test_the_glue_sets_up_without_a_loaded_home_keeper(
    hass: HomeAssistant, entry_args: dict
) -> None:
    hk = await async_setup_fake_home_keeper(hass)
    hk_entry = MockConfigEntry(domain=HK_DOMAIN, **entry_args)
    hk_entry.add_to_hass(hass)
    _refuse_while_not_loaded(hass, hk, hk_entry)

    entry = await _setup_glue(hass)
    await _fire_threshold(hass, low=True)

    assert entry.state is ConfigEntryState.LOADED
    assert hk.tasks == {}


async def test_a_home_keeper_that_never_loads_ends_the_wait(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.home_keeper_battery_notes import wiring

    monkeypatch.setattr(wiring, "_HK_LOAD_TIMEOUT", 0.01)
    hk = await async_setup_fake_home_keeper(hass)
    hk_entry = MockConfigEntry(
        domain=HK_DOMAIN, state=ConfigEntryState.SETUP_IN_PROGRESS
    )
    hk_entry.add_to_hass(hass)
    _refuse_while_not_loaded(hass, hk, hk_entry)

    entry = await _setup_glue(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert hk.tasks == {}
