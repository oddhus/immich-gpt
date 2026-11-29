from sqlalchemy import Column, String, Integer, Float, Text, DateTime, JSON
from sqlalchemy.sql import func
from ..database import Base


class Trip(Base):
    """A group of assets detected as one trip or one event at home.

    Detected from capture time + GPS, optionally named by the AI provider,
    and written to Immich as an album once the user approves it.
    """
    __tablename__ = "trips"

    id = Column(String, primary_key=True)
    user_id = Column(String, nullable=False, index=True)

    # kind: "trip" (overnight away from home), "day_trip", "event" (burst at home)
    kind = Column(String, nullable=False, default="trip", index=True)
    # status: "suggested", "approved", "rejected", "applying", "applied", "failed"
    status = Column(String, nullable=False, default="suggested", index=True)

    start_at = Column(DateTime, nullable=True, index=True)
    end_at = Column(DateTime, nullable=True)
    asset_count = Column(Integer, nullable=False, default=0)
    asset_ids_json = Column(JSON, nullable=True)          # local Asset.id values
    sample_asset_ids_json = Column(JSON, nullable=True)   # local Asset.id values
    # Photos found by a later detection run that are not in the album yet.
    pending_asset_ids_json = Column(JSON, nullable=True)

    places_json = Column(JSON, nullable=True)     # [{"city", "country", "count"}]
    people_json = Column(JSON, nullable=True)     # [{"id", "name", "count"}]
    birthdays_json = Column(JSON, nullable=True)  # [{"person_id", "name", "age", "date"}]
    max_distance_km = Column(Float, nullable=True)

    suggested_name = Column(String, nullable=True)  # rule-based fallback name
    ai_name = Column(String, nullable=True)
    ai_description = Column(Text, nullable=True)
    ai_is_trip = Column(String, nullable=True)       # "yes" / "no" / null
    name = Column(String, nullable=True)             # user's final name

    immich_album_id = Column(String, nullable=True)
    error_message = Column(Text, nullable=True)

    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
