"""RP01: Support carry-forward and explicit reset markers in rp01_mbc_status_overrides.

Revision ID: rp01mbcst002
Revises: rp01mbcst001
Create Date: 2026-12-25
"""
from typing import Sequence, Union
from alembic import op

revision: str = 'rp01mbcst002'
down_revision: Union[str, None] = 'rp01mbcst001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute('''
        ALTER TABLE rp01_mbc_status_overrides
        ADD COLUMN IF NOT EXISTS is_reset BOOLEAN NOT NULL DEFAULT FALSE
    ''')
    op.execute('''
        CREATE INDEX IF NOT EXISTS ix_rp01_mbc_status_overrides_mbc_date
        ON rp01_mbc_status_overrides (UPPER(TRIM(base_mbc_name)), report_date DESC, id DESC)
    ''')


def downgrade() -> None:
    op.execute('DROP INDEX IF EXISTS ix_rp01_mbc_status_overrides_mbc_date')
    op.execute('ALTER TABLE rp01_mbc_status_overrides DROP COLUMN IF EXISTS is_reset')
