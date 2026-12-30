"""Create rp02_revenue_overrides for live RP02 Revenue Register edits

Revision ID: rp02revov001
Revises: rp03unassign001
Create Date: 2026-12-30
"""
from alembic import op

revision = 'rp02revov001'
down_revision = 'rp03unassign001'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''
        CREATE TABLE IF NOT EXISTS rp02_revenue_overrides (
            invoice_no     TEXT PRIMARY KEY,
            cargo_volume   TEXT,
            barcode        TEXT,
            booking_status TEXT,
            updated_by     TEXT,
            updated_at     TIMESTAMP DEFAULT NOW()
        )
    ''')


def downgrade():
    op.execute('DROP TABLE IF EXISTS rp02_revenue_overrides')
