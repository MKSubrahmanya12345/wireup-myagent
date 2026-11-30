"""Structured beta product telemetry and explicit tester feedback.

Revision ID: 003_beta_telemetry
Revises: 002_agent_usage
"""

from alembic import op
import sqlalchemy as sa

revision = '003_beta_telemetry'
down_revision = '002_agent_usage'
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _indexes(table: str) -> set[str]:
    return {index['name'] for index in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    tables = _tables()
    if 'beta_events' not in tables:
        op.create_table(
            'beta_events',
            sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('client_event_id', sa.Uuid(as_uuid=True), nullable=True),
            sa.Column('user_id', sa.Uuid(as_uuid=True), nullable=True),
            sa.Column('session_id', sa.String(length=36), nullable=True),
            sa.Column('event_name', sa.String(length=40), nullable=False),
            sa.Column('route', sa.String(length=200), nullable=False),
            sa.Column('properties', sa.JSON(), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
    if 'beta_feedback' not in tables:
        op.create_table(
            'beta_feedback',
            sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('user_id', sa.Uuid(as_uuid=True), nullable=False),
            sa.Column('category', sa.String(length=24), nullable=False),
            sa.Column('rating', sa.Integer(), nullable=True),
            sa.Column('message', sa.Text(), nullable=False),
            sa.Column('route', sa.String(length=200), nullable=False),
            sa.Column('status', sa.String(length=20), nullable=False, server_default='new'),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )

    for table, name, columns, unique in (
        ('beta_events', 'ix_beta_events_client_event_id', ['client_event_id'], True),
        ('beta_events', 'ix_beta_events_created_at', ['created_at'], False),
        ('beta_events', 'ix_beta_events_user_created', ['user_id', 'created_at'], False),
        ('beta_events', 'ix_beta_events_name_created', ['event_name', 'created_at'], False),
        ('beta_feedback', 'ix_beta_feedback_user_id', ['user_id'], False),
        ('beta_feedback', 'ix_beta_feedback_created_at', ['created_at'], False),
        ('beta_feedback', 'ix_beta_feedback_status_created', ['status', 'created_at'], False),
    ):
        if table in _tables() and name not in _indexes(table):
            op.create_index(name, table, columns, unique=unique)


def downgrade() -> None:
    tables = _tables()
    if 'beta_feedback' in tables:
        op.drop_table('beta_feedback')
    if 'beta_events' in tables:
        op.drop_table('beta_events')
