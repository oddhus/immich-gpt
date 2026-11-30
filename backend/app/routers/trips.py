"""
Trips & events: detect groups of photos from time + GPS, name them with
AI, and turn approved ones into Immich albums.
"""
from datetime import date, datetime
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..database import get_db
from ..dependencies import require_active_user
from ..models.trip import Trip
from ..services.immich_client import ImmichClient, ImmichError
from ..services.trip_service import (
    TripBusyError,
    TripService,
    display_name,
    get_trip_settings,
    save_trip_settings,
    set_include_shared,
)

router = APIRouter(prefix="/api/trips", tags=["trips"])


# ---------------------------------------------------------------------------
# Indirection points (patched in tests)
# ---------------------------------------------------------------------------

def _get_user_immich_client(db: Session, user_id: str) -> ImmichClient:
    from ..workers.tasks import _get_user_immich_client as resolve
    return resolve(db, user_id)


def _get_user_provider(db: Session, user_id: str):
    from ..workers.tasks import get_user_provider
    return get_user_provider(db, user_id)


def _get_image_service(immich: ImmichClient):
    from ..services.image_preparation import ImagePreparationService
    return ImagePreparationService(immich)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class HomeLocation(BaseModel):
    name: str = "Home"
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    radius_km: Optional[float] = Field(default=None, gt=0, le=1000)
    # "home": lived here (optionally only from/to); "cabin": trips there are
    # still trips, named after the place; "routine": never a trip on its own.
    kind: Literal["home", "cabin", "routine"] = "home"
    valid_from: Optional[date] = None
    valid_to: Optional[date] = None


class TripSettings(BaseModel):
    home_locations: List[HomeLocation] = []
    auto_home: bool = True
    away_distance_km: float = Field(default=50.0, gt=0, le=5000)
    max_gap_days: float = Field(default=2.0, ge=0, le=30)
    min_assets: int = Field(default=15, ge=1)
    min_nights: int = Field(default=1, ge=1)
    include_day_trips: bool = False
    day_trip_min_assets: int = Field(default=25, ge=1)
    detect_home_events: bool = True
    event_gap_hours: float = Field(default=3.0, gt=0, le=72)
    event_min_assets: int = Field(default=25, ge=1)
    birthday_window_days: int = Field(default=3, ge=0, le=31)
    name_language: str = Field(default="English", max_length=40)
    detect_routine_places: bool = True


class TripOut(BaseModel):
    id: str
    kind: str
    status: str
    start_at: Optional[datetime]
    end_at: Optional[datetime]
    asset_count: int
    pending_asset_count: int
    shared_asset_count: int
    face_matched_count: int
    shared_sample_ids: List[str]
    include_shared: bool
    sample_asset_ids: List[str]
    places: list
    people: list
    birthdays: list
    max_distance_km: Optional[float]
    legs: list = []
    suggested_name: Optional[str]
    ai_name: Optional[str]
    ai_description: Optional[str]
    ai_is_trip: Optional[str]
    name: Optional[str]
    display_name: str
    immich_album_id: Optional[str]
    error_message: Optional[str]
    merged: bool = False
    # The group just before this one in time (lists only): what "Merge with
    # previous" joins it with. {"id", "name", "start_at", "has_album"}
    merge_into: Optional[dict] = None


class TripMerge(BaseModel):
    into_id: str


class TripDetailOut(TripOut):
    asset_ids: List[str]
    pending_asset_ids: List[str]
    shared_asset_ids: List[str]


class TripUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=120)
    status: Optional[Literal["suggested", "approved", "rejected"]] = None
    include_shared: Optional[bool] = None


def _out(t: Trip, detail: bool = False):
    data = dict(
        id=t.id,
        kind=t.kind,
        status=t.status,
        start_at=t.start_at,
        end_at=t.end_at,
        asset_count=t.asset_count or 0,
        pending_asset_count=len(t.pending_asset_ids_json or []),
        shared_asset_count=len(t.shared_asset_ids_json or []),
        face_matched_count=len(t.face_matched_asset_ids_json or []),
        shared_sample_ids=(t.shared_asset_ids_json or [])[:12],
        include_shared=bool(t.include_shared),
        sample_asset_ids=t.sample_asset_ids_json or [],
        places=t.places_json or [],
        people=t.people_json or [],
        birthdays=t.birthdays_json or [],
        legs=t.legs_json or [],
        max_distance_km=t.max_distance_km,
        suggested_name=t.suggested_name,
        ai_name=t.ai_name,
        ai_description=t.ai_description,
        ai_is_trip=t.ai_is_trip,
        name=t.name,
        display_name=display_name(t),
        immich_album_id=t.immich_album_id,
        error_message=t.error_message,
        merged=bool(t.merged),
    )
    if detail:
        return TripDetailOut(
            asset_ids=t.asset_ids_json or [],
            pending_asset_ids=t.pending_asset_ids_json or [],
            shared_asset_ids=t.shared_asset_ids_json or [],
            **data,
        )
    return TripOut(**data)


def _get_trip(db: Session, user_id: str, trip_id: str) -> Trip:
    t = db.query(Trip).filter(Trip.id == trip_id, Trip.user_id == user_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Trip not found")
    return t


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.get("/settings", response_model=TripSettings)
def read_settings(db: Session = Depends(get_db), current_user=Depends(require_active_user)):
    return TripSettings(**get_trip_settings(db, current_user.id))


@router.put("/settings", response_model=TripSettings)
def update_settings(
    body: TripSettings,
    db: Session = Depends(get_db),
    current_user=Depends(require_active_user),
):
    return TripSettings(**save_trip_settings(db, current_user.id, body.model_dump(mode="json")))


@router.post("/detect")
def detect(db: Session = Depends(get_db), current_user=Depends(require_active_user)):
    """Re-run grouping over all synced assets. Fast: no AI calls."""
    immich = None
    try:
        immich = _get_user_immich_client(db, current_user.id)
    except Exception:
        immich = None  # Birth dates then come from the last sync only.
    return TripService(db, current_user.id, immich).detect()


@router.get("", response_model=List[TripOut])
def list_trips(
    status: Optional[str] = None,
    kind: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user=Depends(require_active_user),
):
    q = db.query(Trip).filter(Trip.user_id == current_user.id)
    if status:
        q = q.filter(Trip.status == status)
    if kind:
        q = q.filter(Trip.kind == kind)
    rows = q.order_by(Trip.start_at.desc()).all()

    # "Previous" is across all groups the user can still merge, whatever the
    # filter shows.
    timeline = (
        db.query(Trip)
        .filter(Trip.user_id == current_user.id, Trip.status != "rejected", Trip.start_at.isnot(None))
        .order_by(Trip.start_at, Trip.id)
        .all()
    )
    previous: dict = {}
    for before, t in zip(timeline, timeline[1:]):
        previous[t.id] = before

    out = []
    for t in rows:
        o = _out(t)
        p = previous.get(t.id)
        if p is not None and t.status != "rejected":
            o.merge_into = {
                "id": p.id,
                "name": display_name(p),
                "start_at": p.start_at.isoformat() if p.start_at else None,
                "has_album": bool(p.immich_album_id),
            }
        out.append(o)
    return out


@router.get("/{trip_id}", response_model=TripDetailOut)
def get_trip(trip_id: str, db: Session = Depends(get_db), current_user=Depends(require_active_user)):
    return _out(_get_trip(db, current_user.id, trip_id), detail=True)


@router.patch("/{trip_id}", response_model=TripOut)
def update_trip(
    trip_id: str,
    body: TripUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(require_active_user),
):
    t = _get_trip(db, current_user.id, trip_id)
    if t.status in ("applied", "applying") and body.status:
        raise HTTPException(status_code=400, detail="Trip is already an Immich album")
    fields = body.model_fields_set
    if "name" in fields:
        t.name = (body.name or "").strip() or None
    if body.status:
        t.status = body.status
    if body.include_shared is not None:
        set_include_shared(t, body.include_shared)
    db.commit()
    return _out(t)


@router.post("/{trip_id}/suggest-name", response_model=TripOut)
def suggest_name(trip_id: str, db: Session = Depends(get_db), current_user=Depends(require_active_user)):
    t = _get_trip(db, current_user.id, trip_id)
    try:
        provider = _get_user_provider(db, current_user.id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    immich = _get_user_immich_client(db, current_user.id)
    svc = TripService(db, current_user.id, immich)
    try:
        svc.suggest_name_with_ai(t, provider, image_service=_get_image_service(immich))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"AI naming failed: {e}")
    return _out(t)


@router.post("/{trip_id}/merge", response_model=TripOut)
def merge_trip(
    trip_id: str,
    body: TripMerge,
    db: Session = Depends(get_db),
    current_user=Depends(require_active_user),
):
    """Join this group with another (e.g. the one before it). Returns the group kept."""
    source = _get_trip(db, current_user.id, trip_id)
    target = _get_trip(db, current_user.id, body.into_id)
    try:
        immich = _get_user_immich_client(db, current_user.id)
    except Exception:
        immich = None  # Birth dates then come from the last sync only.
    try:
        kept = TripService(db, current_user.id, immich).merge(source, target)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _out(kept)


@router.post("/{trip_id}/apply", response_model=TripOut)
def apply_trip(trip_id: str, db: Session = Depends(get_db), current_user=Depends(require_active_user)):
    """Create the Immich album for this trip, or add newly found photos to it."""
    t = _get_trip(db, current_user.id, trip_id)
    if t.status == "rejected":
        raise HTTPException(status_code=400, detail="Trip was rejected")
    try:
        immich = _get_user_immich_client(db, current_user.id)
    except ImmichError as e:
        raise HTTPException(status_code=502, detail=str(e))
    try:
        TripService(db, current_user.id, immich).apply(t)
    except TripBusyError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _out(t)
