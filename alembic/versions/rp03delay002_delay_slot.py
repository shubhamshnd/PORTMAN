"""RP03: Add after_slot to rp03_route_delays so delays can be dropped between vessels.

Revision ID: rp03delay002
Revises: rp03berth001
Create Date: 2026-12-29
"""
from typing import Sequence, Union
from alembic import op

revision: str = 'rp03delay002'
down_revision: Union[str, None] = 'rp03berth001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute('''
        ALTER TABLE rp03_route_delays
        ADD COLUMN IF NOT EXISTS after_slot INTEGER
    ''')


def downgrade() -> None:
    op.execute('ALTER TABLE rp03_route_delays DROP COLUMN IF EXISTS after_slot')
