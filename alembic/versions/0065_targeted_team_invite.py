"""Restrict a task setup invitation to its intended recipient."""
import sqlalchemy as sa
from alembic import op

revision = "0065_targeted_team_invite"
down_revision = "0064_product_journeys"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("team_invites", sa.Column(
        "recipient_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"),
    ))
    op.add_column("team_invites", sa.Column(
        "pending_task_id", sa.Integer(), sa.ForeignKey("team_tasks.id", ondelete="SET NULL"),
    ))


def downgrade():
    op.drop_column("team_invites", "pending_task_id")
    op.drop_column("team_invites", "recipient_user_id")
