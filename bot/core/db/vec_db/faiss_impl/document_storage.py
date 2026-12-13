import hashlib
import json
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from sqlalchemy import Column, DateTime, Text
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import Field, MetaData, SQLModel, col, func, select, text

from bot.core import logger
from bot.core.db.dialect import SCHEMA_LOCK
from bot.core.knowledge_base.retrieval.tokenizer import (
    load_stopwords,
    tokenize_text,
)

# SQLModel annotates `Field(sa_type=...)` as a type, but the value is handed to
# `Column(...)`, which accepts an instance just as well. Keep the explicit instance
# so timestamps stay naive DATETIME instead of SQLModel's inferred UTCDateTime.
_NAIVE_DATETIME = cast(type[Any], DateTime(timezone=False))


class BaseDocModel(SQLModel, table=False):
    metadata = MetaData()


class Document(BaseDocModel, table=True):
    """SQLModel for documents table."""

    __tablename__ = "documents"  # type: ignore

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    doc_id: str = Field(nullable=False, unique=True)
    text: str = Field(nullable=False)
    metadata_: str | None = Field(default=None, sa_column=Column("metadata", Text))
    search_text: str | None = Field(default=None, sa_column=Column("search_text", Text))
    # Retain the legacy local timestamps without reinterpreting them as UTC.
    created_at: datetime | None = Field(default=None, sa_type=_NAIVE_DATETIME)
    updated_at: datetime | None = Field(default=None, sa_type=_NAIVE_DATETIME)


class DocumentStorage:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        from bot.core import db_helper
        from bot.core.utils.bot_path import get_bot_data_path

        relative = (
            Path(db_path)
            .resolve()
            .relative_to(Path(get_bot_data_path()).resolve())
            .as_posix()
        )
        self._schema = "bot_vec_" + hashlib.sha256(relative.encode()).hexdigest()[:24]
        self.DATABASE_URL = db_helper.DATABASE_URL
        self._root_engine = db_helper.engine
        self.engine: AsyncEngine | None = None
        self.async_session_maker: sessionmaker | None = None
        self._stopwords: set[str] | None = None

    async def initialize(self) -> None:
        """Create the documents table and full-text index in a dedicated schema."""
        async with self._root_engine.begin() as conn:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(:key)"), {"key": SCHEMA_LOCK}
            )
            await conn.execute(
                text(f'CREATE SCHEMA IF NOT EXISTS "{self._schema}"')
            )
        await self.connect()
        async with self.engine.begin() as conn:  # type: ignore
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(:key)"), {"key": SCHEMA_LOCK}
            )
            await conn.run_sync(BaseDocModel.metadata.create_all)
            await conn.execute(
                text("ALTER TABLE documents ADD COLUMN IF NOT EXISTS search_text TEXT")
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_documents_search "
                    "ON documents USING gin "
                    "(to_tsvector('simple', coalesce(search_text, text)))"
                )
            )
            for field in ("kb_doc_id", "user_id"):
                await conn.execute(
                    text(
                        f"CREATE INDEX IF NOT EXISTS idx_documents_{field} "
                        f"ON documents ((metadata::jsonb->>'{field}'))"
                    )
                )

    async def connect(self) -> None:
        """Connect to the collection schema."""
        if self.engine is None:
            self.engine = create_async_engine(
                self.DATABASE_URL,
                echo=False,
                future=True,
                pool_pre_ping=True,
                connect_args={"options": f"-csearch_path={self._schema}"},
            )
            self.async_session_maker = sessionmaker(
                self.engine,  # type: ignore
                class_=AsyncSession,
                expire_on_commit=False,
            )  # type: ignore

    @asynccontextmanager
    async def get_session(self):
        """Context manager for database sessions."""
        async with self.async_session_maker() as session:  # type: ignore
            yield session

    @property
    def stopwords(self) -> set[str]:
        """Return the shared CJK stopword set for tokenized search text."""
        if self._stopwords is None:
            stopwords_path = (
                Path(__file__).parents[3]
                / "knowledge_base"
                / "retrieval"
                / "hit_stopwords.txt"
            )
            self._stopwords = load_stopwords(stopwords_path)
        return self._stopwords

    def _search_text(self, content: str) -> str:
        """Tokenize document text so PostgreSQL can match Chinese terms."""
        return " ".join(tokenize_text(content, self.stopwords))

    async def _sync_sequence(self, session: AsyncSession) -> None:
        """Advance the identity sequence after inserts with explicit IDs."""
        await session.execute(
            text(
                "SELECT setval(pg_get_serial_sequence('documents','id'), "
                "GREATEST((SELECT COALESCE(MAX(id), 0) FROM documents), 1))"
            )
        )

    async def get_documents(
        self,
        metadata_filters: dict,
        ids: list | None = None,
        offset: int | None = 0,
        limit: int | None = 100,
    ) -> list[dict]:
        """Retrieve documents by metadata filters and ids.

        Args:
            metadata_filters (dict): The metadata filters to apply.
            ids (list | None): Optional list of document IDs to filter.
            offset (int | None): Offset for pagination.
            limit (int | None): Limit for pagination.

        Returns:
            list: The list of documents that match the filters.

        """
        if self.engine is None:
            logger.warning(
                "Database connection is not initialized, returning empty result",
            )
            return []

        async with self.get_session() as session:
            query = select(Document)

            for key, val in metadata_filters.items():
                query = query.where(
                    sql_cast(Document.metadata_, JSONB)[key].astext == str(val),
                ).params(**{f"filter_{key}": val})

            if ids is not None and len(ids) > 0:
                valid_ids = [int(i) for i in ids if i != -1]
                if valid_ids:
                    query = query.where(col(Document.id).in_(valid_ids))

            if limit is not None:
                query = query.limit(limit)
            if offset is not None:
                query = query.offset(offset)

            result = await session.execute(query)
            documents = result.scalars().all()

            return [self._document_to_dict(doc) for doc in documents]

    async def insert_document(
        self,
        doc_id: str,
        text: str,
        metadata: dict,
        *,
        integer_id: int | None = None,
    ) -> int:
        """Insert a single document and return its integer ID.

        Args:
            doc_id (str): The document ID (UUID string).
            text (str): The document text.
            metadata (dict): The document metadata.
            integer_id (int | None): Original integer ID when restoring a backup.
                Defaults to automatic ID allocation for new documents.

        Returns:
            int: The integer ID of the inserted document.

        """
        assert self.engine is not None, "Database connection is not initialized."

        async with self.get_session() as session, session.begin():
            document = Document(
                id=integer_id,
                doc_id=doc_id,
                text=text,
                metadata_=json.dumps(metadata),
                search_text=self._search_text(text),
                created_at=datetime.now(),
                updated_at=datetime.now(),
            )
            session.add(document)
            await session.flush()  # Flush to get the ID
            if integer_id is not None:
                await self._sync_sequence(session)
            return document.id  # type: ignore

    async def insert_documents_batch(
        self,
        doc_ids: list[str],
        texts: list[str],
        metadatas: list[dict],
    ) -> list[int]:
        """Batch insert documents and return their integer IDs.

        Args:
            doc_ids (list[str]): List of document IDs (UUID strings).
            texts (list[str]): List of document texts.
            metadatas (list[dict]): List of document metadata.

        Returns:
            list[int]: List of integer IDs of the inserted documents.

        """
        assert self.engine is not None, "Database connection is not initialized."

        async with self.get_session() as session, session.begin():
            import json

            documents = []
            for doc_id, text, metadata in zip(doc_ids, texts, metadatas):
                document = Document(
                    doc_id=doc_id,
                    text=text,
                    metadata_=json.dumps(metadata),
                    search_text=self._search_text(text),
                    created_at=datetime.now(),
                    updated_at=datetime.now(),
                )
                documents.append(document)
                session.add(document)

            await session.flush()  # Flush to get all IDs
            return [doc.id for doc in documents]  # type: ignore

    async def delete_document_by_doc_id(self, doc_id: str) -> None:
        """Delete a document by its doc_id.

        Args:
            doc_id (str): The doc_id of the document to delete.

        """
        assert self.engine is not None, "Database connection is not initialized."

        async with self.get_session() as session, session.begin():
            query = select(Document).where(col(Document.doc_id) == doc_id)
            result = await session.execute(query)
            document = result.scalar_one_or_none()

            if document:
                await session.delete(document)

    async def get_document_by_doc_id(self, doc_id: str):
        """Retrieve a document by its doc_id.

        Args:
            doc_id (str): The doc_id of the document to retrieve.

        Returns:
            dict: The document data or None if not found.

        """
        assert self.engine is not None, "Database connection is not initialized."

        async with self.get_session() as session:
            query = select(Document).where(col(Document.doc_id) == doc_id)
            result = await session.execute(query)
            document = result.scalar_one_or_none()

            if document:
                return self._document_to_dict(document)
            return None

    async def update_document_by_doc_id(self, doc_id: str, new_text: str) -> None:
        """Update a document by its doc_id.

        Args:
            doc_id (str): The doc_id.
            new_text (str): The new text to update the document with.

        """
        assert self.engine is not None, "Database connection is not initialized."

        async with self.get_session() as session, session.begin():
            query = select(Document).where(col(Document.doc_id) == doc_id)
            result = await session.execute(query)
            document = result.scalar_one_or_none()

            if document:
                document.text = new_text
                document.search_text = self._search_text(new_text)
                document.updated_at = datetime.now()
                session.add(document)

    async def delete_documents(self, metadata_filters: dict) -> None:
        """Delete documents by their metadata filters.

        Args:
            metadata_filters (dict): The metadata filters to apply.

        """
        if self.engine is None:
            logger.warning(
                "Database connection is not initialized, skipping delete operation",
            )
            return

        async with self.get_session() as session, session.begin():
            query = select(Document)

            for key, val in metadata_filters.items():
                query = query.where(
                    sql_cast(Document.metadata_, JSONB)[key].astext == str(val),
                ).params(**{f"filter_{key}": val})

            result = await session.execute(query)
            documents = result.scalars().all()

            for doc in documents:
                await session.delete(doc)

    async def count_documents(self, metadata_filters: dict | None = None) -> int:
        """Count documents in the database.

        Args:
            metadata_filters (dict | None): Metadata filters to apply.

        Returns:
            int: The count of documents.

        """
        if self.engine is None:
            logger.warning("Database connection is not initialized, returning 0")
            return 0

        async with self.get_session() as session:
            query = select(func.count(col(Document.id)))

            if metadata_filters:
                for key, val in metadata_filters.items():
                    query = query.where(
                        sql_cast(Document.metadata_, JSONB)[key].astext == str(val)
                    ).params(**{f"filter_{key}": val})

            result = await session.execute(query)
            count = result.scalar_one_or_none()
            return count if count is not None else 0

    async def search_sparse(
        self,
        query_tokens: list[str],
        limit: int,
    ) -> list[dict]:
        """Search chunks with PostgreSQL full-text ranking."""
        if limit <= 0:
            return []
        if not [token for token in query_tokens if token.strip()]:
            return []
        async with self.get_session() as session:
            rows = await session.execute(
                text("""SELECT id,doc_id,text,metadata,created_at,updated_at,
                -ts_rank_cd(
                    to_tsvector('simple', coalesce(search_text, text)),
                    websearch_to_tsquery('simple',:query)) AS score
                FROM documents
                WHERE to_tsvector('simple', coalesce(search_text, text))
                    @@ websearch_to_tsquery('simple',:query)
                ORDER BY score,id LIMIT :limit"""),
                {"query": " OR ".join(query_tokens), "limit": limit},
            )
            return [dict(row) for row in rows.mappings()]

    async def get_user_ids(self) -> list[str]:
        """Retrieve all user IDs from the documents table.

        Returns:
            list: A list of user IDs.

        """
        assert self.engine is not None, "Database connection is not initialized."

        async with self.get_session() as session:
            query = text(
                "SELECT DISTINCT user_id FROM documents WHERE user_id IS NOT NULL",
            )
            result = await session.execute(query)
            rows = result.fetchall()
            return [row[0] for row in rows]

    def _document_to_dict(self, document: Document) -> dict:
        """Convert a Document model to a dictionary.

        Args:
            document (Document): The document to convert.

        Returns:
            dict: The converted dictionary.

        """
        return {
            "id": document.id,
            "doc_id": document.doc_id,
            "text": document.text,
            "metadata": document.metadata_,
            "created_at": document.created_at.isoformat()
            if isinstance(document.created_at, datetime)
            else document.created_at,
            "updated_at": document.updated_at.isoformat()
            if isinstance(document.updated_at, datetime)
            else document.updated_at,
        }

    async def tuple_to_dict(self, row):
        """Convert a tuple to a dictionary.

        Args:
            row (tuple): The row to convert.

        Returns:
            dict: The converted dictionary.

        Note: This method is kept for backward compatibility but is no longer used internally.

        """
        return {
            "id": row[0],
            "doc_id": row[1],
            "text": row[2],
            "metadata": row[3],
            "created_at": row[4],
            "updated_at": row[5],
        }

    async def close(self) -> None:
        """Close the shared-schema connection."""
        if self.engine:
            await self.engine.dispose()
            self.engine = None
            self.async_session_maker = None
