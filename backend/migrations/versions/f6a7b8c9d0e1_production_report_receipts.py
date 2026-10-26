"""Atomic unique admission for scheduled production reports."""
from alembic import op
import sqlalchemy as sa

revision = 'f6a7b8c9d0e1'
down_revision = 'e5f6a7b8c9d0'
branch_labels = depends_on = None


def upgrade():
    op.create_table('production_report_receipts',
        sa.Column('id', sa.String(64), primary_key=True),
        sa.Column('org_id', sa.Integer(), nullable=False),
        sa.Column('system_id', sa.Integer(), nullable=False),
        sa.Column('request_id', sa.String(255), nullable=False),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('message_id', sa.Integer(), sa.ForeignKey('system_messages.id', ondelete='SET NULL')),
        sa.Column('created_at', sa.DateTime(), nullable=False))
    op.create_index('ix_production_report_receipts_org_id', 'production_report_receipts', ['org_id'])
    op.create_index('ix_production_report_receipts_system_id', 'production_report_receipts', ['system_id'])


def downgrade():
    op.drop_table('production_report_receipts')
