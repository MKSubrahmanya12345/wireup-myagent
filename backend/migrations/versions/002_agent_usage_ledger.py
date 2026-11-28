"""Agent usage ledger: provider/project/token/cost columns on threads+messages.

Revision ID: 002_agent_usage
Revises: 001_initial
Additive only (the app also backfills missing columns on boot, so running
this migration is optional where it has already been applied by `init_db`).
"""

from alembic import op
import sqlalchemy as sa

revision = '002_agent_usage'
down_revision = '001_initial'
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {column['name'] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    thread_cols = _columns('agent_threads')
    if 'project_id' not in thread_cols:
        op.add_column('agent_threads', sa.Column('project_id', sa.String(64), nullable=True))
    if 'project_name' not in thread_cols:
        op.add_column('agent_threads', sa.Column('project_name', sa.String(200), nullable=True))

    message_cols = _columns('agent_messages')
    for name, column in (
        ('project_id', sa.Column('project_id', sa.String(64), nullable=True)),
        ('project_name', sa.Column('project_name', sa.String(200), nullable=True)),
        ('provider', sa.Column('provider', sa.String(50), nullable=False, server_default='opencode')),
        ('input_tokens', sa.Column('input_tokens', sa.Integer(), nullable=False, server_default='0')),
        ('output_tokens', sa.Column('output_tokens', sa.Integer(), nullable=False, server_default='0')),
        ('reasoning_tokens', sa.Column('reasoning_tokens', sa.Integer(), nullable=False, server_default='0')),
        ('cache_read_tokens', sa.Column('cache_read_tokens', sa.Integer(), nullable=False, server_default='0')),
        ('cache_write_tokens', sa.Column('cache_write_tokens', sa.Integer(), nullable=False, server_default='0')),
        ('cost_usd', sa.Column('cost_usd', sa.Float(), nullable=True)),
    ):
        if name not in message_cols:
            op.add_column('agent_messages', column)
    op.create_index('ix_agent_messages_created_at', 'agent_messages', ['created_at'], if_not_exists=True)
    op.create_index('ix_agent_messages_project_id', 'agent_messages', ['project_id'], if_not_exists=True)


def downgrade() -> None:
    op.drop_index('ix_agent_messages_project_id', table_name='agent_messages')
    op.drop_index('ix_agent_messages_created_at', table_name='agent_messages')
    for name in ('cost_usd', 'cache_write_tokens', 'cache_read_tokens', 'reasoning_tokens',
                 'output_tokens', 'input_tokens', 'provider', 'project_name', 'project_id'):
        op.drop_column('agent_messages', name)
    op.drop_column('agent_threads', 'project_name')
    op.drop_column('agent_threads', 'project_id')
