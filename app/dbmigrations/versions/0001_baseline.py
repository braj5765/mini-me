"""baseline: the schema as of Dev 7b

Revision ID: 0001
Revises: 
Create Date: 2026-12-05 23:44:34.471740
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Every step is guarded: a database that was already created by `create_all` (everything before D1b) is
    # stamped at this revision by app/dbmigrations/__init__.py, and a half-created one can be finished safely.
    existing = set(sa.inspect(op.get_bind()).get_table_names())

    if 'api_tokens' not in existing:
        op.create_table('api_tokens',
        sa.Column('token_id', sa.String(length=16), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('name', sa.String(length=80), nullable=False),
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('token_prefix', sa.String(length=16), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint('token_id'),
        sa.UniqueConstraint('token_hash')
        )

    if 'events' not in existing:
        op.create_table('events',
        sa.Column('event_id', sa.String(length=36), nullable=False),
        sa.Column('idempotency_key', sa.String(length=200), nullable=False),
        sa.Column('event_name', sa.String(length=64), nullable=False),
        sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('recorded_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('session_id', sa.String(length=64), nullable=True),
        sa.Column('device_type', sa.String(length=16), nullable=True),
        sa.Column('channel', sa.String(length=16), nullable=True),
        sa.Column('domain', sa.String(length=64), nullable=True),
        sa.Column('contact_type', sa.String(length=32), nullable=True),
        sa.Column('app_version', sa.String(length=32), nullable=False),
        sa.Column('self_model_version', sa.String(length=64), nullable=True),
        sa.Column('message_id', sa.String(length=64), nullable=True),
        sa.Column('mode', sa.String(length=8), nullable=True),
        sa.Column('classifier_version', sa.String(length=64), nullable=True),
        sa.Column('payload', sa.JSON().with_variant(postgresql.JSONB(), 'postgresql'), nullable=False),
        sa.PrimaryKeyConstraint('event_id'),
        sa.UniqueConstraint('idempotency_key')
        )
        with op.batch_alter_table('events', schema=None) as batch_op:
            batch_op.create_index('ix_events_message', ['message_id'], unique=False)
            batch_op.create_index('ix_events_name_time', ['event_name', 'occurred_at'], unique=False)

    if 'item_tags' not in existing:
        op.create_table('item_tags',
        sa.Column('message_id', sa.String(length=64), nullable=False),
        sa.Column('tag_id', sa.String(length=16), nullable=False),
        sa.Column('tagged_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('message_id')
        )

    if 'message_records' not in existing:
        op.create_table('message_records',
        sa.Column('message_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('channel', sa.String(length=16), nullable=True),
        sa.Column('domain', sa.String(length=64), nullable=True),
        sa.Column('contact_type', sa.String(length=32), nullable=True),
        sa.Column('contact_pseudonym', sa.String(length=32), nullable=True),
        sa.Column('incoming_text', sa.Text(), nullable=True),
        sa.Column('incoming_text_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('draft_text', sa.Text(), nullable=True),
        sa.Column('rationale', sa.Text(), nullable=True),
        sa.Column('confidence', sa.Float(), nullable=True),
        sa.Column('sent_text', sa.Text(), nullable=True),
        sa.Column('outcome', sa.String(length=16), nullable=False),
        sa.Column('edit_class', sa.String(length=16), nullable=True),
        sa.Column('signal', sa.String(length=24), nullable=True),
        sa.Column('autonomy_decision', sa.String(length=32), nullable=True),
        sa.Column('hard_limit', sa.String(length=16), nullable=True),
        sa.Column('topic_triggered', sa.String(length=200), nullable=True),
        sa.Column('shown_state', sa.String(length=8), nullable=True),
        sa.Column('time_to_action_ms', sa.Integer(), nullable=True),
        sa.Column('device_type', sa.String(length=16), nullable=True),
        sa.Column('classifier_version', sa.String(length=64), nullable=True),
        sa.Column('mode', sa.String(length=8), nullable=True),
        sa.Column('scorable', sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint('message_id')
        )
        with op.batch_alter_table('message_records', schema=None) as batch_op:
            batch_op.create_index('ix_msg_channel_created', ['channel', 'created_at'], unique=False)

    if 'self_model_items' not in existing:
        op.create_table('self_model_items',
        sa.Column('item_id', sa.String(length=32), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('layer', sa.String(length=16), nullable=False),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('source', sa.String(length=32), nullable=False),
        sa.Column('source_ref', sa.String(length=200), nullable=True),
        sa.Column('status', sa.String(length=12), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('item_id')
        )
        with op.batch_alter_table('self_model_items', schema=None) as batch_op:
            batch_op.create_index('ix_selfmodel_layer_status', ['layer', 'status'], unique=False)

    if 'sender_tags' not in existing:
        op.create_table('sender_tags',
        sa.Column('tag_id', sa.String(length=16), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('label_enc', sa.Text(), nullable=False),
        sa.Column('kind', sa.String(length=12), nullable=False),
        sa.Column('domain', sa.String(length=64), nullable=False),
        sa.Column('pseudonym', sa.String(length=32), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint('tag_id'),
        sa.UniqueConstraint('pseudonym')
        )

    if 'telegram_threads' not in existing:
        op.create_table('telegram_threads',
        sa.Column('message_id', sa.String(length=64), nullable=False),
        sa.Column('chat_id', sa.String(length=32), nullable=False),
        sa.Column('incoming_tg_msg_id', sa.Integer(), nullable=True),
        sa.Column('prompt_tg_msg_id', sa.Integer(), nullable=True),
        sa.Column('state', sa.String(length=16), nullable=False),
        sa.Column('shown_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('deadline_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('message_id')
        )
        with op.batch_alter_table('telegram_threads', schema=None) as batch_op:
            batch_op.create_index('ix_tgthreads_prompt', ['chat_id', 'prompt_tg_msg_id'], unique=False)
            batch_op.create_index('ix_tgthreads_state_deadline', ['state', 'deadline_at'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('telegram_threads', schema=None) as batch_op:
        batch_op.drop_index('ix_tgthreads_state_deadline')
        batch_op.drop_index('ix_tgthreads_prompt')

    op.drop_table('telegram_threads')
    op.drop_table('sender_tags')
    with op.batch_alter_table('self_model_items', schema=None) as batch_op:
        batch_op.drop_index('ix_selfmodel_layer_status')

    op.drop_table('self_model_items')
    with op.batch_alter_table('message_records', schema=None) as batch_op:
        batch_op.drop_index('ix_msg_channel_created')

    op.drop_table('message_records')
    op.drop_table('item_tags')
    with op.batch_alter_table('events', schema=None) as batch_op:
        batch_op.drop_index('ix_events_name_time')
        batch_op.drop_index('ix_events_message')

    op.drop_table('events')
    op.drop_table('api_tokens')
