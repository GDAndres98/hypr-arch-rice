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
import re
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
OVERPASS = "https://overpass-api.de/api/interpreter"
# Words for "an appointment" that are never part of a title worth matching.
GENERIC_TITLES = {"cita", "evento", "compromiso", "reunion", "appointment", "event", "meeting", "proximo evento", "proxima cita"}

# Colombian addresses: "Carrera 12 # 34-56 Sur" = on Carrera 12, at the corner with Calle 34 Sur.
STREET_TYPES = {
    "avenida calle": "Calle", "avenida carrera": "Carrera", "calle": "Calle", "cll": "Calle",
    "cl": "Calle", "ac": "Calle", "carrera": "Carrera", "cra": "Carrera", "kra": "Carrera",
    "kr": "Carrera", "cr": "Carrera", "ak": "Carrera", "transversal": "Transversal",
    "tv": "Transversal", "diagonal": "Diagonal", "dg": "Diagonal",
}
CO_ADDRESS = re.compile(
    r"\b(" + "|".join(sorted(STREET_TYPES, key=len, reverse=True)) + r")\.?\s*"
    r"(\d+)\s*([a-z])?\s*(?:bis\s*)?([a-z]\b)?\s*(sur|este)?\s*"
    r"(?:#|no\.?|n°|numero)?\s*(\d+)\s*([a-z])?\s*(?:bis\s*)?-\s*\d+\s*(sur|este)?"
)
# Parts of an address that maps don't know: "Piso 2", "Edificio Central", "Apto 301"...
EXTRAS = re.compile(r"\b(piso|edificio|edif|apto|apartamento|oficina|ofi|torre|local|interior|int|consultorio|bloque)\b")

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
        vol.Optional("date"): cv.string,  # hoy / mañana / pasado mañana / YYYY-MM-DD; none = next 7 days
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


def _clean(place: str) -> str:
    """Cut floors, buildings, offices: "Carrera 12 34-56 Piso 2, Edificio X, Bogotá" -> "Carrera 12 34-56, Bogotá"."""
    parts = [EXTRAS.split(_norm(p))[0].strip(" ,-") for p in place.split(",")]
    return ", ".join(p for p in parts if p) or place


def _street_pattern(kind: str, number: str, letter: str | None, suffix: str | None) -> str:
    name = f"{kind} {number}" + (f" ?{letter}" if letter else "")
    return f"^(Avenida )?{name}( Bis)?" + (f" {suffix}" if suffix else "") + "$"


async def _corner(hass: HomeAssistant, place: str) -> tuple[float, float, str] | None:
    """A Colombian street address -> the corner of its two streets, from OpenStreetMap."""
    m = CO_ADDRESS.search(_norm(place))
    if not m:
        return None
    kind = STREET_TYPES[m[1]]
    cross_kinds = "Carrera|Transversal" if kind in ("Calle", "Diagonal") else "Calle|Diagonal"
    # "Sur" belongs to the calle side, "Este" to the carrera side, wherever they were written.
    main_is_calle = kind in ("Calle", "Diagonal")
    main_suffix = cross_suffix = None
    for suffix in (m[5], m[8]):
        if suffix and (suffix == "sur") == main_is_calle:
            main_suffix = suffix
        elif suffix:
            cross_suffix = suffix
    main = _street_pattern(kind, m[2], (m[3] or m[4] or "").upper() or None, main_suffix and main_suffix.title())
    cross = _street_pattern(f"({cross_kinds})", m[6], (m[7] or "").upper() or None, cross_suffix and cross_suffix.title())
    lat, lon = hass.config.latitude, hass.config.longitude
    query = (
        f"[out:json][timeout:25][bbox:{lat - 0.35},{lon - 0.35},{lat + 0.35},{lon + 0.35}];"
        f'way["highway"]["name"~"{main}",i]->.a;way["highway"]["name"~"{cross}",i]->.b;'
        "node(w.a)->.na;node(w.b)->.nb;node.na.nb;out 1;"
    )
    try:
        resp = await get_async_client(hass).post(
            OVERPASS, data={"data": query}, headers={"User-Agent": USER_AGENT}, timeout=30
        )
        resp.raise_for_status()
        nodes = resp.json().get("elements", [])
    except Exception:  # the corner lookup is a fallback; any failure means "not found"
        return None
    if not nodes:
        return None
    label = (
        f"{kind} {m[2]}{(m[3] or '').upper()}" + (f" {main_suffix.title()}" if main_suffix else "")
        + f" con {m[6]}{(m[7] or '').upper()}" + (f" {cross_suffix.title()}" if cross_suffix else "")
    )
    return float(nodes[0]["lat"]), float(nodes[0]["lon"]), label


async def _search(hass: HomeAssistant, place: str) -> tuple[float, float, str]:
    if corner := await _corner(hass, place):  # street addresses: the corner beats a street-wide guess
        return corner
    try:
        return await _nominatim(hass, place)
    except ServiceValidationError:
        if (cleaned := _clean(place)) == place:
            raise
        return await _nominatim(hass, cleaned)


async def _nominatim(hass: HomeAssistant, place: str) -> tuple[float, float, str]:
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
    day = _day(data.get("date"), now.date())
    if day is not None and day >= now.date():
        start, end = dt_util.start_of_local_day(day), dt_util.start_of_local_day(day + dt.timedelta(days=1))
    else:  # no date, or one in the past (voice models often get the year wrong): the coming days
        start, end = now, now + dt.timedelta(days=7 if day is None else 14)
        day = None
    events = await entity.async_get_events(hass, start, end)
    events.sort(key=lambda e: dt_util.as_local(e.start) if isinstance(e.start, dt.datetime) else dt_util.start_of_local_day(e.start))
    title = data.get("title")
    if title and _norm(title).split(" ", 1)[-1] in GENERIC_TITLES:  # "la cita" is any event, not a title
        title = None
    if title:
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
        when = f"el {day}" if day else "en los próximos días"
        raise ServiceValidationError(f"No encontré un evento {what}{when}")
    if (title or time) and day is not None:  # on one given day, several matches = ask which
        if len(events) > 1:
            names = "; ".join(f"'{e.summary}' {_when(e)}" for e in events)
            raise ServiceValidationError(f"Hay varios eventos que coinciden: {names}. Pregunta cuál.")
    event = events[0]
    if not (event.location or "").strip():
        raise ServiceValidationError(f"El evento '{event.summary}' no tiene ubicación")
    return event


def _day(value: str | None, today: dt.date) -> dt.date | None:
    """'hoy', 'mañana', 'pasado mañana' or YYYY-MM-DD; None = no date given."""
    if not value or not value.strip():
        return None
    word = _norm(value)
    relative = {"hoy": 0, "today": 0, "manana": 1, "tomorrow": 1, "pasado manana": 2}
    if word in relative:
        return today + dt.timedelta(days=relative[word])
    day = dt_util.parse_date(value.strip()[:10])
    if day is None:
        raise ServiceValidationError(f"Fecha no válida: {value}. Usa hoy, mañana o AAAA-MM-DD")
    return day


def _when(event: CalendarEvent) -> str:
    if isinstance(event.start, dt.datetime):
        return f"el {dt_util.as_local(event.start):%Y-%m-%d a las %H:%M}"
    return f"el {event.start} (todo el día)"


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
