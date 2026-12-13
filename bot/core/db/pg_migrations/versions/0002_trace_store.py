"""Create the shared diagnostic trace schema."""

from alembic import op
from sqlalchemy import text

revision = "0002_trace_store"
down_revision = "0001_shared_bot_state"
branch_labels = None
depends_on = None


def upgrade():
    """Create the ``bot_trace`` schema used by every replica."""
    from bot.core.utils.trace_store import TRACE_SCHEMA_DDL

    for statement in TRACE_SCHEMA_DDL:
        op.execute(text(statement))


def downgrade():
    """Require explicit restore instead of silently destroying trace history."""
    raise RuntimeError("Restore a PostgreSQL backup to roll back the bot schema")
