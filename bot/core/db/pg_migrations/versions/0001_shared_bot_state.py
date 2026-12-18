"""Create the PostgreSQL bot schema and cross-replica execution ledger."""

from alembic import op
from sqlalchemy import text
from sqlmodel import SQLModel

revision = "0001_shared_bot_state"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    """Create application, knowledge metadata and trace schema under the external lock."""
    from bot.core.db.schema import register_models
    from bot.core.knowledge_base.models import BaseKBModel

    register_models()
    connection = op.get_bind()
    SQLModel.metadata.create_all(connection, tables=[table for name, table in SQLModel.metadata.tables.items() if name != "conversations"])
    BaseKBModel.metadata.create_all(connection)
    op.execute("CREATE TABLE IF NOT EXISTS button_callbacks (token TEXT PRIMARY KEY,payload TEXT NOT NULL)")
    op.execute("""CREATE TABLE IF NOT EXISTS bot_execution_claims (
        namespace TEXT NOT NULL,identity TEXT NOT NULL,expires_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY(namespace,identity))""")
    op.execute("""CREATE TABLE IF NOT EXISTS bot_import_progress (
        source TEXT NOT NULL,table_name TEXT NOT NULL,imported_rows BIGINT NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),PRIMARY KEY(source,table_name))""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_bot_execution_claims_expiry ON bot_execution_claims(expires_at)")
    for name, expression, predicate in (
        ("ix_context_plugin_live", "conversation_ref,seq", "type='context.rebased' AND payload::jsonb->>'origin'='plugin' AND payload IS NOT NULL"),
        ("ix_context_snapshot_source", "conversation_ref,(payload::jsonb->>'source_event_id')", "type='context.rebased' AND payload::jsonb->>'reason'='snapshot' AND payload::jsonb->>'origin'='system'"),
        *[("ix_context_"+kind.replace(".", "_"), f"conversation_ref,(payload::jsonb->>'{field}')", f"type='{kind}'") for kind, field in (("turn.started", "base_leaf_event_id"), ("request.started", "context_leaf_event_id"), ("turn.finished", "turn_id"), ("request.finished", "request_id"))],
    ):
        op.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON conversation_events ({expression}) WHERE {predicate}"))

    from bot.core.utils.trace_store import TRACE_SCHEMA_DDL

    for statement in TRACE_SCHEMA_DDL:
        op.execute(text(statement))


def downgrade():
    """Require explicit restore instead of silently destroying bot state."""
    raise RuntimeError("Restore a PostgreSQL backup to roll back the bot schema")
