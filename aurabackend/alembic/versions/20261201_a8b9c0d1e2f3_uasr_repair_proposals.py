"""uasr_repair_proposals: repairs a batch supports but cannot prove, waiting for a person

ADR-002 phase 2c. One row per source and repair (a unit change in whole units, BUG-622): filed by the batch that
could not prove it, counted by every later batch that raises it, and decided on by a person. Approved, it
authorizes that repair for that source; every heal still proves it on its own batch.

Additive: a new table and nothing else, so an existing database needs no backfill.

Revision ID: a8b9c0d1e2f3
Revises: f2a3b4c5d6e7
Create Date: 2026-12-01 00:00:00.000000+00:00

"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'a8b9c0d1e2f3'
down_revision: Union[str, None] = 'f2a3b4c5d6e7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # BUG-554: a startup create_all can already have built this from the current model.
    if 'uasr_repair_proposals' in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        'uasr_repair_proposals',
        sa.Column('id', sa.String(length=64), primary_key=True),
        sa.Column('source_id', sa.String(length=128), nullable=False),
        sa.Column('repair_type', sa.String(length=16), nullable=False),
        sa.Column('column_name', sa.String(length=255), nullable=False),
        sa.Column('param', sa.String(length=64), nullable=False),
        sa.Column('proof', sa.JSON(), nullable=True),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('times_seen', sa.Integer(), nullable=False),
        sa.Column('rows_held', sa.Integer(), nullable=False),
        sa.Column('last_batch_id', sa.String(length=128), nullable=True),
        sa.Column('last_recovery_id', sa.String(length=64), nullable=True),
        sa.Column('first_seen_at', sa.DateTime(), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(), nullable=False),
        sa.Column('decided_by', sa.String(length=128), nullable=True),
        sa.Column('decision_note', sa.Text(), nullable=True),
        sa.Column('decided_at', sa.DateTime(), nullable=True),
        sa.Column('expires_at', sa.DateTime(), nullable=True),
        sa.Column('ledger_hash', sa.String(length=64), nullable=True),
        sa.UniqueConstraint('source_id', 'repair_type', 'column_name', 'param', name='uq_uasr_repair_proposals_repair'),
    )
    op.create_index('ix_uasr_repair_proposals_source_id', 'uasr_repair_proposals', ['source_id'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_uasr_repair_proposals_source_id', table_name='uasr_repair_proposals')
    op.drop_table('uasr_repair_proposals')
