"""add_trips_and_people

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-11-29 00:00:00.000000

Adds GPS coordinates and recognised people to synced assets, and a
``trips`` table for trip / event grouping.  Existing rows get their
coordinates back-filled from the stored raw Immich payload.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f6a7b8c9d0e1"
down_revision: Union[str, Sequence[str], None] = "e5f6a7b8c9d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("assets", schema=None) as batch_op:
        batch_op.add_column(sa.Column("latitude", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("longitude", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("people_json", sa.JSON(), nullable=True))

    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        # Back-fill from the raw Immich payload so existing libraries do not
        # need a full re-sync before trip detection works.
        try:
            op.execute(
                "UPDATE assets SET "
                "latitude = json_extract(raw_metadata_json, '$.exifInfo.latitude'), "
                "longitude = json_extract(raw_metadata_json, '$.exifInfo.longitude') "
                "WHERE raw_metadata_json IS NOT NULL"
            )
        except Exception:  # pragma: no cover - SQLite built without JSON1
            pass

    op.create_table(
        "trips",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False, server_default="trip"),
        sa.Column("status", sa.String(), nullable=False, server_default="suggested"),
        sa.Column("start_at", sa.DateTime(), nullable=True),
        sa.Column("end_at", sa.DateTime(), nullable=True),
        sa.Column("asset_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("asset_ids_json", sa.JSON(), nullable=True),
        sa.Column("sample_asset_ids_json", sa.JSON(), nullable=True),
        sa.Column("pending_asset_ids_json", sa.JSON(), nullable=True),
        sa.Column("places_json", sa.JSON(), nullable=True),
        sa.Column("people_json", sa.JSON(), nullable=True),
        sa.Column("birthdays_json", sa.JSON(), nullable=True),
        sa.Column("max_distance_km", sa.Float(), nullable=True),
        sa.Column("suggested_name", sa.String(), nullable=True),
        sa.Column("ai_name", sa.String(), nullable=True),
        sa.Column("ai_description", sa.Text(), nullable=True),
        sa.Column("ai_is_trip", sa.String(), nullable=True),
        sa.Column("name", sa.String(), nullable=True),
        sa.Column("immich_album_id", sa.String(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_trips_user_id", "trips", ["user_id"])
    op.create_index("ix_trips_kind", "trips", ["kind"])
    op.create_index("ix_trips_status", "trips", ["status"])
    op.create_index("ix_trips_start_at", "trips", ["start_at"])


def downgrade() -> None:
    op.drop_index("ix_trips_start_at", table_name="trips")
    op.drop_index("ix_trips_status", table_name="trips")
    op.drop_index("ix_trips_kind", table_name="trips")
    op.drop_index("ix_trips_user_id", table_name="trips")
    op.drop_table("trips")

    with op.batch_alter_table("assets", schema=None) as batch_op:
        batch_op.drop_column("people_json")
        batch_op.drop_column("longitude")
        batch_op.drop_column("latitude")
