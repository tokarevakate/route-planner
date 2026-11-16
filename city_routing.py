"""Маршруты между городами из локального справочника через OSRM."""

import csv
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

OSRM_URL = "https://routing.openstreetmap.de/routed-car"
OSRM_LOCK = Lock()
last_request = float("-inf")


class RoutingUnavailable(Exception):
    """Внешний сервис недоступен или вернул неожиданный ответ."""


@dataclass(frozen=True)
class City:
    name: str
    region: str
    lon: float
    lat: float

    @property
    def label(self) -> str:
        if not self.region or normalize(self.name) == normalize(self.region):
            return self.name
        return f"{self.name} — {self.region}"

    @property
    def coordinates(self) -> str:
        return f"{self.lon:.7f},{self.lat:.7f}"


@lru_cache(maxsize=1)
def cities() -> tuple[City, ...]:
    path = Path(__file__).with_name("russian_cities.csv")
    with path.open(encoding="utf-8", newline="") as file:
        return tuple(City(row["name"], row["region"], float(row["lon"]), float(row["lat"]))
                     for row in csv.DictReader(file))


def normalize(name: str) -> str:
    return " ".join(name.casefold().replace("ё", "е").split())


@lru_cache(maxsize=256)
def geocode_city(url: str, name: str) -> tuple[City, ...]:
    params = urlencode({"q": name.replace(" — ", ", "), "countrycodes": "ru",
                        "format": "geocodejson", "layer": "address",
                        "accept-language": "ru", "limit": 20})
    request = Request(url.rstrip("/") + "/search?" + params, headers={
        "Accept": "application/json", "User-Agent": "KlinTverRoutePlanner/2.2",
    })
    try:
        with urlopen(request, timeout=8) as response:
            payload = json.loads(response.read(1_000_000))
        matches = {}
        for feature in payload["features"]:
            address = feature["properties"]["geocoding"]
            if address["type"] not in {"city", "town"}:
                continue
            if normalize(address["name"]) != normalize(name.split(" — ")[0].split(",")[0]):
                continue
            geometry = feature["geometry"]
            if geometry["type"] != "Point":
                continue
            lon, lat = map(float, geometry["coordinates"])
            if not (-180 <= lon <= 180 and -90 <= lat <= 90):
                continue
            city = City(address["name"], address.get("state", ""), lon, lat)
            matches.setdefault(city.label, city)
        return tuple(matches.values())
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise RoutingUnavailable("Не удалось проверить название города во внешнем справочнике.") from exc


def find_city(value: str) -> City:
    if not value.strip() or len(value) > 200:
        raise ValueError("Введите название города из справочника.")
    name = normalize(value)
    name = {"мск": "москва", "спб": "санкт-петербург", "питер": "санкт-петербург",
            "санкт петербург": "санкт-петербург"}.get(name, name)
    matches = [city for city in cities()
               if name in (normalize(city.name), normalize(city.label))]
    geocoder = os.environ.get("ROUTE_PLANNER_GEOCODER_URL", "").strip()
    if not matches and geocoder:
        matches = geocode_city(geocoder, name)
    if not matches:
        raise ValueError(f"«{value}» отсутствует в справочнике городов России.")
    if len(matches) > 1:
        labels = ", ".join(city.label for city in matches)
        raise ValueError(f"Уточните город «{value}». Варианты: {labels}.")
    return matches[0]


@lru_cache(maxsize=64)
def routes_for(base_url: str, start: City, finish: City) -> tuple[dict, ...]:
    global last_request
    params = urlencode({"alternatives": "true", "overview": "full", "geometries": "geojson"})
    path = f"/route/v1/driving/{start.coordinates};{finish.coordinates}?{params}"
    request = Request(base_url.rstrip("/") + path, headers={
        "User-Agent": "KlinTverRoutePlanner/2.0 (+https://github.com/tokarevakate/klin-tver-route-planner)",
        "Accept": "application/json",
    })
    try:
        with OSRM_LOCK:
            sleep(max(0, 1 - (monotonic() - last_request)))
            last_request = monotonic()
            try:
                response = urlopen(request, timeout=12)
            except HTTPError as exc:
                if exc.code != 400:
                    exc.close()
                    raise
                response = exc
            with response:
                payload = json.loads(response.read(4_000_000))
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        raise RoutingUnavailable("Сервис маршрутов временно недоступен. Попробуйте позже.") from exc

    if not isinstance(payload, dict):
        raise RoutingUnavailable("Сервис маршрутов вернул неожиданный ответ.")
    if payload.get("code") in {"NoRoute", "NoSegment"}:
        raise ValueError("Сервис не нашёл автомобильный маршрут между этими городами.")
    if payload.get("code") != "Ok":
        raise RoutingUnavailable("Сервис маршрутов вернул неожиданный ответ.")
    try:
        routes = tuple(
            {"distance": float(route["distance"]), "duration": float(route["duration"]),
             "geometry": route["geometry"]["coordinates"]}
            for route in payload["routes"]
        )
        if not routes or not all(
            isfinite(route["distance"]) and route["distance"] > 0
            and isfinite(route["duration"]) and route["duration"] > 0
            and len(route["geometry"]) >= 2
            and all(len(point) == 2 and all(isfinite(coord) for coord in point)
                    for point in route["geometry"])
            for route in routes
        ):
            raise ValueError("invalid route")
        return routes
    except (KeyError, TypeError, ValueError) as exc:
        raise RoutingUnavailable("Сервис маршрутов вернул неполные данные.") from exc


def city_plan(origin: str, destination: str, objective: str, consumption) -> dict:
    if objective not in {"duration", "distance", "fuel"}:
        raise ValueError("Выберите критерий оптимизации.")
    start, finish = find_city(origin), find_city(destination)
    if start == finish:
        raise ValueError("Выберите два разных города.")
    base_url = os.environ.get("ROUTE_PLANNER_OSRM_URL", OSRM_URL)
    options = []
    for route in routes_for(base_url, start, finish):
        km = route["distance"] / 1000
        minutes = route["duration"] / 60
        speed = min(130, max(10, 60 * km / minutes))
        options.append({"distance": km, "duration": minutes,
                        "fuel": consumption(speed, 0, None) * km / 100,
                        "geometry": route["geometry"]})
    options.sort(key=lambda route: (route[objective], route["duration"], route["distance"]))
    return {"origin": start.label, "destination": finish.label, "routes": options}


VALHALLA_URL = "https://valhalla1.openstreetmap.de/route"


def decode_shape(shape: str) -> list[list[float]]:
    """Valhalla кодирует широту и долготу с точностью 10⁻⁶ градуса."""
    coordinates = []
    totals = [0, 0]
    index = 0
    while index < len(shape):
        for axis in range(2):
            value = shift = 0
            while True:
                chunk = ord(shape[index]) - 63
                index += 1
                if not 0 <= chunk <= 63 or shift > 30:
                    raise ValueError("invalid polyline")
                value |= (chunk & 31) << shift
                if chunk < 32:
                    break
                shift += 5
            totals[axis] += ~(value >> 1) if value & 1 else value >> 1
        coordinates.append([totals[1] / 1e6, totals[0] / 1e6])
    return coordinates


def valhalla_routes(start: City, finish: City, preference: dict) -> list[dict]:
    global last_request
    query = {
        "locations": [{"lat": city.lat, "lon": city.lon} for city in (start, finish)],
        "costing": "auto", "costing_options": {"auto": preference},
        "units": "kilometers", "alternates": 2, "directions_type": "maneuvers",
    }
    params = urlencode({"json": json.dumps(query, separators=(",", ":"))})
    url = os.environ.get("ROUTE_PLANNER_VALHALLA_URL", VALHALLA_URL)
    request = Request(f"{url}?{params}", headers={
        "Accept": "application/json",
        "X-Client-Id": "tokarevakate-klin-tver-route-planner",
        "User-Agent": "KlinTverRoutePlanner/2.1 (+https://github.com/tokarevakate/klin-tver-route-planner)",
    })
    try:
        with OSRM_LOCK:
            sleep(max(0, 1 - (monotonic() - last_request)))
            last_request = monotonic()
            try:
                response = urlopen(request, timeout=20)
            except HTTPError as exc:
                if exc.code != 400:
                    exc.close()
                    raise
                response = exc
            with response:
                payload = json.loads(response.read(8_000_000))
        if payload.get("error_code") in {170, 171, 442, 443}:
            return []
        trips = [payload["trip"], *(item["trip"] for item in payload.get("alternates", []))]
        routes = []
        for trip in trips:
            summary = trip["summary"]
            legs = trip["legs"]
            km, seconds = float(summary["length"]), float(summary["time"])
            geometry = [point for leg in legs for point in decode_shape(leg["shape"])]
            if not (isfinite(km) and km > 0 and isfinite(seconds) and seconds > 0 and len(geometry) >= 2):
                raise ValueError("invalid route")
            flags = [leg["summary"].get("has_toll") for leg in legs]
            trip_flag = summary.get("has_toll")
            toll = True if trip_flag is True or any(flag is True for flag in flags) else (
                False if trip_flag is False or all(flag is False for flag in flags) else None
            )
            paid_roads = list(dict.fromkeys(
                name for leg in legs for maneuver in leg.get("maneuvers", [])
                if maneuver.get("toll")
                for name in maneuver.get("street_names", []) if isinstance(name, str)
            ))
            elapsed = 0
            toll_maneuvers = []
            for leg in legs:
                for maneuver in leg.get("maneuvers", []):
                    if maneuver.get("toll"):
                        names = tuple(name for name in maneuver.get("street_names", [])
                                      if isinstance(name, str))
                        toll_maneuvers.append((names, elapsed))
                    elapsed += float(maneuver.get("time", 0))
            routes.append({"distance": km * 1000, "duration": seconds, "geometry": geometry,
                           "toll_road": toll, "paid_roads": paid_roads, "provider": "Valhalla",
                           "toll_maneuvers": toll_maneuvers})
        return routes
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        raise RoutingUnavailable("Не удалось получить маршруты Valhalla.") from exc


def routes_through_toll_gates(start: City, finish: City, base_url: str) -> tuple[dict, ...]:
    """Builds distinct alternatives that explicitly pass toll plazas near the corridor."""
    path = Path(__file__).with_name("toll_booths.json")
    with path.open(encoding="utf-8") as file:
        booths = json.load(file)

    def distance_to_corridor(booth):
        x1, y1 = start.lon, start.lat
        x2, y2 = finish.lon, finish.lat
        px, py = booth["lon"], booth["lat"]
        dx, dy = x2 - x1, y2 - y1
        fraction = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy or 1)))
        return ((px - (x1 + fraction * dx)) ** 2 + (py - (y1 + fraction * dy)) ** 2) ** 0.5

    candidates = sorted(
        (booth for booth in booths if distance_to_corridor(booth) < 0.18),
        key=distance_to_corridor,
    )[:8]
    routes = []
    for booth in candidates:
        points = f"{start.coordinates};{booth['lon']:.7f},{booth['lat']:.7f};{finish.coordinates}"
        request = Request(
            f"{base_url.rstrip('/')}/route/v1/driving/{points}?"
            "overview=full&geometries=geojson",
            headers={"Accept": "application/json", "User-Agent": "KlinTverRoutePlanner/2.4"},
        )
        try:
            with urlopen(request, timeout=8) as response:
                payload = json.loads(response.read(2_000_000))
            if payload.get("code") != "Ok" or not payload.get("routes"):
                continue
            route = payload["routes"][0]
            geometry = route["geometry"]["coordinates"]
            distance, duration = float(route["distance"]), float(route["duration"])
            if distance <= 0 or duration <= 0:
                continue
            routes.append({
                "distance": distance, "duration": duration, "geometry": geometry,
                "toll_road": True, "paid_roads": [booth["road"]],
                "provider": "OSRM · маршрут через ПВП",
            })
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return tuple(routes)


@lru_cache(maxsize=32)
def discover_routes(start: City, finish: City, osrm_url: str) -> tuple[dict, ...]:
    try:
        routes = valhalla_routes(start, finish, {})
    except RoutingUnavailable:
        routes = []
    if routes:
        preferences = (
            {"exclude_tolls": True},
            {"use_tolls": 1, "use_highways": 1},
            {"use_tolls": 0.25, "use_highways": 0.5},
        )
        for preference in preferences:
            try:
                routes.extend(valhalla_routes(start, finish, preference))
            except RoutingUnavailable:
                continue

    has_paid_route = any(route["toll_road"] is True for route in routes)
    has_free_route = any(route["toll_road"] is False for route in routes)
    if not has_paid_route or not has_free_route or len(routes) < 3:
        try:
            routes.extend(routes_through_toll_gates(start, finish, osrm_url))
        except (OSError, ValueError):
            pass

    unique = {}

    def add(candidate):
        shape = json.dumps(candidate["geometry"], separators=(",", ":"))
        key = hashlib.sha256(shape.encode()).hexdigest()[:16]
        unique.setdefault(key, dict(candidate, id=key))

    for candidate in routes:
        add(candidate)
    has_paid_route = any(route.get("toll_road") is True for route in unique.values())
    has_free_route = any(route.get("toll_road") is False for route in unique.values())
    if len(unique) < 3 or not has_paid_route or not has_free_route:
        try:
            alternatives = routes_for(osrm_url, start, finish)
        except (RoutingUnavailable, ValueError):
            if not unique:
                raise
        else:
            for candidate in alternatives:
                add(dict(candidate, toll_road=None, provider="OSRM"))
    return tuple(unique.values())
