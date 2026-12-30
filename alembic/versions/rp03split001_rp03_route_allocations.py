"""RP03: Create rp03_route_allocations for splitting vessel quantities across routes.

Revision ID: rp03split001
Revises: brn01001
Create Date: 2026-12-28
"""
from typing import Sequence, Union
from alembic import op

revision: str = 'rp03split001'
down_revision: Union[str, None] = 'brn01001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute('''
        CREATE TABLE IF NOT EXISTS rp03_route_allocations (
            id         SERIAL PRIMARY KEY,
            trip_kind  TEXT NOT NULL CHECK (trip_kind IN ('BARGE', 'MBC')),
            trip_id    INTEGER NOT NULL,
            route_id   INTEGER NOT NULL REFERENCES conveyor_routes(id) ON DELETE CASCADE,
            qty        DOUBLE PRECISION NOT NULL CHECK (qty > 0),
            priority   INTEGER,
            updated_by TEXT,
            updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
            UNIQUE (trip_kind, trip_id, route_id)
        )
    ''')
    op.execute('''
        CREATE INDEX IF NOT EXISTS ix_rp03_route_allocations_trip
        ON rp03_route_allocations (trip_kind, trip_id)
    ''')


def downgrade() -> None:
    op.execute('DROP TABLE IF EXISTS rp03_route_allocations')
