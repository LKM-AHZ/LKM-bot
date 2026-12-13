"""PostgreSQL document storage: insert, full-text search and delete."""

import uuid
from pathlib import Path

import pytest

from bot.core.db.vec_db.faiss_impl.document_storage import DocumentStorage
from bot.core.utils.bot_path import get_bot_data_path


@pytest.mark.asyncio
async def test_document_storage_round_trip_on_postgres():
    collection = uuid.uuid4().hex
    path = Path(get_bot_data_path()) / "knowledge_base" / collection / "doc.db"
    storage = DocumentStorage(str(path))
    await storage.initialize()
    try:
        await storage.insert_document(
            "doc-1",
            "知识库内容",
            {"kb_doc_id": "kb-1", "chunk_index": 0, "kb_id": "kb-1"},
        )
        hits = await storage.search_sparse(["知识库"], limit=10)
        assert [hit["doc_id"] for hit in hits] == ["doc-1"]

        await storage.delete_document_by_doc_id("doc-1")
        assert await storage.search_sparse(["知识库"], limit=10) == []
    finally:
        await storage.close()
