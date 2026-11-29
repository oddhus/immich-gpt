"""
People: list Immich's recognised faces and edit their birth dates.

Birth dates are stored in Immich itself (``PUT /api/people/{id}``), so
Immich shows ages too, and trip detection uses them to spot birthdays.
"""
from datetime import date
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import String, cast
from sqlalchemy.orm import Session, load_only

from ..database import get_db
from ..dependencies import require_active_user
from ..models.asset import Asset
from ..services.immich_client import ImmichClient, ImmichError

router = APIRouter(prefix="/api/people", tags=["people"])


def _get_user_immich_client(db: Session, user_id: str) -> ImmichClient:
    from ..workers.tasks import _get_user_immich_client as resolve
    return resolve(db, user_id)


class PersonOut(BaseModel):
    id: str
    name: str
    birth_date: Optional[date]
    age: Optional[int]
    is_hidden: bool
    is_favorite: bool


class BirthDateUpdate(BaseModel):
    birth_date: Optional[date] = None


def _age(bd: Optional[date], today: Optional[date] = None) -> Optional[int]:
    if not bd:
        return None
    today = today or date.today()
    return today.year - bd.year - ((today.month, today.day) < (bd.month, bd.day))


def _parse_date(val) -> Optional[date]:
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


def _to_out(p: dict) -> PersonOut:
    bd = _parse_date(p.get("birthDate"))
    return PersonOut(
        id=p["id"],
        name=p.get("name") or "",
        birth_date=bd,
        age=_age(bd),
        is_hidden=bool(p.get("isHidden")),
        is_favorite=bool(p.get("isFavorite")),
    )


@router.get("", response_model=List[PersonOut])
def list_people(
    named_only: bool = True,
    db: Session = Depends(get_db),
    current_user=Depends(require_active_user),
):
    client = _get_user_immich_client(db, current_user.id)
    try:
        people = client.list_people(with_hidden=False)
    except ImmichError as e:
        raise HTTPException(status_code=502, detail=str(e))
    out = [_to_out(p) for p in people if p.get("id")]
    if named_only:
        out = [p for p in out if p.name.strip()]
    out.sort(key=lambda p: (not p.is_favorite, p.name.lower()))
    return out


@router.put("/{person_id}/birth-date", response_model=PersonOut)
def set_birth_date(
    person_id: str,
    body: BirthDateUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(require_active_user),
):
    if body.birth_date and body.birth_date > date.today():
        raise HTTPException(status_code=400, detail="Birth date cannot be in the future")
    client = _get_user_immich_client(db, current_user.id)
    iso = body.birth_date.isoformat() if body.birth_date else None
    try:
        updated = client.update_person_birth_date(person_id, iso)
    except ImmichError as e:
        raise HTTPException(status_code=e.status_code if e.status_code in (400, 404) else 502, detail=str(e))

    # Keep the local copy in sync so trip detection sees it without a re-sync.
    rows = (
        db.query(Asset)
        .options(load_only(Asset.id, Asset.people_json))
        .filter(
            Asset.user_id == current_user.id,
            cast(Asset.people_json, String).like(f"%{person_id}%"),
        )
    )
    for asset in rows:
        people = asset.people_json or []
        if any(p.get("id") == person_id for p in people):
            asset.people_json = [
                {**p, "birth_date": iso} if p.get("id") == person_id else p for p in people
            ]
    db.commit()
    return _to_out(updated if isinstance(updated, dict) and updated.get("id") else {"id": person_id, "birthDate": iso})


@router.get("/{person_id}/thumbnail")
def person_thumbnail(
    person_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(require_active_user),
):
    client = _get_user_immich_client(db, current_user.id)
    try:
        data = client.get_person_thumbnail(person_id)
    except ImmichError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return Response(content=data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})
