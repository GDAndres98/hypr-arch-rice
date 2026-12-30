"""Calendar tools: delete and update calendar events by date + title.

HA's calendar integration only offers create_event and get_events as actions, and get_events
leaves out each event's uid, so voice assistants can't change or delete events. These actions
find the event themselves (calendar + day + part of the title, optionally the start time) and
then call the calendar entity's own delete/update methods, the same ones HA's calendar UI uses.

Written for arch-journal#8 (Echo Dot voice assistant). Configure with `calendar_tools:` in
configuration.yaml.
"""

from __future__ import annotations

import datetime as dt
import unicodedata
from typing import Any

import voluptuous as vol

from homeassistant.components.calendar import CalendarEntity, CalendarEntityFeature, CalendarEvent
from homeassistant.components.calendar.const import DATA_COMPONENT
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

DOMAIN = "calendar_tools"
CONFIG_SCHEMA = cv.empty_config_schema(DOMAIN)

LOOKUP = {
    vol.Required("entity_id"): cv.entity_id,
    vol.Required("date"): cv.string,  # YYYY-MM-DD: the day the event starts
    vol.Required("title"): cv.string,  # part of the title, case and accents ignored
    vol.Optional("time"): cv.string,  # HH:MM, to pick one of several matches
}
DELETE_SCHEMA = vol.Schema(LOOKUP)
UPDATE_SCHEMA = vol.Schema(
    {
        **LOOKUP,
        vol.Optional("new_title"): cv.string,
        vol.Optional("new_start"): cv.string,  # YYYY-MM-DD HH:MM[:SS], or YYYY-MM-DD for all day
        vol.Optional("new_end"): cv.string,
        vol.Optional("new_description"): cv.string,
    }
)


def _norm(text: str) -> str:
    """Lowercase without accents, so 'Cita Médica' matches 'cita medica'."""
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).casefold().strip()


def _entity(hass: HomeAssistant, entity_id: str) -> CalendarEntity:
    entity = hass.data[DATA_COMPONENT].get_entity(entity_id)
    if entity is None:
        raise ServiceValidationError(f"No existe el calendario {entity_id}")
    return entity


def _parse_moment(value: str) -> dt.date | dt.datetime:
    """'2026-12-30' -> date (all day); '2026-12-30 15:00' -> local datetime."""
    value = value.strip()
    if len(value) == 10:
        if (day := dt_util.parse_date(value)) is None:
            raise ServiceValidationError(f"Fecha no válida: {value}")
        return day
    if (moment := dt_util.parse_datetime(value)) is None:
        raise ServiceValidationError(f"Fecha y hora no válidas: {value}")
    return moment if moment.tzinfo else moment.replace(tzinfo=dt_util.get_default_time_zone())


def _label(hass: HomeAssistant, entity: CalendarEntity) -> str:
    """The name shown in HA (a renamed calendar keeps its old entity.name)."""
    state = hass.states.get(entity.entity_id)
    return state.name if state else str(entity.name)


def _describe(event: CalendarEvent) -> str:
    if isinstance(event.start, dt.datetime):
        return f"'{event.summary}' el {dt_util.as_local(event.start):%Y-%m-%d a las %H:%M}"
    return f"'{event.summary}' el {event.start} (todo el día)"


async def _find(hass: HomeAssistant, call: ServiceCall) -> tuple[CalendarEntity, CalendarEvent]:
    entity = _entity(hass, call.data["entity_id"])
    day = dt_util.parse_date(call.data["date"].strip()[:10])
    if day is None:
        raise ServiceValidationError(f"Fecha no válida: {call.data['date']}")
    start = dt_util.start_of_local_day(day)
    events = await entity.async_get_events(hass, start, start + dt.timedelta(days=1))
    wanted = _norm(call.data["title"])
    matches = [e for e in events if wanted in _norm(e.summary) and e.uid]
    if time := call.data.get("time"):
        hhmm = time.strip()[:5]
        matches = [
            e for e in matches
            if isinstance(e.start, dt.datetime) and f"{dt_util.as_local(e.start):%H:%M}" == hhmm
        ]
    if not matches:
        raise ServiceValidationError(
            f"No encontré un evento con '{call.data['title']}' el {day} en {_label(hass, entity)}"
        )
    if len(matches) > 1:
        options = "; ".join(_describe(e) for e in matches)
        raise ServiceValidationError(f"Hay varios eventos que coinciden: {options}. Pregunta cuál.")
    return entity, matches[0]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions."""

    async def delete_event(call: ServiceCall) -> ServiceResponse:
        entity, event = await _find(hass, call)
        if not entity.supported_features & CalendarEntityFeature.DELETE_EVENT:
            raise ServiceValidationError(f"El calendario {_label(hass, entity)} no permite borrar eventos")
        await entity.async_delete_event(event.uid, recurrence_id=event.recurrence_id)
        return {"deleted": _describe(event), "calendar": _label(hass, entity)}

    async def update_event(call: ServiceCall) -> ServiceResponse:
        entity, event = await _find(hass, call)
        start: dt.date | dt.datetime = event.start
        end: dt.date | dt.datetime = event.end
        if "new_start" in call.data:
            start = _parse_moment(call.data["new_start"])
            if "new_end" in call.data:
                end = _parse_moment(call.data["new_end"])
            elif type(start) is type(event.start):
                end = start + (event.end - event.start)  # keep the length
            else:
                end = start + (dt.timedelta(days=1) if not isinstance(start, dt.datetime)
                               else dt.timedelta(hours=1))
        elif "new_end" in call.data:
            end = _parse_moment(call.data["new_end"])
        if end <= start:
            raise ServiceValidationError("La hora de fin tiene que ser después del inicio")
        new: dict[str, Any] = {
            "summary": call.data.get("new_title", event.summary),
            "dtstart": start,
            "dtend": end,
            "description": call.data.get("new_description", event.description),
        }
        if event.location:
            new["location"] = event.location
        if entity.supported_features & CalendarEntityFeature.UPDATE_EVENT:
            await entity.async_update_event(event.uid, new, recurrence_id=event.recurrence_id)
        elif entity.supported_features & (
            CalendarEntityFeature.CREATE_EVENT | CalendarEntityFeature.DELETE_EVENT
        ) == (CalendarEntityFeature.CREATE_EVENT | CalendarEntityFeature.DELETE_EVENT):
            # Google in HA has no update: create the new one first, so nothing is lost if it fails.
            await entity.async_create_event(**new)
            await entity.async_delete_event(event.uid, recurrence_id=event.recurrence_id)
        else:
            raise ServiceValidationError(f"El calendario {_label(hass, entity)} no permite cambiar eventos")
        after = CalendarEvent(start=start, end=end, summary=new["summary"])
        return {"before": _describe(event), "after": _describe(after), "calendar": _label(hass, entity)}

    hass.services.async_register(
        DOMAIN, "delete_event", delete_event, DELETE_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    hass.services.async_register(
        DOMAIN, "update_event", update_event, UPDATE_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    return True
