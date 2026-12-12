from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    import faiss


class EmbeddingStorage:
    def __init__(self, dimension: int, path: str | None = None) -> None:
        try:
            import faiss
        except ImportError:
            raise ImportError(
                "faiss 未安装。请使用 'pip install faiss-cpu' 或 'pip install faiss-gpu' 安装。",
            )
        self.dimension = dimension
        self.path = path
        self.index = None
        if path and os.path.exists(path):
            self.index = self._read_index(path)
        else:
            if dimension <= 0:
                raise ValueError(
                    f"无效的嵌入向量维度: {dimension}。请检查该知识库使用的 Embedding "
                    "Provider 是否正确配置了 embedding_dimensions。",
                )
            base_index = faiss.IndexFlatL2(dimension)
            self.index = faiss.IndexIDMap(base_index)

    @staticmethod
    def _read_index(path: str) -> faiss.Index:
        """读取 Faiss 索引。"""
        import faiss

        return faiss.read_index(path)

    @staticmethod
    def _write_index(index: faiss.Index, path: str) -> None:
        """保存 Faiss 索引。"""
        import faiss

        dirname = os.path.dirname(path)
        if dirname:
            os.makedirs(dirname, exist_ok=True)

        temporary = path + "." + uuid.uuid4().hex + ".tmp"
        try:
            faiss.write_index(index, temporary)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    async def insert(self, vector: np.ndarray, id: int) -> None:
        """插入向量"""
        assert self.index is not None, "FAISS index is not initialized."
        if vector.shape[0] != self.dimension:
            raise ValueError(
                f"向量维度不匹配, 期望: {self.dimension}, 实际: {vector.shape[0]}",
            )
        await asyncio.to_thread(self._mutate, "add_with_ids", vector.reshape(1, -1), np.array([id], dtype=np.int64))

    async def insert_batch(self, vectors: np.ndarray, ids: list[int]) -> None:
        """批量插入向量"""
        assert self.index is not None, "FAISS index is not initialized."
        if len(vectors.shape) != 2:
            raise ValueError(
                f"向量必须是二维数组, 当前维度: {len(vectors.shape)}",
            )
        if vectors.shape[1] != self.dimension:
            raise ValueError(
                f"向量维度不匹配, 期望: {self.dimension}, 实际: {vectors.shape[1]}",
            )
        await asyncio.to_thread(self._mutate, "add_with_ids", vectors, np.array(ids, dtype=np.int64))

    async def search(self, vector: np.ndarray, k: int) -> tuple:
        """搜索向量

        接受 1D (d,) 或 2D (1, d) 向量，自动展平为 Faiss 期望的 (1, d)。
        """
        assert self.index is not None, "FAISS index is not initialized."
        vector = np.asarray(vector, dtype=np.float32).ravel()
        if vector.shape[0] != self.dimension:
            raise ValueError(
                f"向量维度不匹配, 期望: {self.dimension}, 实际: {vector.shape[0]}",
            )
        return await asyncio.to_thread(self._search, vector.reshape(1, -1), k)

    async def delete(self, ids: list[int]) -> None:
        """删除向量

        删除不存在的 ID 时 Faiss 会抛 RuntimeError。
        由于 remove_ids 为幂等操作，此处忽略该错误。
        """
        assert self.index is not None, "FAISS index is not initialized."
        await asyncio.to_thread(self._mutate, "remove_ids", np.array(ids, dtype=np.int64))

    @contextmanager
    def _locked_index(self):
        if not self.path:
            yield
            return
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with FileLock(self.path + ".lock", timeout=30):
            if os.path.exists(self.path):
                self.index = self._read_index(self.path)
            yield

    def _mutate(self, method, *args):
        with self._locked_index():
            getattr(self.index, method)(*args)
            if self.path:
                self._write_index(self.index, self.path)

    def _search(self, vector, k):
        with self._locked_index():
            return self.index.search(vector, k)

    async def save_index(self) -> None:
        """保存索引"""
        if self.index is None or not self.path:
            return
        self._write_index(self.index, self.path)
