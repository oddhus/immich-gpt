"""Unit tests for the pure trip/event grouping rules."""
from datetime import datetime, timedelta

from app.services.trip_detection import (
    DetectAsset,
    detect_home,
    detect_trips,
    find_birthdays,
    haversine_km,
    pick_samples,
    suggest_name,
)

OSLO = (59.91, 10.75)
ROME = (41.90, 12.50)
FLORENCE = (43.77, 11.25)

_counter = iter(range(1_000_000))


def _a(when, where=None, city=None, country=None, **kw):
    lat, lon = where if where else (None, None)
    return DetectAsset(
        id=f"a{next(_counter)}", taken_at=when, latitude=lat, longitude=lon,
        city=city, country=country, **kw,
    )


def _home_life(start, days, per_day=3):
    """Everyday photos at home: a few per day on many days."""
    out = []
    for d in range(days):
        for h in range(per_day):
            out.append(_a(start + timedelta(days=d, hours=9 + h * 4), OSLO, "Oslo", "Norway"))
    return out


def _burst(start, where, n, city, country, spacing_minutes=20):
    return [
        _a(start + timedelta(minutes=i * spacing_minutes), where, city, country)
        for i in range(n)
    ]


NO_EVENTS = {"detect_home_events": False}


def test_haversine_known_distance():
    assert 1990 < haversine_km(*OSLO, *ROME) < 2010


def test_detect_home_counts_days_not_photos():
    base = datetime(2025, 1, 1)
    home = _home_life(base, 30, per_day=1)
    # A huge holiday: many photos but only 3 days.
    holiday = _burst(datetime(2025, 6, 1), ROME, 300, "Rome", "Italy", spacing_minutes=10)
    h = detect_home(home + holiday, radius_km=50)
    assert h is not None
    assert haversine_km(h.latitude, h.longitude, *OSLO) < 15


def test_simple_trip_is_detected():
    base = datetime(2025, 1, 1)
    home = _home_life(base, 120)
    trip = []
    for d in range(5):
        trip += _burst(datetime(2025, 6, 10 + d, 10), ROME, 10, "Rome", "Italy", 30)
    result = detect_trips(home + trip, NO_EVENTS)
    assert len(result) == 1
    t = result[0]
    assert t.kind == "trip"
    assert len(t.asset_ids) == 50
    assert t.start_at.date().isoformat() == "2025-06-10"
    assert t.end_at.date().isoformat() == "2025-06-14"
    assert t.places[0]["city"] == "Rome"
    assert t.max_distance_km > 1900
    assert "Rome" in t.suggested_name and "June 2025" in t.suggested_name


def test_day_without_photos_does_not_split_trip():
    home = _home_life(datetime(2025, 1, 1), 120)
    trip = (
        _burst(datetime(2025, 6, 10, 10), ROME, 10, "Rome", "Italy", 30)
        + _burst(datetime(2025, 6, 11, 10), ROME, 10, "Rome", "Italy", 30)
        # 12 June: no photos at all
        + _burst(datetime(2025, 6, 13, 10), FLORENCE, 10, "Florence", "Italy", 30)
    )
    result = detect_trips(home + trip, NO_EVENTS)
    assert len(result) == 1
    assert len(result[0].asset_ids) == 30
    cities = {p["city"] for p in result[0].places}
    assert cities == {"Rome", "Florence"}


def test_long_gap_splits_trips():
    home_dates = _home_life(datetime(2025, 1, 1), 30)
    t1 = []
    for d in range(3):
        t1 += _burst(datetime(2025, 3, 1 + d, 10), ROME, 8, "Rome", "Italy")
    t2 = []
    for d in range(3):
        t2 += _burst(datetime(2025, 3, 20 + d, 10), ROME, 8, "Rome", "Italy")
    # No home photo in between, but a 17-day silence.
    result = detect_trips(home_dates + t1 + t2, {**NO_EVENTS, "max_gap_days": 2})
    assert len(result) == 2


def test_photos_without_gps_join_the_trip():
    home = _home_life(datetime(2025, 1, 1), 120)
    trip = []
    for d in range(3):
        trip += _burst(datetime(2025, 6, 10 + d, 10), ROME, 6, "Rome", "Italy", 30)
    camera = [_a(datetime(2025, 6, 11, 15) + timedelta(minutes=i)) for i in range(10)]
    outside = [_a(datetime(2025, 6, 20, 12))]  # after the trip -> not included
    result = detect_trips(home + trip + camera + outside, NO_EVENTS)
    assert len(result) == 1
    ids = set(result[0].asset_ids)
    assert all(c.id in ids for c in camera)
    assert outside[0].id not in ids


def test_screenshots_are_ignored():
    home = _home_life(datetime(2025, 1, 1), 120)
    trip = []
    for d in range(3):
        trip += _burst(datetime(2025, 6, 10 + d, 10), ROME, 6, "Rome", "Italy", 30)
    shot = _a(datetime(2025, 6, 11, 12), is_screenshot=True)
    result = detect_trips(home + trip + [shot], NO_EVENTS)
    assert shot.id not in result[0].asset_ids


def test_single_stray_home_point_does_not_split_trip():
    home = _home_life(datetime(2025, 1, 1), 120)
    trip = []
    for d in range(4):
        trip += _burst(datetime(2025, 6, 10 + d, 10), ROME, 6, "Rome", "Italy", 30)
    # A photo with a bad GPS fix "at home" in the middle of the trip.
    glitch = _a(datetime(2025, 6, 11, 12, 5), OSLO, "Oslo", "Norway")
    result = detect_trips(home + trip + [glitch], NO_EVENTS)
    assert len(result) == 1


def test_small_trip_is_dropped_and_day_trips_are_optional():
    home = _home_life(datetime(2025, 1, 1), 120)
    tiny_trip = _burst(datetime(2025, 6, 10, 20), ROME, 3, "Rome", "Italy", 400)  # spans a night, 3 photos
    day_trip = _burst(datetime(2025, 6, 20, 9), FLORENCE, 30, "Florence", "Italy", 15)
    assets = home + tiny_trip + day_trip

    assert detect_trips(assets, NO_EVENTS) == []
    with_day = detect_trips(assets, {**NO_EVENTS, "include_day_trips": True})
    assert [t.kind for t in with_day] == ["day_trip"]


def test_configured_home_and_cabin():
    cabin = (61.10, 10.47)  # ~135 km north of Oslo
    home = _home_life(datetime(2025, 1, 1), 120)
    cabin_weekend = []
    for d in range(3):
        cabin_weekend += _burst(datetime(2025, 6, 6 + d, 10), cabin, 10, "Lillehammer", "Norway")
    assets = home + cabin_weekend

    assert len(detect_trips(assets, NO_EVENTS)) == 1
    settings = {
        **NO_EVENTS,
        "home_locations": [
            {"name": "Home", "latitude": OSLO[0], "longitude": OSLO[1]},
            {"name": "Cabin", "latitude": cabin[0], "longitude": cabin[1], "radius_km": 20},
        ],
    }
    assert detect_trips(assets, settings) == []


def test_home_event_and_birthday_name():
    emma = {"id": "p-emma", "name": "Emma", "birth_date": "2018-03-15"}
    home = _home_life(datetime(2025, 1, 1), 120, per_day=1)
    party = [
        _a(datetime(2025, 3, 16, 14) + timedelta(minutes=i * 3), OSLO, "Oslo", "Norway", people=[emma])
        for i in range(30)
    ]
    result = detect_trips(home + party)
    events = [t for t in result if t.kind == "event"]
    assert len(events) == 1
    ev = events[0]
    assert ev.birthdays == [{"person_id": "p-emma", "name": "Emma", "age": 7, "date": "2025-03-15"}]
    assert ev.suggested_name == "Emma's 7th birthday"
    assert ev.people == [{"id": "p-emma", "name": "Emma", "count": 30}]


def test_birthday_outside_window_is_ignored():
    p = {"id": "p1", "name": "Ola", "birth_date": "1990-08-01"}
    members = [_a(datetime(2025, 3, 16, 14), people=[p])]
    assert find_birthdays(members, datetime(2025, 3, 16), datetime(2025, 3, 16), 3) == []


def test_birthday_across_new_year():
    p = {"id": "p1", "name": "Nora", "birth_date": "2015-01-02"}
    members = [_a(datetime(2024, 12, 30, 14), people=[p])]
    b = find_birthdays(members, datetime(2024, 12, 28), datetime(2024, 12, 31), 3)
    assert b and b[0]["age"] == 10 and b[0]["date"] == "2025-01-02"


def test_christmas_event_name():
    name = suggest_name("event", datetime(2025, 12, 24, 15), datetime(2025, 12, 24, 22), [], [])
    assert name == "Christmas 2025"


def test_multi_country_trip_name():
    places = [
        {"city": "Paris", "country": "France", "count": 20},
        {"city": "Brussels", "country": "Belgium", "count": 10},
        {"city": "Amsterdam", "country": "Netherlands", "count": 9},
    ]
    name = suggest_name("trip", datetime(2025, 7, 28), datetime(2025, 8, 9), places, [])
    assert name == "France, Belgium & Netherlands · July–August 2025"


def test_pick_samples_spread_and_prefers_photos():
    base = datetime(2025, 1, 1)
    members = [_a(base + timedelta(hours=i)) for i in range(20)]
    members[0].is_video = True
    samples = pick_samples(members, 5)
    assert len(samples) == 5
    assert members[0].id not in samples
    assert samples[-1] == members[-1].id


def test_no_gps_library_only_finds_events():
    assets = [_a(datetime(2025, 4, 1, 12) + timedelta(minutes=i)) for i in range(30)]
    result = detect_trips(assets)
    assert [t.kind for t in result] == ["event"]


def test_zero_zero_gps_is_treated_as_missing():
    a = _a(datetime(2025, 1, 1), (0.0, 0.0))
    assert not a.has_gps
