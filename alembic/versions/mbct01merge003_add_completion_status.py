"""add completion status flags to mbct01_header

Revision ID: mbct01merge003
Revises: rp03eta001
Create Date: 2026-12-07

Changes:
- Add anchorage_completed, port_activity_completed, tug_activity_completed to mbct01_header
"""

from typing import Sequence, Union
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "mbct01merge003"
down_revision: Union[str, None] = "rp03eta001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE mbct01_header
        ADD COLUMN IF NOT EXISTS anchorage_completed BOOLEAN NOT NULL DEFAULT FALSE,
        ADD COLUMN IF NOT EXISTS port_activity_completed BOOLEAN NOT NULL DEFAULT FALSE,
        ADD COLUMN IF NOT EXISTS tug_activity_completed BOOLEAN NOT NULL DEFAULT FALSE;
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE mbct01_header
        DROP COLUMN IF EXISTS anchorage_completed,
        DROP COLUMN IF EXISTS port_activity_completed,
        DROP COLUMN IF EXISTS tug_activity_completed;
    """)
