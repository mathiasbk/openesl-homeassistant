"""Actions: openesl.send (layout + fields), openesl.send_image (a PNG), openesl.draw,
openesl.led (flash a Bluetooth tag's LED), openesl.refresh."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import re
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_DEVICE_ID, ATTR_ENTITY_ID
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .api import OpenEslApiError, OpenEslAuthError, OpenEslError
from .const import (
    ATTR_AT,
    ATTR_COLOR,
    ATTR_DITHER,
    ATTR_DURATION_S,
    ATTR_FIELDS,
    ATTR_FRAME,
    ATTR_ICONS,
    ATTR_INTERVAL_MS,
    ATTR_LAYOUT,
    ATTR_MAC,
    ATTR_PATH,
    ATTR_PRICE_HIGHLIGHT,
    BATCH_MAX,
    BODY_MAX_BYTES,
    BODY_MAX_TOKENS,
    DRAW_MAX_TOKENS,
    DOMAIN,
    LED_COLORS,
    LED_DURATION_S,
    LED_INTERVAL_MS,
    SERVICE_DRAW,
    SERVICE_LED,
    SERVICE_REFRESH,
    SERVICE_SEND,
    SERVICE_SEND_IMAGE,
)
from .coordinator import OpenEslConfigEntry, tag_source

ATTR_CONFIG_ENTRY_ID = "config_entry_id"
MAC_RE = re.compile(r"^[0-9A-F]{16}$")


def _mac(value: Any) -> str:
    mac = re.sub(r"[:\-\s]", "", str(value)).upper()
    if not MAC_RE.match(mac):
        raise vol.Invalid(f"not a 16-digit hex MAC: {value}")
    return mac


def _field(value: Any) -> str:
    # A number from a template (a price, a temperature) is sent as its text
    return "" if value is None else str(value)


# The fields as a list in the layout's order, or (AP firmware after 0.9.2) by field name.
# A mapping is tried first: cv.ensure_list would wrap it in a list.
FIELDS = vol.Any(
    vol.Schema({cv.string: _field}),
    vol.All(cv.ensure_list, [_field]),
)

# What an AP with 0.9.2 or older says to fields as a mapping
OLD_AP_FIELDS = "fields must be an array of strings"
# What an AP older than 0.11.0 says to PUT /api/tags/{mac}/draw: it reads "draw" as part of the MAC
OLD_AP_DRAW = "mac must be 16 hex digits"
# ... and to POST /api/tags/{mac}/led before 1.0.1, for the same reason
OLD_AP_LED = OLD_AP_DRAW
# The AP answers 503 while its Bluetooth is starting or its LED queue is full: tried once more
LED_RETRY_S = 1.0


TARGET = {
    vol.Optional(ATTR_DEVICE_ID): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
    vol.Optional(ATTR_MAC): vol.All(cv.ensure_list, [_mac]),
    vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
}

SEND_SCHEMA = vol.Schema(
    {
        **TARGET,
        vol.Required(ATTR_LAYOUT): cv.string,
        vol.Required(ATTR_FIELDS): FIELDS,
        vol.Optional(ATTR_PRICE_HIGHLIGHT): cv.boolean,
        vol.Optional(ATTR_FRAME): cv.boolean,
        vol.Optional(ATTR_AT): cv.datetime,
    }
)

SEND_IMAGE_SCHEMA = vol.Schema(
    {
        **TARGET,
        vol.Required(ATTR_PATH): cv.string,
        vol.Optional(ATTR_DITHER, default=False): cv.boolean,
    }
)

DRAW_SCHEMA = vol.Schema(
    {
        **TARGET,
        # One layout as in an openESL layout file: {"fields": [...], "elements": [...]}
        vol.Required(ATTR_LAYOUT): vol.All(dict, vol.Length(min=1)),
        vol.Optional(ATTR_ICONS): dict,
        vol.Optional(ATTR_FIELDS): FIELDS,
    }
)

LED_SCHEMA = vol.Schema(
    {
        **TARGET,
        vol.Optional(ATTR_COLOR): vol.In(LED_COLORS),
        vol.Optional(ATTR_INTERVAL_MS): vol.All(vol.Coerce(int), vol.Range(*LED_INTERVAL_MS)),
        vol.Optional(ATTR_DURATION_S): vol.All(vol.Coerce(int), vol.Range(*LED_DURATION_S)),
    }
)

REFRESH_SCHEMA = vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string})


def _entries(hass: HomeAssistant) -> list[OpenEslConfigEntry]:
    return [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.state is ConfigEntryState.LOADED
    ]


def _resolve(hass: HomeAssistant, call: ServiceCall) -> dict[str, list[str]]:
    """The tags the call is for, as config entry id -> MACs, in the order given."""
    entries = _entries(hass)
    if not entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="not_loaded"
        )
    by_id = {e.entry_id: e for e in entries}
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    out: dict[str, list[str]] = defaultdict(list)

    def add(entry_id: str, mac: str) -> None:
        if mac not in out[entry_id]:
            out[entry_id].append(mac)

    device_ids = list(call.data.get(ATTR_DEVICE_ID, []))
    for entity_id in call.data.get(ATTR_ENTITY_ID, []):
        ent = ent_reg.async_get(entity_id)
        if ent is None or ent.device_id is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_a_tag",
                translation_placeholders={"target": entity_id},
            )
        device_ids.append(ent.device_id)

    for device_id in device_ids:
        device = dev_reg.async_get(device_id)
        mac = None
        if device is not None:
            mac = next(
                (i for d, i in device.identifiers if d == DOMAIN and MAC_RE.match(i)),
                None,
            )
        entry_id = next(
            (eid for eid in (device.config_entries if device else ()) if eid in by_id),
            None,
        )
        if mac is not None and entry_id is not None and (source := tag_source(hass, mac)):
            entry_id = source.config_entry.entry_id
        if mac is None or entry_id is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_a_tag",
                translation_placeholders={"target": device.name if device else device_id},
            )
        add(entry_id, mac)

    chosen = call.data.get(ATTR_CONFIG_ENTRY_ID)
    if chosen is not None and chosen not in by_id:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="unknown_ap"
        )
    for mac in call.data.get(ATTR_MAC, []):
        # The AP that heard the tag last; a MAC no AP lists yet goes to the one AP (it keeps
        # the content until the tag appears), or to config_entry_id with more than one
        source = tag_source(hass, mac)
        entry_id = chosen or (source.config_entry.entry_id if source else None)
        if entry_id is None:
            if len(entries) > 1:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="which_ap",
                    translation_placeholders={"mac": mac},
                )
            entry_id = entries[0].entry_id
        add(entry_id, mac)

    if not out:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_tags")
    return out


def _error(
    err: OpenEslError, done: int = 0, by_name: bool = False, ap: str = ""
) -> HomeAssistantError:
    if by_name and isinstance(err, OpenEslApiError) and OLD_AP_FIELDS in err.message:
        # An AP with 0.9.2 or older refuses every batch with fields by name; with several
        # APs in one call, the tags on the APs before it already have the content
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="fields_by_name_unsupported_partly"
            if done
            else "fields_by_name_unsupported",
            translation_placeholders={"ap": ap, "done": str(done)},
        )
    if done:
        # A later batch failed: the ones before it are on the AP
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="failed_partly",
            translation_placeholders={"error": str(err), "done": str(done)},
        )
    if isinstance(err, OpenEslApiError):
        # 422 and the like: the AP says what is wrong (text too long, unknown layout)
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="ap_refused",
            translation_placeholders={"status": str(err.status), "message": err.message},
        )
    if isinstance(err, OpenEslAuthError):
        return HomeAssistantError(translation_domain=DOMAIN, translation_key="auth")
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="cannot_connect",
        translation_placeholders={"error": str(err)},
    )


def _json_tokens(value: Any) -> int:
    """JSON tokens as the AP's parser counts them: one per value and one per key."""
    if isinstance(value, dict):
        return 1 + sum(1 + _json_tokens(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return 1 + sum(_json_tokens(v) for v in value)
    return 1


def _batch_size(row: dict[str, Any]) -> int:
    """How many rows like this one go in one PUT /api/tags: 50, or fewer with many fields."""
    size = len(json.dumps(row).encode()) + 1
    return max(1, min(BATCH_MAX, BODY_MAX_TOKENS // _json_tokens(row), BODY_MAX_BYTES // size))


def _unix(when: datetime) -> int:
    # A time without a zone is Home Assistant's own time zone
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt_util.get_default_time_zone())
    return int(when.timestamp())


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    async def send(call: ServiceCall) -> ServiceResponse:
        content: dict[str, Any] = {
            "layout": call.data[ATTR_LAYOUT],
            "fields": call.data[ATTR_FIELDS],
        }
        for key in (ATTR_PRICE_HIGHLIGHT, ATTR_FRAME):
            if key in call.data:
                content[key] = call.data[key]
        if ATTR_AT in call.data:
            content["at"] = _unix(call.data[ATTR_AT])

        results: list[dict[str, Any]] = []
        for entry_id, macs in _resolve(hass, call).items():
            entry: OpenEslConfigEntry = hass.config_entries.async_get_known_entry(entry_id)
            coordinator = entry.runtime_data
            try:
                step = _batch_size({"mac": macs[0], **content})
                for i in range(0, len(macs), step):
                    rows = [{"mac": m, **content} for m in macs[i : i + step]]
                    results += await coordinator.api.set_tags(rows)
            except OpenEslError as err:
                raise _error(
                    err, len(results), isinstance(content["fields"], dict), entry.title
                ) from err
            finally:
                await coordinator.async_request_refresh()
        return {"tags": results}

    async def send_image(call: ServiceCall) -> ServiceResponse:
        path = call.data[ATTR_PATH]
        if not hass.config.is_allowed_path(path):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="path_not_allowed",
                translation_placeholders={"path": path},
            )
        try:
            png = await hass.async_add_executor_job(Path(path).read_bytes)
        except OSError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="cannot_read",
                translation_placeholders={"path": path, "error": str(err)},
            ) from err

        results: list[dict[str, Any]] = []
        for entry_id, macs in _resolve(hass, call).items():
            entry: OpenEslConfigEntry = hass.config_entries.async_get_known_entry(entry_id)
            coordinator = entry.runtime_data
            try:
                for mac in macs:
                    results.append(
                        await coordinator.api.set_image(mac, png, call.data[ATTR_DITHER])
                    )
            except OpenEslError as err:
                raise _error(err) from err
            finally:
                await coordinator.async_request_refresh()
        return {"tags": results}

    async def draw(call: ServiceCall) -> ServiceResponse:
        body: dict[str, Any] = {"layout": call.data[ATTR_LAYOUT]}
        for key in (ATTR_ICONS, ATTR_FIELDS):
            if key in call.data:
                body[key] = call.data[key]

        if (tokens := _json_tokens(body)) > DRAW_MAX_TOKENS:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="draw_too_big",
                translation_placeholders={"tokens": str(tokens), "max": str(DRAW_MAX_TOKENS)},
            )

        results: list[dict[str, Any]] = []
        for entry_id, macs in _resolve(hass, call).items():
            entry: OpenEslConfigEntry = hass.config_entries.async_get_known_entry(entry_id)
            coordinator = entry.runtime_data
            try:
                for mac in macs:
                    results.append(await coordinator.api.draw(mac, body))
            except OpenEslApiError as err:
                if err.status == 400 and OLD_AP_DRAW in err.message:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="draw_unsupported_partly" if results else "draw_unsupported",
                        translation_placeholders={"ap": entry.title, "done": str(len(results))},
                    ) from err
                raise _error(err, len(results)) from err
            except OpenEslError as err:
                raise _error(err, len(results)) from err
            finally:
                await coordinator.async_request_refresh()
        return {"tags": results}

    async def led(call: ServiceCall) -> ServiceResponse:
        # A key left out is the AP's own default (white, every 500 ms for 10 s)
        body = {
            k: call.data[k] for k in (ATTR_COLOR, ATTR_INTERVAL_MS, ATTR_DURATION_S) if k in call.data
        }
        results: list[dict[str, Any]] = []
        for entry_id, macs in _resolve(hass, call).items():
            entry: OpenEslConfigEntry = hass.config_entries.async_get_known_entry(entry_id)
            api = entry.runtime_data.api
            try:
                for mac in macs:
                    try:
                        results.append(await api.flash_led(mac, body))
                    except OpenEslApiError as err:
                        if err.status != 503:
                            raise
                        await asyncio.sleep(LED_RETRY_S)
                        results.append(await api.flash_led(mac, body))
            except OpenEslApiError as err:
                if err.status == 400 and OLD_AP_LED in err.message:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="led_unsupported_partly" if results else "led_unsupported",
                        translation_placeholders={"ap": entry.title, "done": str(len(results))},
                    ) from err
                raise _error(err, len(results)) from err
            except OpenEslError as err:
                raise _error(err, len(results)) from err
        return {"tags": results}

    async def refresh(call: ServiceCall) -> None:
        chosen = call.data.get(ATTR_CONFIG_ENTRY_ID)
        for entry in _entries(hass):
            if chosen in (None, entry.entry_id):
                await entry.runtime_data.async_refresh()

    hass.services.async_register(
        DOMAIN, SERVICE_SEND, send, SEND_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_IMAGE,
        send_image,
        SEND_IMAGE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_DRAW, draw, DRAW_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    hass.services.async_register(
        DOMAIN, SERVICE_LED, led, LED_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    hass.services.async_register(DOMAIN, SERVICE_REFRESH, refresh, REFRESH_SCHEMA)
