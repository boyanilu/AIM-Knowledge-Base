"""Keep prepared document extractions resumable on transient event embedding failures."""

from collections.abc import Sequence
from time import perf_counter
from typing import Any

from aimlab.sag import DataEngine
from aimlab.sag.db import SourceEvent
from aimlab.sag.exceptions import VectorSyncError
from aimlab.sag.modules.extract.config import ExtractConfig
from aimlab.sag.modules.extract.saver import EventSaver
from aimlab.sag.utils.batch import batch_upsert_vectors, run_batches, split_batches


def install_event_embedding_recovery(engine: DataEngine) -> None:
    """Install before the first commit on this engine, leaving other SDK instances untouched."""
    extractor = engine._extractor
    if extractor is not None and extractor._saver is None:
        extractor._saver = _DocumentEventSaver(
            session_factory=extractor.session_factory,
            repositories=extractor.repositories,
            embedding=extractor.embedding,
        )


class _DocumentEventSaver(EventSaver):
    """The engine drops retryability when its single-event fallback fails."""

    async def _batch_sync_events(
        self,
        events: list[SourceEvent],
        config: ExtractConfig,
        *,
        reuse_vectors: Any = None,
        preserve_retryability: bool = False,
    ) -> dict[str, Any]:
        # Only guarded commits have stable event IDs and a durable prepared extraction.
        # SAG's separate vector reuse path already propagates provider errors directly.
        if not preserve_retryability or reuse_vectors is not None:
            return await super()._batch_sync_events(
                events, config, reuse_vectors=reuse_vectors, preserve_retryability=preserve_retryability,
            )

        started = perf_counter()
        titles = config.write_plan.write_event_title_vectors

        def content(event: SourceEvent) -> str:
            return f"{event.title}\n\n{event.content[:config.embedding_max_length]}"

        async def embed_batch(
            _index: int, batch: Sequence[SourceEvent],
        ) -> tuple[list[dict[str, Any]], list[tuple[str, bool]]]:
            try:
                title_vectors = (
                    await self.embedding.batch_generate([e.title for e in batch]) if titles else [None] * len(batch)
                )
                content_vectors = await self.embedding.batch_generate([content(e) for e in batch])
                documents = [
                    self._build_event_document(event, title, vector)
                    for event, title, vector in zip(batch, title_vectors, content_vectors, strict=True)
                ]
                return documents, []
            except Exception as exc:
                self.logger.warning("事件向量批量生成失败，逐条重试", extra={"error_type": type(exc).__name__})

            documents, failures = [], []
            for event in batch:
                try:
                    title = await self.embedding.generate(event.title) if titles else None
                    vector = await self.embedding.generate(content(event))
                    documents.append(self._build_event_document(event, title, vector))
                except Exception as exc:
                    failures.append((str(event.id), getattr(exc, "retryable", False) is True))
            return documents, failures

        batches = await run_batches(
            split_batches(events, config.embedding_batch_size), embed_batch, concurrency=config.embedding_concurrency,
        )
        failures = [failure for _, failed in batches for failure in failed]
        # Classify all final failures before a partial write can mask an embedding error.
        if failures:
            raise VectorSyncError(
                provider=self._event_repo.vector_store.provider,
                collection=self._event_repo.INDEX_NAME,
                failed_ids=[event_id for event_id, _ in failures],
                reason="embedding generation failed",
                retryable=all(retryable for _, retryable in failures),
            )
        result = await batch_upsert_vectors(
            documents=[doc for documents, _ in batches for doc in documents],
            repository=self._event_repo,
            collection=self._event_repo.INDEX_NAME,
            batch_size=config.vector_batch_size,
            concurrency=config.vector_write_concurrency,
            preserve_retryability=True,
        )
        return {
            "total": len(events),
            "indexed": result["indexed"],
            "embedding_failed": 0,
            "vector_failed": result["failed"],
            "time": f"{perf_counter() - started:.2f}s",
        }
