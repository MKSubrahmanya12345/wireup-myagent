"""Account approval state and per-account lifetime usage budget.

Revision ID: 004_approval_budget
Revises: 003_beta_telemetry

Additive only. ``init_db`` backfills missing model columns on boot, so this
migration is where the change is *recorded* for deployments that manage their
schema through Alembic; the running app is correct either way.

Existing rows keep working: ``approval_status`` defaults to ``approved``, so
every account that could sign in before this change can still sign in. Only
the public request-access endpoint creates a ``pending`` row.
"""

from alembic import op
import sqlalchemy as sa

revision = '004_approval_budget'
down_revision = '003_beta_telemetry'
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    existing = _columns('users')
    if 'approval_status' not in existing:
        op.add_column('users', sa.Column(
            'approval_status', sa.String(20), nullable=False, server_default='approved'))
    if 'approved_at' not in existing:
        op.add_column('users', sa.Column('approved_at', sa.DateTime(timezone=True), nullable=True))
    if 'approved_by' not in existing:
        op.add_column('users', sa.Column('approved_by', sa.String(255), nullable=True))
    if 'requested_at' not in existing:
        op.add_column('users', sa.Column('requested_at', sa.DateTime(timezone=True), nullable=True))
    if 'aws_budget_usd' not in existing:
        # NULL = deployment default, -1 = unlimited, 0 = no metered usage.
        op.add_column('users', sa.Column('aws_budget_usd', sa.Float(), nullable=True))
    op.create_index('ix_users_approval_status', 'users', ['approval_status'], if_not_exists=True)


def downgrade() -> None:
    op.drop_index('ix_users_approval_status', table_name='users')
    for name in ('aws_budget_usd', 'requested_at', 'approved_by', 'approved_at', 'approval_status'):
        op.drop_column('users', name)
