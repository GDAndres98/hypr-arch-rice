"""Travel tools: travel time between two places, for voice assistants.

HA's Waze Travel Time integration routes fine, but Waze's own address search returns an error
page for Colombian place names. This action resolves each place itself, then asks Waze for the
route with live traffic:

1. "casa" / "home" -> HA's home location (never leaves this machine as a search)
2. an HA zone, by name (case and accents ignored) -> its coordinates
3. anything else -> OpenStreetMap Nominatim search, limited to the home country

`time_to_event` does the same to a calendar event's location. It finds the event itself, so a voice
assistant that refuses to act after reading calendar text (TECHO5's realtime voice) asks one question.

Written for arch-journal#8 (Echo Dot voice assistant). Configure with `travel_tools:` in
configuration.yaml.
"""

from __future__ import annotations

import datetime as dt
import unicodedata

import voluptuous as vol
from pywaze.route_calculator import WazeRouteCalculator, WRCError

from homeassistant.components.calendar import CalendarEvent
from homeassistant.components.calendar.const import DATA_COMPONENT
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

DOMAIN = "travel_tools"
CONFIG_SCHEMA = cv.empty_config_schema(DOMAIN)

# Waze's "rest of world" server; its Americas server answers "Internal Error" for Colombia.
WAZE_REGION = "EU"
NOMINATIM = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "home-assistant-travel-tools/0.1"
HOME_WORDS = {"casa", "mi casa", "la casa", "home", "my house", "house", "hogar"}

SCHEMA = vol.Schema(
    {
        vol.Required("origin"): cv.string,
        vol.Required("destination"): cv.string,
        vol.Optional("leave_in_minutes", default=0): vol.All(vol.Coerce(int), vol.Range(0, 1440)),
    }
)


EVENT_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_id,
        vol.Optional("date"): cv.string,  # YYYY-MM-DD, default today
        vol.Optional("title"): cv.string,  # part of the title; none = the next event with a location
        vol.Optional("time"): cv.string,  # HH:MM, to pick one of several matches
        vol.Optional("origin", default="casa"): cv.string,
    }
)


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).casefold().split())


def _zone(hass: HomeAssistant, wanted: str) -> tuple[float, float, str] | None:
    """An HA zone whose name matches ("la margarita" finds the zone "Margarita")."""
    for state in hass.states.async_all("zone"):
        name = _norm(state.name)
        if wanted == name or wanted.removeprefix("el ").removeprefix("la ") == name:
            lat, lon = state.attributes.get("latitude"), state.attributes.get("longitude")
            if lat is not None and lon is not None:
                return float(lat), float(lon), state.name
    return None


async def _search(hass: HomeAssistant, place: str) -> tuple[float, float, str]:
    params = {"q": place, "format": "jsonv2", "limit": "1"}
    if country := hass.config.country:
        params["countrycodes"] = country.lower()
    client = get_async_client(hass)
    try:
        resp = await client.get(NOMINATIM, params=params, headers={"User-Agent": USER_AGENT}, timeout=10)
        resp.raise_for_status()
        found = resp.json()
    except Exception as err:  # network, HTTP or JSON problems all mean "couldn't search"
        raise ServiceValidationError(f"No pude buscar '{place}' en el mapa: {err}") from err
    if not found:
        raise ServiceValidationError(
            f"No encontré '{place}' en el mapa. Prueba con otro nombre, el barrio o la ciudad."
        )
    hit = found[0]
    # "Centro Comercial Andino, 82-71, Carrera 12, UPZs de Bogotá, …, Colombia" is too long to say.
    short = ", ".join(hit.get("display_name", place).split(", ")[:3])
    return float(hit["lat"]), float(hit["lon"]), short


async def _resolve(hass: HomeAssistant, place: str) -> tuple[float, float, str]:
    wanted = _norm(place)
    if wanted in HOME_WORDS:
        return hass.config.latitude, hass.config.longitude, "casa"
    if zone := _zone(hass, wanted):
        return zone
    return await _search(hass, place)


async def _route(hass: HomeAssistant, origin: str, destination: str, leave_in: int) -> dict:
    o_lat, o_lon, o_name = await _resolve(hass, origin)
    d_lat, d_lon, d_name = await _resolve(hass, destination)
    waze = WazeRouteCalculator(region=WAZE_REGION, client=get_async_client(hass))
    try:
        routes = await waze.calc_routes(
            f"{o_lat},{o_lon}",
            f"{d_lat},{d_lon}",
            real_time=True,
            time_delta=leave_in,
            alternatives=1,
        )
    except WRCError as err:
        raise ServiceValidationError(f"Waze no pudo calcular la ruta: {err}") from err
    if not routes:
        raise ServiceValidationError("Waze no encontró una ruta entre esos lugares")
    route = routes[0]
    return {
        "minutes": round(route.duration),
        "km": round(route.distance, 1),
        "via": route.name,
        "from": o_name,
        "to": d_name,
        "leaving_in_minutes": leave_in,
    }


async def _event(hass: HomeAssistant, data: dict) -> CalendarEvent:
    """The event asked for: by title (and time) on the day, or the day's next one with a location."""
    entity = hass.data[DATA_COMPONENT].get_entity(data["entity_id"])
    if entity is None:
        raise ServiceValidationError(f"No existe el calendario {data['entity_id']}")
    now = dt_util.now()
    day = dt_util.parse_date(data["date"].strip()[:10]) if data.get("date") else now.date()
    if day is None:
        raise ServiceValidationError(f"Fecha no válida: {data['date']}")
    start = dt_util.start_of_local_day(day)
    events = await entity.async_get_events(hass, start, start + dt.timedelta(days=1))
    if title := data.get("title"):
        events = [e for e in events if _norm(title) in _norm(e.summary)]
    if time := data.get("time"):
        events = [
            e for e in events
            if isinstance(e.start, dt.datetime) and f"{dt_util.as_local(e.start):%H:%M}" == time.strip()[:5]
        ]
    if not title and not time:  # "my next appointment": still ahead, and somewhere
        events = [e for e in events if e.location and (not isinstance(e.start, dt.datetime) or e.start > now)]
    if not events:
        what = f"con '{title}' " if title else "con ubicación "
        raise ServiceValidationError(f"No encontré un evento {what}el {day}")
    if title or time:
        if len(events) > 1:
            names = "; ".join(f"'{e.summary}' {_when(e)}" for e in events)
            raise ServiceValidationError(f"Hay varios eventos que coinciden: {names}. Pregunta cuál.")
    event = events[0]
    if not (event.location or "").strip():
        raise ServiceValidationError(f"El evento '{event.summary}' no tiene ubicación")
    return event


def _when(event: CalendarEvent) -> str:
    if isinstance(event.start, dt.datetime):
        return f"a las {dt_util.as_local(event.start):%H:%M}"
    return "todo el día"


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions."""

    async def travel_time(call: ServiceCall) -> ServiceResponse:
        return await _route(hass, call.data["origin"], call.data["destination"], call.data["leave_in_minutes"])

    async def time_to_event(call: ServiceCall) -> ServiceResponse:
        event = await _event(hass, call.data)
        route = await _route(hass, call.data["origin"], event.location, 0)
        answer = {"event": event.summary, "starts": _when(event), "location": event.location, **route}
        if isinstance(event.start, dt.datetime):
            leave = dt_util.as_local(event.start) - dt.timedelta(minutes=route["minutes"])
            answer["leave_at"] = f"{leave:%H:%M}"
            answer["late"] = leave < dt_util.now()
        return answer

    hass.services.async_register(
        DOMAIN, "travel_time", travel_time, SCHEMA, supports_response=SupportsResponse.ONLY
    )
    hass.services.async_register(
        DOMAIN, "time_to_event", time_to_event, EVENT_SCHEMA, supports_response=SupportsResponse.ONLY
    )
    return True
