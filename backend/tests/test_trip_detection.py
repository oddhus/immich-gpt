"""Unit tests for the pure trip/event grouping rules."""
from datetime import datetime, timedelta

import pytest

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


def _on(device, assets):
    for a in assets:
        a.device = device
    return assets


def test_photos_at_home_from_another_phone_do_not_split_a_trip():
    home = _on("s22", _home_life(datetime(2025, 1, 1), 120))
    trip = []
    for d in range(4):
        trip += _burst(datetime(2025, 6, 10 + d, 10), ROME, 6, "Rome", "Italy", 30)
    _on("s25", trip)
    # Someone who stayed home takes two photos there in the middle of the trip.
    at_home = _on("s22", [_a(datetime(2025, 6, 11, 12, 5), OSLO, "Oslo", "Norway"),
                          _a(datetime(2025, 6, 11, 12, 6), OSLO, "Oslo", "Norway")])
    result = detect_trips(home + trip + at_home, NO_EVENTS)
    assert len(result) == 1
    assert len(result[0].asset_ids) == len(trip)
    assert not {a.id for a in at_home} & set(result[0].asset_ids)


def test_two_home_photos_from_the_same_phone_still_split_a_trip():
    home = _home_life(datetime(2025, 1, 1), 120)
    # Each runs overnight (20 photos an hour apart) so both count as trips.
    first = _burst(datetime(2025, 6, 10, 10), ROME, 20, "Rome", "Italy", 60)
    second = _burst(datetime(2025, 6, 12, 10), ROME, 20, "Rome", "Italy", 60)
    back_home = [_a(datetime(2025, 6, 11, 12, 5), OSLO), _a(datetime(2025, 6, 11, 12, 6), OSLO)]
    assert len(detect_trips(home + first + second + back_home, NO_EVENTS)) == 2


def test_two_phones_on_the_same_trip_make_one_trip():
    home = _home_life(datetime(2025, 1, 1), 120)
    mine = _on("s25", _burst(datetime(2025, 6, 10, 10), ROME, 20, "Rome", "Italy", 30))
    theirs = _on("s22", _burst(datetime(2025, 6, 11, 10), ROME, 20, "Rome", "Italy", 30))
    result = detect_trips(home + mine + theirs, NO_EVENTS)
    assert len(result) == 1
    assert len(result[0].asset_ids) == 40


def test_device_key_ignores_repeated_make():
    from app.services.trip_detection import device_key
    assert device_key("samsung", "SM-S908B") == device_key("Samsung", "Samsung SM-S908B") == "sm-s908b"
    assert device_key("Samsung", None) == "samsung"
    assert device_key(None, None) is None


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


FLAT = (59.900, 10.700)    # about 3 km from OSLO


def test_event_splits_when_people_move_after_a_long_pause():
    home = _home_life(datetime(2025, 1, 1), 120)
    events = {"detect_home_events": True, "event_gap_hours": 6, "event_min_assets": 20}
    morning = _burst(datetime(2025, 11, 21, 10), FLAT, 22, "Oslo", "Norway", 1)
    outing = _burst(datetime(2025, 11, 21, 13, 30), OSLO, 25, "Oslo", "Norway", 3)
    result = [c for c in detect_trips(home + morning + outing, events) if c.kind == "event"]
    assert sorted(len(c.asset_ids) for c in result) == [22, 25]


def test_event_does_not_split_on_a_pause_in_the_same_place():
    home = _home_life(datetime(2025, 1, 1), 120)
    events = {"detect_home_events": True, "event_gap_hours": 6, "event_min_assets": 20}
    part1 = _burst(datetime(2025, 11, 21, 10), FLAT, 22, "Oslo", "Norway", 1)
    part2 = _burst(datetime(2025, 11, 21, 13, 30), FLAT, 25, "Oslo", "Norway", 3)
    result = [c for c in detect_trips(home + part1 + part2, events) if c.kind == "event"]
    assert [len(c.asset_ids) for c in result] == [47]


def test_norwegian_fallback_names():
    no = "Norwegian"
    places = [{"city": "Sauda", "country": "Norway"}, {"city": "Sand", "country": "Norway"},
              {"city": "Fitjar", "country": "Norway"}]
    assert suggest_name("trip", datetime(2026, 10, 1), datetime(2026, 10, 4), places, [], no) \
        == "Sauda, Sand og Fitjar · oktober 2026"
    assert suggest_name("event", datetime(2026, 6, 27, 12), datetime(2026, 6, 27, 18), [], [], no) \
        == "Hjemme · 27. juni 2026"
    assert suggest_name("event", datetime(2025, 12, 24, 15), datetime(2025, 12, 24, 22), [], [], "norsk") \
        == "Jul 2025"
    bday = [{"person_id": "p", "name": "Marie Evjen ", "age": 2, "date": "2026-06-01"}]
    assert suggest_name("event", datetime(2026, 6, 1, 12), datetime(2026, 6, 1, 18), [], bday, no) \
        == "Marie Evjens 2-årsdag"
    assert suggest_name("day_trip", datetime(2026, 6, 1), datetime(2026, 6, 1), [], [], no) \
        == "Dagstur · juni 2026"


def test_english_birthday_name_ignores_stray_spaces():
    bday = [{"person_id": "p", "name": "Marie Evjen ", "age": 2, "date": "2026-06-01"}]
    assert suggest_name("event", datetime(2026, 6, 1, 12), datetime(2026, 6, 1, 18), [], bday) \
        == "Marie Evjen's 2nd birthday"


def test_detection_uses_the_name_language():
    home = _home_life(datetime(2025, 1, 1), 120)
    trip = []
    for d in range(4):
        trip += _burst(datetime(2025, 6, 10 + d, 10), ROME, 6, "Rome", "Italy", 30)
    result = detect_trips(home + trip, {**NO_EVENTS, "name_language": "Norwegian"})
    assert result[0].suggested_name == "Rome · juni 2025"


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


# --- photos received in chat apps -------------------------------------------

from app.services.trip_detection import looks_shared, split_shared_by_faces

KID = {"id": "p-kid", "name": "Tuva"}
MUM = {"id": "p-mum", "name": "Torhild"}
GRANDPA = {"id": "p-grandpa", "name": "Oddvar"}


@pytest.mark.parametrize("name", [
    "IMG-20261003-WA0005.jpg", "VID-20261012-WA0015.mp4", "WhatsApp Image 2025-05-01 at 10.00.00.jpeg",
    "Snapchat-2131100017.mp4", "received_1258673152135433.jpeg", "signal-2025-07-18-20-46-56-274(1).jpg",
    "FB_IMG_1600000000000.jpg", "n756570656_5223480_4052.jpg", "photo_2024-05-01_12-00-00.jpg",
])
def test_chat_app_names_are_shared(name):
    assert looks_shared(name)


@pytest.mark.parametrize("name", [
    "20261003_143012.jpg", "IMG_0220.mp4", "IMG_20261121_160754.jpg", "DSC04067.jpg", "PXL_20250101_101010.jpg",
    "_1110112.JPG", "Screenshot_20260911_161234.jpg", None,
])
def test_camera_names_are_not_shared(name):
    assert not looks_shared(name)


def _away_day_trip(people=None):
    # A Bergen-like day trip ~130 km from home, own photos with GPS + faces.
    cabin = (61.10, 10.47)
    return [
        _a(datetime(2025, 10, 3, 14) + timedelta(minutes=5 * i), cabin, "Lillehammer", "Norway",
           people=people if people is not None else [KID, MUM])
        for i in range(30)
    ]


DAY_TRIPS = {**NO_EVENTS, "include_day_trips": True, "day_trip_min_assets": 25}


def test_shared_photos_are_offered_not_included():
    home = _home_life(datetime(2025, 1, 1), 120)
    own = _away_day_trip()
    # Grandparents' photos from elsewhere, received during the day trip.
    elsewhere = [_a(datetime(2025, 10, 3, 15, 0, i), is_shared=True, people=[GRANDPA]) for i in range(25)]
    result = detect_trips(home + own + elsewhere, DAY_TRIPS)
    assert len(result) == 1
    t = result[0]
    assert set(t.asset_ids) == {a.id for a in own}
    assert set(t.shared_asset_ids) == {a.id for a in elsewhere}
    assert t.face_matched_asset_ids == []
    assert all(s not in t.sample_asset_ids for s in t.shared_asset_ids)


def test_shared_photos_with_only_trip_people_are_added():
    home = _home_life(datetime(2025, 1, 1), 120)
    own = _away_day_trip()
    same_people = [_a(datetime(2025, 10, 3, 15, 0, i), is_shared=True, people=[KID]) for i in range(5)]
    mixed = [_a(datetime(2025, 10, 3, 15, 1, i), is_shared=True, people=[KID, GRANDPA]) for i in range(3)]
    no_faces = [_a(datetime(2025, 10, 3, 15, 2, i), is_shared=True) for i in range(4)]
    t = detect_trips(home + own + same_people + mixed + no_faces, DAY_TRIPS)[0]
    assert set(t.face_matched_asset_ids) == {a.id for a in same_people}
    assert {a.id for a in same_people} <= set(t.asset_ids)
    assert set(t.shared_asset_ids) == {a.id for a in mixed + no_faces}


def test_shared_photos_do_not_make_a_trip_big_enough():
    home = _home_life(datetime(2025, 1, 1), 120)
    own = _away_day_trip()[:10]  # below the day-trip minimum on its own
    same_people = [_a(datetime(2025, 10, 3, 15, 0, i), is_shared=True, people=[KID]) for i in range(30)]
    assert detect_trips(home + own + same_people, DAY_TRIPS) == []


def test_burst_of_received_photos_is_not_an_event():
    home = _home_life(datetime(2025, 1, 1), 120, per_day=1)
    forwarded = [_a(datetime(2025, 3, 1, 20, 0, i), is_shared=True) for i in range(40)]
    assert [t for t in detect_trips(home + forwarded) if t.kind == "event"] == []



def test_shared_name_with_gps_is_treated_as_own_photo():
    # Rare: the app kept the location, so the photo can place itself.
    home = _home_life(datetime(2025, 1, 1), 120)
    own = _away_day_trip()
    with_gps = _a(datetime(2025, 10, 3, 15), (61.10, 10.47), is_shared=True)
    t = detect_trips(home + own + [with_gps], DAY_TRIPS)[0]
    assert with_gps.id in t.asset_ids and with_gps.id not in t.shared_asset_ids
