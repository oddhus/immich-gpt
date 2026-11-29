"""trip_shared_photos

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-11-29 08:00:00.000000

Chat/social-app photos (WhatsApp, Snapchat, ...) received during a trip
are kept apart and only added to the album when the user opts in, unless
they show only people from the trip's own photos (face-matched).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a7b8c9d0e1f2"
down_revision: Union[str, Sequence[str], None] = "f6a7b8c9d0e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("trips", schema=None) as batch_op:
        batch_op.add_column(sa.Column("shared_asset_ids_json", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("include_shared", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch_op.add_column(sa.Column("face_matched_asset_ids_json", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("trips", schema=None) as batch_op:
        batch_op.drop_column("face_matched_asset_ids_json")
        batch_op.drop_column("include_shared")
        batch_op.drop_column("shared_asset_ids_json")
