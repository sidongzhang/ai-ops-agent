"""Per-operation password confirmation metadata and durable throttling."""
from alembic import op
import sqlalchemy as sa
revision='f7b8c9d0e1f2'
down_revision='f6a7b8c9d0e1'
branch_labels=None
depends_on=None

def upgrade():
    op.create_table('operation_confirmations', sa.Column('id',sa.String(),primary_key=True),
        sa.Column('workflow_id',sa.Integer(),sa.ForeignKey('action_workflows.id'),nullable=False,unique=True),
        sa.Column('org_id',sa.Integer(),nullable=False),sa.Column('system_id',sa.Integer(),nullable=False),
        sa.Column('source',sa.String(),nullable=False),sa.Column('actor_id',sa.String(),nullable=False),
        sa.Column('binding',sa.String(),nullable=False),sa.Column('claims',sa.JSON(),nullable=False),
        sa.Column('created_at',sa.DateTime(),nullable=False),sa.Column('expires_at',sa.DateTime(),nullable=False))
    op.create_table('operation_password_guards',sa.Column('user_id',sa.Integer(),sa.ForeignKey('users.id'),primary_key=True),
        sa.Column('failures',sa.Integer(),nullable=False),sa.Column('window_start',sa.DateTime(),nullable=False))

def downgrade():
    op.drop_table('operation_password_guards')
    op.drop_table('operation_confirmations')
