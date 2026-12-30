"""RP04 Jaigarh Sail Planner: voyage snapshot table and module permissions

One table, owned by RP04 and written only by POST /api/rp04/jaigarh-voyages
(tools/jaigarh_mbc_feed/watch.py on the Jaigarh server). One row per Jaigarh voyage
(DOC_NO), the raw iPortman row in row_data. Nothing else reads or writes it.
Permissions: read for everyone, full for admins, as RP03.

Revision ID: rp04jgd001
Revises: brn01001
Create Date: 2026-12-30
"""
from typing import Sequence, Union

from alembic import op

revision: str = 'rp04jgd001'
down_revision: Union[str, None] = 'brn01001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute('''
        CREATE TABLE IF NOT EXISTS rp04_jaigarh_voyage (
            doc_no      TEXT PRIMARY KEY,
            row_data    JSONB NOT NULL,
            received_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
    ''')
    op.execute('''
        INSERT INTO module_permissions (user_id, module_code, can_read, can_add, can_edit, can_delete)
        SELECT DISTINCT u.id, 'RP04',
            1,
            CASE WHEN u.is_admin = 1 THEN 1 ELSE 0 END,
            CASE WHEN u.is_admin = 1 THEN 1 ELSE 0 END,
            CASE WHEN u.is_admin = 1 THEN 1 ELSE 0 END
        FROM users u
        ON CONFLICT (user_id, module_code) DO NOTHING
    ''')


def downgrade() -> None:
    op.execute("DELETE FROM module_permissions WHERE module_code = 'RP04'")
    op.execute('DROP TABLE IF EXISTS rp04_jaigarh_voyage')
