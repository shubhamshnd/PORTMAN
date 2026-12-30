"""RP03: Create rp03_route_delays for RMHS and Port delays dragged onto route timelines.

Revision ID: rp03delay001
Revises: rp03split001
Create Date: 2026-12-29
"""
from typing import Sequence, Union
from alembic import op

revision: str = 'rp03delay001'
down_revision: Union[str, None] = 'rp03split001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute('''
        CREATE TABLE IF NOT EXISTS rp03_route_delays (
            id         SERIAL PRIMARY KEY,
            section    TEXT NOT NULL CHECK (section IN ('arrived', 'next_tide')),
            route_id   INTEGER NOT NULL REFERENCES conveyor_routes(id) ON DELETE CASCADE,
            delay_type TEXT NOT NULL CHECK (delay_type IN ('RMHS', 'PORT')),
            duration_h DOUBLE PRECISION NOT NULL CHECK (duration_h > 0),
            note       TEXT,
            updated_by TEXT,
            updated_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
    ''')
    op.execute('''
        CREATE INDEX IF NOT EXISTS ix_rp03_route_delays_section_route
        ON rp03_route_delays (section, route_id)
    ''')


def downgrade() -> None:
    op.execute('DROP TABLE IF EXISTS rp03_route_delays')
