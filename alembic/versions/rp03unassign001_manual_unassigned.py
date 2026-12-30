"""Add manual_unassigned flag to rp03_arrival_plan

Revision ID: rp03unassign001
Revises: rp04merge001
Create Date: 2026-12-30
"""
from alembic import op

revision = 'rp03unassign001'
down_revision = 'rp04merge001'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''
        ALTER TABLE rp03_arrival_plan
        ADD COLUMN IF NOT EXISTS manual_unassigned BOOLEAN NOT NULL DEFAULT FALSE
    ''')


def downgrade():
    op.execute('''
        ALTER TABLE rp03_arrival_plan
        DROP COLUMN IF EXISTS manual_unassigned
    ''')
