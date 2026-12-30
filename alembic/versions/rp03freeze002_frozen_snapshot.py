"""Add frozen_snapshot JSONB to rp03_plan_state

Revision ID: rp03freeze002
Revises: rp03freeze001
Create Date: 2026-12-30
"""
from alembic import op

revision = 'rp03freeze002'
down_revision = 'rp03freeze001'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''
        ALTER TABLE rp03_plan_state
        ADD COLUMN IF NOT EXISTS frozen_snapshot JSONB
    ''')


def downgrade():
    op.execute('''
        ALTER TABLE rp03_plan_state
        DROP COLUMN IF EXISTS frozen_snapshot
    ''')
