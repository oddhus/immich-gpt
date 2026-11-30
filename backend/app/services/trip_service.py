"""
Trip persistence, AI naming and Immich write-back.

Detection itself lives in ``trip_detection`` (pure functions); this module
loads synced assets, stores the detected groups in the ``trips`` table,
asks the AI provider for a nicer name, and creates the Immich album when
the user applies a trip.
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import or_
from sqlalchemy.orm import Session

from ..models.app_setting import AppSetting
from ..models.asset import Asset
from ..models.audit_log import AuditLog
from ..models.trip import Trip
from .trip_detection import (
    DetectAsset,
    DetectionInfo,
    TripCandidate,
    _build_candidate,
    detect_trips,
    find_legs,
    device_key,
    is_norwegian,
    looks_shared,
    merge_settings,
)

logger = logging.getLogger(__name__)

TRIP_SETTINGS_KEY = "trip_settings"

# An "applying" claim older than this is assumed abandoned and can be retried.
APPLY_STALE_AFTER = timedelta(minutes=10)


class TripBusyError(Exception):
    """Another request is already creating this trip's album."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def get_trip_settings(db: Session, user_id: str) -> dict:
    row = db.query(AppSetting).filter(
        AppSetting.user_id == user_id, AppSetting.key == TRIP_SETTINGS_KEY
    ).first()
    stored: Optional[dict] = None
    if row and row.value:
        try:
            stored = json.loads(row.value)
        except (TypeError, ValueError):
            stored = None
    return merge_settings(stored)


def save_trip_settings(db: Session, user_id: str, values: dict) -> dict:
    merged = merge_settings({**get_trip_settings(db, user_id), **values})
    row = db.query(AppSetting).filter(
        AppSetting.user_id == user_id, AppSetting.key == TRIP_SETTINGS_KEY
    ).first()
    payload = json.dumps(merged)
    if row:
        row.value = payload
    else:
        db.add(AppSetting(id=str(uuid.uuid4()), user_id=user_id, key=TRIP_SETTINGS_KEY, value=payload))
    db.commit()
    return merged


# ---------------------------------------------------------------------------
# Asset loading
# ---------------------------------------------------------------------------

def _is_screenshot(asset: Asset) -> bool:
    name = (asset.original_filename or "").lower()
    return "screenshot" in name or name.startswith("screen shot") or "skjermbilde" in name


def _coords(asset: Asset):
    if asset.latitude is not None and asset.longitude is not None:
        return asset.latitude, asset.longitude
    # Rows synced before the latitude/longitude columns existed.
    exif = (asset.raw_metadata_json or {}).get("exifInfo") or {}
    lat, lon = exif.get("latitude"), exif.get("longitude")
    try:
        return (float(lat), float(lon)) if lat is not None and lon is not None else (None, None)
    except (TypeError, ValueError):
        return None, None


def to_detect_asset(asset: Asset, birthdays: Optional[Dict[str, str]] = None) -> Optional[DetectAsset]:
    taken = asset.local_date_time or asset.file_created_at
    if taken is None:
        return None
    if taken.tzinfo is not None:
        taken = taken.replace(tzinfo=None)
    lat, lon = _coords(asset)
    people = []
    for p in asset.people_json or []:
        p = dict(p)
        if birthdays and p.get("id") in birthdays:
            # Prefer the live Immich birth date (it may have been set after sync).
            p["birth_date"] = birthdays[p["id"]]
        people.append(p)
    return DetectAsset(
        id=asset.id,
        taken_at=taken,
        latitude=lat,
        longitude=lon,
        city=asset.city,
        country=asset.country,
        is_video=(asset.asset_type or "").upper() == "VIDEO",
        is_screenshot=_is_screenshot(asset),
        is_shared=looks_shared(asset.original_filename),
        people=people,
        device=device_key(asset.camera_make, asset.camera_model),
    )


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class TripService:
    def __init__(self, db: Session, user_id: str, immich_client=None):
        self.db = db
        self.user_id = user_id
        self.immich = immich_client

    # -- detection ---------------------------------------------------------

    def _live_birthdays(self) -> Dict[str, str]:
        """Birth dates from Immich, keyed by person id. Empty if unavailable."""
        if self.immich is None:
            return {}
        try:
            return {
                p["id"]: p["birthDate"]
                for p in self.immich.list_people(with_hidden=True)
                if p.get("id") and p.get("birthDate")
            }
        except Exception:
            logger.warning("Could not load people from Immich; using synced birth dates", exc_info=True)
            return {}

    def detect(self) -> Dict[str, Any]:
        settings = get_trip_settings(self.db, self.user_id)
        birthdays = self._live_birthdays()
        rows = (
            self.db.query(Asset)
            .filter(Asset.user_id == self.user_id, Asset.is_trashed == False)  # noqa: E712
            .all()
        )
        assets = [d for d in (to_detect_asset(a, birthdays) for a in rows) if d]
        info = DetectionInfo()
        candidates = detect_trips(assets, settings, info=info)

        existing = self.db.query(Trip).filter(Trip.user_id == self.user_id).all()
        # A merged album also owns the photos merged into it but not added yet.
        existing_sets = {
            t.id: set(t.asset_ids_json or []) | (set(t.pending_asset_ids_json or []) if t.merged else set())
            for t in existing
        }
        matched: set = set()
        pending_for: Dict[str, List[str]] = {}
        absorb: Dict[str, List[str]] = {}   # merged suggestions: photos found for them

        created = kept = skipped = albums_with_new = new_photos = ai_cleared = 0
        for cand in candidates:
            trip = self._best_match(cand, existing, existing_sets, matched)
            if trip is None:
                inside = self._decided_container(cand, existing, existing_sets)
                if inside is not None and inside.immich_album_id:
                    # Part of a group that already has an album (e.g. it was
                    # split): offer its new photos there instead of a duplicate.
                    pending_for.setdefault(inside.id, []).extend(cand.asset_ids)
                    skipped += 1
                elif inside is not None and inside.merged and inside.status != "rejected":
                    absorb.setdefault(inside.id, []).extend(cand.asset_ids)
                    skipped += 1
                elif inside is not None:
                    skipped += 1   # inside a rejected group: stays rejected
                elif (span := self._merged_span(cand, existing)) is not None:
                    # Found later, within the dates of a group the user merged.
                    if span.immich_album_id:
                        pending_for.setdefault(span.id, []).extend(cand.asset_ids)
                    else:
                        absorb.setdefault(span.id, []).extend(cand.asset_ids)
                    skipped += 1
                else:
                    self.db.add(self._to_row(cand))
                    created += 1
                continue
            matched.add(trip.id)
            if trip.status == "rejected":
                skipped += 1
            elif trip.immich_album_id:
                trip.shared_asset_ids_json = _merge_ids(trip.shared_asset_ids_json, cand.shared_asset_ids)
                offered = list(cand.asset_ids) + (list(trip.shared_asset_ids_json or []) if trip.include_shared else [])
                pending_for.setdefault(trip.id, []).extend(offered)
            elif trip.status == "applying":
                skipped += 1
            elif trip.merged:
                # Merged by the user: never split again, only grows.
                absorb.setdefault(trip.id, []).extend(cand.asset_ids)
                kept += 1
            else:
                # suggested / approved / failed without an album: refresh the
                # grouping but keep the user's name. The AI name is kept
                # unless the group changed enough to need a new one.
                if trip.ai_name and ai_name_outdated(trip, existing_sets[trip.id], cand):
                    trip.ai_name = trip.ai_description = trip.ai_is_trip = None
                    ai_cleared += 1
                self._refresh(trip, cand)
                kept += 1

        # Albums: offer every photo found for them that isn't in the album yet,
        # gathered across all the groups that point at them.
        for t in existing:
            if not t.immich_album_id or t.status == "rejected":
                continue
            if t.id in pending_for:
                in_album = set(t.asset_ids_json or [])
                # Photos the user merged in stay offered until they are added.
                kept_pending = list(t.pending_asset_ids_json or []) if t.merged else []
                extra = [aid for aid in dict.fromkeys(kept_pending + pending_for[t.id]) if aid not in in_album]
                t.pending_asset_ids_json = extra or None
                if extra:
                    albums_with_new += 1
                    new_photos += len(extra)
                elif t.id in matched:
                    skipped += 1

        # Merged suggestions take in any new photos found for them.
        if absorb:
            by_id = {a.id: a for a in assets}
            for t in existing:
                if t.id not in absorb:
                    continue
                new = [aid for aid in dict.fromkeys(absorb[t.id]) if aid not in existing_sets[t.id]]
                if new:
                    self._rebuild(
                        t, list(t.asset_ids_json or []) + new, away=t.kind != "event",
                        max_distance_km=t.max_distance_km, assets_by_id=by_id,
                    )

        # Suggestions that no longer match any group are dropped (never a
        # group the user merged by hand).
        for t in existing:
            if t.status == "suggested" and t.id not in matched and not t.merged:
                self.db.delete(t)
        self.db.commit()
        return {
            "scanned_assets": len(assets),
            "suggested": created,
            "kept_suggestions": kept,
            "ai_names_cleared": ai_cleared,
            "skipped_already_decided": skipped,
            "albums_with_new_photos": albums_with_new,
            "new_photos_for_albums": new_photos,
            "trips": sum(1 for c in candidates if c.kind == "trip"),
            "day_trips": sum(1 for c in candidates if c.kind == "day_trip"),
            "events": sum(1 for c in candidates if c.kind == "event"),
            "routine_skipped": info.dropped_routine,
            "home_periods": [
                {
                    "from": h.valid_from.isoformat() if h.valid_from else None,
                    "to": h.valid_to.isoformat() if h.valid_to else None,
                    "latitude": round(h.latitude, 4),
                    "longitude": round(h.longitude, 4),
                    "auto": h.auto,
                    "name": h.name if not h.auto else _place_name_near(rows, h.latitude, h.longitude),
                }
                for h in sorted(info.homes, key=lambda h: (h.valid_from or date.min))
            ],
        }

    @staticmethod
    def _best_match(
        cand: TripCandidate,
        existing: List[Trip],
        existing_sets: Dict[str, set],
        matched: set,
    ) -> Optional[Trip]:
        """The existing trip that is the same group as *cand*.

        Suggestions follow their group loosely (≥ half of the smaller group
        shared), so names survive a group growing or shrinking. Decided
        groups (rejected, or with an album) must make up at least half of
        *cand* too: a small rejected group inside a new, bigger holiday must
        not hide that holiday.
        """
        ids = set(cand.asset_ids)
        best, best_overlap = None, 0
        for t in existing:
            if t.id in matched:
                continue
            s = existing_sets[t.id]
            if not s:
                continue
            overlap = len(ids & s)
            decided = t.status == "rejected" or bool(t.immich_album_id) or bool(t.merged)
            need = 0.5 * (max(len(ids), len(s)) if decided else min(len(ids), len(s)))
            if overlap >= need and overlap > best_overlap:
                best, best_overlap = t, overlap
        return best

    @staticmethod
    def _decided_container(
        cand: TripCandidate, existing: List[Trip], existing_sets: Dict[str, set],
    ) -> Optional[Trip]:
        """A rejected, merged or album group that already holds most of *cand*'s photos."""
        ids = set(cand.asset_ids)
        for t in existing:
            if t.status != "rejected" and not t.immich_album_id and not t.merged:
                continue
            if ids and len(ids & existing_sets[t.id]) >= 0.7 * len(ids):
                return t
        return None

    @staticmethod
    def _merged_span(cand: TripCandidate, existing: List[Trip]) -> Optional[Trip]:
        """A group the user merged whose dates cover all of *cand*."""
        for t in existing:
            if (
                t.merged and t.status != "rejected" and t.start_at and t.end_at
                and t.start_at <= cand.start_at and cand.end_at <= t.end_at
            ):
                return t
        return None

    @staticmethod
    def _refresh(trip: Trip, cand: TripCandidate) -> None:
        trip.kind = cand.kind
        trip.start_at = cand.start_at
        trip.end_at = cand.end_at
        trip.asset_count = len(cand.asset_ids)
        trip.asset_ids_json = cand.asset_ids
        trip.sample_asset_ids_json = cand.sample_asset_ids
        trip.places_json = cand.places
        trip.people_json = cand.people
        trip.birthdays_json = cand.birthdays
        trip.max_distance_km = cand.max_distance_km
        trip.suggested_name = cand.suggested_name
        trip.shared_asset_ids_json = cand.shared_asset_ids or None
        trip.face_matched_asset_ids_json = cand.face_matched_asset_ids or None
        trip.legs_json = cand.legs or None

    # -- merging -----------------------------------------------------------

    def merge(self, source: Trip, target: Trip) -> Trip:
        """Join two groups into one, e.g. trip days the detector could not link.

        The group that already has an album is kept and the other's photos
        are offered to it (``Add new photos``); otherwise *target* is kept
        and rebuilt from both. The result is marked ``merged`` so detection
        never splits it again.
        """
        if source.id == target.id:
            raise ValueError("Pick another group to merge with")
        for t in (source, target):
            if t.status == "rejected":
                raise ValueError("Undo the rejection before merging")
            if t.status == "applying":
                raise ValueError("An album is being created for one of the groups; try again shortly")
        if source.immich_album_id and target.immich_album_id:
            raise ValueError("Both groups are already albums in Immich; delete one there first")

        keep, other = (source, target) if source.immich_album_id else (target, source)
        starts = [t.start_at for t in (keep, other) if t.start_at]
        ends = [t.end_at for t in (keep, other) if t.end_at]
        # Days too quiet to be a group of their own lie between the two: the
        # user says it is one stretch, so their photos belong to it too.
        between = self._loose_photos(min(starts), max(ends), exclude={keep.id, other.id}) if starts and ends else []
        other_ids = list(other.asset_ids_json or []) + list(other.pending_asset_ids_json or []) + between
        if keep.immich_album_id:
            in_album = set(keep.asset_ids_json or [])
            keep.pending_asset_ids_json = _merge_ids(
                keep.pending_asset_ids_json, [i for i in other_ids if i not in in_album],
            )
            keep.shared_asset_ids_json = _merge_ids(keep.shared_asset_ids_json, other.shared_asset_ids_json or [])
            keep.start_at = min(starts) if starts else None
            keep.end_at = max(ends) if ends else None
        else:
            distances = [d for d in (keep.max_distance_km, other.max_distance_km) if d is not None]
            keep.shared_asset_ids_json = _merge_ids(keep.shared_asset_ids_json, other.shared_asset_ids_json or [])
            self._rebuild(
                keep, list(keep.asset_ids_json or []) + other_ids,
                away=keep.kind != "event" or other.kind != "event",
                max_distance_km=max(distances) if distances else None,
            )
            # The group changed: the AI name no longer fits.
            keep.ai_name = keep.ai_description = keep.ai_is_trip = None
        keep.name = keep.name or other.name
        keep.merged = True
        self.db.delete(other)
        self.db.commit()
        return keep

    def _loose_photos(self, start: datetime, end: datetime, exclude: set) -> List[str]:
        """The user's own photos taken from *start* to *end* that no other group has."""
        claimed: set = set()
        for t in self.db.query(Trip).filter(Trip.user_id == self.user_id, Trip.id.notin_(list(exclude))):
            claimed.update(t.asset_ids_json or [])
            claimed.update(t.pending_asset_ids_json or [])
            claimed.update(t.shared_asset_ids_json or [])
        rows = self.db.query(Asset).filter(
            Asset.user_id == self.user_id,
            Asset.is_trashed == False,  # noqa: E712
            or_(
                Asset.local_date_time.between(start, end),
                (Asset.local_date_time.is_(None) & Asset.file_created_at.between(start, end)),
            ),
        )
        out = []
        for a in rows:
            d = to_detect_asset(a)
            if d is None or a.id in claimed or d.is_screenshot or d.is_shared:
                continue
            if start <= d.taken_at <= end:
                out.append(a.id)
        return out

    def _rebuild(
        self,
        trip: Trip,
        ids: Sequence[str],
        away: bool,
        max_distance_km: Optional[float],
        assets_by_id: Optional[Dict[str, DetectAsset]] = None,
    ) -> None:
        """Recompute a group's dates, kind, places and people from its photos."""
        settings = get_trip_settings(self.db, self.user_id)
        ids = list(dict.fromkeys(ids))
        shared_ids = list(trip.shared_asset_ids_json or [])
        if assets_by_id is None:
            birthdays = self._live_birthdays()
            rows = self.db.query(Asset).filter(
                Asset.user_id == self.user_id,
                Asset.id.in_(ids + shared_ids),
                Asset.is_trashed == False,  # noqa: E712
            )
            assets_by_id = {d.id: d for d in (to_detect_asset(a, birthdays) for a in rows) if d}
        members = sorted(
            (assets_by_id[i] for i in ids if i in assets_by_id), key=lambda a: (a.taken_at, a.id),
        )
        if not members:
            return
        shared = [assets_by_id[i] for i in shared_ids if i in assets_by_id]
        nights = (members[-1].taken_at.date() - members[0].taken_at.date()).days
        if nights >= int(settings["min_nights"]):
            kind = "trip"
        else:
            kind = "day_trip" if away else "event"
        known = next((p.get("city") for p in (trip.places_json or []) if p.get("known")), None)
        cand = _build_candidate(
            kind, members, settings,
            max_distance_km=max_distance_km,
            shared=shared,
            known_place=known,
            legs=find_legs([m for m in members if m.has_gps]) if kind == "trip" else [],
        )
        self._refresh(trip, cand)

    def _to_row(self, cand: TripCandidate) -> Trip:
        return Trip(
            id=str(uuid.uuid4()),
            user_id=self.user_id,
            kind=cand.kind,
            status="suggested",
            start_at=cand.start_at,
            end_at=cand.end_at,
            asset_count=len(cand.asset_ids),
            asset_ids_json=cand.asset_ids,
            shared_asset_ids_json=cand.shared_asset_ids or None,
            face_matched_asset_ids_json=cand.face_matched_asset_ids or None,
            include_shared=False,
            sample_asset_ids_json=cand.sample_asset_ids,
            places_json=cand.places,
            people_json=cand.people,
            birthdays_json=cand.birthdays,
            max_distance_km=cand.max_distance_km,
            suggested_name=cand.suggested_name,
            legs_json=cand.legs or None,
        )

    # -- AI naming ---------------------------------------------------------

    def suggest_name_with_ai(self, trip: Trip, provider, image_service=None, max_images: int = 6) -> Trip:
        settings = get_trip_settings(self.db, self.user_id)
        sample_ids = spread(trip.sample_asset_ids_json or [], max_images)
        assets_by_id = {
            a.id: a for a in self.db.query(Asset).filter(
                Asset.user_id == self.user_id,
                Asset.id.in_(sample_ids),
            )
        }
        images: List[str] = []
        image_people: List[List[str]] = []
        if image_service is not None:
            for aid in sample_ids:
                asset = assets_by_id.get(aid)
                if not asset:
                    continue
                try:
                    images.append(image_service.prepare_for_provider(asset.immich_id)["data_url"])
                except Exception:
                    logger.info("Skipping sample %s for trip naming", aid, exc_info=True)
                    continue
                image_people.append([
                    p["name"] for p in (asset.people_json or [])
                    if isinstance(p, dict) and p.get("name")
                ])

        messages = build_naming_messages(
            trip, images, str(settings.get("name_language") or "English"), image_people,
        )
        raw = provider.classify_routing(messages, None)
        name = str(raw.get("name") or "").strip()[:80]
        if not name:
            raise ValueError("AI returned no name")
        trip.ai_name = name
        trip.ai_description = (str(raw.get("description") or "").strip() or None)
        is_trip = raw.get("is_real_trip")
        trip.ai_is_trip = None if is_trip is None else ("yes" if is_trip else "no")
        self.db.commit()
        return trip

    # -- write-back --------------------------------------------------------

    def _claim_for_apply(self, trip: Trip) -> None:
        """Atomically mark the trip "applying" so two requests can't both create an album.

        A claim older than ``APPLY_STALE_AFTER`` is treated as abandoned
        (e.g. the server restarted mid-way) and may be taken over.
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        claimed = self.db.query(Trip).filter(
            Trip.id == trip.id,
            Trip.user_id == self.user_id,
            or_(
                Trip.status != "applying",
                Trip.updated_at.is_(None),
                Trip.updated_at < now - APPLY_STALE_AFTER,
            ),
        ).update({"status": "applying", "updated_at": now}, synchronize_session=False)
        self.db.commit()
        if not claimed:
            raise TripBusyError("This album is already being created")
        self.db.refresh(trip)

    def apply(self, trip: Trip) -> Trip:
        """Create the trip's Immich album, or add new photos to the existing one.

        Safe to retry: the album ID is saved the moment Immich returns it, so a
        retry after an interruption adds to that album instead of creating a
        second one.  Re-adding photos already in the album is harmless.
        """
        if self.immich is None:
            raise ValueError("Immich is not configured")
        adding_new_only = trip.status == "applied" and bool(trip.immich_album_id)
        if adding_new_only and not trip.pending_asset_ids_json:
            raise ValueError("This album has no new photos to add")
        wanted = (
            list(trip.pending_asset_ids_json or [])
            if adding_new_only
            else list(trip.asset_ids_json or [])
            + list(trip.pending_asset_ids_json or [])
            + (list(trip.shared_asset_ids_json or []) if trip.include_shared else [])
        )
        immich_ids = [
            a.immich_id for a in self.db.query(Asset).filter(
                Asset.user_id == self.user_id,
                Asset.id.in_(wanted),
                Asset.is_trashed == False,  # noqa: E712
            )
        ]
        if not immich_ids:
            raise ValueError("None of this trip's photos are in the library any more")

        self._claim_for_apply(trip)
        album_name = display_name(trip)
        try:
            remaining = immich_ids
            if not trip.immich_album_id:
                # An earlier attempt may have created the album even though
                # its reply never arrived (connection drop, restart).
                found = self._find_marked_album(trip)
                if found:
                    trip.immich_album_id = found
                    self.db.commit()
            if not trip.immich_album_id:
                first, remaining = immich_ids[:500], immich_ids[500:]
                album = self.immich.create_album(album_name, first, album_description(trip))
                album_id = album.get("id")
                if not album_id:
                    raise ValueError("Immich did not return an album id")
                trip.immich_album_id = album_id
                self.db.commit()  # persist before anything else can fail
            for chunk in _chunks(remaining, 500):
                self.immich.add_asset_to_album(trip.immich_album_id, chunk)

            all_ids = list(dict.fromkeys(
                list(trip.asset_ids_json or [])
                + list(trip.pending_asset_ids_json or [])
                + (list(trip.shared_asset_ids_json or []) if trip.include_shared else [])
            ))
            trip.asset_ids_json = all_ids
            trip.asset_count = len(all_ids)
            trip.pending_asset_ids_json = None
            trip.status = "applied"
            trip.error_message = None
            self._audit(trip, "success", {
                "album_name": album_name,
                "asset_count": len(immich_ids),
                "added_to_existing": adding_new_only,
            })
        except Exception as e:
            # Keep "applied" if the album exists and only the top-up failed.
            trip.status = "applied" if adding_new_only else "failed"
            trip.error_message = str(e)[:500]
            self._audit(trip, "failed", {"album_name": album_name}, error=trip.error_message)
        self.db.commit()
        return trip

    def _find_marked_album(self, trip: Trip) -> Optional[str]:
        """Id of an Immich album this app already created for *trip*, if any."""
        marker = album_marker(trip)
        try:
            albums = self.immich.list_albums()
        except Exception:
            # Without album.read we can't look; creating is still correct in
            # the normal case, so don't block on it.
            logger.warning("Could not list Immich albums to check for trip %s", trip.id, exc_info=True)
            return None
        for a in albums or []:
            if marker in (a.get("description") or ""):
                return a.get("id")
        return None

    def _audit(self, trip: Trip, status: str, details: dict, error: Optional[str] = None) -> None:
        self.db.add(AuditLog(
            id=str(uuid.uuid4()),
            user_id=self.user_id,
            asset_id=None,
            action="trip_album_writeback",
            status=status,
            details_json={"trip_id": trip.id, **details},
            error_message=error,
            source="trips",
            level="info" if status == "success" else "error",
        ))


def _merge_ids(old: Optional[List[str]], new: List[str]) -> Optional[List[str]]:
    merged = list(dict.fromkeys(list(old or []) + list(new or [])))
    return merged or None


def set_include_shared(trip: Trip, include: bool) -> None:
    """Opt shared (chat-app) photos in or out of a trip's album.

    For an album that already exists, opting in offers the shared photos as
    new photos to add.  Opting out never removes photos from Immich.
    """
    trip.include_shared = include
    if trip.status != "applied":
        return
    in_album = set(trip.asset_ids_json or [])
    pending = [a for a in (trip.pending_asset_ids_json or [])]
    shared = [a for a in (trip.shared_asset_ids_json or []) if a not in in_album]
    if include:
        pending = list(dict.fromkeys(pending + shared))
    else:
        pending = [a for a in pending if a not in set(shared)]
    trip.pending_asset_ids_json = pending or None


def _chunks(items: List[str], size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def album_marker(trip: Trip) -> str:
    """Tag written into the album description so a retry can find the album
    even if Immich's reply to "create album" was lost."""
    return f"[immich-gpt trip {trip.id}]"


def album_description(trip: Trip) -> str:
    text = (trip.ai_description or "").strip()
    return f"{text}\n\n{album_marker(trip)}" if text else album_marker(trip)


def display_name(trip: Trip) -> str:
    return trip.name or trip.ai_name or trip.suggested_name or "Trip"


# Groups this far from home are holidays: their photos can shift a lot
# between runs (late uploads, merged halves) and still be the same holiday.
FAR_FROM_HOME_KM = 100.0
# Near home, a group that kept less than this share of photos in common
# (overlap / union) is likely a different occasion, so the AI name is redone.
NEAR_HOME_MIN_SIMILARITY = 0.8


def _main_cities(places: Optional[List[dict]], n: int) -> List[str]:
    return [p["city"] for p in (places or []) if p.get("city")][:n]


def _main_countries(places: Optional[List[dict]], n: int) -> List[str]:
    return [p["country"] for p in (places or []) if p.get("country")][:n]


def ai_name_outdated(trip: Trip, old_ids: set, cand: TripCandidate) -> bool:
    """Whether a refreshed group has changed enough that its AI name may be wrong."""
    new_ids = set(cand.asset_ids)
    if trip.kind and trip.kind != cand.kind:
        return True   # e.g. an event became a trip
    far = cand.kind in ("trip", "day_trip") and (cand.max_distance_km or 0) >= FAR_FROM_HOME_KM
    if far:
        # Same holiday unless the main destination is no longer one of the main places.
        old_main = _main_cities(trip.places_json, 1)
        if old_main:
            return old_main[0] not in _main_cities(cand.places, 3)
        old_country = _main_countries(trip.places_json, 1)
        return bool(old_country) and old_country[0] not in _main_countries(cand.places, 3)
    union = old_ids | new_ids
    if not union:
        return False
    return len(old_ids & new_ids) / len(union) < NEAR_HOME_MIN_SIMILARITY


def spread(items: Sequence[str], n: int) -> List[str]:
    """n items evenly spread over the list (first and last included)."""
    items = list(items)
    if len(items) <= n:
        return items
    step = (len(items) - 1) / (n - 1)
    return [items[round(i * step)] for i in range(n)]


def _place_name_near(rows: Sequence[Asset], lat: float, lon: float, km: float = 3.0) -> Optional[str]:
    """The most common city name of synced photos near a point."""
    from .trip_detection import haversine_km
    names: Counter = Counter()
    for a in rows:
        if a.latitude is None or a.longitude is None or not a.city:
            continue
        if abs(a.latitude - lat) > 0.05 or abs(a.longitude - lon) > 0.1:
            continue
        if haversine_km(a.latitude, a.longitude, lat, lon) <= km:
            names[a.city] += 1
    return names.most_common(1)[0][0] if names else None


_SEASONS = {12: "winter", 1: "winter", 2: "winter", 3: "spring", 4: "spring", 5: "spring",
            6: "summer", 7: "summer", 8: "summer", 9: "autumn", 10: "autumn", 11: "autumn"}


def season_label(start: Optional[datetime], end: Optional[datetime]) -> str:
    """e.g. "autumn (November)" or "summer to autumn (August–September)"."""
    if start is None:
        return "unknown"
    end = end or start
    s, e = _SEASONS[start.month], _SEASONS[end.month]
    m1, m2 = start.strftime("%B"), end.strftime("%B")
    months = m1 if (start.year, start.month) == (end.year, end.month) else f"{m1}–{m2}"
    return f"{s} ({months})" if s == e else f"{s} to {e} ({months})"


def short_names(names: Sequence[str]) -> Dict[str, str]:
    """Map full names to first names, keeping the full name when two people share one."""
    firsts = Counter(n.split()[0] for n in names if n.split())
    return {
        n: (n.split()[0] if n.split() and firsts[n.split()[0]] == 1 else n)
        for n in names
    }


NAME_EXAMPLES_EN = "'Sauda, Easter 2024', 'Anna turns 5', 'Copenhagen, June 2023', 'Christmas in Levanger 2025', 'Ulriken hike, May 2024', 'Picnic in the park, June 2008', 'Baking at home, March 2021'"
NAME_EXAMPLES_NO = "'Sauda, påsken 2024', 'Anna 5 år', 'København, juni 2023', 'Jul i Levanger 2025', 'Tur til Ulriken, mai 2024', 'Piknik i parken, juni 2008', 'Baking hjemme, mars 2021'"


def build_naming_messages(
    trip: Trip,
    images: List[str],
    language: str,
    image_people: Optional[List[List[str]]] = None,
) -> List[Dict[str, Any]]:
    def fmt(dt: Optional[datetime]) -> str:
        return dt.strftime("%Y-%m-%d (%A)") if dt else "unknown"

    places = ", ".join(
        "/".join(x for x in (p.get("city"), p.get("country")) if x) + f" ({p.get('count')})"
        for p in (trip.places_json or []) if not p.get("known")
    ) or "unknown"
    known = next((p["city"] for p in (trip.places_json or []) if p.get("known")), None)
    extra = f"Known place: {known} (the family's cabin / second home)\n" if known else ""
    legs = getattr(trip, "legs_json", None) or []
    if legs:
        extra += "Route: " + " -> ".join(
            f"{l.get('place') or '?'} ({l.get('nights', 0)} night{'' if l.get('nights') == 1 else 's'})"
            for l in legs
        ) + "\n"

    people_rows = sorted(
        (p for p in (trip.people_json or []) if p.get("name")),
        key=lambda p: -(p.get("count") or 0),
    )
    all_names = [p["name"] for p in people_rows]
    for names in image_people or []:
        all_names.extend(n for n in names if n not in all_names)
    for b in trip.birthdays_json or []:
        if b.get("name") and b["name"] not in all_names:
            all_names.append(b["name"])
    short = short_names(all_names)

    total = trip.asset_count or 0
    people = ", ".join(
        f"{short[p['name']]} (in {p.get('count') or 0} of {total} photos)" for p in people_rows
    ) or "nobody recognised"
    main = ""
    if people_rows and total and (people_rows[0].get("count") or 0) >= total / 2:
        main = f"Appears most often: {short[people_rows[0]['name']]}\n"
    birthdays = "; ".join(
        f"{short.get(b['name'], b['name'])} turns {b['age']} on {b['date']}"
        for b in (trip.birthdays_json or [])
    ) or "none"
    kind = {
        "trip": "a trip away from home (overnight)",
        "day_trip": "a day trip away from home",
        "event": "an event at or near home (a burst of photos within a few hours)",
    }.get(trip.kind, trip.kind)
    if trip.kind == "event" and places == "unknown":
        # No GPS: "near home" is only a guess, so don't let the AI say "home".
        kind = ("an event (a burst of photos within a few hours); where is unknown (no GPS), "
                "so don't name a place, not even home")

    examples = NAME_EXAMPLES_NO if is_norwegian(language) else NAME_EXAMPLES_EN
    system = (
        "You name albums in a private family photo library. "
        "Given details about a group of photos and a few sample images, "
        "propose a plain, informative album name, the way a family labels its own albums: "
        "where, when, and the occasion if there is one. "
        "No adjectives, no feelings and no marketing language "
        "(not 'cosy', 'magical', 'wonderful', 'unforgettable', 'adventure', 'memories'). "
        f"Good names look like: {examples}. "
        "For an event at home, name what happened (the occasion or activity, e.g. a party, "
        "baking, a walk in the park, a hospital visit) plus the date; use just 'home' and a date "
        "only when nothing in the photos says what the occasion was. "
        "The description is one short factual sentence (two at most) about the whole group: "
        "where, who and the main activity (e.g. hiking, swimming, a birthday party). "
        "Summarise; do not describe individual pictures, and add no adjectives about mood or weather. "
        "Use simple everyday words. "
        "Use place names and occasions when they are clear; never invent facts. "
        "Place names (towns, countries, 'the cabin') come only from the details given, never "
        "from guessing what the pictures show; with no place given, name the activity or "
        "occasion instead. "
        "People are identified by face recognition, which is more reliable than guessing "
        "from how someone looks. Whoever appears most often is usually central, though not "
        "always the occasion (a parent can be in every photo of a child's party). Each "
        "sample image says who was recognised in it. Refer to people by the names given. "
        "Take the season and month from the dates given (Northern Hemisphere), never from "
        "how the pictures look: do not call November summer because the sun is out. "
        f"Write the name and description in {language}. "
        'Return ONLY JSON: {"name": string (max 60 characters), '
        '"description": string (1 short sentence, 2 at most), '
        '"is_real_trip": boolean (false if it looks like commuting, work or routine), '
        '"confidence": number 0-1}.'
    )
    text = (
        f"Group type: {kind}\n"
        f"From: {fmt(trip.start_at)}\nTo: {fmt(trip.end_at)}\n"
        f"Season: {season_label(trip.start_at, trip.end_at)}\n"
        f"Photos: {trip.asset_count}\n"
        f"Places (photo counts): {places}\n"
        f"{extra}"
        f"Max distance from home: {trip.max_distance_km or 'n/a'} km\n"
        f"People recognised: {people}\n"
        f"{main}"
        f"Birthdays during this period: {birthdays}\n"
        f"Current working name: {trip.suggested_name}\n"
        f"{len(images)} sample image(s) attached. Return JSON only."
    )
    content: List[Dict[str, Any]] = [{"type": "text", "text": text}]
    labels = image_people if image_people and len(image_people) == len(images) else None
    for i, url in enumerate(images):
        if labels is not None:
            who = ", ".join(short.get(n, n) for n in labels[i]) or "nobody recognised"
            content.append({"type": "text", "text": f"Image {i + 1}: {who}"})
        content.append({"type": "image_url", "image_url": {"url": url, "detail": "low"}})
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": content},
    ]
