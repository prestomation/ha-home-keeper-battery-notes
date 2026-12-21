"""End-to-end: real Home Keeper + Battery Notes + this glue in a HA container.

We drive Battery Notes' documented events over the REST API and assert that Home
Keeper's to-do list reflects the battery task being armed and cleared. The to-do
list counts incomplete items, and a triggered task is on the list exactly while
armed — so its count is our observable for the full glue → Home Keeper loop.

This is also the contract test for the external assumption that Battery Notes fires
``battery_notes_battery_threshold`` / ``battery_notes_battery_replaced`` with a
``device_id`` and ``battery_low`` field (see const.py): if that contract is wrong,
these assertions fail.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from task_links import part_links

TODO = "todo.home_keeper_tasks"
DEVICE = "e2e_battery_device"

# The Battery Notes surface this glue depends on (mirrors const.py). The static
# contract test below checks these still exist in the *fetched, real* Battery Notes.
BN_SERVICES = ("set_battery_replaced", "check_battery_last_reported")
BN_EVENTS = (
    "battery_notes_battery_threshold",
    "battery_notes_battery_replaced",
    "battery_notes_battery_not_reported",
)

# Where ci/fetch-upstreams.sh stages the real Battery Notes for the docker tier.
_BN_DIR = Path(__file__).resolve().parent / "custom_components" / "battery_notes"


def _count(api) -> int:
    return int(api.state(TODO) or 0)


def test_battery_notes_contract_against_real_source():
    """Guard the external Battery Notes contract this glue depends on.

    The event-driven tests fire synthetic events (provisioning a real Battery Notes
    device — a 4-version, sub-entry config model — in CI is out of scope), so they
    can't catch Battery Notes *renaming* the service or events the glue is coupled
    to. Instead assert those names still exist in the fetched, real Battery Notes
    source. If this fails, Battery Notes moved its surface — update const.py and
    re-pin BN_REF.
    """
    if not _BN_DIR.is_dir():
        pytest.skip("Battery Notes not staged (run ci/fetch-upstreams.sh first)")

    services_yaml = (_BN_DIR / "services.yaml").read_text(encoding="utf-8")
    for service in BN_SERVICES:
        assert f"{service}:" in services_yaml, (
            f"battery_notes.{service} no longer declared — a service the glue calls "
            "moved; update const.py (BN_SERVICE_*)."
        )

    # The event names the glue listens for must still appear in Battery Notes' code.
    source_text = "\n".join(
        p.read_text(encoding="utf-8") for p in _BN_DIR.rglob("*.py")
    )
    for event in BN_EVENTS:
        assert event in source_text, (
            f"Battery Notes no longer references the '{event}' event — update const.py."
        )

    # The reconcile reads the charge level off the "battery plus" sensor, found by its
    # battery device class (the battery-low binary sensor doesn't carry a level). That
    # is undocumented Battery Notes surface, so pin it here: rename the sensor or drop
    # its device class and reconcile-created tasks would quietly lose "was at N%".
    sensor_text = (_BN_DIR / "sensor.py").read_text(encoding="utf-8")
    assert 'key="battery_plus"' in sensor_text, (
        "Battery Notes' battery_plus sensor moved — update const.py "
        "(BN_BATTERY_LEVEL_DEVICE_CLASS) and wiring._scan_battery_sensors."
    )
    assert "SensorDeviceClass.BATTERY" in sensor_text, (
        "Battery Notes' battery_plus sensor no longer declares the battery device "
        "class, which is how the reconcile finds it."
    )


def test_low_then_replaced_arms_then_clears_the_task(api):
    base = _count(api)

    # Battery goes low → a triggered task is created, armed (on the to-do list).
    api.fire(
        "battery_notes_battery_threshold",
        {"device_id": DEVICE, "device_name": "E2E sensor", "battery_low": True},
    )
    api.poll_state(TODO, str(base + 1))

    # Battery replaced → the task records the completion and goes dormant (off the list).
    api.fire("battery_notes_battery_replaced", {"device_id": DEVICE})
    api.poll_state(TODO, str(base))


def test_low_again_rearms_without_duplicating(api):
    base = _count(api)
    # First low + replace.
    api.fire(
        "battery_notes_battery_threshold",
        {"device_id": DEVICE, "device_name": "E2E sensor", "battery_low": True},
    )
    api.poll_state(TODO, str(base + 1))
    api.fire("battery_notes_battery_replaced", {"device_id": DEVICE})
    api.poll_state(TODO, str(base))

    # Low again → re-armed (count back to +1, not +2 — same task reused).
    api.fire(
        "battery_notes_battery_threshold",
        {"device_id": DEVICE, "device_name": "E2E sensor", "battery_low": True},
    )
    api.poll_state(TODO, str(base + 1))
    # Clean up so re-runs start from the same baseline.
    api.fire("battery_notes_battery_replaced", {"device_id": DEVICE})
    api.poll_state(TODO, str(base))


def test_the_real_home_keeper_shows_our_managed_appliance(api):
    """The battery appliance exists in the real Home Keeper, and we own it.

    The glue creates it over ``home_keeper.add_asset`` with a ``managed_by`` block,
    so this is the contract test for the appliance half of INTEGRATING.md §8: the
    service takes the block, Home Keeper stores it, and ``list_assets`` gives it back.
    """
    # A battery type of this test's own, so the assertion that a new part starts
    # uncounted survives a container whose storage another run already counted.
    api.fire(
        "battery_notes_battery_threshold",
        {
            "device_id": "e2e_stock_device",
            "device_name": "Stock sensor",
            "battery_low": True,
            "battery_type": "CR2032",
            "battery_quantity": 2,
        },
    )
    asset = api.poll_asset("battery_stock", "the battery appliance never appeared")

    assert asset["managed_by"]["integration"] == "home_keeper_battery_notes"
    assert asset["managed_by"]["locked_fields"] == ["name", "parts"]
    assert asset["name"] == "Batteries"
    part = next(p for p in asset["parts"] if p["name"] == "CR2032")
    assert part["type"] == "consumable"
    # A part nobody has counted tracks no stock, so no buy task follows.
    assert part["stock"] is None
    assert part["notes"].startswith("Used by 1 device")

    # The replacement task draws the 2 cells the device holds off that part.
    task = api.poll_glue_task(
        "e2e_stock_device",
        lambda t: bool(part_links(t)),
        "linked to the battery part",
    )
    (link,) = part_links(task)
    assert link["asset_id"] == asset["id"]
    assert link["part_id"] == part["id"]
    assert link["quantity"] == 2

    # Clean up so a re-run starts from the same baseline.
    api.fire("battery_notes_battery_replaced", {"device_id": "e2e_stock_device"})
    api.delete_glue_task("e2e_stock_device")
