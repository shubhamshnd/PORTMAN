"""BRN01: Create operation_berth_route_norms table with JSONB cargo values.

Revision ID: brn01001
Revises: rp01mbcst002
Create Date: 2026-12-26
"""
from typing import Sequence, Union
from alembic import op

revision: str = 'brn01001'
down_revision: Union[str, None] = 'rp01mbcst002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute('''
        CREATE TABLE IF NOT EXISTS operation_berth_route_norms (
            id           SERIAL PRIMARY KEY,
            row_order    INTEGER NOT NULL DEFAULT 0,
            berth_used   TEXT NOT NULL,
            route_used   TEXT NOT NULL,
            cargo_values JSONB NOT NULL DEFAULT '{}'::jsonb,
            is_default   BOOLEAN NOT NULL DEFAULT FALSE,
            created_by   TEXT,
            created_at   TIMESTAMP NOT NULL DEFAULT NOW(),
            updated_by   TEXT,
            updated_at   TIMESTAMP NOT NULL DEFAULT NOW(),
            UNIQUE (berth_used, route_used)
        )
    ''')
    op.execute('''
        CREATE INDEX IF NOT EXISTS ix_operation_berth_route_norms_berth
        ON operation_berth_route_norms (berth_used, row_order, id)
    ''')


def downgrade() -> None:
    op.execute('DROP TABLE IF EXISTS operation_berth_route_norms')
