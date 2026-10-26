"""Durable restart authority and collector-bound dispatch state."""
from alembic import op
import sqlalchemy as sa
revision='d4e5f6a7b8c9'
down_revision='c3d4e5f6a7b'
branch_labels=None
depends_on=None

def upgrade():
    op.create_table('restart_executions',
        sa.Column('id',sa.String(),primary_key=True),
        sa.Column('workflow_id',sa.Integer(),sa.ForeignKey('action_workflows.id'),nullable=False,unique=True),
        sa.Column('org_id',sa.Integer(),nullable=False),sa.Column('system_id',sa.Integer(),nullable=False),
        sa.Column('collector_id',sa.Integer(),nullable=True),sa.Column('journal_id',sa.String(),nullable=False),
        sa.Column('binding',sa.String(),nullable=False),sa.Column('resource',sa.String(),nullable=False),
        sa.Column('phase',sa.String(),nullable=False),sa.Column('envelope',sa.JSON(),nullable=False),
        sa.Column('detail',sa.String(),nullable=False),sa.Column('verification',sa.String(),nullable=False),
        sa.Column('acknowledged_by',sa.Integer(),nullable=True),sa.Column('acknowledgment',sa.String(),nullable=False),
        sa.Column('created_at',sa.DateTime(timezone=True),nullable=False),sa.Column('expires_at',sa.DateTime(timezone=True),nullable=False),
        sa.Column('sent_at',sa.DateTime(timezone=True),nullable=True),sa.Column('updated_at',sa.DateTime(timezone=True),nullable=False))
    for name in ('workflow_id','org_id','system_id','collector_id','resource','phase'):
        op.create_index('ix_restart_executions_'+name,'restart_executions',[name])

def downgrade():op.drop_table('restart_executions')
