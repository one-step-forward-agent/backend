"""Allow a separate execution check preference for each friend."""
import sqlalchemy as sa
from alembic import op

revision = "0063_friend_execution_check"
down_revision = "0062_shared_storage"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("friendships", sa.Column("check_default", sa.Boolean(), nullable=True))


def downgrade():
    op.drop_column("friendships", "check_default")
