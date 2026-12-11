"""RP03: logins for the customer-facing arrival dashboard (/rp03/share/)

These are NOT Portbird users: they can only open the shared RP03 board and set route /
priority. Created and switched off by an admin from RP03.

Revision ID: rp03share001
Revises: mbcjgd001
Create Date: 2026-12-11
"""
from typing import Sequence, Union
from alembic import op

revision: str = 'rp03share001'
down_revision: Union[str, None] = 'mbcjgd001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute('''
        CREATE TABLE IF NOT EXISTS rp03_share_users (
            id            SERIAL PRIMARY KEY,
            username      TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            label         TEXT,
            is_active     BOOLEAN NOT NULL DEFAULT TRUE,
            created_by    TEXT,
            created_at    TIMESTAMP NOT NULL DEFAULT NOW(),
            last_login_at TIMESTAMP,
            last_login_ip TEXT
        )
    ''')


def downgrade() -> None:
    op.execute('DROP TABLE IF EXISTS rp03_share_users')
