"""Independent immutable source reports."""
from alembic import op
import sqlalchemy as sa

revision = 'f8c9d0e1f2a3'
down_revision = 'f7b8c9d0e1f2'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('external_reports',
        sa.Column('id', sa.String(), primary_key=True),
        sa.Column('org_id', sa.Integer(), sa.ForeignKey('orgs.id'), nullable=False),
        sa.Column('system_id', sa.Integer(), sa.ForeignKey('systems.id'), nullable=False),
        sa.Column('request_id', sa.String(255), nullable=False),
        sa.Column('report_type', sa.String(), nullable=False),
        sa.Column('title', sa.String(), nullable=False), sa.Column('summary', sa.String(), nullable=False),
        sa.Column('window_start', sa.DateTime()), sa.Column('window_end', sa.DateTime()),
        sa.Column('generated_at', sa.DateTime()), sa.Column('timezone', sa.String(), nullable=False),
        sa.Column('received_at', sa.DateTime(), nullable=False),
        sa.Column('fingerprint', sa.String(), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False), sa.Column('warnings', sa.JSON(), nullable=False),
        sa.Column('supersedes_id', sa.String(), sa.ForeignKey('external_reports.id'), unique=True),
        sa.Column('message_id', sa.Integer(), sa.ForeignKey('system_messages.id'), unique=True),
        sa.Column('migrated', sa.Boolean(), nullable=False),
        sa.UniqueConstraint('org_id', 'system_id', 'request_id', name='uq_external_report_source'))
    for field in ('org_id', 'system_id', 'report_type', 'window_start', 'window_end', 'received_at'):
        op.create_index(f'ix_external_reports_{field}', 'external_reports', [field])


def downgrade():
    op.drop_table('external_reports')
