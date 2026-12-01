"""Store browser product journeys and per-page visit snapshots."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0064_product_journeys"
down_revision = "0063_friend_execution_check"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "product_journeys",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("utm", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    op.create_index("ix_product_journeys_started_at", "product_journeys", ["started_at"])
    op.create_index("ix_product_journeys_user_started", "product_journeys", ["user_id", "started_at"])
    op.create_index("ix_product_journeys_utm", "product_journeys", ["utm"], postgresql_using="gin")
    op.create_table(
        "product_journey_visits",
        sa.Column("journey_id", sa.Uuid(), sa.ForeignKey("product_journeys.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("visit_index", sa.SmallInteger(), primary_key=True),
        sa.Column("page", sa.String(80), nullable=False),
        sa.Column("route", sa.String(120), nullable=False),
        sa.Column("entered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("active_ms", sa.Integer(), nullable=False),
        sa.Column("transition_action", sa.String(120), nullable=True),
        sa.CheckConstraint("visit_index BETWEEN 0 AND 199", name="ck_product_journey_visit_index"),
        sa.CheckConstraint("active_ms BETWEEN 0 AND 86400000", name="ck_product_journey_active_ms"),
    )


def downgrade():
    op.drop_table("product_journey_visits")
    op.drop_table("product_journeys")
