"""MBC01: staging table for MBC loadings pushed from the Jaigarh port system, plus remembered name mappings

Revision ID: mbcjgd001
Revises: mbct01merge003
Create Date: 2026-12-11
"""
from typing import Sequence, Union
from alembic import op

revision: str = 'mbcjgd001'
down_revision: Union[str, None] = 'mbct01merge003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # One row per Jaigarh voyage (VCN) + cargo, as last pushed. mbc_id is set once imported;
    # deleting that MBC puts the voyage back in the import list.
    op.execute('''
        CREATE TABLE IF NOT EXISTS mbc_jaigarh_feed (
            vcn_num      TEXT NOT NULL,
            cargo        TEXT NOT NULL,
            row_data     JSONB NOT NULL,
            received_at  TIMESTAMP NOT NULL DEFAULT NOW(),
            mbc_id       INTEGER REFERENCES mbc_header(id) ON DELETE SET NULL,
            dismissed_by TEXT,
            dismissed_at TIMESTAMP,
            PRIMARY KEY (vcn_num, cargo)
        )
    ''')
    # Jaigarh name -> PORTMAN master name, learned from each import (kind: mbc / customer / cargo).
    op.execute('''
        CREATE TABLE IF NOT EXISTS mbc_jaigarh_name_map (
            kind   TEXT NOT NULL,
            source TEXT NOT NULL,
            target TEXT NOT NULL,
            PRIMARY KEY (kind, source)
        )
    ''')


def downgrade() -> None:
    op.execute('DROP TABLE IF EXISTS mbc_jaigarh_name_map')
    op.execute('DROP TABLE IF EXISTS mbc_jaigarh_feed')
