"""Exercise source versions against a disposable API, SQLite and LanceDB.

Run from apps/api with Python 3.12, for example:

    uv run --frozen python scripts/benchmark_source_versions.py --documents 100 --chunks 10
    uv run --frozen python scripts/benchmark_source_versions.py --serve 3354

Only the published input fixture and embedding responses are synthetic. Timed
operations use the normal HTTP routes and job queue. Verification and fixture
preparation run outside each measured interval. No user data or model is needed.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import secrets
import shutil
import socket
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx
import uvicorn
from fastapi.responses import JSONResponse

API = Path(__file__).resolve().parents[1]
TOPICS = (
    ("产品需求评审规范", "需求说明与验收标准"),
    ("交互设计与组件规范", "交互原型与组件状态表"),
    ("接口设计约定", "接口文档与响应示例"),
    ("测试用例编写指南", "回归用例与测试数据"),
    ("版本发布检查清单", "上线计划与回滚步骤"),
    ("故障复盘与应急流程", "故障时间线与修复方案"),
)
SECTIONS = (
    ("适用范围", "本章介绍如何维护{subject}，供产品、研发和测试团队共同使用。"),
    ("评审准备", "请在评审前一天共享{subject}，标出上次评审后发生的变更。"),
    ("责任分工", "项目负责人指定一名主笔和一名复核人，共同维护{subject}。"),
    ("检查步骤", "按用户操作顺序核对{subject}，逐项确认前置条件与预期结果。"),
    ("风险识别", "检查{subject}是否覆盖网络中断、权限不足和重复提交等情形。"),
    ("反馈收集", "在{subject}中标注疑问，附上复现步骤和对应的界面截图。"),
    ("问题跟踪", "将影响交付的问题写入任务看板，在{subject}中保留任务链接。"),
    ("验收", "验收人员独立走查{subject}，记录验证环境、日期和遗留问题。"),
    ("发布", "发布前归档{subject}，将归档链接写入发布说明，便于值班人员查阅。"),
    ("持续改进", "每月复核{subject}，移除失效内容，补充用户反馈中的新场景。"),
)


def isolate(root: Path, url: str, dimensions: int, web_port: int) -> None:
    # Pydantic resolves .env against cwd on the first sag_api import.
    os.chdir(root)
    shutil.copyfile(API / ".env.example", root / ".env")
    sys.path.insert(0, str(API))
    for key in list(os.environ):
        if key.upper().startswith(("SAG_", "OPENAI_", "ANTHROPIC_", "LITELLM_", "AZURE_")):
            del os.environ[key]
    os.environ.update(
        SAG_ENVIRONMENT="dev", SAG_DEBUG="false", SAG_SECRET_KEY=secrets.token_hex(32), SAG_AUTH_MODE="local",
        SAG_CORS_ORIGINS=f"http://localhost:{web_port},http://127.0.0.1:{web_port}",
        SAG_DATABASE_URL=f"sqlite+aiosqlite:///{root.as_posix()}/app.db?timeout=30",
        SAG_DATA_DIR=str(root / "engine"), SAG_UPLOAD_DIR=str(root / "uploads"),
        SAG_DSH_CONNECTION_FILE=str(root / "dsh.json"), SAG_DSH_LOCAL_DISCOVERY="false",
        SAG_SAG_VECTOR_PROVIDER="lancedb", SAG_SAG_RELATIONAL_PROVIDER="sqlite", SAG_ENGINE_WARMUP_COUNT="0",
        SAG_EMBEDDING_MODEL="offline-hash", SAG_EMBEDDING_BASE_URL=f"{url}/offline/v1",
        SAG_EMBEDDING_API_KEY="offline", SAG_EMBEDDING_DIMENSIONS=str(dimensions),
        SAG_LLM_PROVIDER="openai", SAG_LLM_BASE_URL=f"{url}/offline/v1", SAG_LLM_MODEL="offline-fixture",
        SAG_LLM_API_KEY="", SAG_MINERU_API_KEY="", SAG_DOCUMENT_PARSER="markitdown",
        LITELLM_LOCAL_MODEL_COST_MAP="True", NO_PROXY="127.0.0.1,localhost", HF_HUB_OFFLINE="1",
    )


@dataclass
class OfflineEmbedding:
    dimensions: int
    inputs: int = 0

    async def batch_generate(self, texts):
        self.inputs += len(texts)
        return [
            [(b - 127.5) / 128 for b in hashlib.shake_256(text.encode()).digest(self.dimensions)]
            for text in texts
        ]

    async def endpoint(self, body: dict):
        texts = body["input"]
        vectors = await self.batch_generate([texts] if isinstance(texts, str) else texts)
        return JSONResponse({
            "object": "list", "model": body["model"],
            "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)],
            "usage": {"prompt_tokens": len(vectors), "total_tokens": len(vectors)},
        })


@dataclass
class Article:
    filename: str
    text: str
    input_id: str
    marker: str
    vector_query: str


def make_articles(path, namespace, count, chunks):
    from sag_api.sag.octx_plan_store import OctxPlanStore

    def key(label):
        return str(uuid.uuid5(uuid.NAMESPACE_URL, label))

    articles = []
    with OctxPlanStore(path, namespace) as plan:
        plan.ensure_entity_type("topic")
        for number in range(count):
            topic, subject = TOPICS[number % len(TOPICS)]
            title = topic if count <= len(TOPICS) else f"{topic} · 第 {number + 1:03d} 期"
            marker = f"RD{number + 1:05d}"
            sections = []
            for i in range(chunks):
                section, description = SECTIONS[i % len(SECTIONS)]
                body = f"{description.format(subject=subject)}\n\n记录编号 {marker}-{i + 1:02d}"
                sections.append((f"{title} · {section}", body))
            text = f"# {title}\n\n" + "\n\n".join(f"## {heading}\n\n{body}" for heading, body in sections)
            doc, entity = key(title), key(f"topic-{number}")
            article_id = plan.add_record("document", {"id": doc, "path": f"{title}.md", "body": text})
            plan.add_record("entity", {"id": entity, "type": "topic", "name": title})
            for i, (heading, body) in enumerate(sections):
                chunk, event = key(f"chunk-{number}-{i}"), key(f"event-{number}-{i}")
                plan.add_record("chunk", {
                    "id": chunk, "document_id": doc, "ordinal": i, "heading": heading, "text": body,
                })
                plan.add_record("event", {"id": event, "title": heading, "content": body})
                plan.add_relation("chunk_event", {"chunk_id": chunk, "event_id": event})
                plan.add_relation("event_entity", {"event_id": event, "entity_id": entity})
            # Match the first chunk's exact embedding input. The offline hash does
            # not infer semantic similarity, so a correct nearest hit is testable.
            articles.append(Article(f"{title}.md", text, article_id, marker, "\n\n".join(sections[0])))
    return articles


async def seed(manager, source_id, embedding, args):
    from sag_api.core.db import SessionLocal
    from sag_api.db.models import Source
    from sag_api.sag.octx_importer import import_structured_plan
    from sag_api.sag.octx_vector_rebuilder import rebuild_vectors

    path, namespace = Path("fixture.sqlite"), str(uuid.uuid4())
    articles = make_articles(path, namespace, args.documents, args.chunks)
    async with SessionLocal() as session:
        source = await session.get(Source, source_id)
        config_id = source.sag_source_config_id
        async with manager.maintenance(config_id, source=source) as engine:
            resources = engine.resources
            factory = resources.relational.session_factory()
            await import_structured_plan(
                path, namespace, source_config_id=config_id, source_name=source.name, session_factory=factory,
            )
            await rebuild_vectors(
                config_id, {}, batch_size=200, enable_vector_reuse=False, session_factory=factory,
                embedding_client=embedding, vector_store=resources.vector,
            )
    return articles


async def publish(source_id, articles, chunks):
    from sag_api.core.config import settings
    from sag_api.core.db import SessionLocal
    from sag_api.core.paths import long_path, storage_id
    from sag_api.db.base import new_id
    from sag_api.db.models import Document, Job, Source
    from sag_api.enums import DocumentStatus, JobStatus, JobType
    from sag_api.parsing.document_paths import original_name, parser_cache_path
    from sag_api.sag.document_vector_identity import refresh_source_vector_identity
    from sag_api.sag.octx_vector_protocol import configured_embedding_identity
    from sag_api.services.source_operation_service import touch_source_revision
    from sag_api.services.source_version_files import source_upload_dir

    source_dir = source_upload_dir(source_id)
    async with SessionLocal() as session:
        source = await session.get(Source, source_id)
        jobs = []
        for article in articles:
            doc_id, operation = new_id(), new_id()
            directory = source_dir / storage_id(doc_id)
            long_path(directory).mkdir(parents=True)
            original = directory / original_name(article.filename)
            parsed = parser_cache_path(str(original), "local")
            content = article.text.encode("utf-8")
            long_path(original).write_bytes(content)
            long_path(parsed).write_bytes(content)
            session.add(Document(
                id=doc_id, source_id=source_id, filename=article.filename, storage_path=str(original),
                size_bytes=len(content), content_type="text/markdown", status=DocumentStatus.READY,
                chunk_count=chunks, event_count=chunks, progress=100, processing_stage="ready",
                sag_source_id=article.input_id, published_operation_id=operation, parser_provider="markitdown",
                extraction_model={"model": "offline-fixture"}, vector_identity=configured_embedding_identity(settings),
            ))
            jobs.append(Job(
                type=JobType.PROCESS_DOCUMENT, source_id=source_id, document_id=doc_id, status=JobStatus.SUCCEEDED,
                progress=1.0, payload={
                    "process_request": {
                        "context": {
                            "operation_id": operation, "idempotency_key": operation,
                            "request_digest": hashlib.sha256(content).hexdigest(),
                            "fence_scope": source.sag_source_config_id, "fence_token": 1,
                            "owner_id": "offline-benchmark", "isolation": "input",
                        },
                        "source": {
                            "kind": "document", "content": article.text, "format_hint": "markdown",
                            "descriptor": {
                                "data_source_id": source.sag_source_config_id,
                                "source_id": article.input_id, "source_type": "article",
                            },
                        },
                    },
                    "parsed_artifact": {"path": parsed}, "artifact_paths": [str(original), parsed],
                },
            ))
        source.document_count += len(articles)
        source.chunk_count += chunks * len(articles)
        source.event_count += chunks * len(articles)
        await session.flush()
        session.add_all(jobs)
        await refresh_source_vector_identity(session, source)
        await touch_source_revision(session, source_id)
        await session.commit()


async def check(client, manager, base, articles, full, chunks):
    from sag_api.core.db import SessionLocal
    from sag_api.db.models import Source
    from sag_api.services.retrieval_service import published_document_inputs

    source = (await client.get(base)).raise_for_status().json()
    docs = (await client.get(f"{base}/documents")).raise_for_status().json()
    visible = {d["filename"]: d["id"] for d in docs}
    assert len(docs) == len(articles)
    assert set(visible) == {article.filename for article in articles}
    assert source["document_count"] == len(articles)
    assert source["chunk_count"] == source["event_count"] == len(articles) * chunks
    graph = (await client.get(f"{base}/graph")).raise_for_status().json()
    assert graph["counts"]["events"] == source["event_count"]
    assert graph["counts"]["entities"] == len(articles)
    assert len(graph["events"]) == min(1000, source["event_count"])
    assert all(event["document_id"] in visible.values() for event in graph["events"])
    assert sum(edge["kind"] == "mentions" for edge in graph["relations"]) == len(graph["events"])
    for article in (articles[0], articles[-1]):
        for suffix in ("file", "parsed"):
            path = f"{base}/documents/{visible[article.filename]}/{suffix}"
            assert (await client.get(path)).raise_for_status().text == article.text
    for article in (full[0], full[-1]):
        response = await client.get(f"{base}/grep", params={"pattern": article.marker})
        assert bool(response.raise_for_status().json()["count"]) == (article in articles)
    async with SessionLocal() as session:
        current = await session.get(Source, source["id"])
        config = current.sag_source_config_id
        inputs = await published_document_inputs([current])
        for article in (full[0], full[-1]):
            hits = await manager.search_many(
                [(config, current)], article.vector_query, strategy="vector", top_k=3, source_ids_by_config=inputs,
            )
            assert hits.sections and all(item.source_id in inputs[config] for item in hits.sections)
            assert (article.marker in hits.sections[0].content) == (article in articles)
    return config


async def delete_last(client, base, full):
    documents = (await client.get(f"{base}/documents")).raise_for_status().json()
    target = next(d["id"] for d in documents if d["filename"] == full[-1].filename)
    job = (await client.delete(f"{base}/documents/{target}")).raise_for_status().json()
    async with asyncio.timeout(120):
        while job["status"] in {"queued", "running"}:
            await asyncio.sleep(0.04)
            job = (await client.get(f"/jobs/{job['id']}")).raise_for_status().json()
    if job["status"] != "succeeded":
        raise RuntimeError(job)
    assert (await client.get(f"{base}/documents/{target}/file")).status_code == 404
    state = (await client.get(f"{base}/snapshots")).raise_for_status().json()
    assert state["active_snapshot_id"] is None and len(state["snapshots"]) == 2


async def run(client, manager, embedding, args):
    login = await client.post("/auth/login", json={"name": "演示用户"})
    client.headers["Authorization"] = "Bearer " + login.raise_for_status().json()["access_token"]
    created = await client.post("/sources", json={
        "name": "产品研发手册", "description": "团队研发规范、评审流程与版本发布指南",
    })
    source_id = created.raise_for_status().json()["id"]
    base = f"/sources/{source_id}"
    full = await seed(manager, source_id, embedding, args)
    # The second batch already exists in the physical partition. It must be
    # invisible to snapshot A until the application publishes those inputs.
    first = full[:max(1, args.documents * 4 // 5)]
    await publish(source_id, first, args.chunks)
    await check(client, manager, base, first, full, args.chunks)
    history = f"{base}/snapshots"
    samples = []
    partitions = set()

    async def measure(name, articles, *, target=None, note=""):
        state = (await client.get(history)).raise_for_status().json()
        body = {"expected_revision": state["revision"]}
        path = history
        if target:
            path += f"/{target}/restore"
        else:
            body.update(name=name, note=note, include_vectors=not args.no_vectors)
        before = embedding.inputs
        start = time.perf_counter()
        async with asyncio.timeout(600):
            response = await client.post(path, json=body)
            accepted = time.perf_counter()
            operation = response.raise_for_status().json()
            while True:
                state = (await client.get(history)).raise_for_status().json()
                op = state["operation"]
                if op and op["id"] == operation["id"] and op["status"] in {"succeeded", "failed"}:
                    break
                await asyncio.sleep(0.015)
        end = time.perf_counter()
        if op["status"] != "succeeded":
            raise RuntimeError(op)
        assert state["active_snapshot_id"] == operation["snapshot_id"], state
        assert state["ready_count"] == len(articles)
        assert state["excluded_count"] == state["busy_count"] == 0
        entry = next(s for s in state["snapshots"] if s["id"] == operation["snapshot_id"])
        assert entry["document_count"] == len(articles)
        assert entry["chunk_count"] == entry["event_count"] == len(articles) * args.chunks
        assert entry["includes_vectors"] == (not args.no_vectors)
        inputs = embedding.inputs - before
        if not args.no_vectors:
            assert inputs == 0, "Compatible vectors should be reused"
        partition = await check(client, manager, base, articles, full, args.chunks)
        phase = ("reused" if partition in partitions else "materialized") if target else "saved"
        partitions.add(partition)
        sample = dict(
            phase=phase, version=name, documents=len(articles), chunks=len(articles) * args.chunks,
            bytes=entry["size_bytes"], vectors=entry["includes_vectors"], embedding_inputs=inputs,
            post_ms=round((accepted - start) * 1000, 1), observed_ms=round((end - start) * 1000, 1),
            elapsed_ms=op["elapsed_ms"],
        )
        print(json.dumps(sample, ensure_ascii=False), flush=True)
        samples.append(sample)
        return operation["snapshot_id"]

    a = await measure("评审基线", first, note="冻结评审通过的研发规范，供后续发布时对照。")
    await publish(source_id, full[len(first):], args.chunks)
    b = await measure("正式发布版", full, note="补充发布检查与应急处理流程。")
    for _ in range(args.rounds):
        await measure("评审基线", first, target=a)
        await measure("正式发布版", full, target=b)
    if args.check_deletion:
        # Exercise both a document from the initial publication and its restored
        # replacement. A second deletion also validates the restored job history.
        for _ in range(2):
            await delete_last(client, base, full)
            await check(client, manager, base, full[:-1], full, args.chunks)
            await measure("删除后恢复", full, target=b)
    if args.out:
        args.out.write_text(json.dumps(samples, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Verified source {source_id} at /knowledge/{source_id}", flush=True)


async def serve(sock, args):
    from sag_api.core.config import settings

    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    if settings.effective_embedding_base_url != f"{url}/offline/v1" or settings.llm_base_url != f"{url}/offline/v1":
        raise RuntimeError("The benchmark requires loopback model endpoints")
    if settings.database_url != os.environ["SAG_DATABASE_URL"] or any(
        not Path(path).resolve().is_relative_to(Path.cwd())
        for path in (settings.effective_data_dir, settings.upload_dir)
    ):
        raise RuntimeError("The benchmark requires isolated storage")

    from sag_api.main import app

    embedding = OfflineEmbedding(args.dimensions)
    app.add_api_route("/offline/v1/embeddings", embedding.endpoint, methods=["POST"])
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            if task.done():
                await task
                raise RuntimeError("API startup failed")
            await asyncio.sleep(0.05)
        logging.getLogger().setLevel(logging.WARNING)
        async with httpx.AsyncClient(base_url=f"{url}/api/v1", timeout=120, trust_env=False) as client:
            await run(client, app.state.engine_manager, embedding, args)
        if args.serve:
            stop = Path.cwd() / "STOP"
            print(f"Preview API {url} (local sign-in). Create {stop} to stop.", flush=True)
            while not task.done() and not stop.exists():
                await asyncio.sleep(0.3)
    finally:
        server.should_exit = True
        await task


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--documents", type=int, default=6)
    parser.add_argument("--chunks", type=int, default=10, help="Chunks and events per document")
    parser.add_argument("--dimensions", type=int, default=1024)
    parser.add_argument("--rounds", type=int, default=3, help="Number of A to B round trips after saving B")
    parser.add_argument("--no-vectors", action="store_true")
    parser.add_argument("--check-deletion", action="store_true", help="Delete a document and recover it twice")
    parser.add_argument("--serve", type=int, default=0, metavar="PORT", help="Keep the loopback API open after testing")
    parser.add_argument("--web-port", type=int, default=3000, help="Local web frontend port allowed by CORS")
    parser.add_argument("--out", type=Path, help="Write raw timing samples to this JSON file")
    args = parser.parse_args()
    if args.documents < 2 or min(args.chunks, args.rounds, args.dimensions) < 1:
        parser.error("Need at least two documents and positive chunks, dimensions and rounds")
    if not 0 <= args.serve <= 65535 or not 1 <= args.web_port <= 65535:
        parser.error("Invalid API or web port")
    if args.out:
        args.out = args.out.resolve()
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="versions-") as work, socket.socket() as sock:
        sock.bind(("127.0.0.1", args.serve))
        try:
            isolate(Path(work).resolve(), f"http://127.0.0.1:{sock.getsockname()[1]}", args.dimensions, args.web_port)
            asyncio.run(serve(sock, args))
        finally:
            os.chdir(cwd)
            # Windows cannot remove the temporary directory while errors.jsonl is open.
            logging.shutdown()


if __name__ == "__main__":
    main()
