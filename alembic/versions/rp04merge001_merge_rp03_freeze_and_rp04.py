"""Merge the RP03 freeze line and the RP04 Jaigarh sail planner line

rp03freeze002 (RP03 frozen snapshot) and rp04jgd001 (RP04 sail planner, off
brn01001) were written in parallel, leaving two heads so plain
`alembic upgrade head` refuses to pick one.

No schema of its own; it only joins the two lines.

Revision ID: rp04merge001
Revises: rp03freeze002, rp04jgd001
Create Date: 2026-12-30
"""
from typing import Sequence, Union

revision: str = 'rp04merge001'
down_revision: Union[str, Sequence[str], None] = ('rp03freeze002', 'rp04jgd001')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
