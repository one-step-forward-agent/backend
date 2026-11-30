"""Hierarchical shared file storage."""
import sqlalchemy as sa
from alembic import op

revision = "0062_shared_storage"
down_revision = "0061_proactivity"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "shared_storage_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("team_id", sa.Integer(), sa.ForeignKey("teams.id", ondelete="CASCADE")),
        sa.Column("friendship_id", sa.Integer(), sa.ForeignKey("friendships.id", ondelete="CASCADE")),
        sa.Column("parent_id", sa.Integer(), sa.ForeignKey("shared_storage_entries.id", ondelete="CASCADE")),
        sa.Column("cover_id", sa.Integer(), sa.ForeignKey("shared_storage_entries.id", ondelete="SET NULL")),
        sa.Column("uploader_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("theme", sa.String(16), nullable=False, server_default="folder"),
        sa.Column("image_type", sa.String(32)),
        sa.Column("size", sa.Integer()),
        sa.Column("content", sa.LargeBinary()),
        sa.Column("shared_favorite", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("(team_id IS NULL) <> (friendship_id IS NULL)", name="ck_shared_storage_scope"),
    )
    for name in ("team_id", "friendship_id", "parent_id"):
        op.create_index(f"ix_shared_storage_entries_{name}", "shared_storage_entries", [name])
    op.create_table(
        "shared_storage_favorites",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("entry_id", sa.Integer(), sa.ForeignKey("shared_storage_entries.id", ondelete="CASCADE"), primary_key=True),
    )
    op.create_index("ix_shared_storage_favorites_entry_id", "shared_storage_favorites", ["entry_id"])


def downgrade():
    op.drop_table("shared_storage_favorites")
    op.drop_table("shared_storage_entries")
