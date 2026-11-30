"""
Trip and event detection.

Pure functions only (no DB, no network) so the grouping rules are easy to
test.  The input is a list of ``DetectAsset`` records built from synced
assets; the output is a list of ``TripCandidate`` groups.

How it works
------------
1. Drop photos with impossible dates (unset clocks, the future) and import
   batches (20+ photos without GPS at the very same second).
2. Places: configured homes (optionally with dates), cabins and everyday
   places, plus (auto) where home was over the years: for every month,
   the place photographed on most days in the 12 months around it, with
   each move put on the day that best separates the two homes.
3. Per camera, mark each GPS photo home / away (further than
   ``away_distance_km`` from every home active that day and from every
   everyday place) and smooth out impossible lone points.
4. Per camera, consecutive away photos form a stretch; quiet gaps up to a
   week in the same place don't end it. Stretches from different cameras
   join when they overlap in time and the cameras were together.
5. Photos without GPS follow the same camera's nearest GPS photo; cameras
   without GPS join by time. A phone left at home stays out.
6. Day trips to everyday places are skipped; size rules apply (trips count
   photos, day trips and events count moments, so bursts count once).
   Multi-stop trips get legs; trips to a cabin get its name.
7. Remaining photos at home are split into bursts by time gaps and by
   moving somewhere else after a long pause; bursts big enough become
   events, and same-person birthday events a day apart are joined.
"""
from __future__ import annotations

import bisect
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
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
    # Places visited on many separate weekdays (work, school) don't make trips.
    "detect_routine_places": True,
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
    """A known place.

    kind:
      "home"    – where the family lives; photos within ``away_distance_km``
                  (or ``radius_km`` if larger) are at home. ``valid_from`` /
                  ``valid_to`` limit it to the years they lived there.
      "cabin"   – a cabin or second home: visits are still trips, but get
                  the place's name.
      "routine" – somewhere visited all the time (work, school, the
                  grandparents next door): never a trip on its own.
    """
    name: str
    latitude: float
    longitude: float
    radius_km: float
    kind: str = "home"
    valid_from: Optional[date] = None
    valid_to: Optional[date] = None
    auto: bool = False

    def active(self, day: date) -> bool:
        return (self.valid_from is None or day >= self.valid_from) and (
            self.valid_to is None or day <= self.valid_to
        )

    def distance_km(self, a: "DetectAsset") -> float:
        return haversine_km(a.latitude, a.longitude, self.latitude, self.longitude)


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
    # Stops on a multi-leg trip: [{"place", "country", "start", "end", "nights"}].
    legs: List[dict] = field(default_factory=list)
    # Name of a configured cabin/place where most of the trip happened.
    known_place: Optional[str] = None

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


# Home detection works on a fine grid (~2 km) and scores each cell by the
# distinct days photographed in it *and its neighbours*, so a home that sits
# on a cell border isn't split in two.
_CELL_DEG = 0.02
# A place only counts as "home" for a period if, within a 12-month window,
# photos were taken there on this many days spread over this many months.
# A three-week holiday can't qualify; living somewhere does.
HOME_MIN_DAYS = 30
HOME_MIN_MONTHS = 4
# Home gets photos at weekends too. A place photographed only on weekdays
# (work, school, a folk high school day) is not home.
HOME_MIN_WEEKEND_SHARE = 0.1
HOME_WEEKDAY_CHECK_MIN_DAYS = 8


def _cell(lat: float, lon: float) -> Tuple[int, int]:
    return (int(math.floor(lat / _CELL_DEG)), int(math.floor(lon / _CELL_DEG)))


def _best_block(
    days_per_cell: Dict[Tuple[int, int], set],
    months_per_cell: Optional[Dict[Tuple[int, int], set]] = None,
    top: int = 25,
) -> Optional[Tuple[Tuple[int, int], int, int]]:
    """The cell whose 3×3 block has photos on the most distinct days.

    Returns (cell, days, months) or None.
    """
    if not days_per_cell:
        return None
    best = None
    for c in sorted(days_per_cell, key=lambda c: -len(days_per_cell[c]))[:top]:
        days: set = set()
        months: set = set()
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                n = (c[0] + dy, c[1] + dx)
                days |= days_per_cell.get(n, set())
                if months_per_cell is not None:
                    months |= months_per_cell.get(n, set())
        key = (len(days), len(months))
        if best is None or key > best[1:]:
            best = (c, len(days), len(months))
    return best


def _block_centre(cell: Tuple[int, int], points_per_cell: Dict[Tuple[int, int], List[Tuple[float, float]]]):
    pts = [
        p for dy in (-1, 0, 1) for dx in (-1, 0, 1)
        for p in points_per_cell.get((cell[0] + dy, cell[1] + dx), [])
    ]
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


def detect_home(assets: Sequence[DetectAsset], radius_km: float) -> Optional[HomePlace]:
    """Guess one home for the whole library: the place photographed on most days.

    Counting days instead of photos stops one big holiday from out-voting
    everyday life at home.
    """
    days_per_cell: Dict[Tuple[int, int], set] = defaultdict(set)
    points_per_cell: Dict[Tuple[int, int], List[Tuple[float, float]]] = defaultdict(list)
    for a in assets:
        if not a.has_gps:
            continue
        c = _cell(a.latitude, a.longitude)
        days_per_cell[c].add(a.taken_at.date())
        points_per_cell[c].append((a.latitude, a.longitude))
    best = _best_block(days_per_cell)
    if not best:
        return None
    lat, lon = _block_centre(best[0], points_per_cell)
    return HomePlace(name="Home (auto-detected)", latitude=lat, longitude=lon, radius_km=radius_km, auto=True)


def _month_index(d: date) -> int:
    return d.year * 12 + d.month - 1


def _month_start(idx: int) -> date:
    return date(idx // 12, idx % 12 + 1, 1)


def _month_end(idx: int) -> date:
    return _month_start(idx + 1) - timedelta(days=1)


def _weekday_only(days: set) -> bool:
    if len(days) < HOME_WEEKDAY_CHECK_MIN_DAYS:
        return False
    weekend = sum(1 for d in days if d.weekday() >= 5)
    return weekend < HOME_MIN_WEEKEND_SHARE * len(days)


def _without_dates(home: HomePlace, covered: Sequence[Tuple[date, date]]) -> List[HomePlace]:
    """*home* with the date ranges in *covered* cut out (may split it)."""
    pieces = [(home.valid_from or date.min, home.valid_to or date.max)]
    for cs, ce in covered:
        nxt = []
        for s, e in pieces:
            if ce < s or cs > e:
                nxt.append((s, e))
                continue
            if s < cs:
                nxt.append((s, cs - timedelta(days=1)))
            if e > ce:
                nxt.append((ce + timedelta(days=1), e))
        pieces = nxt
    return [
        replace(home, valid_from=None if s == date.min else s, valid_to=None if e == date.max else e)
        for s, e in pieces
    ]


def detect_home_timeline(
    assets: Sequence[DetectAsset],
    radius_km: float,
    exclude: Sequence[HomePlace] = (),
) -> List[HomePlace]:
    """Where home was over the years, as homes with date ranges.

    For every month, look at the 12 months around it and pick the place
    photographed on the most days; it must pass HOME_MIN_DAYS/MONTHS.
    Months without enough data borrow the nearest month that has it.
    Places in *exclude* (cabins) never become home.
    """
    per_month: Dict[int, Dict[Tuple[int, int], set]] = defaultdict(lambda: defaultdict(set))
    points_per_cell: Dict[Tuple[int, int], List[Tuple[float, float]]] = defaultdict(list)
    for a in assets:
        if not a.has_gps:
            continue
        if any(p.distance_km(a) <= p.radius_km for p in exclude):
            continue
        c = _cell(a.latitude, a.longitude)
        per_month[_month_index(a.taken_at.date())][c].add(a.taken_at.date())
        points_per_cell[c].append((a.latitude, a.longitude))
    if not per_month:
        return []

    first, last = min(per_month), max(per_month)
    chosen: Dict[int, Tuple[int, int]] = {}
    for m in range(first, last + 1):
        days: Dict[Tuple[int, int], set] = defaultdict(set)
        months: Dict[Tuple[int, int], set] = defaultdict(set)
        for w in range(m - 6, m + 6):
            for c, ds in per_month.get(w, {}).items():
                days[c] |= ds
                months[c].add(w)
        for c in [c for c, ds in days.items() if _weekday_only(ds)]:
            del days[c]
        best = _best_block(days, months)
        if best and best[1] >= HOME_MIN_DAYS and best[2] >= HOME_MIN_MONTHS:
            chosen[m] = best[0]
    if not chosen:
        return []

    known = sorted(chosen)
    # Fill gaps from the nearest month with a known home (earlier wins ties).
    timeline: List[Tuple[int, Tuple[int, int]]] = []
    for m in range(first, last + 1):
        if m not in chosen:
            nearest = min(known, key=lambda k: (abs(k - m), k > m))
            chosen_cell = chosen[nearest]
        else:
            chosen_cell = chosen[m]
        timeline.append((m, chosen_cell))

    # A home is a place, not a grid cell: treat cells within 2 km as the same.
    def same(a: Tuple[int, int], b: Tuple[int, int]) -> bool:
        return abs(a[0] - b[0]) <= 1 and abs(a[1] - b[1]) <= 1

    periods: List[List] = []
    for m, c in timeline:
        if periods and same(periods[-1][2], c):
            periods[-1][1] = m
        else:
            periods.append([m, m, c])

    # The 12-month window blurs a move by months. Put each switch on the day
    # that best separates the two places: fewest days at the new home before
    # it plus days at the old home after it.
    def block_days(c: Tuple[int, int], lo: int, hi: int) -> List[date]:
        out = set()
        for m in range(lo, hi + 1):
            for cell, ds in per_month.get(m, {}).items():
                if same(cell, c):
                    out |= ds
        return sorted(out)

    switches: List[Optional[date]] = []
    for i in range(1, len(periods)):
        a, b = periods[i - 1][2], periods[i][2]
        lo, hi = periods[i][0] - 9, periods[i][0] + 9
        days_a, days_b = block_days(a, lo, hi), block_days(b, lo, hi)
        candidates = sorted(set(days_a) | set(days_b))
        best_day, best_err = _month_start(periods[i][0]), None
        for d in candidates:
            err = sum(1 for x in days_b if x < d) + sum(1 for x in days_a if x >= d)
            if best_err is None or err < best_err:
                best_day, best_err = d, err
        switches.append(best_day)

    homes = []
    for i, (m1, m2, c) in enumerate(periods):
        lat, lon = _block_centre(c, points_per_cell)
        homes.append(HomePlace(
            name="Home (auto-detected)", latitude=lat, longitude=lon, radius_km=radius_km,
            valid_from=None if i == 0 else switches[i - 1],
            valid_to=None if i == len(periods) - 1 else switches[i] - timedelta(days=1),
            auto=True,
        ))
    return homes


def resolve_homes(assets: Sequence[DetectAsset], settings: dict) -> List[HomePlace]:
    """Configured places plus (when auto_home is on) where home was over time."""
    away_km = float(settings["away_distance_km"])
    places: List[HomePlace] = []
    for h in settings.get("home_locations") or []:
        try:
            kind = str(h.get("kind") or "home")
            if kind not in ("home", "cabin", "routine"):
                kind = "home"
            radius = h.get("radius_km")
            places.append(HomePlace(
                name=str(h.get("name") or "Home"),
                latitude=float(h["latitude"]),
                longitude=float(h["longitude"]),
                # Without a radius, a home reaches as far as the away distance;
                # a cabin or routine place is a single spot.
                radius_km=float(radius) if radius else (away_km if kind == "home" else 1.0),
                kind=kind,
                valid_from=_parse_birth_date(h.get("valid_from")),
                valid_to=_parse_birth_date(h.get("valid_to")),
            ))
        except (KeyError, TypeError, ValueError):
            continue
    if settings.get("auto_home", True):
        known = [p for p in places if p.kind in ("cabin", "routine")]
        # Homes the user gave dates for win over auto-detection in those
        # years; auto-detection only fills the years they left open.
        covered = [
            (p.valid_from or date.min, p.valid_to or date.max)
            for p in places if p.kind == "home" and (p.valid_from or p.valid_to)
        ]
        for auto in detect_home_timeline(assets, away_km, exclude=known):
            places.extend(_without_dates(auto, covered))
    if not any(p.kind == "home" for p in places) and settings.get("auto_home", True):
        auto = detect_home(assets, away_km)
        if auto:
            places.append(auto)
    return places


def _homes_on(homes: Sequence[HomePlace], day: date) -> List[HomePlace]:
    active = [h for h in homes if h.kind == "home" and h.active(day)]
    return active or [h for h in homes if h.kind == "home"]


def distance_from_home_km(a: DetectAsset, homes: Sequence[HomePlace]) -> Optional[float]:
    if not a.has_gps:
        return None
    active = _homes_on(homes, a.taken_at.date())
    if not active:
        return None
    return min(h.distance_km(a) for h in active)


def is_away(a: DetectAsset, homes: Sequence[HomePlace], away_km: Optional[float] = None) -> bool:
    """Away from every home active on that day and from every routine place."""
    day = a.taken_at.date()
    for h in homes:
        if not h.active(day) or h.kind == "cabin":
            continue
        limit = h.radius_km if (h.kind != "home" or away_km is None) else max(h.radius_km, away_km)
        if h.distance_km(a) <= limit:
            return False
    return True


def known_place_for(points: Sequence[DetectAsset], homes: Sequence[HomePlace]) -> Optional[str]:
    """Name of a configured cabin where at least half of the GPS photos were taken."""
    gps = [p for p in points if p.has_gps]
    if not gps:
        return None
    for h in homes:
        if h.kind == "cabin" and not h.auto:
            inside = sum(1 for p in gps if h.distance_km(p) <= h.radius_km)
            if inside >= 0.5 * len(gps):
                return h.name
    return None


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

def _smooth_flags(points: List[DetectAsset], flags: List[bool], max_gap: timedelta) -> List[bool]:
    """Flip a lone point whose flag disagrees with both neighbours.

    Only when it can't be real: the neighbours are within two hours of it,
    or getting to that point and back would need more than 150 km/h. A
    genuine trip home between two outings hours apart is kept.
    """
    out = list(flags)
    for i in range(1, len(points) - 1):
        if flags[i] == flags[i - 1] or flags[i - 1] != flags[i + 1]:
            continue
        g1 = points[i].taken_at - points[i - 1].taken_at
        g2 = points[i + 1].taken_at - points[i].taken_at
        if g1 > max_gap or g2 > max_gap:
            continue
        if g1 <= timedelta(hours=2) and g2 <= timedelta(hours=2):
            out[i] = flags[i - 1]
            continue
        hours1 = max(g1.total_seconds() / 3600, 1 / 60)
        hours2 = max(g2.total_seconds() / 3600, 1 / 60)
        d1 = haversine_km(points[i - 1].latitude, points[i - 1].longitude, points[i].latitude, points[i].longitude)
        d2 = haversine_km(points[i].latitude, points[i].longitude, points[i + 1].latitude, points[i + 1].longitude)
        if d1 / hours1 > 150 or d2 / hours2 > 150:
            out[i] = flags[i - 1]
    return out


def device_key(make: Optional[str], model: Optional[str]) -> Optional[str]:
    """A stable id for the camera, e.g. ("samsung", "Samsung SM-S908B") -> "sm-s908b"."""
    mk = (make or "").strip().lower()
    md = (model or "").strip().lower()
    if mk and md.startswith(mk):
        md = md[len(mk):].strip()
    return md or mk or None


# A stretch with a quiet gap longer than max_gap_days is still one trip if
# the photos on both sides are this close together and nobody was home.
BRIDGE_MAX_DAYS = 7
BRIDGE_MAX_KM = 20.0
# Far from home a phone may only come out now and then while a camera
# without GPS does the shooting. Two sightings this far away, up to two
# weeks apart, are one trip when nobody was seen at home in between and
# some camera kept taking photos (no quiet gap longer than max_gap_days).
FAR_KM = 300.0
LONG_BRIDGE_MAX_DAYS = 14
# ...and the two sightings are in the same part of the world: flying from
# one holiday straight on to the next keeps them two trips.
LONG_BRIDGE_MAX_KM = 1000.0


def _classify(
    gps_points: List[DetectAsset], homes: Sequence[HomePlace], away_km: float,
) -> Tuple[Dict[Optional[str], List[DetectAsset]], Dict[str, bool]]:
    """Points grouped per camera, and away/home per point (smoothed per camera)."""
    by_device: Dict[Optional[str], List[DetectAsset]] = defaultdict(list)
    for p in gps_points:
        by_device[p.device].append(p)
    away: Dict[str, bool] = {}
    for points in by_device.values():
        flags = [is_away(p, homes, away_km) for p in points]
        flags = _smooth_flags(points, flags, timedelta(hours=12))
        away.update({p.id: f for p, f in zip(points, flags)})
    return by_device, away


def _device_segments(
    points: List[DetectAsset], away: Dict[str, bool], max_gap: timedelta, home_times: List[datetime],
    far: frozenset = frozenset(), activity: Sequence[datetime] = (),
) -> List[List[DetectAsset]]:
    """Away segments for one camera."""
    def home_between(t1: datetime, t2: datetime) -> bool:
        i = bisect.bisect_right(home_times, t1)
        return i < len(home_times) and home_times[i] < t2

    def busy_between(t1: datetime, t2: datetime) -> bool:
        last = t1
        i = bisect.bisect_right(activity, t1)
        while i < len(activity) and activity[i] < t2:
            if activity[i] - last > max_gap:
                return False
            last = activity[i]
            i += 1
        return t2 - last <= max_gap

    def long_bridge(prev: DetectAsset, p: DetectAsset) -> bool:
        return (
            prev.id in far and p.id in far
            and p.taken_at - prev.taken_at <= timedelta(days=LONG_BRIDGE_MAX_DAYS)
            and haversine_km(prev.latitude, prev.longitude, p.latitude, p.longitude) <= LONG_BRIDGE_MAX_KM
            and not home_between(prev.taken_at, p.taken_at)
            and busy_between(prev.taken_at, p.taken_at)
        )

    segments: List[List[DetectAsset]] = []
    current: List[DetectAsset] = []
    for p in points:
        if away[p.id]:
            if current and p.taken_at - current[-1].taken_at > max_gap:
                prev = current[-1]
                bridge = (
                    p.taken_at - prev.taken_at <= timedelta(days=BRIDGE_MAX_DAYS)
                    and haversine_km(prev.latitude, prev.longitude, p.latitude, p.longitude) <= BRIDGE_MAX_KM
                    and not home_between(prev.taken_at, p.taken_at)
                ) or long_bridge(prev, p)
                if not bridge:
                    segments.append(current)
                    current = []
            current.append(p)
        elif current:
            segments.append(current)
            current = []
    if current:
        segments.append(current)
    return segments


# Two cameras are on the same trip only if they were in the same area at
# about the same time (or could have travelled between their positions).
TOGETHER_WITHIN = timedelta(hours=2)
TOGETHER_KM = 50.0
APART_KM = 100.0
TRAVEL_KMH = 100.0


def _together(a: List[DetectAsset], b: List[DetectAsset]) -> bool:
    times = [p.taken_at for p in a]
    close = far = 0
    nearest: Optional[Tuple[float, float]] = None   # (hours apart, km)
    step = max(1, len(b) // 200)
    for q in b[::step]:
        i = bisect.bisect_left(times, q.taken_at)
        for j in (i - 1, i):
            if 0 <= j < len(a):
                p = a[j]
                hours = abs((q.taken_at - p.taken_at).total_seconds()) / 3600
                km = haversine_km(p.latitude, p.longitude, q.latitude, q.longitude)
                if hours <= TOGETHER_WITHIN.total_seconds() / 3600:
                    if km <= TOGETHER_KM:
                        close += 1
                    elif km > APART_KM:
                        far += 1
                if nearest is None or hours < nearest[0]:
                    nearest = (hours, km)
    if close:
        return close >= far
    if far:
        return False
    if nearest is None:
        return True
    hours, km = nearest
    return km <= TOGETHER_KM + TRAVEL_KMH * hours


@dataclass
class _Group:
    points: List[DetectAsset]
    devices: set

    @property
    def start(self) -> datetime:
        return self.points[0].taken_at

    @property
    def end(self) -> datetime:
        return self.points[-1].taken_at


def _away_groups(
    by_device: Dict[Optional[str], List[DetectAsset]],
    away: Dict[str, bool],
    max_gap: timedelta,
    far: frozenset = frozenset(),
    activity: Sequence[datetime] = (),
) -> List[_Group]:
    """Away-from-home stretches, worked out per camera and then joined.

    A camera's stretch joins a group when they overlap in time (or follow
    within max_gap with no camera at home in between) *and* the cameras
    were together. Family members travelling separately stay separate.
    """
    home_times: Dict[Optional[str], List[datetime]] = {
        dev: [p.taken_at for p in pts if not away[p.id]] for dev, pts in by_device.items()
    }
    all_home = sorted(t for ts in home_times.values() for t in ts)

    pieces: List[Tuple[Optional[str], List[DetectAsset]]] = []
    for dev, points in by_device.items():
        pieces.extend((dev, s) for s in _device_segments(points, away, max_gap, all_home, far, activity))
    pieces.sort(key=lambda x: x[1][0].taken_at)

    def home_between(devices: set, start: datetime, end: datetime) -> bool:
        for d in devices:
            ts = home_times[d]
            i = bisect.bisect_right(ts, start)
            if i < len(ts) and ts[i] < end:
                return True
        return False

    groups: List[_Group] = []
    for dev, seg in pieces:
        s, e = seg[0].taken_at, seg[-1].taken_at
        joined = None
        for g in reversed(groups):
            overlaps = s <= g.end and e >= g.start
            follows = timedelta(0) < s - g.end <= max_gap and not home_between(g.devices | {dev}, g.end, s)
            if (overlaps or follows) and _together(g.points, seg):
                joined = g
                break
        if joined:
            joined.points = sorted(joined.points + seg, key=lambda a: (a.taken_at, a.id))
            joined.devices.add(dev)
        else:
            groups.append(_Group(points=list(seg), devices={dev}))
    return groups


def _away_segments(
    gps_points: List[DetectAsset],
    homes: Sequence[HomePlace],
    max_gap: timedelta,
    away_km: Optional[float] = None,
) -> List[List[DetectAsset]]:
    """The GPS photos of each away-from-home stretch (kept for tests and tools)."""
    by_device, away = _classify(gps_points, homes, away_km if away_km is not None else 0.0)
    return [g.points for g in _away_groups(by_device, away, max_gap)]


# How close in time a same-camera GPS photo must be to vouch for where a
# photo without GPS was taken.
NEAREST_GPS_WITHIN = timedelta(hours=12)
# Photos without GPS this close before/after a trip join it when the same
# camera's nearest GPS photo is on the trip (packing, the drive, arriving home).
TRIP_EDGE = timedelta(hours=6)
# A camera session (photos less than this apart) is never cut in two: photos
# just past TRIP_EDGE still join when the session runs on into the trip.
SESSION_GAP = timedelta(hours=2)
# On a trip far from home, photos from cameras that say nothing about where
# they were (no GPS, or none from that camera within NEAREST_GPS_WITHIN) join
# it while the trip lasts, and on the days before the phone's first and after
# its last photo there: up to FAR_EDGE_DAYS calendar days, photos at most
# FAR_EDGE_CHAIN apart, never past a photo taken at home.
FAR_EDGE_DAYS = 2
FAR_EDGE_CHAIN = timedelta(hours=36)


def _assign_no_gps(
    no_gps: List[DetectAsset],
    groups: List[_Group],
    by_device: Dict[Optional[str], List[DetectAsset]],
    away: Dict[str, bool],
    far: frozenset = frozenset(),
) -> Tuple[Dict[int, List[DetectAsset]], set]:
    """Decide which trip (if any) each photo without GPS belongs to.

    Returns ({group index: photos}, ids of no-GPS photos known to be away
    but not in any group). Photos from a camera whose nearest GPS photo
    was at home stay at home, so a phone left behind doesn't leak in.
    """
    group_of: Dict[str, int] = {p.id: i for i, g in enumerate(groups) for p in g.points}
    times = {d: [p.taken_at for p in pts] for d, pts in by_device.items()}
    out: Dict[int, List[DetectAsset]] = defaultdict(list)
    away_elsewhere: set = set()
    people_of = [
        {p.get("id") for a in g.points for p in (a.people or []) if p.get("id")} for g in groups
    ]

    near_miss: Dict[int, List[DetectAsset]] = defaultdict(list)
    for a in no_gps:
        pts = by_device.get(a.device)
        nearest = None
        if pts and a.device is not None:
            ts = times[a.device]
            i = bisect.bisect_left(ts, a.taken_at)
            best = None
            for j in (i - 1, i):
                if 0 <= j < len(pts):
                    gap = abs(pts[j].taken_at - a.taken_at)
                    if gap <= NEAREST_GPS_WITHIN and (best is None or gap < best[0]):
                        best = (gap, pts[j])
            nearest = best[1] if best else None
        if nearest is not None:
            gi = group_of.get(nearest.id)
            if gi is not None:
                g = groups[gi]
                if g.start - TRIP_EDGE <= a.taken_at <= g.end + TRIP_EDGE:
                    out[gi].append(a)
                else:
                    near_miss[gi].append(a)
            elif away[nearest.id]:
                away_elsewhere.add(a.id)
            continue

        # A camera that never records GPS gets the same margin as a phone
        # (the hours before the first and after the last GPS photo).
        edge = TRIP_EDGE if not pts else timedelta(0)
        in_span = [i for i, g in enumerate(groups) if g.start - edge <= a.taken_at <= g.end + edge]
        if not in_span:
            continue
        if pts and a.device is not None:
            # A camera with GPS but nothing nearby: only trust it on its own trip.
            in_span = [i for i in in_span if a.device in groups[i].devices]
            if not in_span:
                continue
        if len(in_span) > 1:
            mine = {p.get("id") for p in (a.people or []) if p.get("id")}
            in_span.sort(key=lambda i: (-len(mine & people_of[i]), -len(groups[i].points)))
        out[in_span[0]].append(a)

    # Grow each trip by its camera sessions that started or ended past the edge.
    for gi, misses in near_miss.items():
        members = groups[gi].points + out[gi]
        for dev in {a.device for a in misses}:
            mine = sorted(m.taken_at for m in members if m.device == dev)
            if not mine:
                continue
            lo, hi = mine[0], mine[-1]
            cands = sorted((a for a in misses if a.device == dev), key=lambda a: a.taken_at)
            for a in reversed([a for a in cands if a.taken_at < lo]):
                if lo - a.taken_at > SESSION_GAP:
                    break
                out[gi].append(a)
                lo = a.taken_at
            for a in (a for a in cands if a.taken_at > hi):
                if a.taken_at - hi > SESSION_GAP:
                    break
                out[gi].append(a)
                hi = a.taken_at

    if far:
        _grow_far_edges(no_gps, groups, by_device, away, far, out)
    return out, away_elsewhere


def _grow_far_edges(
    no_gps: List[DetectAsset],
    groups: List[_Group],
    by_device: Dict[Optional[str], List[DetectAsset]],
    away: Dict[str, bool],
    far: frozenset,
    out: Dict[int, List[DetectAsset]],
) -> None:
    home_times = sorted(p.taken_at for pts in by_device.values() for p in pts if not away[p.id])
    taken = {a.id for members in out.values() for a in members}
    times = {d: [p.taken_at for p in pts] for d, pts in by_device.items()}

    def silent(a: DetectAsset) -> bool:
        """The camera has no GPS photo near this one to say where it was."""
        ts = times.get(a.device)
        if not ts:
            return True
        i = bisect.bisect_left(ts, a.taken_at)
        return all(abs(ts[j] - a.taken_at) > NEAREST_GPS_WITHIN for j in (i - 1, i) if 0 <= j < len(ts))

    loose = [a for a in no_gps if a.id not in taken and a.device is not None and silent(a)]
    if not loose:
        return

    def home_between(t1: datetime, t2: datetime) -> bool:
        i = bisect.bisect_right(home_times, t1)
        return i < len(home_times) and home_times[i] < t2

    for gi, g in enumerate(groups):
        if not any(p.id in far for p in g.points):
            continue
        for a in loose:
            if g.start <= a.taken_at <= g.end and a.id not in taken:
                out[gi].append(a)
                taken.add(a.id)
        # Walk outwards from the phone's first/last sighting. Photos already
        # placed out there (by other rules) keep the chain going.
        members = sorted(a.taken_at for a in g.points + out[gi])
        first_day = g.start.date() - timedelta(days=FAR_EDGE_DAYS)
        last_day = g.end.date() + timedelta(days=FAR_EDGE_DAYS)
        for a in reversed([a for a in loose if a.taken_at < g.start and a.id not in taken]):
            nxt = members[bisect.bisect_right(members, a.taken_at)]
            if nxt - a.taken_at > FAR_EDGE_CHAIN or a.taken_at.date() < first_day:
                break
            if home_between(a.taken_at, g.start):
                break
            out[gi].append(a)
            taken.add(a.id)
            bisect.insort(members, a.taken_at)
        for a in (a for a in loose if a.taken_at > g.end and a.id not in taken):
            prev = members[bisect.bisect_left(members, a.taken_at) - 1]
            if a.taken_at - prev > FAR_EDGE_CHAIN or a.taken_at.date() > last_day:
                break
            if home_between(g.end, a.taken_at):
                break
            out[gi].append(a)
            taken.add(a.id)
            bisect.insort(members, a.taken_at)


# Photos within this many seconds of each other are one "moment" (a burst,
# a photo and its motion clip, RAW+JPEG). Size rules count moments.
MOMENT_SECONDS = 10


def count_moments(members: Sequence[DetectAsset]) -> int:
    n = 0
    last: Optional[datetime] = None
    for a in sorted(members, key=lambda a: a.taken_at):
        if last is None or (a.taken_at - last).total_seconds() > MOMENT_SECONDS:
            n += 1
        last = a.taken_at
    return n


# Routine places: visited on many separate weekdays, rarely overnight.
ROUTINE_MIN_DAYS = 6
ROUTINE_MIN_SPAN_DAYS = 21
# Random dates are ~71% weekdays, so the bar must be well above that.
ROUTINE_WEEKDAY_SHARE = 0.85
ROUTINE_SINGLE_DAY_SHARE = 0.8
# Commutes and errands are close to home; a family place 90 km away isn't.
ROUTINE_MAX_KM = 60.0
# A place visited only on weekdays, month after month, is work or school even
# when the visits fall on back-to-back days.
STEADY_WEEKDAY_SHARE = 0.97
STEADY_MIN_DAYS = 10
STEADY_MIN_MONTHS = 3


def _near_routine(p: DetectAsset, routine: set) -> bool:
    """In a routine cell or right next to one (a place straddles cell borders)."""
    cy, cx = _cell(p.latitude, p.longitude)
    return any((cy + dy, cx + dx) in routine for dy in (-1, 0, 1) for dx in (-1, 0, 1))


def find_routine_cells(points: Sequence[DetectAsset], homes: Sequence[HomePlace] = ()) -> set:
    """Grid cells that look like work, school or errands rather than outings."""
    days: Dict[Tuple[int, int], set] = defaultdict(set)
    for p in points:
        if homes:
            d = distance_from_home_km(p, homes)
            if d is not None and d > ROUTINE_MAX_KM:
                continue
        days[_cell(p.latitude, p.longitude)].add(p.taken_at.date())
    routine = set()
    for c, ds in days.items():
        if len(ds) < ROUTINE_MIN_DAYS or (max(ds) - min(ds)).days < ROUTINE_MIN_SPAN_DAYS:
            continue
        weekdays = sum(1 for d in ds if d.weekday() < 5) / len(ds)
        single = sum(
            1 for d in ds if d - timedelta(days=1) not in ds and d + timedelta(days=1) not in ds
        ) / len(ds)
        steady = (
            weekdays >= STEADY_WEEKDAY_SHARE and len(ds) >= STEADY_MIN_DAYS
            and len({(d.year, d.month) for d in ds}) >= STEADY_MIN_MONTHS
        )
        if steady or (weekdays >= ROUTINE_WEEKDAY_SHARE and single >= ROUTINE_SINGLE_DAY_SHARE):
            routine.add(c)
    return routine


# Dates outside this range are camera clocks that were never set, or scans.
MIN_PLAUSIBLE_YEAR = 1990
# This many photos without GPS at exactly the same second are an import
# or scan batch, not something that happened at that time.
IMPORT_BATCH_SIZE = 20


def plausible(assets: Sequence[DetectAsset], now: Optional[datetime] = None) -> List[DetectAsset]:
    latest = (now or datetime.now()) + timedelta(days=1)
    ok = [
        a for a in assets
        if a.taken_at is not None and MIN_PLAUSIBLE_YEAR <= a.taken_at.year and a.taken_at <= latest
    ]
    same_second = Counter(a.taken_at.replace(microsecond=0) for a in ok if not a.has_gps)
    batches = {t for t, n in same_second.items() if n >= IMPORT_BATCH_SIZE}
    if not batches:
        return ok
    return [a for a in ok if a.has_gps or a.taken_at.replace(microsecond=0) not in batches]


@dataclass
class DetectionInfo:
    """Extra facts from a detection run, for the UI."""
    homes: List[HomePlace] = field(default_factory=list)
    dropped_routine: int = 0
    skipped_implausible: int = 0


def detect_trips(
    assets: Iterable[DetectAsset],
    settings: Optional[dict] = None,
    info: Optional[DetectionInfo] = None,
    now: Optional[datetime] = None,
) -> List[TripCandidate]:
    """Group assets into trips (and optionally home events)."""
    cfg = merge_settings(settings)
    info = info if info is not None else DetectionInfo()
    candidates_in = [a for a in assets if a.taken_at is not None and not a.is_screenshot]
    everything = sorted(plausible(candidates_in, now), key=lambda a: (a.taken_at, a.id))
    info.skipped_implausible = len(candidates_in) - len(everything)
    # Photos received through chat apps carry the time they arrived, not
    # when they were taken, so they never decide a group on their own.
    # They are offered alongside a group instead (see ``shared_asset_ids``).
    shared = [a for a in everything if a.is_shared and not a.has_gps]
    shared_ids = {a.id for a in shared}
    usable = [a for a in everything if a.id not in shared_ids]
    if not usable:
        return []

    homes = resolve_homes(usable, cfg)
    info.homes = [h for h in homes if h.kind == "home"]
    if not any(h.kind == "home" for h in homes):
        # No GPS anywhere — trips cannot be told apart from home life.
        return _detect_events(usable, set(), cfg, shared) if cfg["detect_home_events"] else []

    away_km = float(cfg["away_distance_km"])
    gps_points = [a for a in usable if a.has_gps]
    no_gps = [a for a in usable if not a.has_gps]
    max_gap = timedelta(days=float(cfg["max_gap_days"]))

    by_device, away = _classify(gps_points, homes, away_km)
    far = frozenset(
        p.id for p in gps_points
        if away[p.id] and (distance_from_home_km(p, homes) or 0.0) >= FAR_KM
    )
    activity = [a.taken_at for a in usable]   # already in time order
    groups = _away_groups(by_device, away, max_gap, far, activity)
    extra, away_no_gps = _assign_no_gps(no_gps, groups, by_device, away, far)
    routine = (
        find_routine_cells([p for p in gps_points if away[p.id]], homes)
        if cfg.get("detect_routine_places", True) else set()
    )

    candidates: List[TripCandidate] = []
    claimed: set = {p.id for p in gps_points if away[p.id]} | away_no_gps
    for gi, g in enumerate(groups):
        seg = g.points
        members = sorted(seg + extra.get(gi, []), key=lambda a: (a.taken_at, a.id))
        claimed.update(a.id for a in members)
        start, end = members[0].taken_at, members[-1].taken_at
        nights = (end.date() - start.date()).days
        moments = count_moments(members)

        if routine:
            in_routine = sum(1 for p in seg if _near_routine(p, routine))
            # Separate weekday visits joined across quiet days are still
            # routine, so a longer group counts when every photo is there.
            if in_routine >= 0.8 * len(seg) and (nights <= 1 or in_routine == len(seg)):
                info.dropped_routine += 1
                continue

        if nights >= int(cfg["min_nights"]):
            # Staying away overnight is strong evidence on its own, so trips
            # count photos; bursts only inflate the noisier day trips/events.
            kind = "trip"
            if len(members) < int(cfg["min_assets"]):
                continue
        else:
            if not cfg["include_day_trips"]:
                continue
            kind = "day_trip"
            if moments < int(cfg["day_trip_min_assets"]):
                continue

        distances = [d for d in (distance_from_home_km(a, homes) for a in seg) if d is not None]
        cand = _build_candidate(
            kind, members, cfg,
            max_distance_km=round(max(distances), 1) if distances else None,
            shared=shared,
            known_place=known_place_for(seg, homes),
            legs=find_legs(seg) if kind == "trip" else [],
        )
        candidates.append(cand)

    if cfg["detect_home_events"]:
        candidates.extend(_detect_events(usable, claimed, cfg, shared))

    candidates.sort(key=lambda c: c.start_at)
    return candidates


# A new stop on a trip: more than this far from the previous stop, and
# stayed over at least one night.
LEG_MIN_KM = 100.0


def find_legs(points: Sequence[DetectAsset]) -> List[dict]:
    """Split a trip's GPS photos into stops (only returned when there are 2+)."""
    gps = [p for p in points if p.has_gps]
    if not gps:
        return []
    clusters: List[List[DetectAsset]] = [[gps[0]]]
    anchor = gps[0]
    for p in gps[1:]:
        if haversine_km(anchor.latitude, anchor.longitude, p.latitude, p.longitude) > LEG_MIN_KM:
            clusters.append([p])
            anchor = p
        else:
            clusters[-1].append(p)
    # Stops without an overnight stay are travel; fold them into the previous stop.
    stops: List[List[DetectAsset]] = []
    for c in clusters:
        if stops and c[-1].taken_at.date() == c[0].taken_at.date():
            stops[-1].extend(c)
        else:
            stops.append(list(c))
    if len(stops) > 1 and stops[0][-1].taken_at.date() == stops[0][0].taken_at.date():
        stops[1] = stops[0] + stops[1]
        stops.pop(0)
    # Back-to-back stops in the same town (a detour in between) are one stop.
    def town(s):
        c = Counter(p.city for p in s if p.city)
        return c.most_common(1)[0][0] if c else None
    merged_stops: List[List[DetectAsset]] = []
    for s in stops:
        if merged_stops and town(s) and town(s) == town(merged_stops[-1]):
            merged_stops[-1].extend(s)
        else:
            merged_stops.append(s)
    stops = merged_stops
    if len(stops) < 2:
        return []
    legs = []
    for s in stops:
        cities = Counter(p.city for p in s if p.city)
        countries = Counter(p.country for p in s if p.country)
        legs.append({
            "place": cities.most_common(1)[0][0] if cities else (countries.most_common(1)[0][0] if countries else None),
            "country": countries.most_common(1)[0][0] if countries else None,
            "start": s[0].taken_at.isoformat(),
            "end": s[-1].taken_at.isoformat(),
            "nights": (s[-1].taken_at.date() - s[0].taken_at.date()).days,
        })
    return legs


def _detect_events(
    usable: List[DetectAsset], claimed: set, cfg: dict, shared: List[DetectAsset],
) -> List[TripCandidate]:
    gap = timedelta(hours=float(cfg["event_gap_hours"]))
    remaining = [a for a in usable if a.id not in claimed]
    pieces: List[List[DetectAsset]] = []
    burst: List[DetectAsset] = []

    def flush():
        for piece in _split_on_moves(burst):
            if count_moments(piece) >= int(cfg["event_min_assets"]):
                pieces.append(piece)

    for a in remaining:
        if burst and a.taken_at - burst[-1].taken_at > gap:
            flush()
            burst = []
        burst.append(a)
    if burst:
        flush()

    window = int(cfg["birthday_window_days"])
    events: List[Tuple[List[DetectAsset], List[dict]]] = []
    for piece in pieces:
        bdays = find_birthdays(piece, piece[0].taken_at, piece[-1].taken_at, window)
        if events:
            prev, prev_bdays = events[-1]
            same_person = {b["person_id"] for b in bdays} & {b["person_id"] for b in prev_bdays}
            if same_person and piece[0].taken_at - prev[-1].taken_at <= EVENT_JOIN_BIRTHDAY:
                merged = prev + piece
                events[-1] = (merged, find_birthdays(merged, merged[0].taken_at, merged[-1].taken_at, window))
                continue
        events.append((piece, bdays))
    return [_build_candidate("event", m, cfg, max_distance_km=None, shared=shared) for m, _ in events]


# Two events this close together that celebrate the same person's birthday
# are one celebration (e.g. a family dinner and the party the next day).
EVENT_JOIN_BIRTHDAY = timedelta(hours=36)

# Inside an event, a pause this long followed by photos this far away
# starts a new event (e.g. a morning at a flat, then an outing elsewhere).
EVENT_SPLIT_PAUSE = timedelta(hours=2)
EVENT_SPLIT_KM = 0.5


def _median_point(points: Sequence[DetectAsset]) -> Optional[Tuple[float, float]]:
    if not points:
        return None
    lats = sorted(p.latitude for p in points)
    lons = sorted(p.longitude for p in points)
    return lats[len(lats) // 2], lons[len(lons) // 2]


def _split_on_moves(burst: List[DetectAsset]) -> List[List[DetectAsset]]:
    """Split where a long pause is followed by photos somewhere else.

    Compares where the last few photos before the pause and the first few
    after it were taken (medians), so one odd GPS fix can't decide it.
    """
    pauses = [
        i for i in range(1, len(burst))
        if burst[i].taken_at - burst[i - 1].taken_at >= EVENT_SPLIT_PAUSE
    ]
    pieces: List[List[DetectAsset]] = []
    start = 0
    for n, i in enumerate(pauses):
        next_pause = pauses[n + 1] if n + 1 < len(pauses) else len(burst)
        before = _median_point([a for a in burst[start:i] if a.has_gps][-5:])
        after = _median_point([a for a in burst[i:next_pause] if a.has_gps][:5])
        if before and after and haversine_km(*before, *after) >= EVENT_SPLIT_KM:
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
    known_place: Optional[str] = None,
    legs: Optional[List[dict]] = None,
) -> TripCandidate:
    start, end = members[0].taken_at, members[-1].taken_at
    places = summarize_places(members)
    if known_place:
        places = [{"city": known_place, "country": None, "count": None, "known": True}] + places
    birthdays = find_birthdays(members, start, end, int(cfg["birthday_window_days"]))
    in_span = [a for a in shared if start <= a.taken_at <= end]
    face_matched, offered = split_shared_by_faces(members, in_span)
    people = summarize_people(list(members) + face_matched)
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
        legs=legs or [],
        known_place=known_place,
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

    Faces say *who*, not *when*: an old photo of the same child sent during
    a holiday would pass. So the people must also be in the group's own
    photos within a day of when the chat photo arrived.
    """
    seen = sorted(
        (a.taken_at, p.get("id")) for a in members for p in (a.people or []) if p.get("id")
    )
    times = [t for t, _ in seen]
    matched: List[DetectAsset] = []
    offered: List[DetectAsset] = []
    for a in shared:
        ids = {p.get("id") for p in (a.people or []) if p.get("id")}
        lo = bisect.bisect_left(times, a.taken_at - SHARED_SAME_PEOPLE_WITHIN)
        hi = bisect.bisect_right(times, a.taken_at + SHARED_SAME_PEOPLE_WITHIN)
        present = {pid for _, pid in seen[lo:hi]}
        (matched if ids and ids <= present else offered).append(a)
    return matched, offered


SHARED_SAME_PEOPLE_WITHIN = timedelta(days=1)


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
    weekend before or after the actual date. The person must be in at least
    BIRTHDAY_MIN_MOMENTS separate moments (2 in very small groups): someone
    glimpsed once in the background isn't whose birthday it is.
    """
    lo = start.date() - timedelta(days=window_days)
    hi = end.date() + timedelta(days=window_days)
    seen: Dict[str, dict] = {}
    appearances: Counter = Counter()
    moments_with: Dict[str, set] = defaultdict(set)
    moment = -1
    last: Optional[datetime] = None
    for a in sorted(members, key=lambda a: a.taken_at):
        if last is None or (a.taken_at - last).total_seconds() > MOMENT_SECONDS:
            moment += 1
        last = a.taken_at
        for p in a.people or []:
            pid, name = p.get("id"), p.get("name")
            bd = _parse_birth_date(p.get("birth_date"))
            if not pid or not name or not bd:
                continue
            appearances[pid] += 1
            moments_with[pid].add(moment)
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
    need = BIRTHDAY_MIN_MOMENTS if moment + 1 >= 6 else 2
    out = [b for b in seen.values() if len(moments_with[b["person_id"]]) >= min(need, moment + 1)]
    out.sort(key=lambda b: -appearances[b["person_id"]])
    return out


BIRTHDAY_MIN_MOMENTS = 3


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


_HOLIDAYS = {(12, 24), (12, 25), (12, 26), (12, 31), (1, 1)}


def _birthdays_for_name(kind: str, start: datetime, end: datetime, birthdays: List[dict]) -> List[dict]:
    """On Christmas or New Year, a birthday only names the event if it is that day."""
    if kind != "event" or (start.month, start.day) not in _HOLIDAYS:
        return birthdays
    return [b for b in birthdays if start.date().isoformat() <= str(b.get("date")) <= end.date().isoformat()]


def suggest_name(
    kind: str,
    start: datetime,
    end: datetime,
    places: List[dict],
    birthdays: List[dict],
    language: str = "English",
) -> str:
    """A plain rule-based name; the AI can propose a nicer one later."""
    birthdays = _birthdays_for_name(kind, start, end, birthdays)
    if is_norwegian(language):
        return _suggest_name_no(kind, start, end, places, birthdays)
    period = _period_label(start, end)
    known = next((p["city"] for p in places if p.get("known")), None)
    if known and kind != "event":
        return f"{known} · {period}"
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
    known = next((p["city"] for p in places if p.get("known")), None)
    if known and kind != "event":
        return f"{known} · {period}"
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
