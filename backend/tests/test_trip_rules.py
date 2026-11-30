"""Tests for the second round of grouping rules: homes over time, place
types, routine places, cameras travelling apart, moments, legs and more."""
from datetime import datetime, timedelta

from app.services.trip_detection import (
    DetectAsset,
    DEFAULT_TRIP_SETTINGS,
    count_moments,
    detect_home_timeline,
    detect_trips,
    find_birthdays,
    find_legs,
    plausible,
    resolve_homes,
    split_shared_by_faces,
    suggest_name,
)

OSLO = (59.91, 10.75)
BERGEN = (60.39, 5.32)
ROME = (41.90, 12.50)
MADRID = (40.42, -3.70)
LISBON = (38.72, -9.14)
CABIN = (61.10, 10.47)          # ~140 km from Oslo
OFFICE = (60.17, 10.25)         # ~30 km from Oslo

_ids = iter(range(10_000_000))


def _a(when, where=None, city=None, country=None, **kw):
    lat, lon = where if where else (None, None)
    return DetectAsset(id=f"r{next(_ids)}", taken_at=when, latitude=lat, longitude=lon,
                       city=city, country=country, **kw)


def _life(where, start, days, per_day=2, device=None, city="Home"):
    return [
        _a(start + timedelta(days=d, hours=9 + 5 * h), where, city, "Norway", device=device)
        for d in range(days) for h in range(per_day)
    ]


def _stay(where, start, nights, per_day=8, city="X", country="Y", device=None, step_min=40):
    out = []
    for d in range(nights + 1):
        for i in range(per_day):
            out.append(_a(start + timedelta(days=d, hours=9, minutes=i * step_min), where, city, country, device=device))
    return out


NO_EVENTS = {"detect_home_events": False}


def _away(home, *trips):
    """Everyday photos at home, minus the days spent on the given trips."""
    spans = [(min(a.taken_at for a in t) - timedelta(hours=12), max(a.taken_at for a in t) + timedelta(hours=12))
             for t in trips]
    return [a for a in home if not any(s <= a.taken_at <= e for s, e in spans)]


# -- homes over time ---------------------------------------------------------

def test_home_timeline_follows_a_move():
    old = _life(OSLO, datetime(2020, 1, 1), 730)       # 2020–2021 in Oslo
    new = _life(BERGEN, datetime(2022, 1, 1), 730)     # 2022–2023 in Bergen
    homes = detect_home_timeline(old + new, 50)
    assert len(homes) == 2
    assert abs(homes[0].latitude - OSLO[0]) < 0.05 and homes[0].valid_from is None
    assert abs(homes[1].latitude - BERGEN[0]) < 0.05 and homes[1].valid_to is None
    assert datetime(2021, 6, 1).date() <= homes[1].valid_from <= datetime(2022, 6, 1).date()


def test_everyday_life_at_a_former_home_is_not_a_trip_but_visiting_it_later_is():
    old = _life(OSLO, datetime(2020, 1, 1), 730)
    new = _life(BERGEN, datetime(2022, 1, 1), 730)
    visit = _stay(OSLO, datetime(2023, 5, 10), 3, city="Oslo", country="Norway")
    trips = detect_trips(old + _away(new, visit) + visit, NO_EVENTS)
    assert len(trips) == 1
    assert trips[0].start_at.year == 2023


def test_a_long_holiday_does_not_become_home():
    home = _life(OSLO, datetime(2020, 1, 1), 730)
    holiday = _stay(ROME, datetime(2020, 7, 1), 20, city="Rome", country="Italy")
    trips = detect_trips(_away(home, holiday) + holiday, NO_EVENTS)
    assert len(trips) == 1 and trips[0].places[0]["city"] == "Rome"


def test_home_radius_never_shrinks_the_away_distance():
    home = _life(OSLO, datetime(2025, 1, 1), 120)
    nearby = _stay((59.94, 10.80), datetime(2025, 3, 3), 2, city="Nearby")   # ~4 km away
    settings = {**NO_EVENTS, "away_distance_km": 10,
                "home_locations": [{"name": "Home", "latitude": OSLO[0], "longitude": OSLO[1], "radius_km": 2}]}
    assert detect_trips(home + nearby, settings) == []


def test_configured_home_with_dates_only_applies_then():
    home = _life(BERGEN, datetime(2025, 1, 1), 200)
    oslo_then = _life(OSLO, datetime(2023, 1, 1), 60)
    settings = {**NO_EVENTS, "auto_home": False, "home_locations": [
        {"name": "Bergen", "latitude": BERGEN[0], "longitude": BERGEN[1], "valid_from": "2024-06-01"},
        {"name": "Oslo flat", "latitude": OSLO[0], "longitude": OSLO[1], "valid_to": "2024-05-31"},
    ]}
    assert detect_trips(home + oslo_then, settings) == []
    later_visit = _stay(OSLO, datetime(2025, 3, 3), 2, city="Oslo", country="Norway")
    assert len(detect_trips(_away(home, later_visit) + oslo_then + later_visit, settings)) == 1


def test_a_weekday_only_place_does_not_become_home():
    home = _life(OSLO, datetime(2020, 1, 1), 730)
    school = []
    day = datetime(2020, 8, 17, 10)      # a Monday
    for week in range(40):
        for wd in range(5):
            school.append(_a(day + timedelta(weeks=week, days=wd), OFFICE, "Drammen", "Norway"))
    homes = detect_home_timeline(home + school, 10)
    assert all(abs(h.latitude - OSLO[0]) < 0.05 for h in homes)


def test_dated_homes_win_over_auto_detection_in_their_years():
    # Photos say Drammen on most days in 2020–21, but the user says they lived in Oslo.
    drammen = _life(OFFICE, datetime(2020, 1, 1), 730)
    bergen = _life(BERGEN, datetime(2022, 1, 1), 365)
    settings = {**DEFAULT_TRIP_SETTINGS, "home_locations": [
        {"name": "Oslo", "latitude": OSLO[0], "longitude": OSLO[1], "valid_to": "2021-12-31"},
    ]}
    homes = resolve_homes(drammen + bergen, settings)
    auto = [h for h in homes if h.auto]
    assert auto and all(h.valid_from and h.valid_from.year >= 2022 for h in auto)
    assert all(abs(h.latitude - BERGEN[0]) < 0.05 for h in auto)


# -- place types --------------------------------------------------------------

def test_cabin_visits_are_trips_named_after_the_cabin():
    home = _life(OSLO, datetime(2025, 1, 1), 200)
    weekend = _stay(CABIN, datetime(2025, 3, 7), 2, city="Lillehammer", country="Norway")
    settings = {**NO_EVENTS, "home_locations": [
        {"name": "Hytta", "latitude": CABIN[0], "longitude": CABIN[1], "kind": "cabin"},
    ]}
    t = detect_trips(_away(home, weekend) + weekend, settings)
    assert len(t) == 1
    assert t[0].known_place == "Hytta"
    assert t[0].suggested_name.startswith("Hytta · ")


def test_routine_place_is_never_a_trip():
    home = _life(OSLO, datetime(2025, 1, 1), 200)
    grandparents = _stay(CABIN, datetime(2025, 3, 7), 2, city="Lillehammer", country="Norway")
    settings = {**NO_EVENTS, "home_locations": [
        {"name": "Granny", "latitude": CABIN[0], "longitude": CABIN[1], "kind": "routine", "radius_km": 2},
    ]}
    assert detect_trips(home + grandparents, settings) == []


def test_weekday_visits_to_the_same_place_count_as_routine():
    home = _life(OSLO, datetime(2025, 1, 1), 200)
    office = []
    day = datetime(2025, 2, 3, 9)        # a Monday
    for week in range(6):
        for wd in (0, 2):                # Mondays and Wednesdays
            start = day + timedelta(weeks=week, days=wd)
            office += [_a(start + timedelta(minutes=10 * i), OFFICE, "Drammen", "Norway") for i in range(30)]
    home = _away(home, *[office[i:i + 30] for i in range(0, len(office), 30)])
    settings = {**NO_EVENTS, "include_day_trips": True, "day_trip_min_assets": 20, "away_distance_km": 10}
    assert detect_trips(home + office, settings) == []
    assert len(detect_trips(home + office, {**settings, "detect_routine_places": False})) == 12


def test_weekday_visits_joined_over_quiet_days_are_still_routine():
    home = _life(OSLO, datetime(2025, 1, 1), 200)
    office, weeks = [], []
    day = datetime(2025, 2, 3, 9)        # a Monday
    for week in range(6):
        for wd in (0, 2):                # Mondays and Wednesdays, nothing at home in between
            start = day + timedelta(weeks=week, days=wd)
            office += [_a(start + timedelta(minutes=10 * i), OFFICE, "Drammen", "Norway") for i in range(30)]
        weeks.append(office[-60:])
    home = _away(home, *weeks)
    settings = {**NO_EVENTS, "away_distance_km": 10}
    assert detect_trips(home + office, settings) == []
    assert len(detect_trips(home + office, {**settings, "detect_routine_places": False})) == 6


def test_a_camera_session_is_not_cut_at_the_trip_edge():
    home = _life(OSLO, datetime(2025, 1, 1), 60)
    shoot = [_a(datetime(2025, 1, 20, 3) + timedelta(minutes=30 * i), device="cam") for i in range(18)]
    tagged = _a(datetime(2025, 1, 20, 12, 15), ROME, "Rome", "Italy", device="cam")
    settings = {**NO_EVENTS, "include_day_trips": True, "day_trip_min_assets": 5}
    trips = detect_trips(_away(home, shoot) + shoot + [tagged], settings)
    assert len(trips) == 1
    assert len(trips[0].asset_ids) == 19


def test_a_workplace_visited_on_back_to_back_weekdays_is_routine():
    home = _life(OSLO, datetime(2025, 1, 1), 200)
    office, days = [], []
    day = datetime(2025, 1, 6, 9)        # a Monday
    for week in range(0, 16, 3):         # Mon+Tue every third week, Jan–Apr
        for wd in (0, 1):
            start = day + timedelta(weeks=week, days=wd)
            visit = [_a(start + timedelta(minutes=10 * i), OFFICE, "Drammen", "Norway") for i in range(30)]
            office += visit
            days.append(visit)
    settings = {**NO_EVENTS, "include_day_trips": True, "day_trip_min_assets": 20, "away_distance_km": 10}
    assert detect_trips(_away(home, *days) + office, settings) == []


def test_a_camera_without_gps_joins_the_hours_around_a_trip_day():
    home = _life(OSLO, datetime(2025, 1, 1), 60)
    phone = [_a(datetime(2025, 1, 20, 12) + timedelta(minutes=10 * i), ROME, "Rome", "Italy", device="phone")
             for i in range(10)]
    friend = [_a(datetime(2025, 1, 20, 8) + timedelta(minutes=20 * i), device="friend-cam") for i in range(30)]
    settings = {**NO_EVENTS, "include_day_trips": True, "day_trip_min_assets": 5}
    trips = detect_trips(_away(home, friend) + phone + friend, settings)
    assert len(trips) == 1
    assert len(trips[0].asset_ids) == 40


def _camera_days(start, days, per_day=10, device="g7"):
    return [_a(start + timedelta(days=d, hours=10, minutes=30 * i), device=device)
            for d in range(days) for i in range(per_day)]


def test_a_far_trip_shot_mostly_on_a_camera_without_gps_stays_one_trip():
    """Montenegro and Croatia: the phone came out on day 2 and day 12 only."""
    home = _life(BERGEN, datetime(2018, 5, 1), 90, device="phone")
    camera = _camera_days(datetime(2018, 6, 24), 14)
    phone = [_a(datetime(2018, 6, 25, 13), ROME, "Kotor", "Montenegro", device="phone"),
             _a(datetime(2018, 6, 25, 14), ROME, "Kotor", "Montenegro", device="phone"),
             _a(datetime(2018, 7, 5, 15), ROME, "Dubrovnik", "Croatia", device="phone")]
    trips = detect_trips(_away(home, camera) + camera + phone, NO_EVENTS)
    assert len(trips) == 1
    ids = set(trips[0].asset_ids)
    assert {a.id for a in camera} <= ids
    assert {a.id for a in phone} <= ids


def test_flying_from_one_holiday_straight_to_the_next_keeps_two_trips():
    home = _life(BERGEN, datetime(2018, 5, 1), 90, device="phone")
    camera = _camera_days(datetime(2018, 6, 24), 14)
    phone = [_a(datetime(2018, 6, 25, 13), LISBON, "Lisbon", "Portugal", device="phone"),
             _a(datetime(2018, 7, 5, 15), ROME, "Rome", "Italy", device="phone")]
    trips = detect_trips(_away(home, camera) + camera + phone, NO_EVENTS)
    assert not any({phone[0].id, phone[1].id} <= set(t.asset_ids) for t in trips)


def test_a_guest_camera_with_gps_on_other_days_joins_a_far_trip():
    home = _life(BERGEN, datetime(2018, 5, 1), 90, device="phone")
    trip = _stay(ROME, datetime(2018, 6, 25), 4, city="Rome", country="Italy", device="phone")
    guest_elsewhere = _a(datetime(2018, 1, 10, 12), BERGEN, "Bergen", "Norway", device="guest")
    guest = [_a(datetime(2018, 6, 27, 11, i), device="guest") for i in range(20)]
    trips = detect_trips(_away(home, trip) + trip + guest + [guest_elsewhere], NO_EVENTS)
    assert len(trips) == 1
    assert {a.id for a in guest} <= set(trips[0].asset_ids)


def test_far_trip_edges_take_photos_between_an_early_session_and_the_first_sighting():
    home = _life(BERGEN, datetime(2018, 5, 1), 90, device="phone")
    trip = _stay(ROME, datetime(2018, 6, 27), 3, city="Rome", country="Italy", device="phone")
    early = [_a(datetime(2018, 6, 27, 0, 30) + timedelta(hours=h), device="phone") for h in range(9)]
    guest_elsewhere = _a(datetime(2018, 1, 10, 12), BERGEN, "Bergen", "Norway", device="guest")
    guest = [_a(datetime(2018, 6, 27, 5, i), device="guest") for i in range(10)]
    trips = detect_trips(_away(home, early + trip) + trip + early + guest + [guest_elsewhere], NO_EVENTS)
    assert len(trips) == 1
    ids = set(trips[0].asset_ids)
    assert {a.id for a in early} <= ids
    assert {a.id for a in guest} <= ids


def test_far_sightings_with_a_day_at_home_between_stay_two_trips():
    home = _life(BERGEN, datetime(2018, 5, 1), 90, device="phone")
    camera = _camera_days(datetime(2018, 6, 24), 14)
    phone = [_a(datetime(2018, 6, 25, 13), ROME, "Rome", "Italy", device="phone"),
             _a(datetime(2018, 7, 5, 15), ROME, "Rome", "Italy", device="phone")]
    at_home = [_a(datetime(2018, 6, 30, 12), BERGEN, "Home", "Norway", device="phone")]
    trips = detect_trips(_away(home, camera) + camera + phone + at_home, NO_EVENTS)
    assert len(trips) != 1 or not {a.id for a in phone} <= set(trips[0].asset_ids)


def test_far_sightings_with_a_quiet_week_between_stay_apart():
    home = _life(BERGEN, datetime(2018, 5, 1), 90, device="phone")
    first = _camera_days(datetime(2018, 6, 24), 3)
    second = _camera_days(datetime(2018, 7, 4), 3)
    phone = [_a(datetime(2018, 6, 25, 13), ROME, "Rome", "Italy", device="phone"),
             _a(datetime(2018, 7, 5, 15), ROME, "Rome", "Italy", device="phone")]
    trips = detect_trips(_away(home, first + second) + first + second + phone,
                         {**NO_EVENTS, "include_day_trips": True, "day_trip_min_assets": 5})
    assert not any({phone[0].id, phone[1].id} <= set(t.asset_ids) for t in trips)


# -- several cameras -----------------------------------------------------------

def test_two_phones_on_different_trips_at_the_same_time_stay_apart():
    home = _life(OSLO, datetime(2025, 1, 1), 200)
    mine = _stay(ROME, datetime(2025, 4, 10), 3, city="Rome", country="Italy", device="s25")
    theirs = _stay(MADRID, datetime(2025, 4, 11), 3, city="Madrid", country="Spain", device="s22")
    trips = detect_trips(_away(home, mine, theirs) + mine + theirs, NO_EVENTS)
    assert sorted(t.places[0]["city"] for t in trips) == ["Madrid", "Rome"]


def test_photos_without_gps_from_the_phone_left_at_home_stay_out():
    home = _life(OSLO, datetime(2025, 1, 1), 200, device="s22")
    trip = _stay(ROME, datetime(2025, 4, 10), 3, city="Rome", country="Italy", device="s25")
    at_home_gps = _a(datetime(2025, 4, 11, 12), OSLO, device="s22")
    at_home_no_gps = [_a(datetime(2025, 4, 11, 12, 30 + i), device="s22") for i in range(5)]
    camera = [_a(datetime(2025, 4, 12, 15, i), device="dslr") for i in range(5)]   # a camera without GPS
    t = detect_trips(_away(home, trip) + trip + [at_home_gps] + at_home_no_gps + camera, NO_EVENTS)[0]
    ids = set(t.asset_ids)
    assert not {a.id for a in at_home_no_gps} & ids
    assert {a.id for a in camera} <= ids


def test_small_far_group_does_not_become_an_event_at_home():
    home = _life(OSLO, datetime(2025, 1, 1), 200)
    paris = [_a(datetime(2025, 4, 10, 10, 0, 0) + timedelta(minutes=i), (48.85, 2.35), "Paris", "France")
             for i in range(30)]
    events = {"detect_home_events": True, "event_min_assets": 20, "include_day_trips": True,
              "day_trip_min_assets": 100}
    assert [t for t in detect_trips(home + paris, events) if t.kind == "event"] == []


def test_quiet_days_in_the_same_place_do_not_split_a_trip():
    home = _life(OSLO, datetime(2025, 1, 1), 200)
    first = _stay(ROME, datetime(2025, 4, 1), 2, city="Rome", country="Italy")
    second = _stay(ROME, datetime(2025, 4, 8), 2, city="Rome", country="Italy")
    assert len(detect_trips(_away(home, first + second) + first + second, {**NO_EVENTS, "max_gap_days": 2})) == 1
    # A photo at home in between does split it.
    assert len(detect_trips(_away(home, first, second) + first + second, {**NO_EVENTS, "max_gap_days": 2})) == 2


# -- moments, legs, dates -----------------------------------------------------

def test_a_burst_counts_as_one_moment():
    t0 = datetime(2025, 5, 1, 12)
    burst = [_a(t0 + timedelta(seconds=i)) for i in range(25)]
    assert count_moments(burst) == 1
    assert count_moments(burst + [_a(t0 + timedelta(minutes=5))]) == 2


def test_event_minimum_counts_moments_not_files():
    home = _life(OSLO, datetime(2025, 1, 1), 120, per_day=1)
    burst = [_a(datetime(2025, 3, 1, 15, 0, i), OSLO) for i in range(40)]
    events = {"detect_home_events": True, "event_min_assets": 8}
    assert [t for t in detect_trips(home + burst, events) if t.kind == "event"] == []


def test_multi_city_trip_has_legs():
    home = _life(OSLO, datetime(2025, 1, 1), 200)
    madrid = _stay(MADRID, datetime(2025, 5, 1), 3, city="Madrid", country="Spain")
    lisbon = _stay(LISBON, datetime(2025, 5, 4, 20), 3, city="Lisbon", country="Portugal")
    t = detect_trips(_away(home, madrid + lisbon) + madrid + lisbon, NO_EVENTS)
    assert len(t) == 1
    assert [l["place"] for l in t[0].legs] == ["Madrid", "Lisbon"]
    assert find_legs(madrid) == []


def test_unset_clocks_and_import_batches_are_ignored():
    now = datetime(2026, 1, 1)
    ok = _a(datetime(2025, 5, 1, 12))
    unset = _a(datetime(1970, 1, 1))
    future = _a(datetime(2030, 1, 1))
    batch = [_a(datetime(2019, 3, 3, 3, 3, 3)) for _ in range(25)]
    assert plausible([ok, unset, future] + batch, now) == [ok]


# -- birthdays, holidays, chat photos ----------------------------------------

EMMA = {"id": "p-emma", "name": "Emma", "birth_date": "2018-06-12"}


def test_a_birthday_needs_the_person_in_several_moments():
    t0 = datetime(2025, 6, 12, 14)
    once = [_a(t0, people=[EMMA])] + [_a(t0 + timedelta(minutes=5 * i)) for i in range(1, 20)]
    assert find_birthdays(once, once[0].taken_at, once[-1].taken_at, 3) == []
    often = [_a(t0 + timedelta(minutes=5 * i), people=[EMMA]) for i in range(5)] + once[1:]
    assert find_birthdays(often, t0, often[-1].taken_at, 3)[0]["name"] == "Emma"


def test_christmas_wins_over_a_birthday_a_few_days_away():
    bday = [{"person_id": "p", "name": "Emma", "age": 7, "date": "2025-12-22"}]
    assert suggest_name("event", datetime(2025, 12, 24, 15), datetime(2025, 12, 24, 22), [], bday) == "Christmas 2025"
    same_day = [{"person_id": "p", "name": "Emma", "age": 7, "date": "2025-12-24"}]
    assert suggest_name("event", datetime(2025, 12, 24, 15), datetime(2025, 12, 24, 22), [], same_day) == "Emma's 7th birthday"


def test_chat_photo_needs_the_same_people_around_the_same_day():
    kid = {"id": "p-kid", "name": "Tuva"}
    own = [_a(datetime(2025, 7, 1, 12), ROME, people=[kid])] + [_a(datetime(2025, 7, d, 12), ROME) for d in range(2, 9)]
    same_day = _a(datetime(2025, 7, 1, 20), is_shared=True, people=[kid])
    week_later = _a(datetime(2025, 7, 8, 20), is_shared=True, people=[kid])
    matched, offered = split_shared_by_faces(own, [same_day, week_later])
    assert matched == [same_day] and offered == [week_later]


def test_a_family_place_far_away_is_not_routine_even_on_weekdays():
    home = _life(OSLO, datetime(2025, 1, 1), 200)
    visits = []
    day = datetime(2025, 2, 3, 9)        # Mondays, ~140 km away, overnight
    for week in range(0, 12, 2):
        visits.append(_stay(CABIN, day + timedelta(weeks=week), 1, per_day=10, city="Lillehammer", country="Norway"))
    flat = [a for v in visits for a in v]
    trips = detect_trips(_away(home, *visits) + flat, NO_EVENTS)
    assert len(trips) == 6
