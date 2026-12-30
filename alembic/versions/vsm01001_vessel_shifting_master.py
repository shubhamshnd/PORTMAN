"""VSM01: Vessel Shifting Master table + default symmetric shifting gaps + permissions.

Revision ID: vsm01001
Revises: rp03delay001
Create Date: 2026-12-29
"""
from typing import Sequence, Union
from alembic import op

revision: str = 'vsm01001'
down_revision: Union[str, None] = 'rp03delay001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute('''
        CREATE TABLE IF NOT EXISTS vessel_shifting_master (
            id               SERIAL PRIMARY KEY,
            from_type        TEXT NOT NULL CHECK (from_type IN ('MBC', 'BARGE')),
            to_type          TEXT NOT NULL CHECK (to_type IN ('MBC', 'BARGE')),
            shifting_minutes INTEGER NOT NULL CHECK (shifting_minutes >= 0),
            updated_by       TEXT,
            updated_at       TIMESTAMP NOT NULL DEFAULT NOW(),
            UNIQUE (from_type, to_type)
        )
    ''')
    op.execute('''
        INSERT INTO vessel_shifting_master (from_type, to_type, shifting_minutes, updated_by)
        VALUES
            ('MBC', 'MBC', 90, 'system'),
            ('MBC', 'BARGE', 60, 'system'),
            ('BARGE', 'BARGE', 45, 'system')
        ON CONFLICT (from_type, to_type) DO NOTHING
    ''')
    op.execute('''
        INSERT INTO module_permissions (user_id, module_code, can_read, can_add, can_edit, can_delete)
        SELECT DISTINCT u.id, 'VSM01',
            1,
            CASE WHEN u.is_admin = 1 THEN 1 ELSE 0 END,
            CASE WHEN u.is_admin = 1 THEN 1 ELSE 0 END,
            CASE WHEN u.is_admin = 1 THEN 1 ELSE 0 END
        FROM users u
        ON CONFLICT (user_id, module_code) DO NOTHING
    ''')


def downgrade() -> None:
    op.execute("DELETE FROM module_permissions WHERE module_code = 'VSM01'")
    op.execute('DROP TABLE IF EXISTS vessel_shifting_master')
