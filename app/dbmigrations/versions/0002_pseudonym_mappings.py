"""pseudonym_mappings: the encrypted real-value table behind masked tokens (D3b, 5.16)

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-06
"""
from alembic import op
import sqlalchemy as sa

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    if 'pseudonym_mappings' in set(sa.inspect(op.get_bind()).get_table_names()):
        return                      # guarded like 0001: safe on a database that already has it
    op.create_table('pseudonym_mappings',
    sa.Column('message_id', sa.String(length=64), nullable=False),
    sa.Column('state_enc', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('message_id')
    )
    with op.batch_alter_table('pseudonym_mappings', schema=None) as batch_op:
        batch_op.create_index('ix_pseudonym_mappings_expires', ['expires_at'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('pseudonym_mappings', schema=None) as batch_op:
        batch_op.drop_index('ix_pseudonym_mappings_expires')
    op.drop_table('pseudonym_mappings')
