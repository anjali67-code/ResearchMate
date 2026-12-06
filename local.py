"""Local shop discovery for Personal mode.

The city or PIN code is turned into coordinates with Nominatim (OpenStreetMap)
and the shops themselves come from the Overpass API, so no extra key is needed
and nothing is invented: if OpenStreetMap does not know a shop, it is not
shown. A ``GOOGLE_PLACES_API_KEY`` is optional and only adds ratings and
"open now" data, because OpenStreetMap has no ratings.

Public API
----------
``validate_location(text)``      "" when the input looks usable, else a message.
``geocode(text)``                {"lat", "lon", "city", "label", "pin", "state"}
``search_local(item, location)`` (place, shops) sorted by distance.
"""

from __future__ import annotations

import copy
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone

import requests

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
# Overpass mirrors are independent: the main instance returns 502 or times out
# under load, so each query is tried against several before giving up. Regional
# extracts (for example overpass.osm.ch) are deliberately not used: they return
# an empty result outside their own country.
OVERPASS_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
)
OVERPASS_ATTEMPTS = 1  # per mirror: the next mirror is the better retry
# Wall-clock budget for the whole mirror loop. A blocked or dead network must
# not hold the page for minutes while online stores could already answer.
OVERPASS_BUDGET = 8
PHOTON_URL = "https://photon.komoot.io/api/"
PLACES_URL = "https://maps.googleapis.com/maps/api/place/nearbysearch/json"
USER_AGENT = "Webnest/1.0 (local shop search; personal project)"
IST = timezone(timedelta(hours=5, minutes=30))

DEFAULT_RADIUS_KM = 6
# When a tight radius finds nothing the search widens to these multiples before
# the UI has to fall back to online stores.
RADIUS_STEPS = (1, 2, 4)
MAX_RADIUS_KM = 25
MAX_SHOPS = 14

# Small in-process cache: the Overpass mirrors are rate limited and a repeated
# search within the same session should not wait on them again.
_CACHE: dict[str, tuple[float, object]] = {}
CACHE_TTL = 1800
GEOCODE_TTL = 86400
PIN_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


class LocalError(RuntimeError):
    """Raised with a message that is safe to show to the user."""


# ---------------------------------------------------------------------------
# Cache helpers
# ---------------------------------------------------------------------------

def _cache_get(key: str, ttl: int):
    entry = _CACHE.get(key)
    if not entry:
        return None
    stored_at, value = entry
    if time.time() - stored_at > ttl:
        _CACHE.pop(key, None)
        return None
    return copy.deepcopy(value)


def _cache_set(key: str, value) -> None:
    _CACHE[key] = (time.time(), copy.deepcopy(value))
    if len(_CACHE) > 64:  # keep the process from growing without bound
        oldest = sorted(_CACHE, key=lambda name: _CACHE[name][0])[:16]
        for name in oldest:
            _CACHE.pop(name, None)


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------

def validate_location(text: str) -> str:
    """Return an error message for a bad city/PIN, or "" when it is fine."""
    value = (text or "").strip()
    if not value:
        return "Please enter your city or a 6-digit PIN code."
    if re.fullmatch(r"[\d\s-]+", value):
        digits = re.sub(r"\D", "", value)
        if len(digits) != 6:
            return (
                f"'{value}' is not a valid PIN code - an Indian PIN code has "
                "exactly 6 digits."
            )
        return ""
    if len(value) < 2:
        return "Please enter a city name or a 6-digit PIN code."
    if not re.search(r"[A-Za-z\u0900-\u097F\u0C80-\u0CFF]", value):
        return "Please use letters for a city name, or 6 digits for a PIN code."
    if len(value) > 80:
        return "That location is too long - use a city name or a PIN code."
    return ""


# ---------------------------------------------------------------------------
# Geocoding
# ---------------------------------------------------------------------------

def geocode(text: str, timeout: int = 12) -> dict:
    """Turn "Kalaburagi" or "585101" into coordinates via Nominatim."""
    value = (text or "").strip()
    cache_key = "geo:" + value.lower()
    cached = _cache_get(cache_key, GEOCODE_TTL)
    if cached is not None:
        return cached
    params = {"format": "jsonv2", "addressdetails": 1, "limit": 1}
    pin_match = PIN_RE.search(value)
    digits_only = re.sub(r"[\s-]", "", value).isdigit()

    if pin_match and digits_only:
        params["postalcode"] = pin_match.group(1)
        params["country"] = "India"
    else:
        params["q"] = f"{value}, India"

    try:
        response = requests.get(
            NOMINATIM_URL,
            params=params,
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as exc:
        raise LocalError(
            "The location service could not be reached. Check your internet "
            "connection and try again."
        ) from exc
    except ValueError as exc:
        raise LocalError("The location service returned an unreadable answer.") from exc

    if not data:
        raise LocalError(
            f"I could not find '{value}'. Check the spelling, or try the 6-digit "
            "PIN code instead."
        )

    top = data[0]
    address = top.get("address") or {}
    city = (
        address.get("city")
        or address.get("town")
        or address.get("village")
        or address.get("municipality")
        or address.get("suburb")
        or address.get("state_district")
        or top.get("name")
        or value
    )
    state = address.get("state") or ""
    label = ", ".join(part for part in (city, state) if part)

    try:
        place = {
            "lat": float(top["lat"]),
            "lon": float(top["lon"]),
            "city": str(city),
            "state": str(state),
            "label": label or str(top.get("display_name") or value),
            "pin": str(address.get("postcode") or (pin_match.group(1) if pin_match else "")),
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise LocalError("The location service returned an unusable answer.") from exc

    _cache_set(cache_key, place)
    return place


# ---------------------------------------------------------------------------
# OSM tag selection
# ---------------------------------------------------------------------------

_TAG_KEYWORDS = (
    (("cake", "bakery", "pastry", "bake", "cupcake", "brownie"),
     ("shop=bakery", "shop=confectionery", "shop=pastry", "shop=cake")),
    (("flower", "florist", "bouquet", "rose", "garland"), ("shop=florist", "shop=garden_centre")),
    (("chocolate", "sweet", "mithai"), ("shop=confectionery", "shop=sweets", "shop=chocolate")),
    # "photo frames" is rarely tagged as a photo shop: gift, stationery and
    # printing shops are where frames are actually sold.
    (("photo", "frame", "print", "album", "canvas", "poster"),
     ("shop=photo", "shop=copyshop", "shop=stationery", "shop=gift",
      "shop=frames", "shop=printing", "craft=photographer")),
    (("gift", "hampers", "hamper", "present", "mug", "personalised", "customised", "customized"),
     ("shop=gift", "shop=variety_store", "shop=department_store", "shop=stationery")),
    (("toy", "teddy"), ("shop=toys",)),
    (("jewel", "jewellery", "jewelry", "ring"), ("shop=jewelry",)),
    (("cloth", "clothing", "shirt", "dress", "saree"), ("shop=clothes",)),
    (("book", "stationery", "pen", "notebook"), ("shop=books", "shop=stationery")),
    (("electronic", "mobile", "laptop"), ("shop=electronics", "shop=mobile_phone")),
    (("watch", "clock"), ("shop=watches", "shop=gift")),
)

_DEFAULT_TAGS = (
    "shop=gift",
    "shop=stationery",
    "shop=bakery",
    "shop=florist",
    "shop=confectionery",
    "shop=photo",
    "shop=copyshop",
)

# Broad fallback used when the specific tags return nothing in a small city.
_FALLBACK_TAGS = ("shop=gift", "shop=stationery", "shop=variety_store", "shop=department_store")

# Nominatim matches plain category names far better than a shopping phrase:
# "bakery Kalaburagi" finds shops that "birthday cakes Kalaburagi" misses. These
# are tried when the parsed query finds fewer than three named places, which is
# the usual case in smaller cities and whenever Overpass is unreachable.
_BROAD_TERMS = (
    (("cake", "bakery", "pastry", "bake", "cupcake", "brownie"), ("cake shop", "bakery")),
    (("flower", "florist", "bouquet", "rose", "garland"), ("florist", "flower shop")),
    (("chocolate", "sweet", "mithai"), ("sweet shop", "chocolate shop")),
    (("photo", "frame", "print", "album", "canvas", "poster"),
     ("photo studio", "stationery shop", "printing shop")),
    (("gift", "hampers", "hamper", "present", "mug", "personalised", "customised", "customized"),
     ("gift shop", "stationery shop")),
    (("toy", "teddy"), ("toy shop",)),
    (("jewel", "jewellery", "jewelry", "ring"), ("jewellery shop",)),
    (("cloth", "clothing", "shirt", "dress", "saree"), ("clothing store",)),
    (("book", "stationery", "pen", "notebook"), ("book store", "stationery shop")),
    (("electronic", "mobile", "laptop"), ("mobile shop", "electronics store")),
    (("watch", "clock"), ("watch shop",)),
)

_BROAD_DEFAULT = ("gift shop", "stationery shop", "bakery")


def broad_terms_for(item: str) -> tuple[str, ...]:
    """Plain category names for Nominatim when the phrase alone finds nothing."""
    lowered = (item or "").lower()
    for words, terms in _BROAD_TERMS:
        if any(word in lowered for word in words):
            return terms
    return _BROAD_DEFAULT


def tags_for(item: str) -> tuple[str, ...]:
    """OSM ``shop`` tags that make sense for what the user typed."""
    lowered = (item or "").lower()
    for words, tags in _TAG_KEYWORDS:
        if any(word in lowered for word in words):
            return tags + tuple(tag for tag in _FALLBACK_TAGS if tag not in tags)
    return _DEFAULT_TAGS


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    )
    return 2 * radius * math.asin(math.sqrt(a))


_DAY_KEYS = ("mo", "tu", "we", "th", "fr", "sa", "su")


def _expand_days(text: str) -> set[str]:
    days: set[str] = set()
    for chunk in text.lower().replace(" ", "").split(","):
        if not chunk:
            continue
        match = re.fullmatch(r"([a-z]{2})(?:-([a-z]{2}))?", chunk)
        if not match:
            continue
        start, end = match.group(1), match.group(2) or match.group(1)
        if start not in _DAY_KEYS or end not in _DAY_KEYS:
            continue
        first, last = _DAY_KEYS.index(start), _DAY_KEYS.index(end)
        days.update(_DAY_KEYS[first:last + 1] if first <= last else _DAY_KEYS[first:] + _DAY_KEYS[:last + 1])
    return days


def open_state(hours: str, now: datetime | None = None) -> str:
    """'Open' / 'Closed' / '' (unknown) from an OpenStreetMap ``opening_hours``."""
    hours = (hours or "").strip()
    if not hours:
        return ""
    if hours.lower() in ("24/7", "24h", "24 hours"):
        return "Open"

    now = now or datetime.now(IST)
    today = _DAY_KEYS[now.weekday()]
    minutes_now = now.hour * 60 + now.minute
    known_day = False

    for rule in hours.split(";"):
        rule = rule.strip()
        if not rule:
            continue
        match = re.match(r"^([A-Za-z,\-\s]+)?\s*(\d{1,2}:\d{2})-(\d{1,2}:\d{2})", rule)
        if not match:
            continue
        day_part = (match.group(1) or "").strip()
        days = _expand_days(day_part) if day_part else set(_DAY_KEYS)
        if today not in days:
            continue
        known_day = True
        start_h, start_m = (int(part) for part in match.group(2).split(":"))
        end_h, end_m = (int(part) for part in match.group(3).split(":"))
        start = start_h * 60 + start_m
        end = end_h * 60 + end_m
        if end <= start:  # closes after midnight
            if minutes_now >= start or minutes_now <= end:
                return "Open"
        elif start <= minutes_now <= end:
            return "Open"

    if known_day:
        return "Closed"
    return ""


def _address_of(tags: dict) -> str:
    parts = [
        tags.get("addr:housenumber"),
        tags.get("addr:street"),
        tags.get("addr:suburb") or tags.get("addr:neighbourhood"),
        tags.get("addr:city") or tags.get("addr:town") or tags.get("addr:village"),
        tags.get("addr:postcode"),
    ]
    address = ", ".join(str(part).strip() for part in parts if part and str(part).strip())
    return address or str(tags.get("addr:full") or "")


def _phone_of(tags: dict) -> str:
    return str(
        tags.get("phone")
        or tags.get("contact:phone")
        or tags.get("contact:mobile")
        or ""
    )


def _website_of(tags: dict) -> str:
    site = tags.get("website") or tags.get("contact:website") or ""
    site = str(site).strip()
    if site and not site.startswith(("http://", "https://")):
        site = "https://" + site
    return site


def _norm_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


# ---------------------------------------------------------------------------
# Optional Google Places enrichment (ratings only)
# ---------------------------------------------------------------------------

def _google_places(lat: float, lon: float, keyword: str, radius_m: int, timeout: int = 10) -> list[dict]:
    key = os.getenv("GOOGLE_PLACES_API_KEY", "").strip()
    if not key:
        return []
    try:
        response = requests.get(
            PLACES_URL,
            params={
                "location": f"{lat},{lon}",
                "radius": radius_m,
                "keyword": keyword,
                "key": key,
            },
            timeout=timeout,
        )
        response.raise_for_status()
        return response.json().get("results") or []
    except (requests.RequestException, ValueError):
        return []  # ratings are optional: never fail the search over them


def _attach_ratings(shops: list[dict], places: list[dict]) -> None:
    """Merge Google ratings into OSM shops by name, then by 150 m proximity."""
    if not places:
        return
    by_name = {_norm_name(place.get("name", "")): place for place in places}
    used: set[int] = set()

    for shop in shops:
        candidate = by_name.get(_norm_name(shop["name"]))
        if candidate is None:
            location = (candidate or {}).get("geometry", {}).get("location") or {}
            close = [
                place
                for place in places
                if id(place) not in used
                and (place.get("geometry") or {}).get("location")
                and haversine_km(
                    shop["lat"],
                    shop["lon"],
                    place["geometry"]["location"]["lat"],
                    place["geometry"]["location"]["lng"],
                )
                < 0.15
            ]
            candidate = close[0] if close else None
        if not candidate:
            continue
        used.add(id(candidate))
        if candidate.get("rating"):
            shop["rating"] = round(float(candidate["rating"]), 1)
            shop["rating_count"] = int(candidate.get("user_ratings_total") or 0)
        opening = (candidate.get("opening_hours") or {}).get("open_now")
        if isinstance(opening, bool):
            shop["open_now"] = "Open" if opening else "Closed"


# ---------------------------------------------------------------------------
# Overpass
# ---------------------------------------------------------------------------

# Nominatim matches words inside names ("Little Flower School" for "flower"),
# so obviously non-shop place types are dropped.
NON_SHOP_TYPES = frozenset(
    {
        "school", "college", "university", "kindergarten", "hospital", "clinic",
        "doctors", "bank", "atm", "place_of_worship", "police", "fire_station",
        "fuel", "parking", "bus_station", "railway", "station", "library",
        "government_office", "post_office", "memorial", "monument",
    }
)

_OVERPASS_COOLDOWN = {"until": 0.0}

NAME_STOPWORDS = {
    "the", "and", "for", "with", "near", "shop", "shops", "online", "delivery",
    "deliver", "customised", "customized", "personalised", "personalized", "best",
    "order", "buy", "price", "store", "stores", "gift", "gifts",
}


def _search_term(item: str) -> str:
    """The noun worth sending to Nominatim ("flower delivery" -> "flower")."""
    words = [
        word
        for word in re.findall(r"[a-z]{3,}", (item or "").lower())
        if word not in NAME_STOPWORDS
    ]
    if not words:
        return (item or "").strip()
    # The last noun carries the product ("customised birthday cakes" -> "cakes").
    return words[-1]


def _name_pattern(item: str) -> str:
    """A case-insensitive regex of the item words, to catch untagged shops."""
    words = [
        re.sub(r"[^a-z0-9 ]", "", word)
        for word in (item or "").lower().split()
    ]
    words = [word for word in words if len(word) >= 4 and word not in NAME_STOPWORDS]
    if not words:
        return ""
    # Singular keeps "cakes" matching both "cake" and "cakes".
    stems = sorted({word[:-1] if word.endswith("s") and len(word) > 4 else word for word in words})
    return "|".join(stems)


def _overpass(tags: tuple[str, ...], lat: float, lon: float, radius_m: int, item: str = "") -> list[dict]:
    clauses = "".join(
        f'nwr["{tag.split("=")[0]}"="{tag.split("=")[1]}"](around:{radius_m},{lat},{lon});'
        for tag in tags
    )
    pattern = _name_pattern(item)
    if pattern:
        clauses += f'nwr["name"~"{pattern}",i](around:{radius_m},{lat},{lon});'

    if time.time() < _OVERPASS_COOLDOWN["until"]:
        raise LocalError("The OpenStreetMap service is busy right now.")

    query = f"[out:json][timeout:10];({clauses});out center tags 80;"
    last_error: Exception | None = None
    deadline = time.time() + OVERPASS_BUDGET

    for endpoint in OVERPASS_ENDPOINTS:
        remaining = deadline - time.time()
        if remaining <= 1:
            break  # budget spent: stop waiting on the remaining mirrors
        for _attempt in range(OVERPASS_ATTEMPTS):
            try:
                response = requests.post(
                    endpoint,
                    data={"data": query},
                    headers={"User-Agent": USER_AGENT},
                    timeout=min(10, max(2, remaining)),
                )
                response.raise_for_status()
                elements = response.json().get("elements")
                if elements is not None:
                    return elements
                last_error = ValueError("unreadable answer")
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
            break  # move on to the next mirror rather than retrying this one

    # After a failure the public instances are usually down for a while; a short
    # pause stops every new search from waiting on them again.
    _OVERPASS_COOLDOWN["until"] = time.time() + 120
    raise LocalError(
        "The open map service (OpenStreetMap) is busy right now. "
        "Try again in a minute, or use the online stores below."
    ) from last_error


def _nominatim_pois(item: str, place: dict, radius_km: int, timeout: int = 15) -> list[dict]:
    """Named shops from Nominatim, bounded to a box around the city.

    Overpass only sees shops tagged ``shop=*``; Nominatim also returns places
    that are merely named "... Bakery", which is most of what exists in
    smaller Indian cities. It is fast and needs no key.
    """
    span = max(0.06, radius_km / 111.0 + 0.05)
    params = {
        "q": f"{_search_term(item)} {place.get('city') or place.get('label') or ''}".strip(),
        "format": "jsonv2",
        "addressdetails": 1,
        "extratags": 1,
        "limit": 25,
        "bounded": 1,
        "viewbox": (
            f"{place['lon'] - span},{place['lat'] + span},"
            f"{place['lon'] + span},{place['lat'] - span}"
        ),
    }
    try:
        response = requests.get(NOMINATIM_URL, params=params, headers={"User-Agent": USER_AGENT}, timeout=timeout)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError):
        return []

    shops: list[dict] = []
    for entry in data:
        if (entry.get("category") or "") not in ("shop", "amenity"):
            continue
        if str(entry.get("type") or "").lower() in NON_SHOP_TYPES:
            continue
        name = str(entry.get("name") or (entry.get("display_name") or "").split(",")[0]).strip()
        if not name:
            continue
        try:
            lat, lon = float(entry["lat"]), float(entry["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        distance = haversine_km(place["lat"], place["lon"], lat, lon)
        if distance > radius_km:
            continue
        address = entry.get("address") or {}
        extra = entry.get("extratags") or {}
        hours = str(extra.get("opening_hours") or "")
        shops.append(
            {
                "name": name,
                "lat": lat,
                "lon": lon,
                "distance_km": round(distance, 1),
                "address": _address_of({**extra, **{f"addr:{k}": str(v) for k, v in address.items()}}),
                "phone": _phone_of(extra),
                "website": _website_of(extra),
                "hours": hours,
                "hours_state": open_state(hours),
                "rating": None,
                "rating_count": 0,
                "kind": str(entry.get("type") or "shop"),
                "osm_id": f"{entry.get('osm_type', 'node')}/{entry.get('osm_id', '')}",
            }
        )
    return shops


def _photon_pois(item: str, place: dict, radius_km: int, timeout: int = 12) -> list[dict]:
    """Tag-aware shop search via Photon (free, no key).

    Nominatim only matches words in a shop's *name*, so "bakery" misses shops
    called "Hatti's Cake Celebrations". Photon searches OpenStreetMap tags the
    way Overpass does, needs no key and answers in about two seconds, so it
    stands in when the public Overpass mirrors are unreachable.
    """
    terms: list[str] = []
    for term in (*broad_terms_for(item)[:2], _search_term(item)):
        cleaned = (term or "").strip()
        if cleaned and cleaned.lower() not in {seen.lower() for seen in terms}:
            terms.append(cleaned)

    # A bounding box keeps Photon on the town itself: without it the nearest
    # matches are ranked by country-wide popularity and land 30 km away.
    span = max(0.06, radius_km / 111.0 + 0.02)
    bbox = (
        f"{place['lon'] - span},{place['lat'] - span},"
        f"{place['lon'] + span},{place['lat'] + span}"
    )

    shops: list[dict] = []
    for term in terms:
        params = {
            "q": term,
            "bbox": bbox,
            "limit": 25,
            "lang": "en",
        }
        try:
            response = requests.get(
                PHOTON_URL, params=params, headers={"User-Agent": USER_AGENT}, timeout=timeout
            )
            response.raise_for_status()
            features = response.json().get("features") or []
        except (requests.RequestException, ValueError):
            continue
        for feature in features:
            props = feature.get("properties") or {}
            if str(props.get("osm_key") or "") not in ("shop", "amenity"):
                continue
            if str(props.get("osm_value") or "").lower() in NON_SHOP_TYPES:
                continue
            name = str(props.get("name") or "").strip()
            coords = (feature.get("geometry") or {}).get("coordinates") or []
            if not name or len(coords) < 2:
                continue
            try:
                lon, lat = float(coords[0]), float(coords[1])
            except (TypeError, ValueError):
                continue
            distance = haversine_km(place["lat"], place["lon"], lat, lon)
            if distance > radius_km:
                continue
            address = ", ".join(
                str(part).strip()
                for part in (props.get("housenumber"), props.get("street"), props.get("postcode"))
                if part and str(part).strip()
            )
            shops.append(
                {
                    "name": name,
                    "lat": lat,
                    "lon": lon,
                    "distance_km": round(distance, 1),
                    "address": address,
                    "phone": "",
                    "website": "",
                    "hours": "",
                    "hours_state": "",
                    "rating": None,
                    "rating_count": 0,
                    "kind": str(props.get("osm_value") or "shop"),
                    "osm_id": f"{str(props.get('osm_type') or '').lower()}/{props.get('osm_id') or ''}",
                }
            )
        if len(shops) >= MAX_SHOPS:
            break
    return shops


def _merge_shops(primary: list[dict], secondary: list[dict]) -> list[dict]:
    """Union of two shop lists, de-duplicated by name (nearest wins)."""
    by_name: dict[str, dict] = {}
    for shop in primary + secondary:
        key = _norm_name(shop["name"])
        if not key:
            continue
        current = by_name.get(key)
        if current is None or shop["distance_km"] < current["distance_km"]:
            by_name[key] = {**current, **shop} if current else shop
    return list(by_name.values())


def _collect(item: str, place: dict, radius_km: int) -> tuple[list[dict], bool]:
    """Named shops (Nominatim) plus tag matches (Overpass) inside ``radius_km``."""
    radius_m = max(1000, int(radius_km * 1000))
    named = _nominatim_pois(item, place, radius_km)
    # A shopping phrase ("birthday cakes") matches almost no OSM name; the plain
    # category ("bakery") does. Try those before giving up on the map entirely.
    if len(named) < 3:
        for term in broad_terms_for(item):
            extra = _nominatim_pois(term, place, radius_km)
            if extra:
                named = _merge_shops(named, extra)
            if len(named) >= 6:
                break
    # Still nothing? Photon reads OSM tags, so it finds named shops that
    # Nominatim's text match misses, without depending on a healthy Overpass.
    if len(named) < 3:
        photon = _photon_pois(item, place, radius_km)
        if photon:
            named = _merge_shops(named, photon)
    elements: list[dict] = []
    map_offline = False
    if len(named) < 3:
        try:
            elements = _overpass(tags_for(item), place["lat"], place["lon"], radius_m, item)
        except LocalError:
            # The map service being busy must not lose the named places we
            # already have, nor stop the online-store fallback.
            map_offline = True

    shops: list[dict] = []
    seen: set[str] = set()
    for element in elements:
        tags = element.get("tags") or {}
        name = str(tags.get("name") or tags.get("operator") or "").strip()
        if not name:
            continue
        center = element.get("center") or {}
        lat = element.get("lat", center.get("lat"))
        lon = element.get("lon", center.get("lon"))
        if lat is None or lon is None:
            continue

        key = _norm_name(name)
        if key in seen:
            continue
        seen.add(key)

        distance = haversine_km(place["lat"], place["lon"], float(lat), float(lon))
        hours = str(tags.get("opening_hours") or "")
        shops.append(
            {
                "name": name,
                "lat": float(lat),
                "lon": float(lon),
                "distance_km": round(distance, 1),
                "address": _address_of(tags),
                "phone": _phone_of(tags),
                "website": _website_of(tags),
                "hours": hours,
                "hours_state": open_state(hours),
                "rating": None,
                "rating_count": 0,
                "kind": str(tags.get("shop") or tags.get("amenity") or "shop"),
                "osm_id": f"{element.get('type', 'node')}/{element.get('id', '')}",
            }
        )

    shops = _merge_shops(named, shops)
    _attach_ratings(shops, _google_places(place["lat"], place["lon"], item, radius_m))

    shops.sort(key=lambda shop: (shop["distance_km"], shop["name"].lower()))
    return shops[:MAX_SHOPS], map_offline


def search_local(
    item: str,
    location: str,
    radius_km: int = DEFAULT_RADIUS_KM,
) -> tuple[dict, list[dict]]:
    """Geocode ``location`` then return (place, shops) sorted by distance.

    Nominatim supplies named places quickly; Overpass then fills in shops that
    carry no name-based hit. Overpass is skipped when Nominatim already found
    enough, because the public Overpass instances are slow. An empty result is
    retried at wider radii before the caller falls back to online stores; the
    radius actually used is reported as ``place["radius_km"]``.
    """
    problem = validate_location(location)
    if problem:
        raise LocalError(problem)

    cache_key = "local:{0}|{1}|{2}".format(
        (item or "").strip().lower(), (location or "").strip().lower(), radius_km
    )
    cached = _cache_get(cache_key, CACHE_TTL)
    if cached is not None:
        return cached

    place = geocode(location)

    shops: list[dict] = []
    map_offline = False
    used_radius = radius_km
    for step in RADIUS_STEPS:
        used_radius = min(radius_km * step, MAX_RADIUS_KM)
        shops, map_offline = _collect(item, place, used_radius)
        # Widening only helps when the map itself answered. If every Overpass
        # mirror failed there is nothing further out to find, and retrying the
        # wider ring just makes the visitor wait again.
        if shops or map_offline:
            break

    if map_offline:
        place["map_offline"] = True
    place["radius_km"] = used_radius

    result = (place, shops)
    if shops:
        _cache_set(cache_key, result)
    return result
