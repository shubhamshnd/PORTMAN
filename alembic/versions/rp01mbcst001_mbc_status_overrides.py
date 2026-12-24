"""RP01: Create table for editable MBC Status report overrides.

Revision ID: rp01mbcst001
Revises: rp03share001
Create Date: 2026-12-24
"""
from typing import Sequence, Union
from alembic import op

revision: str = 'rp01mbcst001'
down_revision: Union[str, None] = 'rp03share001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute('''
        CREATE TABLE IF NOT EXISTS rp01_mbc_status_overrides (
            id              SERIAL PRIMARY KEY,
            report_date     DATE NOT NULL,
            base_mbc_name   TEXT NOT NULL,
            mbc_name        TEXT NOT NULL,
            mbc_status      TEXT NOT NULL,
            original_status TEXT,
            updated_by      TEXT,
            updated_at      TIMESTAMP NOT NULL DEFAULT NOW(),
            UNIQUE (report_date, base_mbc_name)
        )
    ''')
    op.execute('''
        CREATE INDEX IF NOT EXISTS ix_rp01_mbc_status_overrides_date
        ON rp01_mbc_status_overrides (report_date)
    ''')


def downgrade() -> None:
    op.execute('DROP TABLE IF EXISTS rp01_mbc_status_overrides')
