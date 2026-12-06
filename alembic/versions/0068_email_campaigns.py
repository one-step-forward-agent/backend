"""Durable admin email campaigns and per-user delivery state."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0068_email_campaigns"
down_revision = "0067_start_visit_actions"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "email_campaigns",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("html", sa.Text(), nullable=False),
        sa.Column("audience", postgresql.JSONB(), nullable=False),
        sa.Column("recipient_count", sa.Integer(), nullable=False),
    )
    op.create_table(
        "email_deliveries",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("campaign_id", sa.Integer(), sa.ForeignKey("email_campaigns.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("campaign_id", "user_id", name="uq_email_campaign_user"),
        sa.CheckConstraint("status IN ('draft','pending','sending','sent','failed','unknown','skipped')", name="ck_email_delivery_status"),
    )
    op.create_index("ix_email_delivery_queue", "email_deliveries", ["status", "id"])
    op.create_index("ix_email_deliveries_user_id", "email_deliveries", ["user_id"])


def downgrade():
    op.drop_table("email_deliveries")
    op.drop_table("email_campaigns")
