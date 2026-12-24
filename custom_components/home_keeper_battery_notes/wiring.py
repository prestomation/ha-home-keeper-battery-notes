"""Home Assistant wiring for the Battery Notes glue.

Turns the pure decisions in :mod:`logic` into Home Keeper service calls, and wires
Battery Notes events + a startup reconcile to drive them. Everything that crosses to
another integration is guarded with ``has_service`` so we degrade gracefully when
Home Keeper (or Battery Notes) isn't present.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_STATE_CHANGED
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.translation import async_get_translations

from . import logic
from .const import (
    BN_BATTERY_LEVEL_DEVICE_CLASS,
    BN_BATTERY_LOW_DEVICE_CLASS,
    BN_DOMAIN,
    BN_EVENT_INCREASED,
    BN_EVENT_NOT_REPORTED,
    BN_EVENT_REPLACED,
    BN_EVENT_THRESHOLD,
    BN_FIELD_DAYS_LAST_REPORTED,
    BN_FIELD_RAISE_EVENTS,
    BN_SERVICE_CHECK_LAST_REPORTED,
    BN_SERVICE_SET_REPLACED,
    DEFAULT_CHARGE_NAME_TEMPLATE,
    DEFAULT_CLEAR_ON_RECOVERY,
    DEFAULT_NAME_TEMPLATE,
    DEFAULT_NOT_REPORTED_DAYS,
    DEFAULT_STOCK_APPLIANCE_NAME,
    DEFAULT_STOCK_ENABLED,
    DEFAULT_TREAT_NOT_REPORTED,
    DEFAULT_TWO_WAY,
    DOMAIN,
    FIELD_BATTERY_LEVEL,
    FIELD_BATTERY_LOW,
    FIELD_BATTERY_QUANTITY,
    FIELD_BATTERY_TYPE,
    FIELD_DEVICE_ID,
    FIELD_DEVICE_NAME,
    FIELD_LAST_REPORTED_DAYS,
    HK_DOMAIN,
    HK_ERROR_NOT_LOADED,
    HK_EVENT_REGISTER_COMPANIONS,
    HK_EVENT_TASK_COMPLETED,
    HK_SERVICE_ADD_ASSET,
    HK_SERVICE_LIST_ASSETS,
    HK_SERVICE_REGISTER_COMPANION,
    HK_SERVICE_SET_TASK_CONSUMABLE,
    HK_SERVICE_UPDATE_MANAGED_ASSET,
    KIND_CHARGE,
    OPT_CHARGE_NAME_TEMPLATE,
    OPT_CLEAR_ON_RECOVERY,
    OPT_NAME_TEMPLATE,
    OPT_NOT_REPORTED_DAYS,
    OPT_STOCK_APPLIANCE_NAME,
    OPT_STOCK_ENABLED,
    OPT_TREAT_NOT_REPORTED,
    OPT_TWO_WAY,
    ORIGIN,
    SOURCE_NS,
    STOCK_DEVICE_KEY,
)

# How often the glue asks Battery Notes to re-check which batteries have stopped
# reporting. Battery Notes only computes "not reported" on demand (no continuous
# sensor), so we drive its check action on this cadence; a dead battery is days-scale
# news, so daily is plenty and cheap.
_NOT_REPORTED_SCAN_INTERVAL = timedelta(days=1)

# A Home Keeper reload takes about a second. A slower one starts a reconcile of ours
# when it is done, so this limit only stops a pass from holding the lock.
_HK_LOAD_TIMEOUT = 10
# The states of a Home Keeper entry that do not become loaded in that time.
_HK_STUCK_STATES = (
    ConfigEntryState.SETUP_ERROR,
    ConfigEntryState.SETUP_RETRY,
    ConfigEntryState.MIGRATION_ERROR,
    ConfigEntryState.FAILED_UNLOAD,
)

_LOGGER = logging.getLogger(__name__)


def _as_level(state: str) -> tuple[float, str] | None:
    """Parse a battery-level state, or ``None`` when it isn't one.

    A silent battery reads ``unknown``/``unavailable``, and nothing stops an upstream
    from putting some other placeholder there — note one of those as a level and the
    task would read *"was at unavailable%"*. Anything that isn't a finite number is
    therefore no level at all. Returns the parsed value (to compare two of them)
    alongside the original text, so the note reads exactly as the sensor does.
    """
    try:
        value = float(state)
    except (TypeError, ValueError):
        return None
    return (value, state) if math.isfinite(value) else None


class BatteryNotesGlue:
    """Listens to Battery Notes and drives Home Keeper triggered tasks."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        # Serialize the list-tasks → decide → execute span so two rapid Battery
        # Notes events (it re-fires on coordinator refresh) can't both read an empty
        # task list and each create a task. The glue is stateless, so this lock is
        # the only thing preventing a create/create interleave.
        self._lock = asyncio.Lock()
        # Set while we're waiting for HA to finish starting; see _cancel_start_listener.
        self._cancel_started: CALLBACK_TYPE | None = None
        # What a Battery Notes event said about a device the entity registry has no
        # battery sensor for. The registry is the source of truth and wins on every
        # device it holds; this only fills the gap between an event and the entity
        # behind it, so the battery pool does not lose a type between two events. It
        # is memory only, and a restart rebuilds it from the registry.
        self._event_devices: dict[str, dict[str, Any]] = {}

    # ── options ──────────────────────────────────────────────────────────────
    @property
    def _name_template(self) -> str:
        return self.entry.options.get(OPT_NAME_TEMPLATE, DEFAULT_NAME_TEMPLATE)

    @property
    def _two_way(self) -> bool:
        return self.entry.options.get(OPT_TWO_WAY, DEFAULT_TWO_WAY)

    @property
    def _clear_on_recovery(self) -> bool:
        return self.entry.options.get(OPT_CLEAR_ON_RECOVERY, DEFAULT_CLEAR_ON_RECOVERY)

    @property
    def _treat_not_reported(self) -> bool:
        return self.entry.options.get(
            OPT_TREAT_NOT_REPORTED, DEFAULT_TREAT_NOT_REPORTED
        )

    @property
    def _not_reported_days(self) -> int:
        return int(
            self.entry.options.get(OPT_NOT_REPORTED_DAYS, DEFAULT_NOT_REPORTED_DAYS)
        )

    @property
    def _rechargeable_mode(self) -> str:
        return logic.resolve_rechargeable_mode(self.entry.options)

    @property
    def _charge_name_template(self) -> str:
        return self.entry.options.get(
            OPT_CHARGE_NAME_TEMPLATE, DEFAULT_CHARGE_NAME_TEMPLATE
        )

    @property
    def _stock_enabled(self) -> bool:
        return self.entry.options.get(OPT_STOCK_ENABLED, DEFAULT_STOCK_ENABLED)

    async def _stock_appliance_name(self) -> str:
        """The appliance name: the option when the user typed one, else a translation.

        Home Keeper stores the name as plain text, so the glue picks the language.
        An empty option, or the English default that the options form used to save,
        means no name was typed.
        """
        name = str(self.entry.options.get(OPT_STOCK_APPLIANCE_NAME) or "").strip()
        if name and name != DEFAULT_STOCK_APPLIANCE_NAME:
            return name
        translations = await async_get_translations(
            self.hass, self.hass.config.language, "device", [DOMAIN]
        )
        return (
            translations.get(f"component.{DOMAIN}.device.{STOCK_DEVICE_KEY}.name")
            or DEFAULT_STOCK_APPLIANCE_NAME
        )

    # ── lifecycle ────────────────────────────────────────────────────────────
    async def async_setup(self) -> None:
        """Subscribe to events and schedule the startup reconcile."""
        bus = self.hass.bus
        self.entry.async_on_unload(
            bus.async_listen(BN_EVENT_THRESHOLD, self._on_threshold)
        )
        self.entry.async_on_unload(
            bus.async_listen(BN_EVENT_REPLACED, self._on_replaced)
        )
        self.entry.async_on_unload(
            bus.async_listen(BN_EVENT_INCREASED, self._on_increased)
        )
        self.entry.async_on_unload(
            bus.async_listen(BN_EVENT_NOT_REPORTED, self._on_not_reported)
        )
        self.entry.async_on_unload(
            bus.async_listen(HK_EVENT_TASK_COMPLETED, self._on_hk_completed)
        )
        # Announce this glue to Home Keeper's companion discovery so it shows up under
        # Home Keeper's Settings → Companions as a connected pairing (with a Configure
        # link back to our options). Register now, and again whenever Home Keeper asks
        # companions to re-announce (covers Home Keeper starting after us).
        self.entry.async_on_unload(
            bus.async_listen(HK_EVENT_REGISTER_COMPANIONS, self._on_register_request)
        )
        # Battery Notes fires its threshold event only when a new battery reading
        # crosses the threshold. A changed threshold reloads its entry and turns the
        # low sensor on or off with no event, so the sensor itself is watched too.
        self.entry.async_on_unload(
            bus.async_listen(
                EVENT_STATE_CHANGED,
                self._on_low_sensor_changed,
                event_filter=self._is_low_sensor_flip,
            )
        )
        await self._register_companion()

        # Poll Battery Notes for batteries that have stopped reporting (opt-in). The
        # timer fires the check on a cadence; the resulting events flow to
        # _on_not_reported. Only armed when the option is on (setup re-runs on an
        # options change), so a disabled glue schedules nothing.
        if self._treat_not_reported:
            self.entry.async_on_unload(
                async_track_time_interval(
                    self.hass,
                    self._check_not_reported,
                    _NOT_REPORTED_SCAN_INTERVAL,
                )
            )

        # Reconcile once everything is up. after_dependencies only orders setup; it
        # doesn't guarantee Battery Notes' entities or Home Keeper's services exist
        # yet, so wait for HA-started (or run now if we're already past start-up).
        if self.hass.is_running:
            await self._reconcile()
            await self._check_not_reported()
        else:
            self._cancel_started = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, self._on_started
            )
            self.entry.async_on_unload(self._cancel_start_listener)

    @callback
    def _cancel_start_listener(self) -> None:
        """Drop the HA-started listener, but only while it is still registered.

        ``async_listen_once`` removes its own listener when the event fires, so handing
        its canceller straight to ``async_on_unload`` makes the next unload — the first
        options change after a restart — remove it a second time, which Home Assistant
        logs as an ``Unable to remove unknown job listener`` error with a traceback.
        """
        if self._cancel_started is not None:
            self._cancel_started()
            self._cancel_started = None

    async def _on_started(self, _event: Event) -> None:
        self._cancel_started = None  # fired, so Home Assistant has already removed it
        await self._reconcile()
        await self._check_not_reported()

    @callback
    def _is_low_sensor_flip(self, event_data: Any) -> bool:
        """True when a Battery Notes low sensor now reads "on" or "off" and changed.

        Runs for every state change in Home Assistant, so the cheap checks come first
        and the registry is read last. A move *to* ``unavailable``/``unknown`` is
        not a flip: that is a silent battery, and the not-reported path owns it. A
        move *from* one is a flip, because a reload goes unavailable -> on.
        """
        entity_id = event_data.get("entity_id", "")
        if not entity_id.startswith("binary_sensor."):
            return False
        new = event_data.get("new_state")
        old = event_data.get("old_state")
        if new is None or old is None:
            return False
        if new.state not in ("on", "off"):
            return False
        if old.state == new.state:
            return False
        entity = er.async_get(self.hass).async_get(entity_id)
        if entity is None or entity.platform != BN_DOMAIN:
            return False
        return (entity.device_class or entity.original_device_class) == (
            BN_BATTERY_LOW_DEVICE_CLASS
        )

    async def _on_low_sensor_changed(self, _event: Event) -> None:
        """A Battery Notes low sensor flipped with no threshold event: reconcile."""
        if not self.hass.is_running:
            return  # the start-up reconcile covers it
        _LOGGER.debug("Battery Notes low sensor changed: reconcile")
        await self._reconcile()

    async def _on_register_request(self, _event: Event) -> None:
        """Home Keeper asked its companions to announce themselves.

        Home Keeper fires this at its own setup, which is the one moment we know its
        services are there. Reconcile as well as register, so a Home Keeper that
        started after us gets the tasks and the battery stock it missed.
        """
        await self._register_companion()
        await self._reconcile()

    async def _register_companion(self) -> None:
        """Announce this glue to Home Keeper's companion registry (best-effort)."""
        if not self._hk_ready(HK_SERVICE_REGISTER_COMPANION):
            return
        try:
            await self.hass.services.async_call(
                HK_DOMAIN,
                HK_SERVICE_REGISTER_COMPANION,
                {
                    "domain": DOMAIN,
                    "name": "Battery Notes",
                    "icon": "mdi:battery-alert-variant-outline",
                    "description": (
                        "Turns Battery Notes low-battery alerts into Home Keeper "
                        "“replace battery” (or “charge battery”) tasks, kept in "
                        "sync both ways."
                    ),
                    "config_entry_id": self.entry.entry_id,
                    "docs_url": (
                        "https://github.com/prestomation/ha-home-keeper-battery-notes"
                    ),
                    "capabilities": ["battery_replacement"],
                },
                blocking=False,
            )
        except Exception:
            _LOGGER.debug("Home Keeper companion registration failed", exc_info=True)

    # ── Home Keeper helpers ──────────────────────────────────────────────────
    def _hk_ready(self, service: str) -> bool:
        return self.hass.services.has_service(HK_DOMAIN, service)

    async def _list_tasks(self) -> list[dict[str, Any]] | None:
        """Every Home Keeper task, or ``None`` when Home Keeper is not loaded.

        Home Keeper 0.35.0 and later keeps its services while its entry reloads, and a
        call then fails. A reload is short and frequent, so wait for it. Otherwise the
        battery event that needs the tasks is lost.
        """
        if not self._hk_ready("list_tasks"):
            return []
        for wait in (True, False):
            try:
                resp = await self.hass.services.async_call(
                    HK_DOMAIN, "list_tasks", {}, blocking=True, return_response=True
                )
            except HomeAssistantError as err:
                if err.translation_key != HK_ERROR_NOT_LOADED:
                    raise
                if wait and await self._wait_for_hk():
                    continue
                break
            return list((resp or {}).get("tasks", []))
        # Home Keeper asks its companions to register when it is set up again, and
        # that starts a reconcile.
        _LOGGER.debug("Home Keeper is not loaded: skip this pass")
        return None

    async def _wait_for_hk(self) -> bool:
        """Wait for a Home Keeper entry that is on its way to loaded.

        False at once when no entry can load by itself (none, disabled, or a failed
        setup), and False after :data:`_HK_LOAD_TIMEOUT`.
        """
        loaded = asyncio.Event()

        @callback
        def _entry_changed(_change: ConfigEntryChange, entry: ConfigEntry) -> None:
            if entry.domain == HK_DOMAIN and entry.state is ConfigEntryState.LOADED:
                loaded.set()

        entries = self.hass.config_entries.async_entries(HK_DOMAIN)
        if any(entry.state is ConfigEntryState.LOADED for entry in entries):
            return True
        if not any(
            entry.disabled_by is None and entry.state not in _HK_STUCK_STATES
            for entry in entries
        ):
            return False
        unsubscribe = async_dispatcher_connect(
            self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, _entry_changed
        )
        try:
            async with asyncio.timeout(_HK_LOAD_TIMEOUT):
                await loaded.wait()
        except TimeoutError:
            return False
        finally:
            unsubscribe()
        return True

    async def _list_assets(self) -> list[dict[str, Any]]:
        if not self._hk_ready(HK_SERVICE_LIST_ASSETS):
            return []
        resp = await self.hass.services.async_call(
            HK_DOMAIN, HK_SERVICE_LIST_ASSETS, {}, blocking=True, return_response=True
        )
        return list((resp or {}).get("assets", []))

    async def _execute(self, action: logic.Action | logic.StockAction) -> None:
        if isinstance(action, logic.CreateTask):
            if self._hk_ready("add_task"):
                # ``return_response`` so the caller has the new task's id straight
                # away: the stock pass that follows links it to its battery type.
                resp = await self.hass.services.async_call(
                    HK_DOMAIN,
                    "add_task",
                    action.payload,
                    blocking=True,
                    return_response=True,
                )
                _LOGGER.debug(
                    "Created battery task %s for device %s",
                    (resp or {}).get("task_id"),
                    action.device_id,
                )
        elif isinstance(action, logic.ArmTask):
            if self._hk_ready("trigger_task"):
                await self.hass.services.async_call(
                    HK_DOMAIN, "trigger_task", {"task_id": action.task_id}, blocking=True
                )
                _LOGGER.debug("Armed battery task %s", action.task_id)
        elif isinstance(action, logic.ClearTask):
            if action.replaced:
                if self._hk_ready("complete_task"):
                    await self.hass.services.async_call(
                        HK_DOMAIN,
                        "complete_task",
                        {"task_id": action.task_id, "origin": ORIGIN},
                        blocking=True,
                    )
                    _LOGGER.debug("Completed battery task %s", action.task_id)
            elif self._hk_ready("skip_task"):
                # The level recovered on its own. A skip sends the task dormant but
                # records no completion and takes nothing off the stock count.
                await self.hass.services.async_call(
                    HK_DOMAIN,
                    "skip_task",
                    {"task_id": action.task_id, "origin": ORIGIN},
                    blocking=True,
                )
                _LOGGER.debug("Cleared battery task %s without a completion", action.task_id)
        elif isinstance(action, logic.DeleteTask):
            if self._hk_ready("delete_task"):
                # ``force`` because our own tasks are deletion-protected while our
                # config entry resolves; we're retiring a task that shouldn't exist.
                await self.hass.services.async_call(
                    HK_DOMAIN,
                    "delete_task",
                    {"task_id": action.task_id, "force": True},
                    blocking=True,
                )
                _LOGGER.debug("Deleted battery task %s", action.task_id)
        elif isinstance(action, logic.RecreateTask):
            # Delete then add: the task's name is locked, and Home Keeper strips locked
            # fields from every update_task payload, so a kind change can't be a rename.
            if self._hk_ready("delete_task") and self._hk_ready("add_task"):
                await self.hass.services.async_call(
                    HK_DOMAIN,
                    "delete_task",
                    {"task_id": action.task_id, "force": True},
                    blocking=True,
                )
                await self.hass.services.async_call(
                    HK_DOMAIN, "add_task", action.payload, blocking=True
                )
                _LOGGER.debug(
                    "Recreated battery task %s for device %s as a %s task",
                    action.task_id,
                    action.device_id,
                    action.payload["source"][SOURCE_NS]["kind"],
                )
        elif isinstance(action, logic.UpdateChips) and self._hk_ready("update_task"):
            await self.hass.services.async_call(
                HK_DOMAIN,
                "update_task",
                {"task_id": action.task_id, "task_chips": action.chips},
                blocking=True,
            )
            _LOGGER.debug("Updated chips on battery task %s", action.task_id)
        elif isinstance(action, logic.EnsureAsset):
            await self._call_stock(HK_SERVICE_ADD_ASSET, action.payload)
            _LOGGER.debug("Created the battery appliance")
        elif isinstance(action, logic.UpdateManagedAsset):
            data: dict[str, Any] = {"asset_id": action.asset_id}
            if action.name is not None:
                data["name"] = action.name
            if action.parts is not None:
                data["parts"] = action.parts
            await self._call_stock(HK_SERVICE_UPDATE_MANAGED_ASSET, data)
            _LOGGER.debug("Updated the battery appliance %s", action.asset_id)
        elif isinstance(action, logic.LinkConsumable):
            await self._set_task_parts(action.task_id, action.parts)
            _LOGGER.debug(
                "Task %s now takes %s from part %s",
                action.task_id,
                action.quantity,
                action.part_id,
            )
        elif isinstance(action, logic.UnlinkConsumable):
            await self._set_task_parts(action.task_id, action.parts)
            _LOGGER.debug(
                "Task %s no longer takes a battery off the count", action.task_id
            )

    async def _set_task_parts(self, task_id: str, parts: list[dict[str, Any]]) -> None:
        """Store *parts* as the whole list of consumable links on a task.

        Home Keeper 0.35.0 and later takes the ``parts`` list, and logs a deprecation
        warning for the 1-link fields. An older one refuses the unknown ``parts``
        field, and then the 1-link fields say the same thing. A list of 2 or more
        exists only on a Home Keeper that takes the list.
        """
        try:
            await self._call_stock(
                HK_SERVICE_SET_TASK_CONSUMABLE, {"task_id": task_id, "parts": parts}
            )
        except vol.Invalid as err:
            if len(parts) > 1:
                raise HomeAssistantError(str(err)) from err
            link = parts[0] if parts else {"asset_id": None, "part_id": None}
            await self._call_stock(
                HK_SERVICE_SET_TASK_CONSUMABLE, {"task_id": task_id, **link}
            )

    async def _call_stock(self, service: str, data: dict[str, Any]) -> None:
        """Call one of Home Keeper's appliance services, if it has it.

        A Home Keeper without the appliance contract simply has no such service, and
        the glue stays on its task behaviour. A call Home Keeper refuses is logged
        and dropped: a battery task must not be lost because a count was not written.
        """
        if not self._hk_ready(service):
            return
        try:
            await self.hass.services.async_call(HK_DOMAIN, service, data, blocking=True)
        except (HomeAssistantError, ValueError) as err:
            _LOGGER.warning("home_keeper.%s failed: %s", service, err)

    # ── Battery Notes event handlers ─────────────────────────────────────────
    async def _on_threshold(self, event: Event) -> None:
        data = event.data
        device_id = data.get(FIELD_DEVICE_ID)
        if not device_id:
            return
        async with self._lock:
            tasks = await self._list_tasks()
            if tasks is None:
                return
            if data.get(FIELD_BATTERY_LOW):
                action = logic.plan_battery_low(
                    tasks,
                    device_id=device_id,
                    device_name=data.get(FIELD_DEVICE_NAME) or device_id,
                    config_entry_id=self.entry.entry_id,
                    name_template=self._name_template,
                    battery_type=data.get(FIELD_BATTERY_TYPE),
                    battery_quantity=data.get(FIELD_BATTERY_QUANTITY),
                    battery_level=data.get(FIELD_BATTERY_LEVEL),
                    charge_name_template=self._charge_name_template,
                    rechargeable_mode=self._rechargeable_mode,
                )
            elif self._clear_on_recovery:
                action = logic.plan_battery_cleared(tasks, device_id=device_id)
            else:
                action = None
            self._learn_from_event(dict(data))
            if action is not None:
                await self._execute(action)
                # Only after a task really changed. Battery Notes re-fires a threshold
                # event on every coordinator refresh, and a pass over an unchanged task
                # would ask Home Keeper for its appliances and its tasks each time.
                await self._reconcile_stock(
                    self._stock_devices(self._scan_battery_sensors()[3])
                )

    async def _on_replaced(self, event: Event) -> None:
        device_id = event.data.get(FIELD_DEVICE_ID)
        if not device_id:
            return
        async with self._lock:
            tasks = await self._list_tasks()
            if tasks is None:
                return
            action = logic.plan_battery_cleared(
                tasks, device_id=device_id, replaced=True
            )
            if action is not None:
                await self._execute(action)

    async def _on_increased(self, event: Event) -> None:
        """A level jump from a low battery shows a new cell, so record it.

        The user may never press "Battery replaced". Battery Notes sends the threshold
        event first (the recovery), then this one, so the task is already dormant and
        waits for this replacement.
        """
        if not logic.is_replacement_jump(event.data):
            return
        await self._on_replaced(event)

    async def _on_not_reported(self, event: Event) -> None:
        """A battery hasn't reported in a while → treat as suspected-dead, arm a task.

        Same create-or-arm decision as a low battery (keyed on the device), so a
        battery that was already low and then went dark just stays armed rather than
        spawning a second task. Guarded by the opt-in option.
        """
        if not self._treat_not_reported:
            return
        device_id = event.data.get(FIELD_DEVICE_ID)
        if not device_id:
            return
        async with self._lock:
            tasks = await self._list_tasks()
            if tasks is None:
                return
            action = logic.plan_battery_low(
                tasks,
                device_id=device_id,
                device_name=event.data.get(FIELD_DEVICE_NAME) or device_id,
                config_entry_id=self.entry.entry_id,
                name_template=self._name_template,
                battery_type=event.data.get(FIELD_BATTERY_TYPE),
                battery_quantity=event.data.get(FIELD_BATTERY_QUANTITY),
                reason="not_reported",
                last_reported_days=event.data.get(FIELD_LAST_REPORTED_DAYS),
                charge_name_template=self._charge_name_template,
                rechargeable_mode=self._rechargeable_mode,
            )
            self._learn_from_event(dict(event.data))
            if action is not None:
                await self._execute(action)
                await self._reconcile_stock(
                    self._stock_devices(self._scan_battery_sensors()[3])
                )

    async def _check_not_reported(self, _now: Any = None) -> None:
        """Ask Battery Notes which batteries have stopped reporting.

        Battery Notes computes "not reported" only on demand (no continuous sensor),
        raising a ``battery_notes_battery_not_reported`` event per matching device,
        which _on_not_reported turns into a task. A no-op unless the option is on and
        Battery Notes exposes the action.
        """
        if not self._treat_not_reported:
            return
        if not self.hass.services.has_service(
            BN_DOMAIN, BN_SERVICE_CHECK_LAST_REPORTED
        ):
            return
        try:
            await self.hass.services.async_call(
                BN_DOMAIN,
                BN_SERVICE_CHECK_LAST_REPORTED,
                {
                    BN_FIELD_DAYS_LAST_REPORTED: self._not_reported_days,
                    BN_FIELD_RAISE_EVENTS: True,
                },
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.debug("check_battery_last_reported failed: %s", err)

    async def _on_hk_completed(self, event: Event) -> None:
        """Two-way sync: mirror a Home-Keeper-side completion to Battery Notes.

        Only for *our* tasks, and only completions we did NOT initiate (origin guard).
        We just push "replaced" to Battery Notes — Home Keeper has already recorded the
        completion and set the task dormant, so we must not re-complete or re-arm
        (that would loop). See Home Keeper INTEGRATING.md §4.

        A *charge* task is never mirrored: the user plugged the device in, they did not
        change the cell, and Battery Notes has no "charged" to record — pushing
        set_battery_replaced would stamp a replacement date that never happened and
        falsify the device's replacement history.
        """
        if not self._two_way:
            return
        if event.data.get("origin") == ORIGIN:
            return  # the echo of a completion we triggered
        src = (event.data.get("source") or {}).get(SOURCE_NS)
        if not isinstance(src, dict):
            return  # not one of our tasks
        if src.get("kind") == KIND_CHARGE:
            return  # charged, not replaced — nothing to tell Battery Notes
        device_id = src.get("device_id")
        if not device_id:
            return
        if self.hass.services.has_service(BN_DOMAIN, BN_SERVICE_SET_REPLACED):
            try:
                await self.hass.services.async_call(
                    BN_DOMAIN,
                    BN_SERVICE_SET_REPLACED,
                    {FIELD_DEVICE_ID: device_id},
                    blocking=True,
                )
            except HomeAssistantError as err:
                # Battery Notes rejects an unknown/removed device. Don't let a stale
                # task's mirror attempt bubble an exception out of the event listener.
                _LOGGER.debug(
                    "set_battery_replaced failed for device %s: %s", device_id, err
                )
                return
            _LOGGER.debug("Mirrored completion to Battery Notes for device %s", device_id)

    # ── startup reconcile ────────────────────────────────────────────────────
    async def _reconcile(self) -> None:
        """Catch up on signals missed while we were down.

        Enumerate Battery Notes' battery-low binary sensors from the entity registry
        (robust to entity_id renames) and converge tasks to match: arm/create for
        devices currently low, clear tasks whose device is no longer low.
        """
        if not self._hk_ready("list_tasks"):
            return
        async with self._lock:
            low_devices, recovered_devices, rechargeable_devices, all_devices = (
                self._scan_battery_sensors()
            )
            tasks = await self._list_tasks()
            if tasks is None:
                return
            actions = logic.plan_reconcile(
                tasks,
                low_devices,
                recovered_devices,
                config_entry_id=self.entry.entry_id,
                name_template=self._name_template,
                charge_name_template=self._charge_name_template,
                rechargeable_mode=self._rechargeable_mode,
                rechargeable_devices=rechargeable_devices,
            )
            for action in actions:
                # Honour the clear-on-recovery option during reconcile too: skip clears
                # for recovered batteries if the user disabled automatic recovery.
                if isinstance(action, logic.ClearTask) and not self._clear_on_recovery:
                    continue
                await self._execute(action)
            if actions:
                _LOGGER.debug("Reconcile applied %d action(s)", len(actions))
            await self._reconcile_stock(self._stock_devices(all_devices))

    # ── battery stock ────────────────────────────────────────────────────────
    async def _reconcile_stock(self, devices: dict[str, dict[str, Any]]) -> None:
        """Converge the battery appliance and the consumable link on every task.

        Runs after the task actions, so a task created in this pass is linked in the
        same pass. The plan is re-read after a write to the appliance, because a part
        gets its id from Home Keeper and a task can only link to a stored part. It is
        re-read after a link too, because our chip is cleared only from a task whose
        link is stored. So a new type takes 3 passes: the part, the link, the chip.
        The caller holds the lock.
        """
        if not self._stock_enabled or not self._hk_ready(HK_SERVICE_LIST_ASSETS):
            return
        try:
            for _pass in range(3):
                tasks = await self._list_tasks()
                if tasks is None:
                    return
                actions = logic.plan_stock_reconcile(
                    await self._list_assets(),
                    tasks,
                    devices,
                    config_entry_id=self.entry.entry_id,
                    appliance_name=await self._stock_appliance_name(),
                )
                if not actions:
                    return
                for action in actions:
                    await self._execute(action)
                _LOGGER.debug("Battery stock applied %d action(s)", len(actions))
                if not any(
                    isinstance(
                        action,
                        (
                            logic.EnsureAsset,
                            logic.UpdateManagedAsset,
                            logic.LinkConsumable,
                        ),
                    )
                    for action in actions
                ):
                    return
        except (HomeAssistantError, ValueError) as err:
            # The stock pass is a bonus on top of the task flow. A Home Keeper that
            # refuses a read here must not turn into an error in the event listener
            # that created or armed the task a moment ago.
            _LOGGER.warning("Battery stock pass skipped: %s", err)

    def _learn_from_event(self, data: dict[str, Any]) -> None:
        """Remember what a Battery Notes event said about a device's battery."""
        device_id = data.get(FIELD_DEVICE_ID)
        battery_type = data.get(FIELD_BATTERY_TYPE)
        if not device_id or not battery_type:
            return
        battery = {
            "battery_type": battery_type,
            "battery_quantity": data.get(FIELD_BATTERY_QUANTITY),
            "rechargeable": logic.is_rechargeable(battery_type),
        }
        self._event_devices[device_id] = {
            "name": data.get(FIELD_DEVICE_NAME) or device_id,
            **battery,
            "batteries": [battery],
        }

    def _stock_devices(
        self, scanned: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """The device snapshot a stock pass reads: the registry, then the events."""
        devices = dict(scanned)
        for device_id, record in self._event_devices.items():
            devices.setdefault(device_id, record)
        return devices

    def _scan_battery_sensors(
        self,
    ) -> tuple[
        dict[str, dict[str, Any]],
        set[str],
        frozenset[str],
        dict[str, dict[str, Any]],
    ]:
        """Snapshot Battery Notes' battery-low sensors for a reconcile.

        Returns ``(low, recovered, rechargeable, all_devices)``: *low* maps
        ``device_id`` → battery
        info for sensors reading ``on`` (arm/create), *recovered* is the set of devices
        whose sensor reads ``off`` — an affirmative "reporting and not low" signal we
        clear on — and *rechargeable* is the set of devices whose battery type is
        rechargeable (any state), so a reconcile can retire their tasks regardless of
        whether they're currently low, recovered, or silent. A sensor that's
        ``unknown``/``unavailable`` (or absent) lands in neither *low* nor *recovered*:
        that's the suspected-dead case, so we neither arm from it here (the
        not-reported path, with its day threshold, handles that) nor clear on it.

        *all_devices* is every Battery Notes device with a battery-low sensor, in any
        state, as ``{"name", "battery_type", "battery_quantity", "rechargeable"}`` plus
        a ``batteries`` list for a device with 2 Battery Notes entries. The battery
        stock reads it: a battery counts in the pool whether or not it is low today.

        Battery Notes splits the information across two entities, so we walk both: the
        battery-low *binary sensor* carries type/quantity, and the "battery plus"
        *sensor* on the same device carries the charge level.
        """
        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)
        low: dict[str, dict[str, Any]] = {}
        recovered: set[str] = set()
        rechargeable: set[str] = set()
        all_devices: dict[str, dict[str, Any]] = {}
        levels: dict[str, tuple[float, str]] = {}
        for entity in ent_reg.entities.values():
            if entity.platform != BN_DOMAIN or not entity.device_id:
                continue
            device_class = entity.device_class or entity.original_device_class
            state = self.hass.states.get(entity.entity_id)
            if state is None:
                continue
            if entity.domain == "sensor":
                # The "battery plus" sensor: the only place the level is exposed.
                if device_class == BN_BATTERY_LEVEL_DEVICE_CLASS:
                    parsed = _as_level(state.state)
                    # A device with two battery notes has two of these. Keep the
                    # lowest: it's the one worth reporting on a low-battery task, and
                    # unlike "whichever the registry happened to yield last" it is the
                    # same answer on every run.
                    if parsed is not None and (
                        entity.device_id not in levels
                        or parsed[0] < levels[entity.device_id][0]
                    ):
                        levels[entity.device_id] = parsed
                continue
            if entity.domain != "binary_sensor":
                continue
            if device_class != BN_BATTERY_LOW_DEVICE_CLASS:
                continue
            # Battery Notes carries battery_type as an attribute regardless of the
            # low sensor's on/off/unknown state, so we can classify rechargeables even
            # for a device that has since recovered or gone silent.
            if logic.is_rechargeable(state.attributes.get(FIELD_BATTERY_TYPE)):
                rechargeable.add(entity.device_id)
            device = dev_reg.async_get(entity.device_id)
            device_name = (device.name_by_user or device.name) if device else None
            self._record_device(
                all_devices,
                entity.device_id,
                device_name or entity.device_id,
                state.attributes,
            )
            if state.state == "off":
                recovered.add(entity.device_id)
                continue
            if state.state != "on":
                continue
            # Battery Notes exposes battery_type/quantity as attributes on the
            # battery-low sensor, so a reconcile-created task gets the same notes as
            # one created from a live event (rather than an empty note).
            attrs = state.attributes
            low[entity.device_id] = {
                "name": device_name or entity.device_id,
                "battery_type": attrs.get(FIELD_BATTERY_TYPE),
                "battery_quantity": attrs.get(FIELD_BATTERY_QUANTITY),
                "battery_level": attrs.get(FIELD_BATTERY_LEVEL),
            }
        # The level lives on the sibling sensor, which the registry may hand us either
        # side of its binary sensor — so fill it in once the walk is done.
        for device_id, info in low.items():
            if info.get("battery_level") in (None, ""):
                found = levels.get(device_id)
                info["battery_level"] = found[1] if found else None
        return low, recovered, frozenset(rechargeable), all_devices

    @staticmethod
    def _record_device(
        devices: dict[str, dict[str, Any]],
        device_id: str,
        name: str,
        attrs: Any,
    ) -> None:
        """Add one Battery Notes battery to the *devices* snapshot.

        Battery Notes allows 2 entries on one device, which is 2 battery-low sensors
        with one device id. The second battery joins the first in the record's
        ``batteries`` list, so both types count in the stock.
        """
        battery = {
            "battery_type": attrs.get(FIELD_BATTERY_TYPE),
            "battery_quantity": attrs.get(FIELD_BATTERY_QUANTITY),
            "rechargeable": logic.is_rechargeable(attrs.get(FIELD_BATTERY_TYPE)),
        }
        record = devices.get(device_id)
        if record is None:
            devices[device_id] = {"name": name, **battery, "batteries": [battery]}
            return
        record["batteries"].append(battery)
