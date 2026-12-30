"""Travel tools: travel time between two places, for voice assistants.

HA's Waze Travel Time integration routes fine, but Waze's own address search returns an error
page for Colombian place names. This action resolves each place itself, then asks Waze for the
route with live traffic:

1. "casa" / "home" -> HA's home location (never leaves this machine as a search)
2. an HA zone, by name (case and accents ignored) -> its coordinates
3. anything else -> OpenStreetMap Nominatim search, limited to the home country

Written for arch-journal#8 (Echo Dot voice assistant). Configure with `travel_tools:` in
configuration.yaml.
"""

from __future__ import annotations

import unicodedata

import voluptuous as vol
from pywaze.route_calculator import WazeRouteCalculator, WRCError

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.helpers.typing import ConfigType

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


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the action."""

    async def travel_time(call: ServiceCall) -> ServiceResponse:
        o_lat, o_lon, o_name = await _resolve(hass, call.data["origin"])
        d_lat, d_lon, d_name = await _resolve(hass, call.data["destination"])
        waze = WazeRouteCalculator(region=WAZE_REGION, client=get_async_client(hass))
        try:
            routes = await waze.calc_routes(
                f"{o_lat},{o_lon}",
                f"{d_lat},{d_lon}",
                real_time=True,
                time_delta=call.data["leave_in_minutes"],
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
            "leaving_in_minutes": call.data["leave_in_minutes"],
        }

    hass.services.async_register(
        DOMAIN, "travel_time", travel_time, SCHEMA, supports_response=SupportsResponse.ONLY
    )
    return True
