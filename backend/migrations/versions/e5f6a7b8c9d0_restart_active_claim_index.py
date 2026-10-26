"""Enforce one unresolved restart per target, including concurrent API workers."""
from alembic import op
import sqlalchemy as sa
revision='e5f6a7b8c9d0'
down_revision='d4e5f6a7b8c9'
branch_labels=None
depends_on=None

def upgrade():
    if 'uq_restart_active_resource' not in {i['name'] for i in sa.inspect(op.get_bind()).get_indexes('restart_executions')}:
        predicate=sa.text("phase IN ('queued','sending','accepted','executing','succeeded','verifying','unknown') AND acknowledged_by IS NULL")
        op.create_index('uq_restart_active_resource','restart_executions',['resource'],unique=True,
            postgresql_where=predicate,sqlite_where=predicate)

def downgrade():
    op.drop_index('uq_restart_active_resource',table_name='restart_executions')
