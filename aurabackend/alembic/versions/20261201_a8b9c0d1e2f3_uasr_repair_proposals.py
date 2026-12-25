"""uasr_repair_proposals: repairs a batch supports but cannot prove, waiting for a person

ADR-002 phase 2c. One row per source and repair (a unit change in whole units, BUG-622): filed by the batch that
could not prove it, counted by every later batch that raises it, and decided on by a person (a row of
uasr_repair_decisions each). Approved, it authorizes that repair for that source; every heal still proves it on its
own batch.

Additive: two new tables and nothing else, so an existing database needs no backfill.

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
    # BUG-554: a startup create_all can already have built these from the current model.
    existing = sa.inspect(op.get_bind()).get_table_names()
    if 'uasr_repair_proposals' not in existing:
        _create_proposals()
    if 'uasr_repair_decisions' not in existing:
        _create_decisions()


def _create_proposals() -> None:
    op.create_table(
        'uasr_repair_proposals',
        sa.Column('id', sa.String(length=64), primary_key=True),
        sa.Column('source_id', sa.String(length=128), nullable=False),
        sa.Column('repair_type', sa.String(length=16), nullable=False),
        sa.Column('column_name', sa.Text(), nullable=False),
        sa.Column('param', sa.String(length=64), nullable=False),
        sa.Column('proof', sa.JSON(), nullable=False),
        sa.Column('times_seen', sa.Integer(), nullable=False),
        sa.Column('rows_held', sa.Integer(), nullable=False),
        sa.Column('last_batch_id', sa.Text(), nullable=True),
        sa.Column('last_recovery_id', sa.String(length=64), nullable=True),
        sa.Column('first_seen_at', sa.DateTime(), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(), nullable=False),
        sa.UniqueConstraint('source_id', 'repair_type', 'column_name', 'param', name='uq_uasr_repair_proposals_repair'),
    )
    op.create_index('ix_uasr_repair_proposals_source_id', 'uasr_repair_proposals', ['source_id'], unique=False)


def _create_decisions() -> None:
    op.create_table(
        'uasr_repair_decisions',
        sa.Column('id', sa.String(length=64), primary_key=True),
        sa.Column('proposal_id', sa.String(length=64), sa.ForeignKey('uasr_repair_proposals.id'), nullable=False),
        sa.Column('source_id', sa.String(length=128), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('decision', sa.String(length=16), nullable=False),
        sa.Column('decided_by', sa.Text(), nullable=False),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('decided_at', sa.DateTime(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=True),
        sa.Column('baseline', sa.String(length=80), nullable=True),
        sa.Column('proof_sha256', sa.String(length=80), nullable=False),
        sa.Column('ledger_hash', sa.String(length=64), nullable=True),
        sa.UniqueConstraint('proposal_id', 'seq', name='uq_uasr_repair_decisions_seq'),
    )
    op.create_index('ix_uasr_repair_decisions_source_id', 'uasr_repair_decisions', ['source_id'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_uasr_repair_decisions_source_id', table_name='uasr_repair_decisions')
    op.drop_table('uasr_repair_decisions')
    op.drop_index('ix_uasr_repair_proposals_source_id', table_name='uasr_repair_proposals')
    op.drop_table('uasr_repair_proposals')
