"""drop gateway_schema_context: copies of what uploaded files hold, which nothing read and nothing removed

BUG-745. After every upload the gateway stored a description of all of the account's files there, sample rows
included. Only the existence of a row was ever looked at, and a row outlived the files it described.

Revision ID: b9c0d1e2f3a4
Revises: a8b9c0d1e2f3
Create Date: 2026-12-29 00:00:00.000000+00:00

"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b9c0d1e2f3a4'
down_revision: Union[str, None] = 'a8b9c0d1e2f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # A database that a startup create_all built from the current models never had it.
    if 'gateway_schema_context' in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table('gateway_schema_context')


def downgrade() -> None:
    op.create_table(
        'gateway_schema_context',
        sa.Column('fingerprint', sa.String(length=64), primary_key=True),
        sa.Column('context_json', sa.Text(), nullable=False),
        sa.Column('last_indexed_at', sa.String(length=64), nullable=False),
    )
    op.create_index('ix_schema_context_indexed_at', 'gateway_schema_context', ['last_indexed_at'], unique=False)
