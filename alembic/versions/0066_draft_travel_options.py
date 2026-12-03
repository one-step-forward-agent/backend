"""Keep the user's itinerary budget selections on the draft."""
import sqlalchemy as sa
from alembic import op

revision = "0066_draft_travel_options"
down_revision = "0065_targeted_team_invite"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("assistant_drafts", sa.Column("travel_options", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("assistant_drafts", "travel_options")
