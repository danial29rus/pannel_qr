"""Persist QR acquisition duration and shared login rate limits."""
from alembic import op
import sqlalchemy as sa

revision = "0012_qr_timing_login_limits"
down_revision = "0011_external_payment_request"
branch_labels = None
depends_on = None


def upgrade():
    # The historical baseline creates current metadata on a fresh database.
    op.execute("ALTER TABLE transactions ADD COLUMN IF NOT EXISTS qr_acquisition_ms BIGINT")
    op.create_table(
        "login_rate_limits",
        sa.Column("bucket_key", sa.String(80), primary_key=True),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.BigInteger(), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_login_rate_limits_window_start", "login_rate_limits", ["window_start"], if_not_exists=True)


def downgrade():
    op.drop_table("login_rate_limits")
    op.drop_column("transactions", "qr_acquisition_ms")
