from sqlalchemy import Column, String, Integer, Float, Text, DateTime, JSON, Boolean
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
    # Chat/social-app photos (WhatsApp, Snapchat, ...) received during the
    # trip. Only added to the album when the user ticks include_shared.
    shared_asset_ids_json = Column(JSON, nullable=True)
    include_shared = Column(Boolean, nullable=False, default=False)
    # Chat photos added automatically because they show only people who are
    # in the trip's own photos (already part of asset_ids_json).
    face_matched_asset_ids_json = Column(JSON, nullable=True)

    places_json = Column(JSON, nullable=True)     # [{"city", "country", "count"}]
    people_json = Column(JSON, nullable=True)     # [{"id", "name", "count"}]
    birthdays_json = Column(JSON, nullable=True)  # [{"person_id", "name", "age", "date"}]
    max_distance_km = Column(Float, nullable=True)
    legs_json = Column(JSON, nullable=True)       # [{"place", "country", "start", "end", "nights"}]

    suggested_name = Column(String, nullable=True)  # rule-based fallback name
    ai_name = Column(String, nullable=True)
    ai_description = Column(Text, nullable=True)
    ai_is_trip = Column(String, nullable=True)       # "yes" / "no" / null
    name = Column(String, nullable=True)             # user's final name

    # The user merged other groups into this one: re-detection keeps all of
    # its photos together (and adds any new ones it finds), never splits it.
    merged = Column(Boolean, nullable=False, default=False, server_default="0")

    immich_album_id = Column(String, nullable=True)
    error_message = Column(Text, nullable=True)

    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
