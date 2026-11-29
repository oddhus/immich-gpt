"""
Trip and event detection.

Pure functions only (no DB, no network) so the grouping rules are easy to
test.  The input is a list of ``DetectAsset`` records built from synced
assets; the output is a list of ``TripCandidate`` groups.

How it works
------------
1. Find "home": the user's configured home places, or (auto) the ~11 km
   grid cell where photos were taken on the most distinct days.
2. Sort GPS-tagged photos by local capture time and mark each one as
   home / away (further than ``away_distance_km`` from every home).
3. Smooth out single stray GPS points that disagree with both neighbours.
4. Consecutive away photos form a trip.  A trip ends at the next home
   photo, or when the gap between two away photos exceeds ``max_gap_days``.
5. Photos without GPS (cameras, WhatsApp saves) taken inside a trip's time
   span join that trip.  Screenshots are ignored.
6. Trips with too few photos are dropped; a trip that never spans a night
   is a "day_trip" and is kept only when ``include_day_trips`` is on.
7. Optionally, photos at home are split into bursts by time gaps; a burst
   with enough photos becomes an "event" (birthday, Christmas, ...).
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

DEFAULT_TRIP_SETTINGS: Dict[str, object] = {
    # [{"name": "Home", "latitude": 59.91, "longitude": 10.75, "radius_km": 30}]
    "home_locations": [],
    "auto_home": True,
    "away_distance_km": 50.0,
    "max_gap_days": 2.0,
    "min_assets": 15,
    "min_nights": 1,
    "include_day_trips": False,
    "day_trip_min_assets": 25,
    "detect_home_events": True,
    "event_gap_hours": 3.0,
    "event_min_assets": 25,
    "birthday_window_days": 3,
    "name_language": "English",
}


def merge_settings(stored: Optional[dict]) -> dict:
    out = dict(DEFAULT_TRIP_SETTINGS)
    for k, v in (stored or {}).items():
        if k in DEFAULT_TRIP_SETTINGS and v is not None:
            out[k] = v
    return out


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

@dataclass
class DetectAsset:
    id: str
    taken_at: datetime                      # local capture time (naive)
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    city: Optional[str] = None
    country: Optional[str] = None
    is_video: bool = False
    is_screenshot: bool = False
    # Received through a chat / social app (WhatsApp, Snapchat, ...).
    is_shared: bool = False
    people: List[dict] = field(default_factory=list)  # [{"id","name","birth_date"}]
    # Which camera/phone took it. Family members' phones often upload into
    # the same library; each one is tracked on its own so a photo taken at
    # home by someone who stayed behind doesn't cut a trip in two.
    device: Optional[str] = None

    @property
    def has_gps(self) -> bool:
        return (
            self.latitude is not None and self.longitude is not None
            # Many cameras write 0,0 when they have no fix.
            and not (abs(self.latitude) < 1e-6 and abs(self.longitude) < 1e-6)
        )


@dataclass
class HomePlace:
    name: str
    latitude: float
    longitude: float
    radius_km: float


@dataclass
class TripCandidate:
    kind: str                       # "trip" | "day_trip" | "event"
    start_at: datetime
    end_at: datetime
    asset_ids: List[str]
    sample_asset_ids: List[str]
    places: List[dict]
    people: List[dict]
    birthdays: List[dict]
    max_distance_km: Optional[float]
    suggested_name: str
    # Chat/social-app photos received during the group's time span. Their
    # timestamps are arrival times, so they are only offered, not included.
    shared_asset_ids: List[str] = field(default_factory=list)
    # Chat photos showing only people from the group's own photos: included.
    face_matched_asset_ids: List[str] = field(default_factory=list)

    @property
    def nights(self) -> int:
        return (self.end_at.date() - self.start_at.date()).days


# File names chat and social apps give to photos they save. Matched only for
# photos without GPS; the apps strip location (and the capture time).
_SHARED_NAME_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in (
        r"-WA\d{3,}",                                  # WhatsApp (Android): IMG-20261003-WA0005.jpg
        r"^WhatsApp (Image|Video)",                    # WhatsApp (iOS / desktop)
        r"^Snapchat-\d+",                              # Snapchat
        r"^received_\d+",                              # Facebook Messenger
        r"^FB_IMG_\d+",                                # Facebook
        r"^n\d{6,}_\d+_\d+",                           # old Facebook downloads
        r"^signal-\d{4}-\d{2}-\d{2}",                  # Signal
        r"^(photo|video)_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}",  # Telegram desktop
    )
]


def looks_shared(filename: Optional[str]) -> bool:
    """True for file names that chat/social apps give to received photos."""
    name = filename or ""
    return any(p.search(name) for p in _SHARED_NAME_PATTERNS)


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def detect_home(assets: Sequence[DetectAsset], radius_km: float) -> Optional[HomePlace]:
    """Guess home as the ~0.1° grid cell with photos on the most distinct days.

    Counting days instead of photos stops one big holiday from out-voting
    everyday life at home.
    """
    days_per_cell: Dict[Tuple[float, float], set] = defaultdict(set)
    points_per_cell: Dict[Tuple[float, float], List[Tuple[float, float]]] = defaultdict(list)
    for a in assets:
        if not a.has_gps:
            continue
        cell = (round(a.latitude, 1), round(a.longitude, 1))
        days_per_cell[cell].add(a.taken_at.date())
        points_per_cell[cell].append((a.latitude, a.longitude))
    if not days_per_cell:
        return None
    best = max(days_per_cell, key=lambda c: (len(days_per_cell[c]), len(points_per_cell[c])))
    pts = points_per_cell[best]
    lat = sum(p[0] for p in pts) / len(pts)
    lon = sum(p[1] for p in pts) / len(pts)
    return HomePlace(name="Home (auto-detected)", latitude=lat, longitude=lon, radius_km=radius_km)


def resolve_homes(assets: Sequence[DetectAsset], settings: dict) -> List[HomePlace]:
    away_km = float(settings["away_distance_km"])
    homes: List[HomePlace] = []
    for h in settings.get("home_locations") or []:
        try:
            homes.append(HomePlace(
                name=str(h.get("name") or "Home"),
                latitude=float(h["latitude"]),
                longitude=float(h["longitude"]),
                radius_km=float(h.get("radius_km") or away_km),
            ))
        except (KeyError, TypeError, ValueError):
            continue
    if not homes and settings.get("auto_home", True):
        auto = detect_home(assets, away_km)
        if auto:
            homes.append(auto)
    return homes


def distance_from_home_km(a: DetectAsset, homes: Sequence[HomePlace]) -> Optional[float]:
    if not a.has_gps or not homes:
        return None
    return min(haversine_km(a.latitude, a.longitude, h.latitude, h.longitude) for h in homes)


def is_away(a: DetectAsset, homes: Sequence[HomePlace]) -> bool:
    return all(
        haversine_km(a.latitude, a.longitude, h.latitude, h.longitude) > h.radius_km
        for h in homes
    )


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

def _smooth_flags(points: List[DetectAsset], flags: List[bool], max_gap: timedelta) -> List[bool]:
    """Flip a lone point whose flag disagrees with both close neighbours."""
    out = list(flags)
    for i in range(1, len(points) - 1):
        if (
            flags[i] != flags[i - 1]
            and flags[i - 1] == flags[i + 1]
            and points[i].taken_at - points[i - 1].taken_at <= max_gap
            and points[i + 1].taken_at - points[i].taken_at <= max_gap
        ):
            out[i] = flags[i - 1]
    return out


def device_key(make: Optional[str], model: Optional[str]) -> Optional[str]:
    """A stable id for the camera, e.g. ("samsung", "Samsung SM-S908B") -> "sm-s908b"."""
    mk = (make or "").strip().lower()
    md = (model or "").strip().lower()
    if mk and md.startswith(mk):
        md = md[len(mk):].strip()
    return md or mk or None


def _device_segments(
    points: List[DetectAsset], homes: Sequence[HomePlace], max_gap: timedelta,
) -> Tuple[List[List[DetectAsset]], List[datetime]]:
    """Away segments and home-photo times for one camera."""
    flags = [is_away(p, homes) for p in points]
    flags = _smooth_flags(points, flags, timedelta(hours=12))

    segments: List[List[DetectAsset]] = []
    current: List[DetectAsset] = []
    for p, away in zip(points, flags):
        if away:
            if current and p.taken_at - current[-1].taken_at > max_gap:
                segments.append(current)
                current = []
            current.append(p)
        elif current:
            segments.append(current)
            current = []
    if current:
        segments.append(current)
    at_home = [p.taken_at for p, away in zip(points, flags) if not away]
    return segments, at_home


def _away_segments(
    gps_points: List[DetectAsset],
    homes: Sequence[HomePlace],
    max_gap: timedelta,
) -> List[List[DetectAsset]]:
    """Away-from-home stretches, worked out per camera and then joined.

    Joining rules: stretches that overlap in time are one trip. Stretches
    with a short gap between them are joined only if none of the cameras
    involved took a photo at home during the gap.
    """
    by_device: Dict[Optional[str], List[DetectAsset]] = defaultdict(list)
    for p in gps_points:
        by_device[p.device].append(p)

    pieces: List[Tuple[Optional[str], List[DetectAsset]]] = []
    home_times: Dict[Optional[str], List[datetime]] = {}
    for dev, points in by_device.items():
        segs, at_home = _device_segments(points, homes, max_gap)
        pieces.extend((dev, s) for s in segs)
        home_times[dev] = at_home
    pieces.sort(key=lambda x: x[1][0].taken_at)

    def home_between(devices: set, start: datetime, end: datetime) -> bool:
        return any(start < t < end for d in devices for t in home_times[d])

    merged: List[Tuple[set, List[DetectAsset]]] = []
    for dev, seg in pieces:
        if merged:
            devs, cur = merged[-1]
            cur_end = max(p.taken_at for p in cur)
            start = seg[0].taken_at
            if start <= cur_end or (
                start - cur_end <= max_gap and not home_between(devs | {dev}, cur_end, start)
            ):
                cur.extend(seg)
                devs.add(dev)
                continue
        merged.append(({dev}, list(seg)))

    return [sorted(seg, key=lambda a: (a.taken_at, a.id)) for _, seg in merged]


def detect_trips(
    assets: Iterable[DetectAsset],
    settings: Optional[dict] = None,
) -> List[TripCandidate]:
    """Group assets into trips (and optionally home events)."""
    cfg = merge_settings(settings)
    everything = sorted(
        (a for a in assets if a.taken_at is not None and not a.is_screenshot),
        key=lambda a: (a.taken_at, a.id),
    )
    # Photos received through chat apps carry the time they arrived, not
    # when they were taken, so they never decide a group on their own.
    # They are offered alongside a group instead (see ``shared_asset_ids``).
    shared = [a for a in everything if a.is_shared and not a.has_gps]
    shared_ids = {a.id for a in shared}
    usable = [a for a in everything if a.id not in shared_ids]
    if not usable:
        return []

    homes = resolve_homes(usable, cfg)
    if not homes:
        # No GPS anywhere — trips cannot be told apart from home life.
        return _detect_events(usable, set(), cfg, shared) if cfg["detect_home_events"] else []

    gps_points = [a for a in usable if a.has_gps]
    no_gps = [a for a in usable if not a.has_gps]
    max_gap = timedelta(days=float(cfg["max_gap_days"]))

    candidates: List[TripCandidate] = []
    claimed: set = set()
    for seg in _away_segments(gps_points, homes, max_gap):
        start, end = seg[0].taken_at, seg[-1].taken_at
        members = list(seg) + [a for a in no_gps if start <= a.taken_at <= end]
        members.sort(key=lambda a: (a.taken_at, a.id))

        nights = (end.date() - start.date()).days
        if nights >= int(cfg["min_nights"]):
            kind = "trip"
            if len(members) < int(cfg["min_assets"]):
                continue
        else:
            if not cfg["include_day_trips"]:
                continue
            kind = "day_trip"
            if len(members) < int(cfg["day_trip_min_assets"]):
                continue

        distances = [d for d in (distance_from_home_km(a, homes) for a in seg) if d is not None]
        cand = _build_candidate(
            kind, members, cfg,
            max_distance_km=round(max(distances), 1) if distances else None,
            shared=shared,
        )
        candidates.append(cand)
        claimed.update(a.id for a in members)

    if cfg["detect_home_events"]:
        candidates.extend(_detect_events(usable, claimed, cfg, shared))

    candidates.sort(key=lambda c: c.start_at)
    return candidates


def _detect_events(
    usable: List[DetectAsset], claimed: set, cfg: dict, shared: List[DetectAsset],
) -> List[TripCandidate]:
    gap = timedelta(hours=float(cfg["event_gap_hours"]))
    remaining = [a for a in usable if a.id not in claimed]
    events: List[TripCandidate] = []
    burst: List[DetectAsset] = []

    def flush():
        for piece in _split_on_moves(burst):
            if len(piece) >= int(cfg["event_min_assets"]):
                events.append(_build_candidate("event", piece, cfg, max_distance_km=None, shared=shared))

    for a in remaining:
        if burst and a.taken_at - burst[-1].taken_at > gap:
            flush()
            burst = []
        burst.append(a)
    if burst:
        flush()
    return events


# Inside an event, a pause this long followed by photos this far away
# starts a new event (e.g. a morning at a flat, then an outing elsewhere).
EVENT_SPLIT_PAUSE = timedelta(hours=2)
EVENT_SPLIT_KM = 0.5


def _split_on_moves(burst: List[DetectAsset]) -> List[List[DetectAsset]]:
    pauses = [
        i for i in range(1, len(burst))
        if burst[i].taken_at - burst[i - 1].taken_at >= EVENT_SPLIT_PAUSE
    ]
    pieces: List[List[DetectAsset]] = []
    start = 0
    for n, i in enumerate(pauses):
        next_pause = pauses[n + 1] if n + 1 < len(pauses) else len(burst)
        before = next((a for a in reversed(burst[start:i]) if a.has_gps), None)
        after = next((a for a in burst[i:next_pause] if a.has_gps), None)
        if before and after and haversine_km(
            before.latitude, before.longitude, after.latitude, after.longitude,
        ) >= EVENT_SPLIT_KM:
            pieces.append(burst[start:i])
            start = i
    pieces.append(burst[start:])
    return pieces


# ---------------------------------------------------------------------------
# Candidate details: places, people, birthdays, samples, names
# ---------------------------------------------------------------------------

def _build_candidate(
    kind: str,
    members: List[DetectAsset],
    cfg: dict,
    max_distance_km,
    shared: Sequence[DetectAsset] = (),
) -> TripCandidate:
    start, end = members[0].taken_at, members[-1].taken_at
    places = summarize_places(members)
    people = summarize_people(members)
    birthdays = find_birthdays(members, start, end, int(cfg["birthday_window_days"]))
    in_span = [a for a in shared if start <= a.taken_at <= end]
    face_matched, offered = split_shared_by_faces(members, in_span)
    return TripCandidate(
        kind=kind,
        start_at=start,
        end_at=end,
        # Face-matched chat photos join the group, but only after the size
        # rules above were met by the user's own photos.
        asset_ids=[a.id for a in members] + [a.id for a in face_matched],
        shared_asset_ids=[a.id for a in offered],
        face_matched_asset_ids=[a.id for a in face_matched],
        sample_asset_ids=pick_samples(members),
        places=places,
        people=people,
        birthdays=birthdays,
        max_distance_km=max_distance_km,
        suggested_name=suggest_name(
            kind, start, end, places, birthdays, language=str(cfg.get("name_language") or "English"),
        ),
    )


def split_shared_by_faces(
    members: Sequence[DetectAsset],
    shared: Sequence[DetectAsset],
):
    """Split chat-app photos into (face-matched, offered).

    A shared photo is face-matched when it shows at least one recognised
    person and *everyone* in it also appears in the group's own photos;
    then it was very likely sent from the same trip or event.  Photos with
    someone who isn't in the group, or with no faces at all, are only
    offered.  Matching uses Immich person ids, so unnamed faces count too.
    """
    present = {p.get("id") for a in members for p in (a.people or []) if p.get("id")}
    matched: List[DetectAsset] = []
    offered: List[DetectAsset] = []
    for a in shared:
        ids = {p.get("id") for p in (a.people or []) if p.get("id")}
        (matched if ids and ids <= present else offered).append(a)
    return matched, offered


def summarize_places(members: Sequence[DetectAsset], limit: int = 6) -> List[dict]:
    counts: Counter = Counter()
    for a in members:
        if a.city or a.country:
            counts[(a.city or "", a.country or "")] += 1
    return [
        {"city": city or None, "country": country or None, "count": n}
        for (city, country), n in counts.most_common(limit)
    ]


def summarize_people(members: Sequence[DetectAsset], limit: int = 12) -> List[dict]:
    counts: Counter = Counter()
    names: Dict[str, str] = {}
    for a in members:
        for p in a.people or []:
            pid = p.get("id")
            if not pid or not p.get("name"):
                continue
            counts[pid] += 1
            names[pid] = p["name"]
    return [{"id": pid, "name": names[pid], "count": n} for pid, n in counts.most_common(limit)]


def _parse_birth_date(val) -> Optional[date]:
    if not val:
        return None
    if isinstance(val, date):
        return val
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


def _birthday_in_year(bd: date, year: int) -> date:
    try:
        return bd.replace(year=year)
    except ValueError:  # 29 February in a non-leap year
        return date(year, 2, 28)


def find_birthdays(
    members: Sequence[DetectAsset],
    start: datetime,
    end: datetime,
    window_days: int,
) -> List[dict]:
    """Birthdays of people *in the photos* that fall inside the group's span.

    The window widens the span a little, since a party is often held on the
    weekend before or after the actual date.
    """
    lo = start.date() - timedelta(days=window_days)
    hi = end.date() + timedelta(days=window_days)
    seen: Dict[str, dict] = {}
    appearances: Counter = Counter()
    for a in members:
        for p in a.people or []:
            pid, name = p.get("id"), p.get("name")
            bd = _parse_birth_date(p.get("birth_date"))
            if not pid or not name or not bd:
                continue
            appearances[pid] += 1
            if pid in seen:
                continue
            for year in {lo.year, hi.year}:
                day = _birthday_in_year(bd, year)
                if lo <= day <= hi:
                    seen[pid] = {
                        "person_id": pid,
                        "name": name,
                        "age": year - bd.year,
                        "date": day.isoformat(),
                    }
                    break
    out = list(seen.values())
    out.sort(key=lambda b: -appearances[b["person_id"]])
    return out


def pick_samples(members: Sequence[DetectAsset], n: int = 8) -> List[str]:
    """Evenly spaced photos across the group (videos only as a fallback)."""
    photos = [a for a in members if not a.is_video] or list(members)
    if len(photos) <= n:
        return [a.id for a in photos]
    step = (len(photos) - 1) / (n - 1)
    return [photos[round(i * step)].id for i in range(n)]


_MONTHS = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


_MONTHS_NO = [
    "januar", "februar", "mars", "april", "mai", "juni",
    "juli", "august", "september", "oktober", "november", "desember",
]


def is_norwegian(language: Optional[str]) -> bool:
    lang = (language or "").strip().lower()
    return any(w in lang for w in ("norw", "norsk", "bokmål", "bokmal", "nynorsk"))


def _period_label(start: datetime, end: datetime, months: List[str] = _MONTHS) -> str:
    if start.year == end.year and start.month == end.month:
        return f"{months[start.month - 1]} {start.year}"
    if start.year == end.year:
        return f"{months[start.month - 1]}–{months[end.month - 1]} {start.year}"
    return f"{months[start.month - 1]} {start.year}–{months[end.month - 1]} {end.year}"


def _join_names(names: List[str], word: str = "&") -> str:
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + f" {word} " + names[-1]


def _possessive(name: str) -> str:
    return f"{name}'" if name.endswith("s") else f"{name}'s"


def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def suggest_name(
    kind: str,
    start: datetime,
    end: datetime,
    places: List[dict],
    birthdays: List[dict],
    language: str = "English",
) -> str:
    """A plain rule-based name; the AI can propose a nicer one later."""
    if is_norwegian(language):
        return _suggest_name_no(kind, start, end, places, birthdays)
    period = _period_label(start, end)
    birthdays = [{**b, "name": str(b["name"]).strip()} for b in birthdays]

    if kind == "event":
        if birthdays:
            b = birthdays[0]
            if b["age"] > 0:
                return f"{_possessive(b['name'])} {_ordinal(b['age'])} birthday"
            return f"{_possessive(b['name'])} birthday {start.year}"
        md = (start.month, start.day)
        if md in {(12, 24), (12, 25), (12, 26)}:
            return f"Christmas {start.year}"
        if md in {(12, 31), (1, 1)}:
            return f"New Year's Eve {start.year if start.month == 12 else start.year - 1}"
        return f"Event · {start.strftime('%d')} {_MONTHS[start.month - 1]} {start.year}"

    countries = [p["country"] for p in places if p.get("country")]
    distinct_countries = list(dict.fromkeys(countries))
    cities = list(dict.fromkeys(p["city"] for p in places if p.get("city")))

    if len(distinct_countries) >= 3:
        where = _join_names(distinct_countries[:3])
    elif cities:
        where = _join_names(cities[:3])
    elif distinct_countries:
        where = _join_names(distinct_countries[:2])
    else:
        where = "Trip" if kind == "trip" else "Day trip"
    return f"{where} · {period}"


def _suggest_name_no(
    kind: str, start: datetime, end: datetime, places: List[dict], birthdays: List[dict],
) -> str:
    """Norwegian (bokmål) version of ``suggest_name``."""
    def possessive(name: str) -> str:
        name = name.strip()
        return f"{name}'" if name[-1:].lower() in ("s", "x", "z") else f"{name}s"

    period = _period_label(start, end, _MONTHS_NO)
    if kind == "event":
        if birthdays:
            b = birthdays[0]
            if b["age"] > 0:
                return f"{possessive(str(b['name']))} {b['age']}-årsdag"
            return f"{possessive(str(b['name']))} bursdag {start.year}"
        md = (start.month, start.day)
        if md in {(12, 24), (12, 25), (12, 26)}:
            return f"Jul {start.year}"
        if md in {(12, 31), (1, 1)}:
            return f"Nyttårsaften {start.year if start.month == 12 else start.year - 1}"
        return f"Hjemme · {start.day}. {_MONTHS_NO[start.month - 1]} {start.year}"

    countries = list(dict.fromkeys(p["country"] for p in places if p.get("country")))
    cities = list(dict.fromkeys(p["city"] for p in places if p.get("city")))
    if len(countries) >= 3:
        where = _join_names(countries[:3], "og")
    elif cities:
        where = _join_names(cities[:3], "og")
    elif countries:
        where = _join_names(countries[:2], "og")
    else:
        where = "Tur" if kind == "trip" else "Dagstur"
    return f"{where} · {period}"
