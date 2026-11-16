"""Получение тарифа для готового маршрута через TollGuru TollTally."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
from html import unescape
from math import isfinite
import os
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

URL = "https://apis.tollguru.com/toll/v2/complete-polyline-from-mapping-service"
SOURCE = ("TollGuru · тарифы по маршруту", "https://tollguru.com/toll-calculator-russia")


def encode_polyline(geometry):
    encoded = []
    previous = [0, 0]
    for lon, lat in geometry:
        for axis, coordinate in enumerate((lat, lon)):
            value = round(coordinate * 100_000)
            delta = value - previous[axis]
            previous[axis] = value
            bits = ~(delta << 1) if delta < 0 else delta << 1
            while bits >= 32:
                encoded.append(chr((32 | (bits & 31)) + 63))
                bits >>= 5
            encoded.append(chr(bits + 63))
    return "".join(encoded)


def quote(key, geometry, departure):
    request = Request(URL, json.dumps({
        "mapProvider": "osm",
        "polyline": encode_polyline(geometry),
        "departure_time": departure,
        "vehicle": {"type": "2AxlesAuto"},
        "units": {"currency": "RUB"},
    }).encode(), {"Content-Type": "application/json", "x-api-key": key})
    try:
        with urlopen(request, timeout=8) as response:
            payload = json.loads(response.read(4_000_000))
        if payload.get("status") != "OK":
            return None, None
        route = payload["route"]
        if route["hasTolls"] is False:
            return False, 0
        if route["hasTolls"] is not True:
            return None, None
        if payload["summary"]["currency"] != "RUB":
            return True, None
        costs = route["costs"]
        for method in ("cash", "licensePlate"):
            amount = costs.get(method)
            if type(amount) in (int, float) and isfinite(amount) and amount > 0:
                return True, amount
        return True, None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, None


def route_quotes(routes, minutes):
    key = os.environ.get("TOLLGURU_API_KEY", "").strip()
    if not key:
        return [(None, None)] * len(routes)
    now = datetime.now(ZoneInfo("Europe/Moscow"))
    departure = now.replace(hour=minutes // 60, minute=minutes % 60, second=0, microsecond=0)
    if departure < now.replace(second=0, microsecond=0):
        departure += timedelta(days=1)
    timestamp = int(departure.timestamp())
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(lambda route: quote(key, route["geometry"], timestamp), routes))

PUBLIC_PLANNER_URL = "https://platnayadoroga.ru/api/planner/multi-road"
PUBLIC_SOURCE = ("Платная дорога · тарифная база", "https://platnayadoroga.ru/istochniki")
ROAD_SLUGS = {
    "М-11 «Нева»": "m11-neva",
    "М-4 «Дон»": "m4-don",
    "М-12 «Восток»": "m12-vostok",
    "М-1 Беларусь": "m1-belarus",
    "М-3 «Украина»": "m3-ukraina",
    "А-113 ЦКАД": "ckad",
    "ЗСД": "zsd",
    "Обход Одинцова": "obkhod-odintsova",
    "МСД": "msd",
    "Проспект Багратиона": "bagrationa",
    "Мытищинская хорда": "mytishchinskaya-khorda",
    "А-289 Краснодар-Крымский мост": "a289",
}


def public_route_quote(geometry, departure_minutes):
    """Цена участков с ПВП по открытой базе сайта Платная дорога."""
    data_path = os.path.join(os.path.dirname(__file__), "toll_booths.json")
    try:
        with open(data_path, encoding="utf-8") as file:
            booths = json.load(file)
        for booth in booths:
            booth["road"] = unescape(booth["road"]).replace("\\xab", "«").replace("\\xbb", "»")
            booth["name"] = unescape(booth["name"]).replace("\\xab", "«").replace("\\xbb", "»")
    except (OSError, ValueError):
        return None

    matched = []
    for index, point in enumerate(geometry):
        lon, lat = point
        for booth in booths:
            if abs(lat - booth["lat"]) < 0.003 and abs(lon - booth["lon"]) < 0.004:
                matched.append((index, booth))
    by_road = {}
    for index, booth in matched:
        by_road.setdefault(booth["road"], []).append((index, booth))

    roads = [(name, entries) for name, entries in by_road.items()
             if name in ROAD_SLUGS]
    if not roads:
        return 0

    departure = f"{departure_minutes // 60:02}:{departure_minutes % 60:02}"
    body = {
        "roadSlugs": [ROAD_SLUGS[name] for name, _ in roads],
        "roadReverses": [entries[0][0] > entries[-1][0] for _, entries in roads],
        "roadFirstKm": [entries[0][1].get("km") for _, entries in roads],
        "roadLastKm": [entries[-1][1].get("km") for _, entries in roads],
        "fuelConsumption": 8, "tankVolume": 50, "fuelType": "ai95",
        "fuelPrice": 60, "currentFuelPercent": 100,
        "departureTime": departure, "travelWith": "family",
        "maxDriveHours": 5, "noNightStop": True,
    }
    request = Request(PUBLIC_PLANNER_URL, json.dumps(body).encode(), {
        "Content-Type": "application/json",
        "User-Agent": "KlinTverRoutePlanner/2.4",
    }, method="POST")
    try:
        with urlopen(request, timeout=12) as response:
            payload = json.loads(response.read(2_000_000))
        amount = payload["costs"]["toll"]
        if type(amount) is int and amount >= 0:
            return amount
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def public_route_quotes(routes, departure_minutes):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(
            lambda route: public_route_quote(route["geometry"], departure_minutes),
            routes,
        ))
