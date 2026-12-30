"""RP03: Create rp03_plan_state table to store Freeze / Unfreeze state for the planner.

Revision ID: rp03freeze001
Revises: rp03delay002
Create Date: 2026-12-30
"""
from typing import Sequence, Union
from alembic import op

revision: str = 'rp03freeze001'
down_revision: Union[str, None] = 'rp03delay002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute('''
        CREATE TABLE IF NOT EXISTS rp03_plan_state (
            id         INTEGER PRIMARY KEY CHECK (id = 1),
            is_frozen  BOOLEAN NOT NULL DEFAULT FALSE,
            frozen_by  TEXT,
            frozen_at  TIMESTAMP
        )
    ''')
    op.execute('''
        INSERT INTO rp03_plan_state (id, is_frozen)
        VALUES (1, FALSE)
        ON CONFLICT (id) DO NOTHING
    ''')


def downgrade() -> None:
    op.execute('DROP TABLE IF EXISTS rp03_plan_state')
