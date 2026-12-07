"""Coordinator for Sub-Zero BLE."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
import json
import logging
import math
from typing import Any, NoReturn, TypedDict, TypeVar

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import SubZeroBleClient, SubZeroInvalidPin
from .const import (
    ACCENT_LIGHT_DEFAULT_ON_LEVEL,
    ACCENT_LIGHT_LEVEL,
    APPLIANCE_HIGH_USAGE,
    APPLIANCE_LONG_VACATION,
    APPLIANCE_MODE_FLAGS,
    APPLIANCE_MODE_PARAMS,
    APPLIANCE_NORMAL,
    APPLIANCE_SABBATH,
    APPLIANCE_SHORT_VACATION,
    CONF_PIN,
    CONNECTION_DISCONNECTED,
    CONNECTION_INVALID_PIN,
    CONNECTION_NOT_IN_RANGE,
    DOMAIN,
    HUMIDITY_CONTROL_LABELS,
    HUMIDITY_CONTROL_VALUES,
    ICE_MAKER_MAX_ICE,
    ICE_MAKER_MODE_PARAMS,
    ICE_MAKER_NIGHT_ICE,
    ICE_MAKER_NORMAL,
    ICE_MAKER_OFF,
    POLL_ATTEMPTS,
    RECONNECT_GAP_SECONDS,
    UPDATE_INTERVAL_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")


class _DeviceInfoUpdates(TypedDict, total=False):
    """Keyword arguments for DeviceRegistry.async_update_device."""

    model: str
    serial_number: str
    sw_version: str


@dataclass
class SubZeroData:
    """Parsed state data from appliance."""

    fridge_temp: float | None = None
    freezer_temp: float | None = None
    fridge_door_open: bool | None = None
    freezer_door_open: bool | None = None
    ice_maker_on: bool | None = None
    water_filter_life: int | None = None
    air_filter_life: int | None = None
    fields: dict[str, Any] = field(default_factory=dict)
    # Last accent_light_level above 0. A later 0 must not erase it, because
    # turning the light back on writes this model-specific level.
    accent_on_level: int | None = None

    def has_values(self) -> bool:
        """Return True if any field was present in the payload."""
        if self.fields:
            return True
        return any(
            value is not None
            for value in (
                self.fridge_temp,
                self.freezer_temp,
                self.fridge_door_open,
                self.freezer_door_open,
                self.ice_maker_on,
                self.water_filter_life,
                self.air_filter_life,
            )
        )

    def merge(self, update: SubZeroData) -> SubZeroData:
        """Overlay non-None fields from a poll or push onto current state."""
        fields = dict(self.fields)
        fields.update(update.fields)
        return SubZeroData(
            fridge_temp=_keep(update.fridge_temp, self.fridge_temp),
            freezer_temp=_keep(update.freezer_temp, self.freezer_temp),
            fridge_door_open=_keep(update.fridge_door_open, self.fridge_door_open),
            freezer_door_open=_keep(update.freezer_door_open, self.freezer_door_open),
            ice_maker_on=_keep(update.ice_maker_on, self.ice_maker_on),
            water_filter_life=_keep(update.water_filter_life, self.water_filter_life),
            air_filter_life=_keep(update.air_filter_life, self.air_filter_life),
            fields=fields,
            accent_on_level=_remember_accent_on_level(
                self.accent_on_level, update.fields
            ),
        )


def _keep(new: _T | None, old: _T | None) -> _T | None:
    """Prefer the update value when the payload included it."""
    return new if new is not None else old


def _parse_accent_level(value: object) -> int | None:
    """Return an accent_light_level integer, or None if it is not one."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def accent_light_level(data: SubZeroData) -> int | None:
    """Return accent_light_level, or None when the payload did not include it."""
    if ACCENT_LIGHT_LEVEL not in data.fields:
        return None
    return _parse_accent_level(data.fields[ACCENT_LIGHT_LEVEL])


def accent_light_is_on(data: SubZeroData) -> bool | None:
    """Return whether the accent light is on.

    Missing or non-numeric values stay unknown. Zero and negative levels are off.
    """
    if ACCENT_LIGHT_LEVEL not in data.fields:
        return None
    level = accent_light_level(data)
    if level is None:
        return None
    return level > 0


def accent_light_on_level(data: SubZeroData | None) -> int:
    """Return the level to write when turning the accent light on."""
    remembered = None if data is None else data.accent_on_level
    if remembered is not None and remembered > 0:
        return remembered
    return ACCENT_LIGHT_DEFAULT_ON_LEVEL


def _remember_accent_on_level(
    current: int | None, fields: dict[str, Any]
) -> int | None:
    """Keep the last positive accent level. Zero does not clear it."""
    if ACCENT_LIGHT_LEVEL not in fields:
        return current
    level = _parse_accent_level(fields[ACCENT_LIGHT_LEVEL])
    if level is not None and level > 0:
        return level
    return current


def field_bool(data: SubZeroData, key: str) -> bool | None:
    """Return a boolean appliance field, or None if it was not in the payload."""
    if key not in data.fields:
        return None
    return bool(data.fields[key])


def field_nonempty(data: SubZeroData, key: str) -> bool | None:
    """Return True if an appliance list/string field has content."""
    if key not in data.fields:
        return None
    value = data.fields[key]
    if value is None:
        return False
    if isinstance(value, (list, dict, str)):
        return bool(value)
    return True


def ice_maker_mode(data: SubZeroData) -> str | None:
    """Map ice_maker_on / max_ice_on / night_ice_on to a select option."""
    if "ice_maker_on" not in data.fields:
        return None
    if not data.fields["ice_maker_on"]:
        return ICE_MAKER_OFF
    if data.fields.get("max_ice_on"):
        return ICE_MAKER_MAX_ICE
    if data.fields.get("night_ice_on"):
        return ICE_MAKER_NIGHT_ICE
    return ICE_MAKER_NORMAL


def appliance_mode(data: SubZeroData) -> str | None:
    """Map high_use / vacation / sabbath flags to a select option."""
    if not any(key in data.fields for key in APPLIANCE_MODE_FLAGS):
        return None
    if data.fields.get("sabbath_on"):
        return APPLIANCE_SABBATH
    if data.fields.get("long_vacation_on"):
        return APPLIANCE_LONG_VACATION
    if data.fields.get("short_vacation_on"):
        return APPLIANCE_SHORT_VACATION
    if data.fields.get("high_use_on"):
        return APPLIANCE_HIGH_USAGE
    return APPLIANCE_NORMAL


def humidity_control(data: SubZeroData) -> str | None:
    """Map humidity_control 1/2 to Normal/Enhanced."""
    if "humidity_control" not in data.fields:
        return None
    value = data.fields["humidity_control"]
    try:
        wire = int(value)
    except (TypeError, ValueError):
        return None
    return HUMIDITY_CONTROL_LABELS.get(wire)


def field_text(data: SubZeroData, key: str) -> str | None:
    """Return an appliance field as a diagnostic string."""
    if key not in data.fields:
        return None
    value = data.fields[key]
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        if not value:
            return ""
        return json.dumps(value, separators=(",", ":"))
    return str(value)


def notif_count(data: SubZeroData) -> int | None:
    """Return how many entries are in the appliance notification log."""
    if "notifs" not in data.fields:
        return None
    value = data.fields["notifs"]
    if value is None:
        return 0
    if isinstance(value, list):
        return len(value)
    return None


def notif_attributes(data: SubZeroData) -> dict[str, Any]:
    """Expose each notifs entry as notif_<seq> for entity attributes."""
    value = data.fields.get("notifs")
    if not isinstance(value, list):
        return {}
    attributes: dict[str, Any] = {}
    for index, item in enumerate(value):
        if isinstance(item, dict) and item.get("notif_seq") is not None:
            seq = item["notif_seq"]
            attributes[f"notif_{seq}"] = {
                key: item[key] for key in ("notif_type", "timestamp") if key in item
            }
        else:
            attributes[f"notif_{index}"] = item
    return attributes


def build_info_desc(data: SubZeroData) -> str | None:
    """Return build_info.desc as the Build Info sensor state."""
    if "build_info" not in data.fields:
        return None
    value = data.fields["build_info"]
    if isinstance(value, dict):
        desc = value.get("desc")
        if desc is None:
            return None
        return str(desc)
    if value is None:
        return None
    return str(value)


def build_info_attributes(data: SubZeroData) -> dict[str, Any]:
    """Expose build_info keys other than desc as entity attributes."""
    value = data.fields.get("build_info")
    if not isinstance(value, dict):
        return {}
    return {key: item for key, item in value.items() if key != "desc"}


def field_number(data: SubZeroData, key: str) -> float | int | None:
    """Return a numeric appliance field."""
    if key not in data.fields:
        return None
    value = data.fields[key]
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def format_version(data: SubZeroData) -> str | None:
    """Return firmware/API version as a short diagnostic string."""
    if "version" not in data.fields:
        return None
    value = data.fields["version"]
    if isinstance(value, dict):
        parts: list[str] = []
        if fw := value.get("fw"):
            parts.append(f"fw {fw}")
        if api := value.get("api"):
            parts.append(f"api {api}")
        if appliance := value.get("appliance"):
            parts.append(str(appliance))
        if parts:
            return " / ".join(parts)
        return json.dumps(value, separators=(",", ":"))
    if value is None:
        return None
    return str(value)


def _is_ascii_digits(text: str) -> bool:
    """Return True if text is a non-empty string of ASCII digits."""
    return bool(text) and text.isascii() and text.isdigit()


def _parse_uptime_str(value: str) -> int | None:
    """Parse an uptime string, including Sub-Zero's 8-char truncated format.

    Firmware formats uptime with `snprintf(buf, 9, "%02d:%02d:%02d", h, m, s)`,
    so as the hour count grows past 99 the trailing fields are clipped:
      0..99 h:            "HH:MM:SS"
      100..999 h:         "HHH:MM:S"   (tens digit of seconds)
      1,000..9,999 h:     "HHHH:MM:"   (seconds dropped)
      10,000..99,999 h:   "HHHHH:MM"   (colon and seconds dropped)
      100,000..999,999 h: "HHHHHH:M"   (tens digit of minutes)
      1,000,000+ h:       "HHHHHHH:"   (minutes and seconds dropped)
    """
    parts = value.split(":")
    if len(parts) == 2:
        if len(value) != 8:
            return None
        hours_str, minutes_str = parts
        if not _is_ascii_digits(hours_str):
            return None
        if len(hours_str) == 5 and len(minutes_str) == 2:
            if not _is_ascii_digits(minutes_str):
                return None
            minutes = int(minutes_str)
        elif len(hours_str) == 6 and len(minutes_str) == 1:
            if not _is_ascii_digits(minutes_str):
                return None
            minutes = int(minutes_str) * 10
        elif len(hours_str) == 7 and minutes_str == "":
            minutes = 0
        else:
            return None
        if minutes >= 60:
            return None
        return int(hours_str) * 3600 + minutes * 60

    if len(parts) == 3:
        hours_str, minutes_str, seconds_str = parts
        if not _is_ascii_digits(hours_str) or not _is_ascii_digits(minutes_str):
            return None
        if len(minutes_str) > 2:
            return None
        minutes = int(minutes_str)
        if minutes >= 60:
            return None
        if seconds_str == "":
            if not (len(value) == 8 and len(hours_str) == 4 and len(minutes_str) == 2):
                return None
            seconds = 0
        elif (
            len(value) == 8
            and len(hours_str) == 3
            and len(minutes_str) == 2
            and len(seconds_str) == 1
        ):
            if not _is_ascii_digits(seconds_str):
                return None
            seconds = int(seconds_str) * 10
        else:
            if not _is_ascii_digits(seconds_str) or len(seconds_str) > 2:
                return None
            seconds = int(seconds_str)
        if seconds >= 60:
            return None
        return int(hours_str) * 3600 + minutes * 60 + seconds

    return None


def parse_uptime_seconds(data: SubZeroData) -> int | None:
    """Parse appliance uptime (`HH:MM:SS`, 8-char truncated, or seconds) into seconds."""
    if "uptime" not in data.fields:
        return None
    value = data.fields["uptime"]
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if value < 0:
            return None
        return int(value)
    if isinstance(value, str):
        return _parse_uptime_str(value)
    return None


class SubZeroDataUpdateCoordinator(DataUpdateCoordinator[SubZeroData]):
    """Manage fetching Sub-Zero appliance data via BLE."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=entry.title,
            config_entry=entry,
            update_interval=timedelta(seconds=UPDATE_INTERVAL_SECONDS),
        )
        self.entry = entry
        self.address = entry.data[CONF_ADDRESS]
        self.client: SubZeroBleClient | None = None
        self._connection_status = CONNECTION_DISCONNECTED
        self._display_pin_task: asyncio.Task[None] | None = None
        # None until the first poll that carries state. True after any payload
        # includes accent_light_level. False when a poll with other state omits it.
        self.accent_light_reported: bool | None = None

    @property
    def connection_status(self) -> str:
        """Return BLE connection / pairing status for the diagnostic sensor."""
        return self._connection_status

    def _set_connection_status(self, status: str) -> None:
        self._connection_status = status

    def _handle_client_disconnect(self) -> None:
        """Unexpected GATT drop; keep the status entity available."""

        def _apply() -> None:
            if self._connection_status != CONNECTION_INVALID_PIN:
                self._connection_status = CONNECTION_DISCONNECTED
            self.async_update_listeners()

        self.hass.loop.call_soon_threadsafe(_apply)

    def _make_client(self, ble_device: Any) -> SubZeroBleClient:
        return SubZeroBleClient(
            ble_device,
            on_push=self._handle_push,
            on_disconnect=self._handle_client_disconnect,
            pin=self._pin(),
        )

    def _pin(self) -> str | None:
        """Return the configured pairing PIN, if any."""
        return self.entry.data.get(CONF_PIN) or self.entry.options.get(CONF_PIN)

    def _raise_invalid_pin(self, err: SubZeroInvalidPin) -> NoReturn:
        """Start reauth after the appliance rejected the stored PIN."""
        self._set_connection_status(CONNECTION_INVALID_PIN)
        self.entry.async_start_reauth(self.hass)
        raise HomeAssistantError(str(err)) from err

    async def _async_ready_client(self, *, require_pin: bool = False) -> SubZeroBleClient:
        """Return a BLE client, creating it if needed."""
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if ble_device is None:
            raise HomeAssistantError(
                f"Sub-Zero appliance {self.address} is not currently in range"
            )
        pin = self._pin()
        if require_pin and not pin:
            raise HomeAssistantError(
                "Enter the 6-digit PIN under Configure first. "
                "Writes use encrypted channel D5."
            )
        if self.client is None:
            self.client = self._make_client(ble_device)
        else:
            self.client.update_ble_device(ble_device)
            if self.client.update_pin(pin):
                await self.client.async_disconnect()
        return self.client

    async def async_display_pin(self) -> None:
        """Start display_pin retries (door-closed writes fail until a door opens)."""
        client = await self._async_ready_client(require_pin=False)
        if self._display_pin_task is not None and not self._display_pin_task.done():
            self._display_pin_task.cancel()
            try:
                await self._display_pin_task
            except asyncio.CancelledError:
                pass

        async def _run() -> None:
            try:
                await client.async_display_pin()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.warning("Show PIN stopped: %s", err)

        self._display_pin_task = self.hass.async_create_task(
            _run(), name=f"{self.name} show PIN"
        )

    async def async_ensure_display_pin(self) -> None:
        """Start Show PIN if a loop is not already running."""
        if self._display_pin_task is not None and not self._display_pin_task.done():
            return
        await self.async_display_pin()

    async def async_set_temperature(self, property_key: str, value: float) -> None:
        """Write a fridge or freezer setpoint on D5."""
        wire = int(round(value))
        client = await self._async_ready_client(require_pin=True)
        try:
            await client.async_set_property(property_key, wire)
        except SubZeroInvalidPin as err:
            self._raise_invalid_pin(err)
        except Exception as err:
            raise HomeAssistantError(str(err)) from err
        if property_key == "ref_set_temp":
            update = SubZeroData(fridge_temp=float(wire), fields={property_key: wire})
        elif property_key == "frz_set_temp":
            update = SubZeroData(freezer_temp=float(wire), fields={property_key: wire})
        else:
            update = SubZeroData(fields={property_key: wire})
        self._apply_push(update)

    async def async_set_bool(self, key: str, value: bool) -> None:
        """Write a boolean appliance property on D5."""
        await self.async_set_value(key, value)

    async def async_set_value(self, key: str, value: object) -> None:
        """Write one appliance property on D5 and merge it into state."""
        client = await self._async_ready_client(require_pin=True)
        try:
            await client.async_set_property(key, value)
        except SubZeroInvalidPin as err:
            self._raise_invalid_pin(err)
        except Exception as err:
            raise HomeAssistantError(str(err)) from err
        self._apply_push(SubZeroData(fields={key: value}))

    async def async_set_ice_maker_mode(self, option: str) -> None:
        """Write ice_maker_on / max_ice_on / night_ice_on for a UI mode."""
        await self._async_set_grouped_flags(ICE_MAKER_MODE_PARAMS, option, "ice maker")

    async def async_set_appliance_mode(self, option: str) -> None:
        """Write high_use / vacation / sabbath flags for a UI mode."""
        await self._async_set_grouped_flags(
            APPLIANCE_MODE_PARAMS, option, "appliance"
        )

    async def async_set_humidity_control(self, option: str) -> None:
        """Write humidity_control as 1 (Normal) or 2 (Enhanced)."""
        wire = HUMIDITY_CONTROL_VALUES.get(option)
        if wire is None:
            raise HomeAssistantError(f"Unknown humidity control mode: {option}")
        await self.async_set_value("humidity_control", wire)

    async def _async_set_grouped_flags(
        self, table: dict[str, dict[str, bool]], option: str, label: str
    ) -> None:
        """Write a mutually exclusive group of boolean properties on D5."""
        params = table.get(option)
        if params is None:
            raise HomeAssistantError(f"Unknown {label} mode: {option}")
        client = await self._async_ready_client(require_pin=True)
        try:
            await client.async_set_properties(params)
        except SubZeroInvalidPin as err:
            self._raise_invalid_pin(err)
        except Exception as err:
            raise HomeAssistantError(str(err)) from err
        update = SubZeroData(fields=dict(params))
        if "ice_maker_on" in params:
            update.ice_maker_on = params["ice_maker_on"]
        self._apply_push(update)

    def _note_accent_light(self, update: SubZeroData, *, from_poll: bool) -> None:
        """Record whether this payload reports an accent light.

        A notification that omits the key is a partial update, so it leaves
        the current answer in place. A poll that includes other state and
        omits the key means this product has no accent light. An empty poll
        is not that report.
        """
        if ACCENT_LIGHT_LEVEL in update.fields:
            self.accent_light_reported = True
            return
        if from_poll and update.has_values():
            self.accent_light_reported = False

    def _apply_push(self, data: SubZeroData) -> None:
        """Merge an unsolicited notification into coordinator state."""
        self._note_accent_light(data, from_poll=False)
        current = self.data or SubZeroData()
        merged = current.merge(data)
        _LOGGER.info(
            "Applying Sub-Zero push for %s: fridge_door=%s freezer_door=%s",
            self.address,
            merged.fridge_door_open,
            merged.freezer_door_open,
        )
        self._sync_device_info(merged)
        self.async_set_updated_data(merged)

    def _sync_device_info(self, data: SubZeroData) -> None:
        """Copy model/serial/firmware from the appliance into the device registry."""
        registry = dr.async_get(self.hass)
        device = registry.async_get_device(identifiers={(DOMAIN, self.address)})
        if device is None:
            return
        updates: _DeviceInfoUpdates = {}
        if model := data.fields.get("appliance_model"):
            updates["model"] = str(model)
        if serial := data.fields.get("appliance_serial"):
            updates["serial_number"] = str(serial)
        version = format_version(data)
        if version:
            updates["sw_version"] = version
        if updates:
            registry.async_update_device(device.id, **updates)

    def _handle_push(self, data: SubZeroData) -> None:
        """Receive a push from the BLE thread/loop and apply it on the HA loop."""
        self.hass.loop.call_soon_threadsafe(self._apply_push, data)

    async def async_disconnect(self) -> None:
        """Disconnect the BLE client."""
        if self._display_pin_task is not None and not self._display_pin_task.done():
            self._display_pin_task.cancel()
            try:
                await self._display_pin_task
            except asyncio.CancelledError:
                pass
            self._display_pin_task = None
        if self.client is not None:
            await self.client.async_disconnect()

    async def _async_poll_with_retries(self) -> SubZeroData:
        """Poll, retrying transient BLE errors immediately before going unavailable."""
        assert self.client is not None
        last_err: Exception | None = None
        for attempt in range(1, POLL_ATTEMPTS + 1):
            try:
                return await self.client.poll_state()
            except SubZeroInvalidPin:
                raise
            except Exception as err:
                last_err = err
                await self.client.async_disconnect()
                if attempt == POLL_ATTEMPTS:
                    break
                _LOGGER.warning(
                    "Sub-Zero poll failed for %s (attempt %s/%s); retrying: %s",
                    self.address,
                    attempt,
                    POLL_ATTEMPTS,
                    err,
                )
                await asyncio.sleep(RECONNECT_GAP_SECONDS)
        assert last_err is not None
        self._set_connection_status(CONNECTION_DISCONNECTED)
        raise UpdateFailed(f"BLE communication error: {last_err}") from last_err

    async def _async_update_data(self) -> SubZeroData:
        _LOGGER.info("Starting Sub-Zero update for %s", self.address)
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if ble_device is None:
            _LOGGER.warning(
                "Sub-Zero appliance %s is not currently visible over Bluetooth",
                self.address,
            )
            self._set_connection_status(CONNECTION_NOT_IN_RANGE)
            raise UpdateFailed(f"Sub-Zero appliance {self.address} not in range")

        pin = self._pin()
        if self.client is None:
            self.client = self._make_client(ble_device)
        else:
            self.client.update_ble_device(ble_device)
            if self.client.update_pin(pin):
                await self.client.async_disconnect()

        try:
            parsed = await self._async_poll_with_retries()
        except SubZeroInvalidPin as err:
            if self.client is not None:
                await self.client.async_disconnect()
            self._set_connection_status(CONNECTION_INVALID_PIN)
            raise ConfigEntryAuthFailed(str(err)) from err

        self._set_connection_status(self.client.connection_status())
        # Use the poll payload itself. Merge keeps older keys, so a missing
        # accent_light_level would still be in the combined state.
        self._note_accent_light(parsed, from_poll=True)

        current = self.data or SubZeroData()
        merged = current.merge(parsed)
        self._sync_device_info(merged)
        _LOGGER.info(
            "Sub-Zero poll complete for %s: fridge_door=%s freezer_door=%s",
            self.address,
            merged.fridge_door_open,
            merged.freezer_door_open,
        )
        return merged
