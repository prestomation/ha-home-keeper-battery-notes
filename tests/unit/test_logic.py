"""Unit tests for the pure glue decision logic."""

import bn_logic as L

CFG = "entry123"
TMPL = "Replace battery: {device_name}"
CHARGE_TMPL = "Charge battery: {device_name}"


def _task(device_id, *, next_due="2026-06-11T00:00:00-04:00", extra_source=None):
    """A Home-Keeper-shaped task owned by us (or by *extra_source* if given).

    Carries no ``kind``, like every task written before charge tasks existed — so the
    conversion path is exercised by the plain helper.
    """
    source = {"home_keeper_battery_notes": {"device_id": device_id}}
    if extra_source is not None:
        source = extra_source
    return {"id": f"task_{device_id}", "next_due": next_due, "source": source}


def _charge_task(device_id, *, next_due="2026-06-11T00:00:00-04:00"):
    """A task we already created as a charge task."""
    task = _task(device_id, next_due=next_due)
    task["source"]["home_keeper_battery_notes"]["kind"] = "charge"
    return task


# ── helpers ──────────────────────────────────────────────────────────────────
def test_task_for_device_matches_only_our_namespace():
    ours = _task("dev1")
    foreign = _task("dev1", extra_source={"other_integration": {"device_id": "dev1"}})
    assert L.task_for_device([foreign, ours], "dev1") is ours
    assert L.task_for_device([foreign], "dev1") is None


def test_is_armed():
    assert L.is_armed(_task("d", next_due="2026-01-01T00:00:00-04:00")) is True
    assert L.is_armed(_task("d", next_due=None)) is False


# ── battery low ──────────────────────────────────────────────────────────────
def test_low_with_no_task_creates_armed_triggered_task():
    action = L.plan_battery_low(
        [],
        device_id="dev1",
        device_name="Front door",
        config_entry_id=CFG,
        name_template=TMPL,
        battery_type="AAA",
        battery_quantity=2,
        battery_level=8,
    )
    assert isinstance(action, L.CreateTask)
    p = action.payload
    assert p["recurrence_type"] == "triggered"
    assert p["name"] == "Replace battery: Front door"
    assert "2× AAA" in p["notes"] and "8%" in p["notes"]
    assert p["device_id"] == "dev1"
    assert p["source"]["home_keeper_battery_notes"]["device_id"] == "dev1"
    mb = p["managed_by"]
    assert mb["integration"] == "home_keeper_battery_notes"
    assert mb["config_entry_id"] == CFG
    assert mb["deletion_protected"] is True
    assert mb["locked_fields"] == ["name", "notes", "device_id", "recurrence_type"]


def test_locked_fields_cover_every_field_we_write():
    """Each field the payload owns is declared, so a user edit to it cannot survive.

    ``source``, ``task_chips`` and ``managed_by`` are excluded on purpose: they are not
    fields the edit form offers, and locking ``task_chips`` would break the
    ``UpdateChips`` backfill below.

    This is a *completeness* check, not a correctness one, and deliberately so. It
    derives what it expects from the payload's own keys, so it cannot tell you whether a
    field ought to be locked — only that we did not write one and forget to declare it.
    That is the whole design rule here: lock everything we write, except what we patch
    in place. When a new field makes this go red, the fix is to decide which side of
    that rule it falls on and then either declare it or add it to the exclusions above,
    with a reason — not to make the assertion pass.
    """
    action = L.plan_battery_low(
        [],
        device_id="dev1",
        device_name="Front door",
        config_entry_id=CFG,
        name_template=TMPL,
    )
    p = action.payload
    written = set(p) - {"source", "task_chips", "managed_by"}
    assert written == set(p["managed_by"]["locked_fields"])


def test_task_chips_is_not_locked():
    """``UpdateChips`` patches ``task_chips`` through ``update_task``.

    Home Keeper strips locked fields from *every* update, ours included, so locking this
    one would silently stop the chip backfill for a task created before its battery type
    was known.
    """
    action = L.plan_battery_low(
        [],
        device_id="dev1",
        device_name="Front door",
        config_entry_id=CFG,
        name_template=TMPL,
    )
    assert "task_chips" not in action.payload["managed_by"]["locked_fields"]


def test_low_with_dormant_task_arms_it():
    tasks = [_task("dev1", next_due=None)]
    action = L.plan_battery_low(
        tasks, device_id="dev1", device_name="x", config_entry_id=CFG, name_template=TMPL
    )
    assert action == L.ArmTask("task_dev1", "dev1")


def test_low_with_already_armed_task_is_noop():
    tasks = [_task("dev1", next_due="2026-06-01T00:00:00-04:00")]
    action = L.plan_battery_low(
        tasks, device_id="dev1", device_name="x", config_entry_id=CFG, name_template=TMPL
    )
    assert action is None


# ── rechargeable batteries ───────────────────────────────────────────────────
def test_is_rechargeable_matches_label_case_insensitively():
    assert L.is_rechargeable("Rechargeable") is True
    assert L.is_rechargeable("rechargeable") is True
    assert L.is_rechargeable("  Li-ion (Rechargeable)  ") is True
    assert L.is_rechargeable("AAA") is False
    assert L.is_rechargeable("CR2032") is False
    assert L.is_rechargeable(None) is False
    assert L.is_rechargeable(42) is False


def test_low_rechargeable_skipped_creates_no_task():
    # "skip": a low charge on a rechargeable is the owner's business, not a task.
    action = L.plan_battery_low(
        [],
        device_id="phone",
        device_name="Fold7",
        config_entry_id=CFG,
        name_template=TMPL,
        battery_type="Rechargeable",
        battery_quantity=1,
        battery_level=9,
        rechargeable_mode="skip",
    )
    assert action is None


def test_low_rechargeable_deletes_existing_task():
    # An upgrade into "skip" retires a stale replace-battery task.
    tasks = [_task("phone", next_due=None)]
    action = L.plan_battery_low(
        tasks,
        device_id="phone",
        device_name="Fold7",
        config_entry_id=CFG,
        name_template=TMPL,
        battery_type="Rechargeable",
        rechargeable_mode="skip",
    )
    assert action == L.DeleteTask("task_phone", "phone")


def test_low_rechargeable_creates_charge_task():
    # "charge": the valve/lock case — a charge task, named from its own template, with
    # its own kind, chip icon and completion prompt.
    action = L.plan_battery_low(
        [],
        device_id="valve",
        device_name="Bedroom valve",
        config_entry_id=CFG,
        name_template=TMPL,
        charge_name_template=CHARGE_TMPL,
        battery_type="Rechargeable",
        battery_quantity=1,
        battery_level=9,
        rechargeable_mode="charge",
    )
    assert isinstance(action, L.CreateTask)
    p = action.payload
    assert p["name"] == "Charge battery: Bedroom valve"
    assert p["source"]["home_keeper_battery_notes"] == {
        "device_id": "valve",
        "kind": "charge",
    }
    assert p["task_chips"] == [{"label": "1× Rechargeable", "icon": "mdi:battery-charging"}]
    assert p["managed_by"]["completion_prompt"] == "Mark battery as charged?"
    assert p["recurrence_type"] == "triggered"


def test_low_rechargeable_replace_mode_creates_replace_task():
    # "replace": the opt-out for users who track rechargeable replacements by hand.
    action = L.plan_battery_low(
        [],
        device_id="phone",
        device_name="Fold7",
        config_entry_id=CFG,
        name_template=TMPL,
        charge_name_template=CHARGE_TMPL,
        battery_type="Rechargeable",
        rechargeable_mode="replace",
    )
    assert isinstance(action, L.CreateTask)
    assert action.payload["name"] == "Replace battery: Fold7"
    assert action.payload["source"]["home_keeper_battery_notes"]["kind"] == "replace"


def test_disposable_is_unaffected_by_charge_mode():
    # The mode only routes rechargeables — an AAA still gets a replace task.
    action = L.plan_battery_low(
        [],
        device_id="dev1",
        device_name="Front door",
        config_entry_id=CFG,
        name_template=TMPL,
        charge_name_template=CHARGE_TMPL,
        battery_type="AAA",
        rechargeable_mode="charge",
    )
    assert isinstance(action, L.CreateTask)
    assert action.payload["name"] == "Replace battery: Front door"
    assert action.payload["task_chips"] == [{"label": "AAA", "icon": "mdi:battery"}]


def test_task_kind_defaults_to_replace_for_a_legacy_task():
    # Tasks written before kinds existed carry none, and were replace tasks.
    assert L.task_kind(_task("dev1")) == "replace"
    assert L.task_kind({"source": {"home_keeper_battery_notes": {"kind": "charge"}}}) == (
        "charge"
    )
    # An unrecognised value is not trusted into the payload we'd build from it.
    assert L.task_kind({"source": {"home_keeper_battery_notes": {"kind": "nope"}}}) == (
        "replace"
    )


def test_low_recreates_a_task_whose_kind_no_longer_matches():
    # Switching to "charge" converts the stale replace task. The name is locked and
    # Home Keeper strips locked fields from update_task, so it can't be a rename.
    tasks = [_task("valve", next_due=None)]
    action = L.plan_battery_low(
        tasks,
        device_id="valve",
        device_name="Bedroom valve",
        config_entry_id=CFG,
        name_template=TMPL,
        charge_name_template=CHARGE_TMPL,
        battery_type="Rechargeable",
        rechargeable_mode="charge",
    )
    assert isinstance(action, L.RecreateTask)
    assert action.task_id == "task_valve"
    assert action.device_id == "valve"
    assert action.payload["name"] == "Charge battery: Bedroom valve"
    assert action.payload["source"]["home_keeper_battery_notes"]["kind"] == "charge"


def test_low_arms_an_existing_charge_task_rather_than_recreating_it():
    # Once converted, the same charge task is re-armed on every drain — that cycle is
    # the point, and recreating it each time would throw the charge log away.
    tasks = [_charge_task("valve", next_due=None)]
    action = L.plan_battery_low(
        tasks,
        device_id="valve",
        device_name="Bedroom valve",
        config_entry_id=CFG,
        name_template=TMPL,
        charge_name_template=CHARGE_TMPL,
        battery_type="Rechargeable",
        rechargeable_mode="charge",
    )
    assert action == L.ArmTask("task_valve", "valve")


def test_armed_charge_task_is_a_noop():
    tasks = [_charge_task("valve")]
    action = L.plan_battery_low(
        tasks,
        device_id="valve",
        device_name="Bedroom valve",
        config_entry_id=CFG,
        name_template=TMPL,
        charge_name_template=CHARGE_TMPL,
        battery_type="Rechargeable",
        rechargeable_mode="charge",
    )
    assert action is None


def test_not_reported_rechargeable_is_skipped_too():
    # The suspected-dead path honours the same mode (a rechargeable can't be "dead").
    action = L.plan_battery_low(
        [],
        device_id="phone",
        device_name="Fold7",
        config_entry_id=CFG,
        name_template=TMPL,
        battery_type="Rechargeable",
        reason="not_reported",
        last_reported_days=12,
        rechargeable_mode="skip",
    )
    assert action is None


def test_not_reported_rechargeable_charges_when_mode_is_charge():
    # A rechargeable that's gone silent is a flat pack: charge it.
    action = L.plan_battery_low(
        [],
        device_id="valve",
        device_name="Bedroom valve",
        config_entry_id=CFG,
        name_template=TMPL,
        charge_name_template=CHARGE_TMPL,
        battery_type="Rechargeable",
        reason="not_reported",
        last_reported_days=12,
        rechargeable_mode="charge",
    )
    assert isinstance(action, L.CreateTask)
    assert action.payload["name"] == "Charge battery: Bedroom valve"
    assert "not reporting for 12 days" in action.payload["notes"]


# ── the rechargeable_mode option (with its legacy boolean) ───────────────────
def test_resolve_rechargeable_mode_reads_the_mode():
    assert L.resolve_rechargeable_mode({"rechargeable_mode": "charge"}) == "charge"
    assert L.resolve_rechargeable_mode({"rechargeable_mode": "replace"}) == "replace"
    assert L.resolve_rechargeable_mode({"rechargeable_mode": "skip"}) == "skip"


def test_resolve_rechargeable_mode_defaults_to_skip():
    # Nothing configured (and nothing recognisable) leaves rechargeables alone.
    assert L.resolve_rechargeable_mode({}) == "skip"
    assert L.resolve_rechargeable_mode(None) == "skip"
    assert L.resolve_rechargeable_mode({"rechargeable_mode": "bogus"}) == "skip"


def test_resolve_rechargeable_mode_migrates_the_legacy_boolean():
    # skip_rechargeable off meant "a low rechargeable is a task" — which is a *charge*
    # task now that we can say so; on meant skip.
    assert L.resolve_rechargeable_mode({"skip_rechargeable": False}) == "charge"
    assert L.resolve_rechargeable_mode({"skip_rechargeable": True}) == "skip"
    # An explicit mode wins over a boolean left behind next to it.
    assert (
        L.resolve_rechargeable_mode(
            {"skip_rechargeable": False, "rechargeable_mode": "skip"}
        )
        == "skip"
    )


# ── battery cleared ──────────────────────────────────────────────────────────
def test_clear_armed_task_returns_clear_action():
    tasks = [_task("dev1", next_due="2026-06-01T00:00:00-04:00")]
    assert L.plan_battery_cleared(tasks, device_id="dev1") == L.ClearTask("task_dev1", "dev1")
    # A recovery alone is not a replacement; only the replaced event records one.
    assert L.ClearTask("task_dev1", "dev1").replaced is False
    assert L.plan_battery_cleared(tasks, device_id="dev1", replaced=True) == L.ClearTask(
        "task_dev1", "dev1", True
    )


def test_clear_dormant_or_absent_is_noop():
    assert L.plan_battery_cleared([_task("dev1", next_due=None)], device_id="dev1") is None
    assert L.plan_battery_cleared([], device_id="dev1") is None


# ── not reported (suspected dead) ────────────────────────────────────────────
def test_not_reported_with_no_task_creates_armed_task_with_dead_notes():
    action = L.plan_battery_low(
        [],
        device_id="dev1",
        device_name="Hall sensor",
        config_entry_id=CFG,
        name_template=TMPL,
        battery_type="CR2032",
        battery_quantity=1,
        reason="not_reported",
        last_reported_days=12,
    )
    assert isinstance(action, L.CreateTask)
    notes = action.payload["notes"]
    assert "CR2032" in notes
    assert "not reporting for 12 days" in notes
    assert "%" not in notes  # no spurious "was at None%"


def test_not_reported_without_days_still_notes_not_reporting():
    action = L.plan_battery_low(
        [], device_id="d", device_name="x", config_entry_id=CFG,
        name_template=TMPL, reason="not_reported",
    )
    assert isinstance(action, L.CreateTask)
    assert action.payload["notes"] == "not reporting"


def test_not_reported_reuses_existing_task_no_duplicate():
    # A battery already low (armed) that then goes dark must not spawn a second task.
    tasks = [_task("dev1", next_due="2026-06-01T00:00:00-04:00")]
    assert L.plan_battery_low(
        tasks, device_id="dev1", device_name="x", config_entry_id=CFG,
        name_template=TMPL, reason="not_reported",
    ) is None
    # Dormant task -> just re-arm it (keeps history), still no new task.
    dormant = [_task("dev1", next_due=None)]
    assert L.plan_battery_low(
        dormant, device_id="dev1", device_name="x", config_entry_id=CFG,
        name_template=TMPL, reason="not_reported",
    ) == L.ArmTask("task_dev1", "dev1")


# ── reconcile ────────────────────────────────────────────────────────────────
def test_reconcile_creates_arms_and_clears_to_converge():
    tasks = [
        _task("low_known_dormant", next_due=None),       # low now -> arm
        _task("recovered_still_armed", next_due="2026-06-01T00:00:00-04:00"),  # off -> clear
        _task("low_already_armed", next_due="2026-06-01T00:00:00-04:00"),       # low + armed -> noop
    ]
    low = {
        "low_known_dormant": {"name": "A"},
        "low_already_armed": {"name": "B"},
        "brand_new_low": {"name": "C"},                  # no task -> create
    }
    recovered = {"recovered_still_armed"}
    actions = L.plan_reconcile(
        tasks, low, recovered, config_entry_id=CFG, name_template=TMPL
    )

    kinds = {type(a) for a in actions}
    assert L.CreateTask in kinds and L.ArmTask in kinds and L.ClearTask in kinds
    assert L.ArmTask("task_low_known_dormant", "low_known_dormant") in actions
    assert L.ClearTask("task_recovered_still_armed", "recovered_still_armed") in actions
    creates = [a for a in actions if isinstance(a, L.CreateTask)]
    assert len(creates) == 1 and creates[0].device_id == "brand_new_low"
    # The low+armed device produces no action (idempotent).
    assert not any(
        isinstance(a, L.ArmTask) and a.device_id == "low_already_armed" for a in actions
    )


def test_reconcile_does_not_clear_armed_task_for_silent_device():
    # A device that's neither low nor affirmatively recovered (e.g. dead/unknown, so
    # absent from both sets) must keep its armed task — clearing it would record a
    # phantom replacement and fight the not-reported path.
    tasks = [_task("gone_dark", next_due="2026-06-01T00:00:00-04:00")]
    actions = L.plan_reconcile(
        tasks, {}, set(), config_entry_id=CFG, name_template=TMPL
    )
    assert actions == []


def test_reconcile_deletes_rechargeable_task_regardless_of_state():
    # A rechargeable device's task must be retired even when it isn't currently low
    # (recovered/silent → absent from low_devices), which the low/recovered passes
    # alone would miss. Only the rechargeable pass catches it.
    tasks = [
        _task("phone_recovered", next_due=None),                       # dormant, recovered
        _task("phone_low", next_due="2026-06-01T00:00:00-04:00"),      # still armed + low
        _task("aaa_low", next_due="2026-06-01T00:00:00-04:00"),        # disposable, untouched
    ]
    low = {
        "phone_low": {"name": "Fold7", "battery_type": "Rechargeable"},
        "aaa_low": {"name": "Remote", "battery_type": "AAA"},
    }
    actions = L.plan_reconcile(
        tasks,
        low,
        set(),
        config_entry_id=CFG,
        name_template=TMPL,
        rechargeable_mode="skip",
        rechargeable_devices=frozenset({"phone_recovered", "phone_low"}),
    )
    assert L.DeleteTask("task_phone_recovered", "phone_recovered") in actions
    assert L.DeleteTask("task_phone_low", "phone_low") in actions
    # The low rechargeable is deleted exactly once (not also re-armed/duplicated).
    assert sum(isinstance(a, L.DeleteTask) for a in actions) == 2
    assert not any(
        isinstance(a, (L.ArmTask, L.ClearTask)) and a.device_id.startswith("phone")
        for a in actions
    )
    # A disposable battery is unaffected by the rechargeable skip (no delete/arm/clear).
    assert not any(
        isinstance(a, (L.DeleteTask, L.ArmTask, L.ClearTask)) and a.device_id == "aaa_low"
        for a in actions
    )


def test_reconcile_converts_a_low_rechargeable_to_a_charge_task():
    # Switching to "charge" with the device currently low: one RecreateTask, and no
    # stray UpdateChips for the id that's about to stop existing.
    tasks = [_task("valve", next_due=None)]
    actions = L.plan_reconcile(
        tasks,
        {"valve": {"name": "Bedroom valve", "battery_type": "Rechargeable", "battery_quantity": 1}},
        set(),
        config_entry_id=CFG,
        name_template=TMPL,
        charge_name_template=CHARGE_TMPL,
        rechargeable_mode="charge",
        rechargeable_devices=frozenset({"valve"}),
    )
    assert len(actions) == 1
    assert isinstance(actions[0], L.RecreateTask)
    assert actions[0].payload["name"] == "Charge battery: Bedroom valve"
    assert actions[0].payload["task_chips"] == [
        {"label": "1× Rechargeable", "icon": "mdi:battery-charging"}
    ]


def test_reconcile_retires_a_wrong_kind_task_for_a_charged_rechargeable():
    # Same switch, but the device isn't currently low. It must not be re-created armed
    # (nothing is due), so the stale replace task is simply retired; the next drain
    # creates the charge task.
    tasks = [_task("valve", next_due=None)]
    actions = L.plan_reconcile(
        tasks,
        {},
        {"valve"},
        config_entry_id=CFG,
        name_template=TMPL,
        charge_name_template=CHARGE_TMPL,
        rechargeable_mode="charge",
        rechargeable_devices=frozenset({"valve"}),
    )
    assert actions == [L.DeleteTask("task_valve", "valve")]


def test_reconcile_leaves_a_matching_charge_task_alone():
    # A charge task on a recovered rechargeable is cleared, not retired — that's the
    # charge being recorded, which is the whole point of the cycle.
    tasks = [_charge_task("valve")]
    actions = L.plan_reconcile(
        tasks,
        {},
        {"valve"},
        config_entry_id=CFG,
        name_template=TMPL,
        charge_name_template=CHARGE_TMPL,
        rechargeable_mode="charge",
        rechargeable_devices=frozenset({"valve"}),
    )
    assert actions == [L.ClearTask("task_valve", "valve", True)]


def test_reconcile_ignores_foreign_tasks():
    tasks = [_task("dev1", extra_source={"pawsistant": {"x": 1}}, next_due="2026-01-01T00:00:00-04:00")]
    # No low devices, none recovered, and the only task isn't ours -> nothing to do.
    assert L.plan_reconcile(
        tasks, {}, set(), config_entry_id=CFG, name_template=TMPL
    ) == []


def test_malformed_tasks_are_ignored():
    # Defensive: a non-dict entry or a task missing "id" must not match or crash.
    malformed = [
        "not-a-dict",
        {"source": {"home_keeper_battery_notes": {"device_id": "dev1"}}},  # no id
        {"id": "x", "source": {"other": {"device_id": "dev1"}}},  # not ours
    ]
    assert L.task_for_device(malformed, "dev1") is None
    assert L.our_tasks(malformed) == []
    # And a low event for that device creates a fresh task rather than KeyError-ing.
    action = L.plan_battery_low(
        malformed, device_id="dev1", device_name="x", config_entry_id=CFG, name_template=TMPL
    )
    assert isinstance(action, L.CreateTask)


def test_name_template_falls_back_on_bad_template():
    action = L.plan_battery_low(
        [], device_id="d", device_name="Garage", config_entry_id=CFG,
        name_template="Battery {nonexistent}",
    )
    assert isinstance(action, L.CreateTask)
    assert action.payload["name"] == "Replace battery: Garage"


def test_charge_name_template_falls_back_to_the_charge_default():
    # A mis-typed template must not drop the task, and must not fall back to the
    # *replace* wording for a battery we're asking the user to charge.
    action = L.plan_battery_low(
        [], device_id="d", device_name="Garage", config_entry_id=CFG,
        name_template=TMPL,
        charge_name_template="Battery {nonexistent}",
        battery_type="Rechargeable",
        rechargeable_mode="charge",
    )
    assert isinstance(action, L.CreateTask)
    assert action.payload["name"] == "Charge battery: Garage"


# ── build_battery_chip ───────────────────────────────────────────────────────

def test_build_battery_chip_with_quantity():
    chip = L.build_battery_chip("AAA", 2)
    assert chip == {"label": "2× AAA", "icon": "mdi:battery"}


def test_build_battery_chip_without_quantity():
    chip = L.build_battery_chip("CR2032", None)
    assert chip == {"label": "CR2032", "icon": "mdi:battery"}


def test_build_battery_chip_no_type():
    assert L.build_battery_chip(None, 2) is None
    assert L.build_battery_chip("", 2) is None


def test_build_battery_chip_charge_kind_uses_the_charging_icon():
    chip = L.build_battery_chip("Rechargeable", 1, kind="charge")
    assert chip == {"label": "1× Rechargeable", "icon": "mdi:battery-charging"}


# ── task_chips in add_task payload ───────────────────────────────────────────

def test_build_add_task_payload_includes_chip():
    payload = L.build_add_task_payload(
        device_id="dev1",
        device_name="Front door",
        config_entry_id=CFG,
        name_template=TMPL,
        battery_type="AAA",
        battery_quantity=2,
        battery_level=8,
    )
    assert payload["task_chips"] == [{"label": "2× AAA", "icon": "mdi:battery"}]


def test_build_add_task_payload_no_chip_when_type_unknown():
    payload = L.build_add_task_payload(
        device_id="dev1",
        device_name="Front door",
        config_entry_id=CFG,
        name_template=TMPL,
    )
    assert payload["task_chips"] == []


def test_plan_battery_low_creates_task_with_chip():
    action = L.plan_battery_low(
        [],
        device_id="dev1",
        device_name="Garage",
        config_entry_id=CFG,
        name_template=TMPL,
        battery_type="CR2032",
        battery_quantity=1,
    )
    assert isinstance(action, L.CreateTask)
    assert action.payload["task_chips"] == [{"label": "1× CR2032", "icon": "mdi:battery"}]


# ── UpdateChips during reconcile ─────────────────────────────────────────────

def _task_with_chips(device_id, chips, *, next_due="2026-06-11T00:00:00-04:00"):
    t = _task(device_id, next_due=next_due)
    return {**t, "task_chips": chips}


def test_reconcile_emits_update_chips_when_type_becomes_known():
    # Task was created without a chip (battery_type was unknown at the time).
    task = _task("dev1", next_due="2026-06-01T00:00:00-04:00")  # no task_chips
    actions = L.plan_reconcile(
        [task],
        {"dev1": {"name": "Sensor", "battery_type": "AAA", "battery_quantity": 2}},
        set(),
        config_entry_id=CFG,
        name_template=TMPL,
    )
    chip_actions = [a for a in actions if isinstance(a, L.UpdateChips)]
    assert len(chip_actions) == 1
    assert chip_actions[0].task_id == "task_dev1"
    assert chip_actions[0].chips == [{"label": "2× AAA", "icon": "mdi:battery"}]


def test_reconcile_skips_update_chips_when_chips_already_set():
    task = _task_with_chips(
        "dev1", [{"label": "2× AAA", "icon": "mdi:battery"}],
        next_due="2026-06-01T00:00:00-04:00",
    )
    actions = L.plan_reconcile(
        [task],
        {"dev1": {"name": "Sensor", "battery_type": "AAA", "battery_quantity": 2}},
        set(),
        config_entry_id=CFG,
        name_template=TMPL,
    )
    assert not any(isinstance(a, L.UpdateChips) for a in actions)


def test_reconcile_skips_update_chips_when_type_still_unknown():
    task = _task("dev1", next_due="2026-06-01T00:00:00-04:00")
    actions = L.plan_reconcile(
        [task],
        {"dev1": {"name": "Sensor", "battery_type": None}},
        set(),
        config_entry_id=CFG,
        name_template=TMPL,
    )
    assert not any(isinstance(a, L.UpdateChips) for a in actions)


# ── battery stock: normalizing a battery type ────────────────────────────────
def test_normalize_battery_type_trims_and_collapses_whitespace():
    assert L.normalize_battery_type("  AAA  ") == "AAA"
    assert L.normalize_battery_type("CR 2032") == "CR 2032"
    assert L.normalize_battery_type("CR  2032\n") == "CR 2032"


def test_normalize_battery_type_keeps_the_spelling_and_folds_only_the_key():
    assert L.normalize_battery_type("aaa") == "aaa"
    assert L.battery_type_key("AAA") == L.battery_type_key("aaa")


def test_normalize_battery_type_rejects_empty_none_and_non_strings():
    assert L.normalize_battery_type(None) is None
    assert L.normalize_battery_type("") is None
    assert L.normalize_battery_type("   ") is None
    assert L.normalize_battery_type(9) is None
    assert L.normalize_battery_type(["AAA"]) is None


# ── battery stock: the usage note ────────────────────────────────────────────
def test_usage_note_names_the_devices_in_alphabetical_order():
    note = L.usage_note([("Hall remote", 2), ("Front door sensor", 2)])
    assert note == "Used by 2 devices · 4 installed — Front door sensor (2), Hall remote (2)"


def test_usage_note_is_singular_for_one_device_and_one_cell():
    assert L.usage_note([("Front door sensor", 1)]) == (
        "Used by 1 device · 1 installed — Front door sensor (1)"
    )


def test_usage_note_counts_the_devices_it_does_not_name():
    entries = [(f"Sensor {index}", 1) for index in range(1, 9)]
    note = L.usage_note(entries)
    assert "Used by 8 devices · 8 installed" in note
    assert "Sensor 6 (1)" in note
    assert "Sensor 7" not in note
    assert note.endswith("+2 more")


def test_usage_note_without_a_device_says_so():
    assert L.usage_note([]) == "Not used by any device"


# ── battery stock: the part list we want ─────────────────────────────────────
def _device(name, battery_type, quantity=1, *, batteries=None):
    record = {
        "name": name,
        "battery_type": battery_type,
        "battery_quantity": quantity,
        "rechargeable": L.is_rechargeable(battery_type),
    }
    if batteries is not None:
        record["batteries"] = batteries
    return record


def _battery(battery_type, quantity=1):
    return {
        "battery_type": battery_type,
        "battery_quantity": quantity,
        "rechargeable": L.is_rechargeable(battery_type),
    }


def _stored_part(part_id, name, *, notes="", stock=None):
    return {"id": part_id, "name": name, "type": "consumable", "notes": notes, "stock": stock}


def test_desired_parts_makes_one_consumable_part_per_type():
    parts = L.desired_parts(
        {
            "d1": _device("Front door sensor", "AAA", 2),
            "d2": _device("Kitchen remote", "AA", 1),
        },
        [],
    )
    assert [part["name"] for part in parts] == ["AA", "AAA"]
    assert {part["type"] for part in parts} == {"consumable"}
    assert parts[1]["notes"] == "Used by 1 device · 2 installed — Front door sensor (2)"
    assert "id" not in parts[0]


def test_desired_parts_collapses_types_that_differ_by_case_or_space():
    parts = L.desired_parts(
        {
            "d1": _device("Front door sensor", "AAA", 2),
            "d2": _device("Hall remote", " aaa ", 2),
        },
        [],
    )
    assert len(parts) == 1
    assert parts[0]["name"] == "AAA"
    assert parts[0]["notes"] == (
        "Used by 2 devices · 4 installed — Front door sensor (2), Hall remote (2)"
    )


def test_desired_parts_echoes_the_stored_part_id_and_name():
    stored = [_stored_part("p1", "AAA", notes="stale")]
    parts = L.desired_parts({"d1": _device("Front door sensor", "aaa", 2)}, stored)
    assert parts[0]["id"] == "p1"
    assert parts[0]["name"] == "AAA"


def test_desired_parts_keeps_a_counted_type_no_device_uses():
    stored = [_stored_part("p1", "CR2032", notes="old", stock=4)]
    parts = L.desired_parts({"d1": _device("Kitchen remote", "AA", 1)}, stored)
    assert [part["name"] for part in parts] == ["AA", "CR2032"]
    assert parts[1]["notes"] == "Not used by any device"


def test_desired_parts_drops_an_uncounted_type_no_device_uses():
    stored = [_stored_part("p1", "CR2032")]
    parts = L.desired_parts({"d1": _device("Kitchen remote", "AA", 1)}, stored)
    assert [part["name"] for part in parts] == ["AA"]


def test_desired_parts_leaves_out_a_rechargeable_and_an_unknown_type():
    parts = L.desired_parts(
        {
            "d1": _device("Hallway lock", "Rechargeable", 1),
            "d2": _device("Old sensor", None),
            "d3": _device("Kitchen remote", "AA", 1),
        },
        [],
    )
    assert [part["name"] for part in parts] == ["AA"]


def test_desired_parts_counts_both_entries_of_one_device():
    device = _device(
        "Weather station",
        "AA",
        2,
        batteries=[_battery("AA", 2), _battery("AAA", 3)],
    )
    parts = L.desired_parts({"d1": device}, [])
    assert [part["name"] for part in parts] == ["AA", "AAA"]
    assert parts[0]["notes"] == "Used by 1 device · 2 installed — Weather station (2)"
    assert parts[1]["notes"] == "Used by 1 device · 3 installed — Weather station (3)"


# ── battery stock: the plan ──────────────────────────────────────────────────
def _asset(parts, *, name="Batteries", asset_id="asset1"):
    return {
        "id": asset_id,
        "name": name,
        "parts": parts,
        "source": {"home_keeper_battery_notes": {"role": "battery_stock"}},
        "managed_by": {"integration": "home_keeper_battery_notes"},
    }


def _plan(assets, tasks, devices, *, appliance_name="Batteries"):
    return L.plan_stock_reconcile(
        assets,
        tasks,
        devices,
        config_entry_id=CFG,
        appliance_name=appliance_name,
    )


def test_plan_without_an_appliance_creates_one_with_its_parts():
    actions = _plan([], [], {"d1": _device("Front door sensor", "AAA", 2)})
    assert len(actions) == 1
    action = actions[0]
    assert isinstance(action, L.EnsureAsset)
    assert action.payload["name"] == "Batteries"
    assert action.payload["kind"] == "virtual"
    assert action.payload["source"] == {
        "home_keeper_battery_notes": {"role": "battery_stock"}
    }
    managed = action.payload["managed_by"]
    assert managed["integration"] == "home_keeper_battery_notes"
    assert managed["config_entry_id"] == CFG
    assert managed["deletion_protected"] is True
    assert managed["locked_fields"] == ["name", "parts"]
    assert [part["name"] for part in action.payload["parts"]] == ["AAA"]


def test_plan_ignores_an_appliance_that_is_not_ours():
    theirs = {"id": "a9", "name": "Batteries", "parts": [], "source": {"other": {}}}
    assert L.find_our_asset([theirs]) is None
    assert isinstance(_plan([theirs], [], {})[0], L.EnsureAsset)


def test_plan_renames_the_appliance_when_the_option_changes():
    asset = _asset([_stored_part("p1", "AAA", notes="Not used by any device", stock=2)])
    actions = _plan([asset], [], {}, appliance_name="Battery drawer")
    assert actions == [L.UpdateManagedAsset("asset1", name="Battery drawer", parts=None)]


def test_plan_writes_the_parts_when_a_type_appears():
    asset = _asset([])
    actions = _plan([asset], [], {"d1": _device("Front door sensor", "AAA", 2)})
    assert len(actions) == 1
    assert isinstance(actions[0], L.UpdateManagedAsset)
    assert actions[0].name is None
    assert [part["name"] for part in actions[0].parts] == ["AAA"]


def test_plan_links_a_replace_task_for_the_quantity_the_device_holds():
    notes = "Used by 1 device · 2 installed — Front door sensor (2)"
    asset = _asset([_stored_part("p1", "AAA", notes=notes)])
    task = _task("d1")
    actions = _plan([asset], [task], {"d1": _device("Front door sensor", "AAA", 2)})
    assert actions == [L.LinkConsumable("task_d1", "asset1", "p1", 2)]


def test_plan_links_one_cell_when_the_device_reports_no_quantity():
    notes = "Used by 1 device · 1 installed — Front door sensor (1)"
    asset = _asset([_stored_part("p1", "AAA", notes=notes)])
    task = _task("d1")
    actions = _plan([asset], [task], {"d1": _device("Front door sensor", "AAA", None)})
    assert actions == [L.LinkConsumable("task_d1", "asset1", "p1", 1)]


def test_plan_is_idempotent_on_a_second_pass():
    asset = _asset(
        [
            {
                "id": "p1",
                "name": "AAA",
                "type": "consumable",
                "notes": "Used by 1 device · 2 installed — Front door sensor (2)",
                "stock": 4,
            }
        ]
    )
    task = _task("d1")
    task["source"]["part"] = {
        "asset_id": "asset1",
        "part_id": "p1",
        "manual": True,
        "quantity": 2,
    }
    assert _plan([asset], [task], {"d1": _device("Front door sensor", "AAA", 2)}) == []


def test_plan_relinks_when_the_quantity_changes():
    asset = _asset(
        [
            {
                "id": "p1",
                "name": "AAA",
                "type": "consumable",
                "notes": "Used by 1 device · 2 installed — Front door sensor (2)",
                "stock": 4,
            }
        ]
    )
    task = _task("d1")
    task["source"]["part"] = {
        "asset_id": "asset1",
        "part_id": "p1",
        "manual": True,
        "quantity": 1,
    }
    actions = _plan([asset], [task], {"d1": _device("Front door sensor", "AAA", 2)})
    assert L.LinkConsumable("task_d1", "asset1", "p1", 2) in actions


def test_plan_never_links_a_charge_task():
    notes = "Used by 1 device · 2 installed — Hallway lock (2)"
    asset = _asset([_stored_part("p1", "AAA", notes=notes)])
    charge = _charge_task("d1")
    actions = _plan([asset], [charge], {"d1": _device("Hallway lock", "AAA", 2)})
    assert actions == []


def test_plan_unlinks_a_charge_task_that_carries_a_link():
    notes = "Used by 1 device · 2 installed — Hallway lock (2)"
    asset = _asset([_stored_part("p1", "AAA", notes=notes)])
    charge = _charge_task("d1")
    charge["source"]["part"] = {"asset_id": "asset1", "part_id": "p1", "manual": True}
    actions = _plan([asset], [charge], {"d1": _device("Hallway lock", "AAA", 2)})
    # The link goes, and the task gets our chip back, with the charging icon.
    assert actions == [
        L.UnlinkConsumable("task_d1"),
        L.UpdateChips(
            "task_d1", "d1", [{"label": "2× AAA", "icon": "mdi:battery-charging"}]
        ),
    ]


def test_plan_unlinks_a_task_whose_device_is_gone():
    asset = _asset(
        [_stored_part("p1", "AAA", notes="Not used by any device", stock=4)]
    )
    task = _task("d1")
    task["source"]["part"] = {"asset_id": "asset1", "part_id": "p1", "manual": True}
    actions = _plan([asset], [task], {})
    # The chip comes back from the part the link named, 1 cell when it said none.
    assert actions == [
        L.UnlinkConsumable("task_d1"),
        L.UpdateChips("task_d1", "d1", [{"label": "1× AAA", "icon": "mdi:battery"}]),
    ]


def test_plan_leaves_an_unlinked_task_with_an_unknown_type_alone():
    asset = _asset(
        [_stored_part("p1", "AAA", notes="Not used by any device", stock=4)]
    )
    task = _task("d1")
    actions = _plan([asset], [task], {"d1": _device("Old sensor", None)})
    assert actions == []


def test_plan_links_a_two_entry_device_to_the_larger_quantity():
    asset = _asset(
        [
            _stored_part(
                "p1", "AA", notes="Used by 1 device · 2 installed — Weather station (2)"
            ),
            _stored_part(
                "p2",
                "AAA",
                notes="Used by 1 device · 3 installed — Weather station (3)",
            ),
        ]
    )
    task = _task("d1")
    device = _device(
        "Weather station",
        "AA",
        2,
        batteries=[_battery("AA", 2), _battery("AAA", 3)],
    )
    actions = _plan([asset], [task], {"d1": device})
    assert L.LinkConsumable("task_d1", "asset1", "p2", 3) in actions


def test_plan_waits_for_the_part_before_it_links():
    # The type is new, so the part has no id yet. The link follows the write.
    asset = _asset([])
    task = _task("d1")
    actions = _plan([asset], [task], {"d1": _device("Front door sensor", "AAA", 2)})
    assert len(actions) == 1
    assert isinstance(actions[0], L.UpdateManagedAsset)


# ── battery stock: one chip on a linked task ─────────────────────────────────
_AAA_NOTES = "Used by 1 device · 2 installed — Front door sensor (2)"
_AAA_CHIP = {"label": "2× AAA", "icon": "mdi:battery"}


def _linked_task(device_id, *, chips=None, quantity=2):
    task = _task(device_id)
    task["source"]["part"] = {
        "asset_id": "asset1",
        "part_id": "p1",
        "manual": True,
        "quantity": quantity,
    }
    if chips is not None:
        task["task_chips"] = chips
    return task


def test_plan_clears_our_chip_once_the_link_is_stored():
    # Home Keeper's part chip says the same thing, and it opens the part.
    asset = _asset([_stored_part("p1", "AAA", notes=_AAA_NOTES)])
    task = _linked_task("d1", chips=[_AAA_CHIP])
    actions = _plan([asset], [task], {"d1": _device("Front door sensor", "AAA", 2)})
    assert actions == [L.UpdateChips("task_d1", "d1", [])]


def test_plan_keeps_our_chip_while_the_link_is_only_being_written():
    # A refused link must not leave the task with no chip at all, so the chip is
    # cleared on a later pass, once the link is stored.
    asset = _asset([_stored_part("p1", "AAA", notes=_AAA_NOTES)])
    task = {**_task("d1"), "task_chips": [_AAA_CHIP]}
    actions = _plan([asset], [task], {"d1": _device("Front door sensor", "AAA", 2)})
    assert actions == [L.LinkConsumable("task_d1", "asset1", "p1", 2)]


def test_plan_keeps_our_chip_while_a_changed_link_is_being_written():
    asset = _asset([_stored_part("p1", "AAA", notes=_AAA_NOTES)])
    task = _linked_task("d1", chips=[_AAA_CHIP], quantity=1)
    actions = _plan([asset], [task], {"d1": _device("Front door sensor", "AAA", 2)})
    assert actions == [L.LinkConsumable("task_d1", "asset1", "p1", 2)]


def test_plan_leaves_a_charge_task_its_chip():
    notes = "Used by 1 device · 2 installed — Hallway lock (2)"
    asset = _asset([_stored_part("p1", "AAA", notes=notes)])
    charge = {
        **_charge_task("d1"),
        "task_chips": [{"label": "2× AAA", "icon": "mdi:battery-charging"}],
    }
    assert _plan([asset], [charge], {"d1": _device("Hallway lock", "AAA", 2)}) == []


def test_plan_does_not_restore_a_chip_the_task_still_has():
    asset = _asset([_stored_part("p1", "AAA", notes="Not used by any device", stock=4)])
    task = _linked_task("d1", chips=[_AAA_CHIP])
    actions = _plan([asset], [task], {"d1": _device("Front door sensor", None)})
    assert actions == [L.UnlinkConsumable("task_d1")]


def test_plan_restores_the_chip_from_the_link_when_the_device_is_gone():
    # A device known only from an event is not in the snapshot after a restart.
    asset = _asset([_stored_part("p1", "AAA", notes="Not used by any device", stock=4)])
    task = _linked_task("d1", chips=[])
    assert _plan([asset], [task], {}) == [
        L.UnlinkConsumable("task_d1"),
        L.UpdateChips("task_d1", "d1", [_AAA_CHIP]),
    ]


def test_plan_restores_the_chip_from_the_link_when_the_type_is_unknown():
    asset = _asset([_stored_part("p1", "AAA", notes="Not used by any device", stock=4)])
    task = _linked_task("d1", chips=[], quantity=2.0)
    actions = _plan([asset], [task], {"d1": _device("Old sensor", None)})
    assert actions == [
        L.UnlinkConsumable("task_d1"),
        L.UpdateChips("task_d1", "d1", [_AAA_CHIP]),
    ]


def test_plan_prefers_the_device_battery_over_the_link():
    # The device now takes a rechargeable, so the task is a charge task and the
    # restored chip names what the device reports, not the part it used to take.
    asset = _asset([_stored_part("p1", "AAA", notes="Not used by any device", stock=4)])
    charge = _charge_task("d1")
    charge["source"]["part"] = {"asset_id": "asset1", "part_id": "p1", "quantity": 2}
    actions = _plan([asset], [charge], {"d1": _device("Hallway lock", "Rechargeable", 1)})
    assert actions == [
        L.UnlinkConsumable("task_d1"),
        L.UpdateChips(
            "task_d1", "d1", [{"label": "1× Rechargeable", "icon": "mdi:battery-charging"}]
        ),
    ]


def test_plan_restores_no_chip_when_the_linked_part_is_gone_too():
    asset = _asset([])
    task = _linked_task("d1", chips=[])
    assert _plan([asset], [task], {}) == [L.UnlinkConsumable("task_d1")]


def test_reconcile_backfills_no_chip_on_a_linked_task():
    task = _linked_task("d1")
    task["next_due"] = "2026-06-01T00:00:00-04:00"
    actions = L.plan_reconcile(
        [task],
        {"d1": {"name": "Sensor", "battery_type": "AAA", "battery_quantity": 2}},
        set(),
        config_entry_id=CFG,
        name_template=TMPL,
    )
    assert not any(isinstance(a, L.UpdateChips) for a in actions)


# ── a recovery that waits for its replacement ────────────────────────────────
def _dormant(**extra):
    return {**_task("dev1", next_due=None), **extra}


def test_unconfirmed_recovery_needs_a_skip_newer_than_the_last_completion():
    skip = {"ts": "2026-11-02T10:00:00+00:00"}
    assert not L.has_unconfirmed_recovery(_dormant())
    assert L.has_unconfirmed_recovery(_dormant(skips=[skip]))
    done_after = {"last_completed": "2026-11-03T10:00:00+00:00", "skips": [skip]}
    assert not L.has_unconfirmed_recovery(_dormant(**done_after))
    done_before = {"last_completed": "2026-11-01T10:00:00+00:00", "skips": [skip]}
    assert L.has_unconfirmed_recovery(_dormant(**done_before))


def test_replaced_clears_a_dormant_task_with_an_unconfirmed_recovery():
    skip = [{"ts": "2026-11-02T10:00:00+00:00"}]
    tasks = [_dormant(skips=skip)]
    assert L.plan_battery_cleared(tasks, device_id="dev1", replaced=True) == L.ClearTask(
        "task_dev1", "dev1", True
    )
    # A recovery alone never acts on a dormant task.
    assert L.plan_battery_cleared(tasks, device_id="dev1") is None


def test_replacement_jump_starts_at_or_below_the_low_threshold():
    def event(level, previous, low=15):
        return {
            "battery_level": level,
            "previous_battery_level": previous,
            "battery_low_threshold": low,
        }

    assert L.is_replacement_jump(event(95, 10))
    assert L.is_replacement_jump(event(60, 15))
    assert not L.is_replacement_jump(event(90, 60))
    assert not L.is_replacement_jump(event(100, 0))  # no level: sent on every recovery
    assert not L.is_replacement_jump({})
    assert not L.is_replacement_jump(event("unknown", 10))


def test_a_skip_and_a_completion_with_the_same_timestamp_owe_nothing():
    # Home Keeper stamps a skip and a completion with its own clock, so a tie can
    # only come from a completion back-dated to the exact microsecond of a skip. The
    # comparison is strict, so a tie reads as "nothing owed". It never invents a
    # second completion.
    stamp = "2026-11-02T10:00:00.123456+00:00"
    task = _dormant(skips=[{"ts": stamp}], last_completed=stamp)
    assert not L.has_unconfirmed_recovery(task)


def test_recovery_of_a_charge_task_records_a_charge():
    tasks = [_charge_task("valve")]
    assert L.plan_battery_cleared(tasks, device_id="valve") == L.ClearTask(
        "task_valve", "valve", True
    )


def test_reconcile_recovery_of_a_charge_task_records_a_charge():
    tasks = [_charge_task("valve")]
    actions = L.plan_reconcile(
        tasks, {}, {"valve"}, config_entry_id=CFG, name_template=TMPL
    )
    assert actions == [L.ClearTask("task_valve", "valve", True)]


def test_reconcile_recovery_of_a_replace_task_records_no_completion():
    tasks = [_task("dev1")]
    actions = L.plan_reconcile(
        tasks, {}, {"dev1"}, config_entry_id=CFG, name_template=TMPL
    )
    assert actions == [L.ClearTask("task_dev1", "dev1", False)]


# ── battery stock: the list of links (Home Keeper 0.35.0 and later) ──────────
_THEIRS = {"asset_id": "asset9", "part_id": "p9", "quantity": 3}


def _list_task(*links, chips=()):
    task = {**_task("d1"), "task_chips": list(chips)}
    task["source"]["parts"] = list(links)
    return task


def _battery_link(part_id, quantity=2):
    return {"asset_id": "asset1", "part_id": part_id, "quantity": quantity}


def _two_type_asset():
    return _asset(
        [
            _stored_part("p1", "AAA", notes=_AAA_NOTES),
            _stored_part("p2", "AA", notes="Not used by any device", stock=4),
        ]
    )


_FRONT_DOOR = {"d1": _device("Front door sensor", "AAA", 2)}


def test_plan_reads_the_link_list():
    asset = _two_type_asset()
    assert _plan([asset], [_list_task(_battery_link("p1"))], _FRONT_DOOR) == []
    chipped = _list_task(_battery_link("p1"), chips=[_AAA_CHIP])
    assert _plan([asset], [chipped], _FRONT_DOOR) == [L.UpdateChips("task_d1", "d1", [])]


def test_the_link_list_wins_over_an_old_link():
    task = _list_task(_battery_link("p1"))
    task["source"]["part"] = _battery_link("p2")
    assert _plan([_two_type_asset()], [task], _FRONT_DOOR) == []


def test_plan_survives_a_malformed_link_list():
    for bad in (None, "p1", ["p1", None]):
        task = _list_task()
        task["source"]["parts"] = bad
        assert _plan([_two_type_asset()], [task], _FRONT_DOOR) == [
            L.LinkConsumable("task_d1", "asset1", "p1", 2)
        ]


def test_plan_adds_our_link_beside_a_link_the_user_added():
    (action,) = _plan([_two_type_asset()], [_list_task(_THEIRS)], _FRONT_DOOR)
    assert action == L.LinkConsumable("task_d1", "asset1", "p1", 2, (_THEIRS,))
    assert action.parts == [_battery_link("p1"), _THEIRS]


def test_plan_moves_our_link_when_the_type_changes():
    task = _list_task(_THEIRS, _battery_link("p2"))
    (action,) = _plan([_two_type_asset()], [task], _FRONT_DOOR)
    assert action.parts == [_battery_link("p1"), _THEIRS]


def test_plan_keeps_a_second_battery_type_the_user_added():
    # A device with 2 battery types: we link 1 of them, and the user adds the other.
    asset = _two_type_asset()
    task = _list_task(_battery_link("p1"), _battery_link("p2", 1))
    assert _plan([asset], [task], _FRONT_DOOR) == []
    task = _list_task(_battery_link("p1", 1), _battery_link("p2", 1))
    (action,) = _plan([asset], [task], _FRONT_DOOR)
    assert action.parts == [_battery_link("p1"), _battery_link("p2", 1)]


def test_plan_unlinks_only_our_link():
    asset = _asset([_stored_part("p1", "AAA", notes="Not used by any device", stock=4)])
    unlink, chip = _plan([asset], [_list_task(_THEIRS, _battery_link("p1"))], {})
    assert unlink == L.UnlinkConsumable("task_d1", (_THEIRS,))
    assert unlink.parts == [_THEIRS]
    assert chip == L.UpdateChips("task_d1", "d1", [_AAA_CHIP])
    assert _plan([asset], [_list_task(_THEIRS)], {}) == []


def test_plan_unlinks_nothing_when_it_cannot_tell_which_link_is_ours():
    asset = _asset(
        [
            _stored_part("p1", "AAA", notes="Not used by any device", stock=4),
            _stored_part("p2", "AA", notes="Not used by any device", stock=4),
        ]
    )
    task = _list_task(_battery_link("p1"), _battery_link("p2"))
    assert _plan([asset], [task], {}) == []


def test_plan_never_replaces_an_old_link_the_user_made():
    # Before 0.35.0 a task takes 1 link, so a link of ours would replace this one.
    task = _task("d1")
    task["source"]["part"] = {**_THEIRS, "manual": True}
    assert _plan([_two_type_asset()], [task], _FRONT_DOOR) == []
    assert _plan([_asset([])], [task], {}) == []


def test_reconcile_backfills_no_chip_on_a_task_with_a_link_list():
    task = _list_task(_battery_link("p1"))
    actions = L.plan_reconcile(
        [task],
        {"d1": {"name": "Sensor", "battery_type": "AAA", "battery_quantity": 2}},
        set(),
        config_entry_id=CFG,
        name_template=TMPL,
    )
    assert not any(isinstance(a, L.UpdateChips) for a in actions)
