"""API tests for /api/trips and /api/people."""
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from app.models.asset import Asset
from app.models.trip import Trip
from app.services.immich_client import ImmichError
from tests.conftest import TEST_USER_ID, TEST_ADMIN_ID

OSLO = (59.91, 10.75)
ROME = (41.90, 12.50)


def _asset(db, when, where=None, city=None, country=None, user_id=TEST_USER_ID, people=None, **kw):
    a = Asset(
        id=str(uuid.uuid4()),
        user_id=user_id,
        immich_id=f"im-{uuid.uuid4()}",
        original_filename=kw.pop("filename", "IMG.jpg"),
        local_date_time=when,
        asset_type="IMAGE",
        latitude=where[0] if where else None,
        longitude=where[1] if where else None,
        city=city,
        country=country,
        people_json=people,
        **kw,
    )
    db.add(a)
    return a


def _seed_library(db, user_id=TEST_USER_ID):
    for d in range(90):
        for h in (9, 13, 17):
            _asset(db, datetime(2025, 1, 1, h) + timedelta(days=d), OSLO, "Oslo", "Norway", user_id=user_id)
    trip = []
    for d in range(4):
        for i in range(8):
            trip.append(_asset(
                db, datetime(2025, 6, 10 + d, 10) + timedelta(minutes=30 * i),
                ROME, "Rome", "Italy", user_id=user_id,
            ))
    db.commit()
    return trip


def _no_immich():
    m = MagicMock()
    m.list_people.side_effect = ImmichError("not configured")
    return m


def test_detect_creates_trip(client, db):
    trip_assets = _seed_library(db)
    with patch("app.routers.trips._get_user_immich_client", return_value=_no_immich()):
        r = client.post("/api/trips/detect")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["trips"] == 1
    assert body["suggested"] == 1

    trips = client.get("/api/trips").json()
    assert len(trips) == 1
    t = trips[0]
    assert t["kind"] == "trip"
    assert t["status"] == "suggested"
    assert t["asset_count"] == len(trip_assets)
    assert t["display_name"] == "Rome · June 2025"
    assert 0 < len(t["sample_asset_ids"]) <= 8

    detail = client.get(f"/api/trips/{t['id']}").json()
    assert set(detail["asset_ids"]) == {a.id for a in trip_assets}


def test_detect_is_scoped_to_current_user(client, db):
    _seed_library(db, user_id=TEST_ADMIN_ID)
    with patch("app.routers.trips._get_user_immich_client", return_value=_no_immich()):
        r = client.post("/api/trips/detect")
    assert r.json()["suggested"] == 0
    assert client.get("/api/trips").json() == []


def test_redetect_keeps_rejected_and_does_not_resuggest(client, db):
    _seed_library(db)
    with patch("app.routers.trips._get_user_immich_client", return_value=_no_immich()):
        client.post("/api/trips/detect")
        tid = client.get("/api/trips").json()[0]["id"]
        assert client.patch(f"/api/trips/{tid}", json={"status": "rejected"}).status_code == 200
        r = client.post("/api/trips/detect").json()
    assert r["suggested"] == 0
    assert r["skipped_already_decided"] == 1
    trips = client.get("/api/trips").json()
    assert [t["status"] for t in trips] == ["rejected"]


def test_rename_trip(client, db):
    _seed_library(db)
    with patch("app.routers.trips._get_user_immich_client", return_value=_no_immich()):
        client.post("/api/trips/detect")
    tid = client.get("/api/trips").json()[0]["id"]
    r = client.patch(f"/api/trips/{tid}", json={"name": "Roma with the kids"})
    assert r.json()["display_name"] == "Roma with the kids"
    r = client.patch(f"/api/trips/{tid}", json={"name": ""})
    assert r.json()["display_name"] == "Rome · June 2025"


def test_apply_creates_album(client, db):
    trip_assets = _seed_library(db)
    with patch("app.routers.trips._get_user_immich_client", return_value=_no_immich()):
        client.post("/api/trips/detect")
    tid = client.get("/api/trips").json()[0]["id"]

    immich = MagicMock()
    immich.create_album.return_value = {"id": "album-123"}
    with patch("app.routers.trips._get_user_immich_client", return_value=immich):
        r = client.post(f"/api/trips/{tid}/apply")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "applied"
    assert r.json()["immich_album_id"] == "album-123"
    name, ids, _desc = immich.create_album.call_args.args
    assert name == "Rome · June 2025"
    assert set(ids) == {a.immich_id for a in trip_assets}


def test_apply_failure_is_recorded(client, db):
    _seed_library(db)
    with patch("app.routers.trips._get_user_immich_client", return_value=_no_immich()):
        client.post("/api/trips/detect")
    tid = client.get("/api/trips").json()[0]["id"]
    immich = MagicMock()
    immich.create_album.side_effect = ImmichError("boom", 500)
    with patch("app.routers.trips._get_user_immich_client", return_value=immich):
        r = client.post(f"/api/trips/{tid}/apply")
    assert r.json()["status"] == "failed"
    assert "boom" in r.json()["error_message"]


def test_rejected_trip_cannot_be_applied(client, db):
    _seed_library(db)
    with patch("app.routers.trips._get_user_immich_client", return_value=_no_immich()):
        client.post("/api/trips/detect")
    tid = client.get("/api/trips").json()[0]["id"]
    client.patch(f"/api/trips/{tid}", json={"status": "rejected"})
    with patch("app.routers.trips._get_user_immich_client", return_value=MagicMock()):
        assert client.post(f"/api/trips/{tid}/apply").status_code == 400


def test_ai_name_suggestion(client, db):
    _seed_library(db)
    with patch("app.routers.trips._get_user_immich_client", return_value=_no_immich()):
        client.post("/api/trips/detect")
    tid = client.get("/api/trips").json()[0]["id"]

    provider = MagicMock()
    provider.classify_routing.return_value = {
        "name": "Roman holiday", "description": "Four days in Rome.", "is_real_trip": True,
    }
    images = MagicMock()
    images.prepare_for_provider.return_value = {"data_url": "data:image/jpeg;base64,AAAA"}
    with patch("app.routers.trips._get_user_provider", return_value=provider), \
         patch("app.routers.trips._get_user_immich_client", return_value=MagicMock()), \
         patch("app.routers.trips._get_image_service", return_value=images):
        r = client.post(f"/api/trips/{tid}/suggest-name")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["ai_name"] == "Roman holiday"
    assert out["display_name"] == "Roman holiday"
    assert out["ai_is_trip"] == "yes"

    messages = provider.classify_routing.call_args.args[0]
    user_parts = messages[1]["content"]
    assert "Rome" in user_parts[0]["text"]
    assert sum(1 for p in user_parts if p["type"] == "image_url") == images.prepare_for_provider.call_count


def test_naming_prompt_says_who_is_in_most_photos_and_each_image():
    from app.services.trip_service import build_naming_messages

    trip = Trip(
        id="t", user_id=TEST_USER_ID, kind="event", status="suggested", asset_count=63,
        people_json=[
            {"id": "m", "name": "Maia", "count": 15},
            {"id": "a", "name": "Anna Huseby", "count": 63},
        ],
        birthdays_json=[], places_json=[],
    )
    messages = build_naming_messages(
        trip, ["data:a", "data:b"], "Norwegian", [["Anna Huseby"], ["Maia", "Anna Huseby"]],
    )
    parts = messages[1]["content"]
    text = parts[0]["text"]
    assert "Anna (in 63 of 63 photos), Maia (in 15 of 63 photos)" in text
    assert "Appears most often: Anna" in text
    assert "Huseby" not in text
    assert [p.get("text") for p in parts[1:] if p["type"] == "text"] == [
        "Image 1: Anna", "Image 2: Maia, Anna",
    ]
    assert [p["type"] for p in parts] == ["text", "text", "image_url", "text", "image_url"]


def _cand(kind, ids, km=None, cities=()):
    from app.services.trip_detection import TripCandidate
    return TripCandidate(
        kind=kind, start_at=datetime(2026, 11, 5), end_at=datetime(2026, 11, 8),
        asset_ids=list(ids), sample_asset_ids=[], people=[], birthdays=[],
        places=[{"city": c, "country": "Norway", "count": 1} for c in cities],
        max_distance_km=km, suggested_name="x",
    )


def test_far_holiday_keeps_its_ai_name_when_it_grows():
    from app.services.trip_service import ai_name_outdated
    old = Trip(places_json=[{"city": "Levanger", "count": 87}])
    old_ids = {f"a{i}" for i in range(87)}
    grown = _cand("trip", [f"a{i}" for i in range(351)], km=491, cities=["Levanger"])
    assert not ai_name_outdated(old, old_ids, grown)


def test_far_holiday_ai_name_is_redone_when_the_destination_changes():
    from app.services.trip_service import ai_name_outdated
    old = Trip(places_json=[{"city": "Rome", "count": 50}])
    cand = _cand("trip", [f"a{i}" for i in range(100)], km=2000, cities=["Florence", "Pisa", "Siena"])
    assert ai_name_outdated(old, {f"a{i}" for i in range(50)}, cand)


def test_near_home_event_ai_name_is_redone_after_a_big_change():
    from app.services.trip_service import ai_name_outdated
    old = Trip(places_json=[{"city": "Nesttun", "count": 41}])
    old_ids = {f"a{i}" for i in range(41)}
    assert ai_name_outdated(old, old_ids, _cand("event", [f"a{i}" for i in range(11, 41)]))   # 30/41
    assert not ai_name_outdated(old, old_ids, _cand("event", [f"a{i}" for i in range(3, 41)]))  # 38/41


def test_detect_clears_outdated_ai_names_but_never_the_users_name(client, db):
    _seed_library(db)
    with patch("app.routers.trips._get_user_immich_client", return_value=_no_immich()):
        client.post("/api/trips/detect")
        t = db.query(Trip).filter(Trip.user_id == TEST_USER_ID).first()
        ids = list(t.asset_ids_json)
        # Pretend the stored group used to be twice as big near home.
        t.asset_ids_json = ids + [f"gone-{i}" for i in range(len(ids))]
        t.max_distance_km = 5
        t.ai_name, t.name = "Old AI name", "My own name"
        db.commit()
        with patch("app.services.trip_service.FAR_FROM_HOME_KM", 1e9):
            out = client.post("/api/trips/detect").json()
    db.refresh(t)
    assert out["ai_names_cleared"] == 1
    assert t.ai_name is None and t.name == "My own name"


def test_naming_prompt_gives_the_season_from_the_dates():
    from app.services.trip_service import build_naming_messages, season_label

    assert season_label(datetime(2026, 11, 21, 10), datetime(2026, 11, 21, 15)) == "autumn (November)"
    assert season_label(datetime(2026, 8, 30), datetime(2026, 9, 2)) == "summer to autumn (August–September)"
    assert season_label(datetime(2026, 12, 28), datetime(2027, 1, 2)) == "winter (December–January)"
    trip = Trip(id="t", user_id=TEST_USER_ID, kind="event", status="suggested", asset_count=5,
                start_at=datetime(2026, 11, 21, 10), end_at=datetime(2026, 11, 21, 15))
    text = build_naming_messages(trip, [], "Norwegian")[1]["content"][0]["text"]
    assert "Season: autumn (November)" in text


def test_naming_prompt_keeps_full_names_when_first_names_clash():
    from app.services.trip_service import short_names

    assert short_names(["Anna Huseby", "Anna Berg", "Ola"]) == {
        "Anna Huseby": "Anna Huseby", "Anna Berg": "Anna Berg", "Ola": "Ola",
    }


def test_ai_name_without_provider_is_400(client, db):
    _seed_library(db)
    with patch("app.routers.trips._get_user_immich_client", return_value=_no_immich()):
        client.post("/api/trips/detect")
    tid = client.get("/api/trips").json()[0]["id"]
    with patch("app.routers.trips._get_user_provider", side_effect=ValueError("No AI provider configured.")):
        r = client.post(f"/api/trips/{tid}/suggest-name")
    assert r.status_code == 400


def test_settings_roundtrip(client):
    s = client.get("/api/trips/settings").json()
    assert s["away_distance_km"] == 50.0
    s["away_distance_km"] = 80
    s["home_locations"] = [{"name": "Cabin", "latitude": 61.1, "longitude": 10.47, "radius_km": 15}]
    r = client.put("/api/trips/settings", json=s)
    assert r.status_code == 200
    again = client.get("/api/trips/settings").json()
    assert again["away_distance_km"] == 80
    assert again["home_locations"][0]["name"] == "Cabin"


def test_settings_validation(client):
    s = client.get("/api/trips/settings").json()
    s["home_locations"] = [{"name": "Bad", "latitude": 200, "longitude": 0}]
    assert client.put("/api/trips/settings", json=s).status_code == 422


def test_trip_of_other_user_is_404(client, db):
    t = Trip(id="other", user_id=TEST_ADMIN_ID, kind="trip", status="suggested", asset_count=0)
    db.add(t)
    db.commit()
    assert client.get("/api/trips/other").status_code == 404
    assert client.patch("/api/trips/other", json={"name": "x"}).status_code == 404


def test_birthdays_from_immich_feed_event_names(client, db):
    emma_ref = {"id": "p-emma", "name": "Emma", "birth_date": None}
    for d in range(60):
        _asset(db, datetime(2025, 1, 1, 9) + timedelta(days=d), OSLO, "Oslo", "Norway")
    for i in range(30):
        _asset(db, datetime(2025, 3, 15, 14) + timedelta(minutes=3 * i), OSLO, "Oslo", "Norway", people=[emma_ref])
    db.commit()
    immich = MagicMock()
    immich.list_people.return_value = [{"id": "p-emma", "name": "Emma", "birthDate": "2019-03-15"}]
    with patch("app.routers.trips._get_user_immich_client", return_value=immich):
        client.post("/api/trips/detect")
    events = client.get("/api/trips", params={"kind": "event"}).json()
    assert len(events) == 1
    assert events[0]["display_name"] == "Emma's 6th birthday"
    assert events[0]["birthdays"][0]["age"] == 6


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------

def test_list_people_named_only_sorted(client):
    immich = MagicMock()
    immich.list_people.return_value = [
        {"id": "1", "name": "Ola", "birthDate": None},
        {"id": "2", "name": "", "birthDate": None},
        {"id": "3", "name": "Anna", "birthDate": "2010-05-01", "isFavorite": False},
        {"id": "4", "name": "Zoe", "birthDate": None, "isFavorite": True},
    ]
    with patch("app.routers.people._get_user_immich_client", return_value=immich):
        r = client.get("/api/people")
    assert r.status_code == 200
    names = [p["name"] for p in r.json()]
    assert names == ["Zoe", "Anna", "Ola"]
    anna = r.json()[1]
    assert anna["birth_date"] == "2010-05-01"
    assert isinstance(anna["age"], int)


def test_set_birth_date_updates_immich_and_local_assets(client, db):
    a = _asset(db, datetime(2025, 1, 1), people=[{"id": "p1", "name": "Ola", "birth_date": None}])
    other = _asset(db, datetime(2025, 1, 1), people=[{"id": "p2", "name": "Kari", "birth_date": None}])
    db.commit()
    immich = MagicMock()
    immich.update_person_birth_date.return_value = {"id": "p1", "name": "Ola", "birthDate": "2015-02-03"}
    with patch("app.routers.people._get_user_immich_client", return_value=immich):
        r = client.put("/api/people/p1/birth-date", json={"birth_date": "2015-02-03"})
    assert r.status_code == 200, r.text
    assert r.json()["birth_date"] == "2015-02-03"
    immich.update_person_birth_date.assert_called_once_with("p1", "2015-02-03")
    db.refresh(a)
    db.refresh(other)
    assert a.people_json[0]["birth_date"] == "2015-02-03"
    assert other.people_json[0]["birth_date"] is None


def test_clear_birth_date(client):
    immich = MagicMock()
    immich.update_person_birth_date.return_value = {"id": "p1", "name": "Ola", "birthDate": None}
    with patch("app.routers.people._get_user_immich_client", return_value=immich):
        r = client.put("/api/people/p1/birth-date", json={"birth_date": None})
    assert r.status_code == 200
    immich.update_person_birth_date.assert_called_once_with("p1", None)


def test_future_birth_date_rejected(client):
    with patch("app.routers.people._get_user_immich_client", return_value=MagicMock()):
        r = client.put("/api/people/p1/birth-date", json={"birth_date": "2999-01-01"})
    assert r.status_code == 400


def test_people_immich_error_is_502(client):
    immich = MagicMock()
    immich.list_people.side_effect = ImmichError("down")
    with patch("app.routers.people._get_user_immich_client", return_value=immich):
        assert client.get("/api/people").status_code == 502


# ---------------------------------------------------------------------------
# Review fixes: retry-safe album creation, kept names, late photos
# ---------------------------------------------------------------------------

def _detect(client, immich=None):
    with patch("app.routers.trips._get_user_immich_client", return_value=immich or _no_immich()):
        return client.post("/api/trips/detect").json()


def _big_trip(db, n=620):
    assets = [
        _asset(db, datetime(2025, 6, 10, 10) + timedelta(minutes=i), ROME, "Rome", "Italy")
        for i in range(n)
    ]
    t = Trip(
        id=str(uuid.uuid4()), user_id=TEST_USER_ID, kind="trip", status="suggested",
        start_at=assets[0].local_date_time, end_at=assets[-1].local_date_time,
        asset_count=n, asset_ids_json=[a.id for a in assets], suggested_name="Rome · June 2025",
    )
    db.add(t)
    db.commit()
    return t, assets


def test_album_id_is_saved_before_batches_and_retry_reuses_it(db):
    import pytest
    from app.services.trip_service import TripService

    trip, assets = _big_trip(db)
    immich = MagicMock()
    immich.create_album.return_value = {"id": "album-1"}
    # The process dies while adding the second batch.
    immich.add_asset_to_album.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        TripService(db, TEST_USER_ID, immich).apply(trip)

    db.rollback()
    db.refresh(trip)
    assert trip.immich_album_id == "album-1"
    assert trip.status == "applying"

    # A fresh claim is refused...
    from app.services.trip_service import TripBusyError
    with pytest.raises(TripBusyError):
        TripService(db, TEST_USER_ID, MagicMock()).apply(trip)

    # ...but a stale one may be retried, and it reuses the saved album.
    trip.updated_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    db.commit()
    retry = MagicMock()
    TripService(db, TEST_USER_ID, retry).apply(trip)
    retry.create_album.assert_not_called()
    added = [i for call in retry.add_asset_to_album.call_args_list for i in call.args[1]]
    assert call_album_ids(retry) == {"album-1"}
    assert set(added) == {a.immich_id for a in assets}
    assert trip.status == "applied"


def call_album_ids(mock):
    return {c.args[0] for c in mock.add_asset_to_album.call_args_list}


def test_apply_while_busy_is_409(client, db):
    trip, _ = _big_trip(db, n=5)
    trip.status = "applying"
    db.commit()
    with patch("app.routers.trips._get_user_immich_client", return_value=MagicMock()):
        r = client.post(f"/api/trips/{trip.id}/apply")
    assert r.status_code == 409


def test_redetect_keeps_names_and_ai_names(client, db):
    _seed_library(db)
    _detect(client)
    tid = client.get("/api/trips").json()[0]["id"]
    client.patch(f"/api/trips/{tid}", json={"name": "Roma with the kids"})
    t = db.query(Trip).filter(Trip.id == tid).first()
    t.ai_name, t.ai_description = "Roman holiday", "Four days in Rome."
    db.commit()

    r = _detect(client)
    assert r["suggested"] == 0
    assert r["kept_suggestions"] == 1
    trips = client.get("/api/trips").json()
    assert [x["id"] for x in trips] == [tid]
    assert trips[0]["display_name"] == "Roma with the kids"
    assert trips[0]["ai_name"] == "Roman holiday"


def test_redetect_drops_suggestions_that_disappeared(client, db):
    trip_assets = _seed_library(db)
    _detect(client)
    for a in trip_assets:
        a.is_trashed = True
    db.commit()
    _detect(client)
    assert client.get("/api/trips").json() == []


def test_late_photos_are_offered_to_existing_album(client, db):
    _seed_library(db)
    _detect(client)
    tid = client.get("/api/trips").json()[0]["id"]
    immich = MagicMock()
    immich.create_album.return_value = {"id": "album-9"}
    with patch("app.routers.trips._get_user_immich_client", return_value=immich):
        client.post(f"/api/trips/{tid}/apply")

    # Another camera is synced later: 12 photos without GPS during the trip.
    late = [_asset(db, datetime(2025, 6, 11, 11) + timedelta(minutes=i)) for i in range(12)]
    db.commit()
    r = _detect(client)
    assert r["albums_with_new_photos"] == 1
    assert r["new_photos_for_albums"] == 12
    t = client.get(f"/api/trips/{tid}").json()
    assert t["status"] == "applied"
    assert t["pending_asset_count"] == 12
    assert set(t["pending_asset_ids"]) == {a.id for a in late}

    top_up = MagicMock()
    with patch("app.routers.trips._get_user_immich_client", return_value=top_up):
        r = client.post(f"/api/trips/{tid}/apply")
    assert r.status_code == 200, r.text
    top_up.create_album.assert_not_called()
    added = top_up.add_asset_to_album.call_args.args
    assert added[0] == "album-9"
    assert set(added[1]) == {a.immich_id for a in late}
    out = r.json()
    assert out["pending_asset_count"] == 0
    assert out["asset_count"] == 32 + 12

    # Nothing new any more -> applying again is refused, detection offers nothing.
    with patch("app.routers.trips._get_user_immich_client", return_value=MagicMock()):
        assert client.post(f"/api/trips/{tid}/apply").status_code == 400
    assert _detect(client)["albums_with_new_photos"] == 0


# ---------------------------------------------------------------------------
# Review round 2: restarts and lost "create album" replies
# ---------------------------------------------------------------------------

def test_lost_create_reply_reuses_marked_album(db):
    import pytest
    from app.services.trip_service import TripService, album_marker

    trip, assets = _big_trip(db, n=20)
    immich = MagicMock()
    immich.list_albums.return_value = []
    # Immich creates the album, but the reply never arrives.
    immich.create_album.side_effect = ImmichError("Connection reset")
    TripService(db, TEST_USER_ID, immich).apply(trip)
    assert trip.status == "failed"
    desc = immich.create_album.call_args.args[2]
    assert album_marker(trip) in desc

    retry = MagicMock()
    retry.list_albums.return_value = [
        {"id": "other", "albumName": "Rome · June 2025", "description": "made by hand"},
        {"id": "album-lost", "albumName": "Rome · June 2025", "description": desc},
    ]
    TripService(db, TEST_USER_ID, retry).apply(trip)
    retry.create_album.assert_not_called()
    assert trip.immich_album_id == "album-lost"
    assert trip.status == "applied"
    added = [i for c in retry.add_asset_to_album.call_args_list for i in c.args[1]]
    assert set(added) == {a.immich_id for a in assets}


def test_album_description_keeps_ai_text_and_marker(db):
    from app.services.trip_service import album_description, album_marker
    trip, _ = _big_trip(db, n=3)
    trip.ai_description = "Four days in Rome."
    assert album_description(trip).startswith("Four days in Rome.")
    assert album_description(trip).endswith(album_marker(trip))


def test_create_proceeds_when_albums_cannot_be_listed(db):
    from app.services.trip_service import TripService
    trip, _ = _big_trip(db, n=3)
    immich = MagicMock()
    immich.list_albums.side_effect = ImmichError("missing album.read", 403)
    immich.create_album.return_value = {"id": "new"}
    TripService(db, TEST_USER_ID, immich).apply(trip)
    assert trip.status == "applied" and trip.immich_album_id == "new"


def test_startup_marks_interrupted_jobs_and_albums_failed(db):
    from app.models.job_run import JobRun
    from app.services.startup_recovery import recover_interrupted_work

    def job(status):
        j = JobRun(id=str(uuid.uuid4()), user_id=TEST_USER_ID, job_type="asset_sync", status=status, log_lines_json=[])
        db.add(j)
        return j

    running, queued, paused, done = job("syncing_assets"), job("queued"), job("paused"), job("completed")
    trip, _ = _big_trip(db, n=3)
    trip.status = "applying"
    db.commit()

    result = recover_interrupted_work(db, redis_enabled=False)
    assert result == {"jobs": 2, "trips": 1}
    assert running.status == queued.status == "failed"
    assert "restart" in running.message
    assert running.log_lines_json[-1].endswith(running.message)
    assert paused.status == "paused" and done.status == "completed"
    assert trip.status == "failed" and "restart" in trip.error_message


def test_startup_leaves_jobs_alone_with_redis(db):
    from app.models.job_run import JobRun
    from app.services.startup_recovery import recover_interrupted_work
    j = JobRun(id="j1", user_id=TEST_USER_ID, job_type="asset_sync", status="queued", log_lines_json=[])
    db.add(j)
    db.commit()
    assert recover_interrupted_work(db, redis_enabled=True)["jobs"] == 0
    assert j.status == "queued"


# ---------------------------------------------------------------------------
# Shared (chat-app) photos
# ---------------------------------------------------------------------------

def _seed_with_whatsapp(db):
    trip_assets = _seed_library(db)
    wa = [
        _asset(db, datetime(2025, 6, 11, 12) + timedelta(minutes=i), filename=f"IMG-20250611-WA{i:04d}.jpg",
               people=[{"id": "p-grandpa", "name": "Oddvar", "birth_date": None}])
        for i in range(6)
    ]
    db.commit()
    return trip_assets, wa


def test_whatsapp_photos_are_offered_and_can_be_included(client, db):
    trip_assets, wa = _seed_with_whatsapp(db)
    _detect(client)
    t = client.get("/api/trips").json()[0]
    assert t["asset_count"] == len(trip_assets)
    assert t["shared_asset_count"] == 6 and t["include_shared"] is False
    assert set(t["shared_sample_ids"]) == {a.id for a in wa}

    # Left out by default...
    immich = MagicMock()
    immich.list_albums.return_value = []
    immich.create_album.return_value = {"id": "al"}
    with patch("app.routers.trips._get_user_immich_client", return_value=immich):
        client.post(f"/api/trips/{t['id']}/apply")
    sent = set(immich.create_album.call_args.args[1])
    assert sent == {a.immich_id for a in trip_assets}

    # ...and opting in afterwards offers them as new photos for the album.
    r = client.patch(f"/api/trips/{t['id']}", json={"include_shared": True}).json()
    assert r["include_shared"] is True and r["pending_asset_count"] == 6
    top_up = MagicMock()
    with patch("app.routers.trips._get_user_immich_client", return_value=top_up):
        client.post(f"/api/trips/{t['id']}/apply")
    assert set(top_up.add_asset_to_album.call_args.args[1]) == {a.immich_id for a in wa}

    # Opting out again doesn't remove anything, and re-detection keeps the choice.
    _detect(client)
    assert client.get(f"/api/trips/{t['id']}").json()["include_shared"] is True


def test_included_shared_photos_go_into_new_album(client, db):
    trip_assets, wa = _seed_with_whatsapp(db)
    _detect(client)
    tid = client.get("/api/trips").json()[0]["id"]
    client.patch(f"/api/trips/{tid}", json={"include_shared": True})
    immich = MagicMock()
    immich.list_albums.return_value = []
    immich.create_album.return_value = {"id": "al"}
    with patch("app.routers.trips._get_user_immich_client", return_value=immich):
        r = client.post(f"/api/trips/{tid}/apply").json()
    assert set(immich.create_album.call_args.args[1]) == {a.immich_id for a in trip_assets + wa}
    assert r["asset_count"] == len(trip_assets) + len(wa)


def test_face_matched_whatsapp_photos_are_added(client, db):
    kid = {"id": "p-kid", "name": "Tuva", "birth_date": None}
    for d in range(90):
        _asset(db, datetime(2025, 1, 1, 9) + timedelta(days=d), OSLO, "Oslo", "Norway")
    own = [
        _asset(db, datetime(2025, 6, 10 + d, 10) + timedelta(minutes=30 * i), ROME, "Rome", "Italy", people=[kid])
        for d in range(4) for i in range(8)
    ]
    wa = [_asset(db, datetime(2025, 6, 11, 12, i), filename=f"IMG-20250611-WA{i:04d}.jpg", people=[kid]) for i in range(4)]
    db.commit()
    _detect(client)
    t = client.get("/api/trips").json()[0]
    assert t["face_matched_count"] == 4
    assert t["shared_asset_count"] == 0
    assert t["asset_count"] == len(own) + 4


def test_small_rejected_group_does_not_hide_a_new_big_holiday():
    from app.services.trip_service import TripService
    rejected = Trip(id="r", user_id=TEST_USER_ID, kind="trip", status="rejected", asset_ids_json=[f"a{i}" for i in range(10)])
    sets = {"r": set(rejected.asset_ids_json)}
    big = _cand("trip", [f"a{i}" for i in range(500)], km=2000)
    assert TripService._best_match(big, [rejected], sets, set()) is None
    assert TripService._decided_container(big, [rejected], sets) is None
    small = _cand("trip", [f"a{i}" for i in range(9)], km=2000)
    assert TripService._best_match(small, [rejected], sets, set()) is rejected


def test_suggestion_still_follows_its_group_when_it_grows():
    from app.services.trip_service import TripService
    sugg = Trip(id="s", user_id=TEST_USER_ID, kind="trip", status="suggested", asset_ids_json=[f"a{i}" for i in range(87)])
    grown = _cand("trip", [f"a{i}" for i in range(351)], km=491)
    assert TripService._best_match(grown, [sugg], {"s": set(sugg.asset_ids_json)}, set()) is sugg


def test_ai_samples_cover_the_whole_trip():
    from app.services.trip_service import spread
    assert spread(list("abcdefgh"), 6) == ["a", "b", "d", "e", "g", "h"]
    assert spread(list("abc"), 6) == ["a", "b", "c"]


def test_naming_prompt_mentions_route_and_cabin():
    from app.services.trip_service import build_naming_messages
    trip = Trip(id="t", user_id=TEST_USER_ID, kind="trip", status="suggested", asset_count=50,
                start_at=datetime(2025, 5, 1), end_at=datetime(2025, 5, 8),
                places_json=[{"city": "Hytta", "country": None, "count": None, "known": True},
                             {"city": "Madrid", "country": "Spain", "count": 30}],
                legs_json=[{"place": "Madrid", "nights": 3}, {"place": "Lisbon", "nights": 1}])
    text = build_naming_messages(trip, [], "English")[1]["content"][0]["text"]
    assert "Known place: Hytta" in text
    assert "Route: Madrid (3 nights) -> Lisbon (1 night)" in text
    assert "None)" not in text


def test_settings_accept_place_types_and_dates(client):
    s = client.get("/api/trips/settings").json()
    s["home_locations"] = [
        {"name": "Old flat", "latitude": 60.39, "longitude": 5.32, "kind": "home", "valid_to": "2022-06-30"},
        {"name": "Hytta", "latitude": 61.1, "longitude": 10.47, "kind": "cabin"},
    ]
    assert client.put("/api/trips/settings", json=s).status_code == 200
    again = client.get("/api/trips/settings").json()
    assert again["home_locations"][0]["valid_to"] == "2022-06-30"
    assert again["home_locations"][1]["kind"] == "cabin"
    assert again["detect_routine_places"] is True


# ---------------------------------------------------------------------------
# Merging groups by hand
# ---------------------------------------------------------------------------

def _two_day_events(db):
    """Two days of photos without GPS (a trip the detector cannot see)."""
    day1 = [_asset(db, datetime(2025, 4, 20, 11) + timedelta(minutes=5 * i)) for i in range(30)]
    day2 = [_asset(db, datetime(2025, 4, 21, 11) + timedelta(minutes=5 * i)) for i in range(30)]
    db.commit()
    return day1, day2


def _by_start(client, prefix):
    return [t for t in client.get("/api/trips").json() if (t["start_at"] or "").startswith(prefix)]


def test_list_says_which_group_comes_before(client, db):
    _seed_library(db)
    _two_day_events(db)
    _detect(client)
    [day2] = _by_start(client, "2025-04-21")
    [day1] = _by_start(client, "2025-04-20")
    assert day2["merge_into"]["id"] == day1["id"]
    assert day2["merge_into"]["has_album"] is False


def test_merge_two_events_into_one_trip_that_survives_redetection(client, db):
    _seed_library(db)
    day1, day2 = _two_day_events(db)
    _detect(client)
    [e1] = _by_start(client, "2025-04-20")
    [e2] = _by_start(client, "2025-04-21")
    client.patch(f"/api/trips/{e2['id']}", json={"name": "Lisboa"})

    with patch("app.routers.trips._get_user_immich_client", return_value=_no_immich()):
        r = client.post(f"/api/trips/{e2['id']}/merge", json={"into_id": e1["id"]})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["id"] == e1["id"]
    assert out["kind"] == "trip"
    assert out["asset_count"] == 60
    assert out["merged"] is True
    assert out["name"] == "Lisboa"
    assert client.get(f"/api/trips/{e2['id']}").status_code == 404

    # Detection would split them again; the merged group stays whole.
    _detect(client)
    april = _by_start(client, "2025-04-2")
    assert len(april) == 1
    detail = client.get(f"/api/trips/{april[0]['id']}").json()
    assert set(detail["asset_ids"]) == {a.id for a in day1 + day2}

    # Photos synced later, within its dates, join it instead of a new group.
    late = [_asset(db, datetime(2025, 4, 20, 18) + timedelta(minutes=5 * i)) for i in range(30)]
    db.commit()
    _detect(client)
    april = _by_start(client, "2025-04-2")
    assert len(april) == 1
    assert april[0]["asset_count"] == 90
    assert {a.id for a in late} <= set(client.get(f"/api/trips/{april[0]['id']}").json()["asset_ids"])


def test_merge_into_an_album_offers_the_photos_and_keeps_offering_them(client, db):
    _seed_library(db)
    _two_day_events(db)
    _detect(client)
    [e1] = _by_start(client, "2025-04-20")
    [e2] = _by_start(client, "2025-04-21")
    immich = MagicMock()
    immich.create_album.return_value = {"id": "album-1"}
    with patch("app.routers.trips._get_user_immich_client", return_value=immich):
        client.post(f"/api/trips/{e1['id']}/apply")

    with patch("app.routers.trips._get_user_immich_client", return_value=_no_immich()):
        r = client.post(f"/api/trips/{e1['id']}/merge", json={"into_id": e2["id"]})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["id"] == e1["id"]          # the album is kept, whichever way round
    assert out["pending_asset_count"] == 30
    assert out["end_at"].startswith("2025-04-21")

    _detect(client)
    t = client.get(f"/api/trips/{e1['id']}").json()
    assert t["pending_asset_count"] == 30
    assert _by_start(client, "2025-04-21") == []


def test_merge_is_refused_for_two_albums_and_for_rejected_groups(client, db):
    _seed_library(db)
    _two_day_events(db)
    _detect(client)
    [e1] = _by_start(client, "2025-04-20")
    [e2] = _by_start(client, "2025-04-21")
    client.patch(f"/api/trips/{e1['id']}", json={"status": "rejected"})
    r = client.post(f"/api/trips/{e2['id']}/merge", json={"into_id": e1["id"]})
    assert r.status_code == 400

    client.patch(f"/api/trips/{e1['id']}", json={"status": "suggested"})
    immich = MagicMock()
    immich.create_album.side_effect = [{"id": "a1"}, {"id": "a2"}]
    with patch("app.routers.trips._get_user_immich_client", return_value=immich):
        client.post(f"/api/trips/{e1['id']}/apply")
        client.post(f"/api/trips/{e2['id']}/apply")
    r = client.post(f"/api/trips/{e2['id']}/merge", json={"into_id": e1["id"]})
    assert r.status_code == 400
    assert "Both groups" in r.json()["detail"]
    assert client.post(f"/api/trips/{e2['id']}/merge", json={"into_id": e2["id"]}).status_code == 400


def test_merge_takes_in_quiet_photos_between_the_two_groups(client, db):
    _seed_library(db)
    day1, day2 = _two_day_events(db)
    quiet = [_asset(db, datetime(2025, 4, 20, 20) + timedelta(minutes=10 * i)) for i in range(5)]
    chat = _asset(db, datetime(2025, 4, 20, 21), filename="IMG-20250420-WA0001.jpg")
    db.commit()
    _detect(client)
    [e1] = _by_start(client, "2025-04-20")
    [e2] = _by_start(client, "2025-04-21")
    with patch("app.routers.trips._get_user_immich_client", return_value=_no_immich()):
        out = client.post(f"/api/trips/{e2['id']}/merge", json={"into_id": e1["id"]}).json()
    ids = set(client.get(f"/api/trips/{out['id']}").json()["asset_ids"])
    assert {a.id for a in day1 + day2 + quiet} <= ids
    assert chat.id not in ids
