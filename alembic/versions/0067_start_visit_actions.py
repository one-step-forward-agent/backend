"""Store cumulative landing interactions on the visit that produced them."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0067_start_visit_actions"
down_revision = "0066_draft_travel_options"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("product_journey_visits", sa.Column(
        "start_actions", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb"),
    ))


def downgrade():
    op.drop_column("product_journey_visits", "start_actions")
