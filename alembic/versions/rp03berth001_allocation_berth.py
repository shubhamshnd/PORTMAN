"""RP03: Add berth_id column to rp03_route_allocations for per-route berth selection.

Revision ID: rp03berth001
Revises: vsm01001
Create Date: 2026-12-29
"""
from typing import Sequence, Union
from alembic import op

revision: str = 'rp03berth001'
down_revision: Union[str, None] = 'vsm01001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute('''
        ALTER TABLE rp03_route_allocations
        ADD COLUMN IF NOT EXISTS berth_id INTEGER REFERENCES port_berth_master(id) ON DELETE SET NULL
    ''')


def downgrade() -> None:
    op.execute('ALTER TABLE rp03_route_allocations DROP COLUMN IF EXISTS berth_id')
