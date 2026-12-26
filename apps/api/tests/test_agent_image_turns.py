"""Image-specific Agent boundaries. Use the real runtime and the local message store."""

import asyncio
import base64
import json
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import UploadFile
from sqlalchemy import select

from sag_agent import ModelChunk, ToolCall
from sag_api.api.v1 import attachments
from sag_api.core.config import Settings, settings
from sag_api.core.db import SessionLocal, init_db
from sag_api.core.errors import ConfigurationError, ValidationError
from sag_api.db.models import Document, Message, Source
from sag_api.enums import BindingTargetType, MessageRole
from sag_api.schemas.agent import AskRequest, MessageOut
from sag_api.services import agent_domain, agent_service
from sag_api.tools import ToolResult, registry
from sag_api.tools.builtin import SearchContextTool

_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


@pytest.fixture
async def chat(tmp_path, monkeypatch):
    await init_db()
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    uploads = tmp_path / "attachments"
    uploads.mkdir()
    image = uploads / f"{uuid4().hex}.png"
    image.write_bytes(_PNG)
    async with SessionLocal() as session:
        agent = await agent_domain.create_agent(session, name="图片问答")
        thread = await agent_domain.create_thread(session, agent)
        yield SimpleNamespace(
            session=session, agent=agent, thread=thread, image=image,
            manager=SimpleNamespace(_settings=settings.model_copy(update={
                "embedding_model": "qwen3-vl-embedding", "embedding_base_url": "https://embedding.invalid/v1",
                "active_vector_generation": None,
            })),
        )
        await agent_domain.delete_agent(session, agent.id)


async def _ask(chat, **kwargs):
    return await agent_domain.prepare_ask(
        chat.session, agent=chat.agent, thread=chat.thread, user_id="owner", **kwargs,
    )


def _stream(chat, plan, model):
    return agent_service.generate_stream(
        SessionLocal, plan=plan, agent=chat.agent, thread_id=chat.thread.id,
        engine_manager=chat.manager, llm=model, tool_registry=registry, knowledge_only=True,
    )


async def test_relative_upload_and_history_after_switching_to_absolute_root(chat, tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.chdir(config)
    monkeypatch.setenv("SAG_UPLOAD_DIR", "../data/uploads")
    root = tmp_path / "data" / "uploads"
    relative = Settings(_env_file=None)
    assert Path(relative.upload_dir) == root
    monkeypatch.setattr(settings, "upload_dir", relative.upload_dir)
    result = await attachments.upload(UploadFile(BytesIO(_PNG), filename="示意图.png"))
    image_id = result["id"]
    original = await _ask(chat, query="看图", attachments=[image_id])
    assert original.attachments[0]["path"] == str(root / "attachments" / image_id)

    monkeypatch.setenv("SAG_UPLOAD_DIR", str(root))
    monkeypatch.setattr(settings, "upload_dir", Settings(_env_file=None).upload_dir)
    followup = await _ask(
        chat, query="继续问这张图", history_message_id=original.user_message_id, attachments=[image_id],
    )
    expected = "data:image/png;base64," + base64.b64encode(_PNG).decode()
    for plan in (original, followup):
        assert str(plan.messages[-1]).count(expected) == 1


async def test_history_attachment_requires_a_matching_user_message_and_current_selection(chat):
    image_id = chat.image.name
    original = await _ask(chat, query="首问", attachments=[image_id], source_ids=["old-scope"])
    message = await chat.session.get(Message, original.user_message_id)
    assert MessageOut.model_validate(message).attachments == [{"id": image_id, "media_type": "image/png"}]
    text = await _ask(chat, query="不传图")
    assert not text.attachments and "data:image" not in str(text.messages)
    selected = dict(query="本轮原文", history_message_id=message.id, attachments=[image_id])
    followup = await _ask(chat, **selected, source_ids=["missing-source"])
    assert followup.source_scope == [{"id": "missing-source", "name": "missing-source"}]
    assert followup.attachments[0]["path"] == str(chat.image)
    assert str(followup.messages).count("data:image/png") == 1
    assert "data:image" not in followup.prompt_preview and not followup.citations
    assert await agent_domain.resolve_sources(chat.session, chat.agent, followup.source_ids) == []
    another = await agent_domain.create_thread(chat.session, chat.agent)
    for user, thread in [("another-user", chat.thread), ("owner", another)]:
        with pytest.raises(ValidationError) as error:
            await agent_domain.prepare_ask(
                chat.session, agent=chat.agent, thread=thread, user_id=user, **selected,
            )
        assert error.value.code == "history_image_forbidden"
    with pytest.raises(ValidationError):
        await _ask(chat, **{**selected, "history_message_id": text.user_message_id})
    assistant = await agent_domain.persist_answer(SessionLocal, chat.thread.id, "库图", [], plan=original)
    with pytest.raises(ValidationError):
        await _ask(chat, **{**selected, "history_message_id": assistant})
    chat.image.write_bytes(b"invalid")
    with pytest.raises(ValidationError, match="重新上传") as error:
        await _ask(chat, **selected)
    assert error.value.code == "history_image_unavailable"


async def test_decoder_unavailable_preserves_the_text_and_distinguishes_history_error(chat, monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    plan = await _ask(chat, query="独立文字问题", attachments=[chat.image.name])
    assert plan.messages[-1]["content"] == "独立文字问题"
    assert plan.attachments[0]["path"] is None

    class Model:
        async def stream_turn(self, request, cancellation):
            assert "缺少图片解码组件" in request.messages[0].content
            yield ModelChunk(text_delta="仅处理文字")

    events = [event async for event in _stream(chat, plan, Model())]
    assert events[-1].data["payload"]["output"] == "仅处理文字"
    with pytest.raises(ConfigurationError) as error:
        await _ask(chat, query="", history_message_id=plan.user_message_id, attachments=[chat.image.name])
    assert error.value.code == "image_decoder_unavailable"


async def test_http_stream_error_marks_the_answer_unconfirmed_without_echoing_the_request(chat, monkeypatch, caplog):
    from fastapi import Request

    from sag_api.api.v1 import agents

    async def broken_stream(*args, plan, **kwargs):
        yield agent_service.AgentStreamEvent(type="run.started", data={"run_id": plan.run_id, "sequence": 1})
        raise ValueError("data:image/png;base64,hidden")

    monkeypatch.setattr(agent_service, "generate_stream", broken_stream)
    request = Request({"type": "http", "state": {"request_id": "image-request"}})
    response = await agents.ask(
        chat.agent.id, chat.thread.id, AskRequest(attachments=[chat.image.name]),
        request=request,
        _user=SimpleNamespace(id="owner"), session=chat.session, engine_manager=chat.manager,
        llm=SimpleNamespace(configured=True), tool_registry=registry, agent_runtime=None,
    )
    events = [json.loads(frame["data"]) async for frame in response.body_iterator]
    assert len(events) == 2 and events[-1]["type"] == "run.failed"
    assert events[0]["run_id"] == events[-1]["run_id"] == request.state.run_id
    assert events[-1]["sequence"] == 2
    assert events[-1]["payload"]["output_unconfirmed"] is True
    assert "data:image" not in str(events) + caplog.text


async def test_model_sees_only_readable_uploads_and_no_guessed_search(chat):
    bad = chat.image.with_name(f"{uuid4().hex}.png")
    bad.write_bytes(b"bad image")
    plan = await _ask(chat, query="", attachments=[bad.name, chat.image.name])
    assert [(a["input_index"], a["path"]) for a in plan.attachments] == [(1, None), (2, str(chat.image))]
    assert "〔附图 ×1〕" in plan.prompt_preview
    assert str(chat.image) not in plan.prompt_preview

    class Model:
        async def stream_turn(self, request, cancellation):
            assert not request.tools  # No sources in this custom agent.
            assert "第 1 张附件无法读取" in request.messages[0].content
            assert "对应第 2 张" in request.messages[0].content
            assert "解读图片" in request.messages[0].content
            assert "无法按图核验" in request.messages[0].content
            assert [part["type"] for part in request.messages[-1].content] == ["text", "image_url"]
            raise ValueError("model does not support image input")
            yield  # pragma: no cover

    events = [event async for event in _stream(chat, plan, Model())]
    payload = events[-1].data["payload"]
    assert payload["error"]["code"] == "image_input_unsupported"
    assert payload["partial_output"] == "" and payload["citations"] == []
    assert "data:image" not in str(events)
    assert (await chat.session.get(Message, payload["message_id"])).error == payload["error"]


async def test_formula_verification_sends_only_requested_crop_to_model(chat, publication_source, monkeypatch):
    from sag_api.sag import RetrievedSection
    from sag_api.services.citation_preview import FormulaImage

    source = await publication_source("公式", uuid4().hex, "book")
    doc = await chat.session.scalar(select(Document).where(Document.source_id == source.id))
    await agent_domain.add_binding(chat.session, chat.agent, target_type=BindingTargetType.SOURCE, target_id=source.id)
    plan = await _ask(chat, query="核对第二个公式")
    calls = []

    ocr = r"\sum_{\substack{i>0\\j>0}} a_{ij}"

    async def lookup(self, args, ctx):
        # The same formula is cited twice and also occurs in an overlapping chunk.
        equation = "$$" + ocr + "$$"
        both = "$$x$$" + equation
        sections = [
            RetrievedSection(
                chunk_id=chunk, source_id="book", source_config_id=source.sag_source_config_id, content=text,
            )
            for chunk, text in (("ch", both), ("ch", both), ("overlap", equation))
        ]
        return ToolResult(
            content="\n".join(f"[{n}] {s.content}" for n, s in enumerate(sections, 1)),
            citations=[
                {"n": n, "chunk_id": s.chunk_id, "source_id": source.id, "snippet": s.content}
                for n, s in enumerate(sections, 1)
            ],
            data={"sections": sections},
        )

    async def read(session, visible, manager, chunk_id, index, *, publication):
        calls.append((visible.id, chunk_id, index, publication))
        return FormulaImage(
            _PNG, "image/png", (source.id, "book", source.sag_source_config_id, doc.id, None), recognized_text=ocr,
        )

    monkeypatch.setattr(SearchContextTool, "invoke", lookup)
    monkeypatch.setattr("sag_api.services.citation_preview.read_formula_image", read)

    class Model:
        async def stream_turn(self, request, cancellation):
            if request.turn == 1:
                yield ModelChunk(tool_calls=(ToolCall(id="s", name="search_context", arguments={"query": "公式"}),))
            elif request.turn == 2:
                assert not calls and "data:image" not in str(request.messages)
                yield ModelChunk(tool_calls=(
                    ToolCall(id="bad", name="read_formula_image", arguments={"citation": 99, "formula_index": 1}),
                    ToolCall(id="ok", name="read_formula_image", arguments={"citation": 1, "formula_index": 2}),
                    ToolCall(id="alias", name="read_formula_image", arguments={"citation": 2, "formula_index": 2}),
                    ToolCall(id="other", name="read_formula_image", arguments={"citation": 3, "formula_index": 1}),
                ))
            else:
                assert request.turn == 3
                assert [m.role for m in request.messages[-5:]] == ["tool"] * 4 + ["user"]
                assert f"$$\n{ocr}\n$$" in request.messages[-4].content
                assert "并列条件" in request.messages[-4].content
                assert "已读取的 [1]" in request.messages[-3].content
                label, image, guidance = request.messages[-1].content
                assert "[1] 第 2 个公式" in label["text"] and "[3] 第 1 个公式" in label["text"]
                assert image["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(_PNG).decode()
                assert r"\tag" in guidance["text"] and "未编号" in guidance["text"]
                yield ModelChunk(text_delta="核对结果 [1]")

    events = [event async for event in _stream(chat, plan, Model())]
    assert calls == [(source.id, "ch", 2, "book"), (source.id, "overlap", 1, "book")]
    payload = events[-1].data["payload"]
    assert payload["output"] == "核对结果 [1]" and payload["citations"][0]["chunk_id"] == "ch"
    saved = await chat.session.get(Message, payload["message_id"])
    assert "data:image" not in str(events) + str(saved.steps) + str(saved.prompt_preview)
    assert "待校对的识别文本" not in str(saved.steps)


@pytest.mark.parametrize("separate", [False, True])
async def test_model_refusal_survives_provider_sanitization(chat, monkeypatch, caplog, separate):
    from sag_api.core.chatbot_config import Environment
    from sag_api.generation.chatbot import QueryLLM
    from sag_api.services import chatbot_service as rt

    stock = settings.model_copy(update={"llm_model": "stock-model", "llm_api_key": "stock-key"})
    environment = Environment({
        "SAG_CHATBOT_LLM_ENABLED": str(separate).lower(),
        "SAG_CHATBOT_LLM_MODEL": "query-model",
        "SAG_CHATBOT_LLM_API_KEY": "query-key",
    })
    manager = rt.Manager(environment, stock)
    manager.loaded = True
    monkeypatch.setattr(rt, "manager", manager)

    async def reject(**kwargs):
        assert kwargs["model"].endswith("query-model" if separate else "stock-model")
        assert kwargs["messages"][-1]["content"][-1]["type"] == "image_url"
        reason = "image_url is only supported by certain models" if separate else "The model does not support images"
        raise ValueError(f"{reason}. Private request: data:image/png;base64,hidden")

    monkeypatch.setattr("sag_api.generation.llm._litellm_completion", reject)
    plan = await _ask(chat, query="描述图片", attachments=[chat.image.name])
    events = [event async for event in _stream(chat, plan, QueryLLM(stock))]
    assert events[-1].data["payload"]["error"]["code"] == "image_input_unsupported"
    assert "Private request" not in str(events) + caplog.text


@pytest.mark.parametrize("outcome", [
    "ok", "failed", "cancelled", "disconnect", "disconnect_tool", "hidden", "generation", "replaced", "missing_link",
])
async def test_tool_turns_do_not_leak_into_final_image_answer(chat, publication_source, monkeypatch, outcome):
    source = await publication_source("图册", uuid4().hex, "published")
    doc = await chat.session.scalar(select(Document).where(Document.source_id == source.id))
    await agent_domain.add_binding(
        chat.session, chat.agent, target_type=BindingTargetType.SOURCE, target_id=source.id,
    )
    explicit = outcome == "ok"
    if explicit:
        current = await chat.session.get(Source, source.id)
        current.hidden = True
        await chat.session.commit()
        assert await agent_domain.resolve_sources(chat.session, chat.agent) == []
    plan = await _ask(
        chat, query="查一下", attachments=[chat.image.name], source_ids=[source.id] if explicit else None,
    )
    url = f"/api/v1/sources/{source.id}/assets/book.assets/images/b.png?publication=published"
    body = f"![候选]({url})"
    model_body = "![候选](#fig-1)"
    stale = outcome in {"hidden", "generation", "replaced"}
    disconnected = outcome in {"disconnect", "disconnect_tool"}
    tool_started = asyncio.Event()

    async def lookup(self, args, ctx):
        assert ctx.image_inputs == {1: str(chat.image)}
        assert ctx.original_query == "查一下" and ctx.citation_offset == 0
        if outcome == "disconnect_tool":
            tool_started.set()
            await asyncio.Event().wait()
        return ToolResult(content=body, data={
            "sections": [], "image_mode": "image_text", "image_matches": [], "image_count": 1,
            "_image_sources": [{
                "image_url": url, "match_kind": "exact" if outcome == "missing_link" else "similar",
                "document_id": doc.id,
                "source_id": source.id, "source_config_id": source.sag_source_config_id,
                "publication_id": "published", "chunk_id": "B", "context_status": "chunk",
                "citation": {
                    "source_id": source.id, "chunk_id": "B", "heading": "图例",
                    "snippet": "含图原文", "score": 0, "score_source": "image_reference",
                },
            }],
        })

    class Model:
        async def stream_turn(self, request, cancellation):
            if request.turn == 1:
                assert request.tool_choice["function"]["name"] == "search_context"
                assert "#fig-" in request.messages[0].content
                yield ModelChunk(text_delta="不应进入正文 ![候选](")
                yield ModelChunk(tool_calls=(ToolCall(id="c1", name="search_context", arguments={"query": ""}),))
                return
            assert model_body == request.messages[-1].content
            if outcome == "hidden":
                current = await chat.session.get(Source, source.id)
                current.hidden = True
                await chat.session.commit()
            elif outcome == "generation":
                chat.manager._settings.active_vector_generation = "b" * 32
            elif outcome == "replaced":
                doc.sag_source_id = "replacement"
                await chat.session.commit()
            yield ModelChunk(text_delta="只写了图号" if outcome == "missing_link" else model_body)
            if outcome == "disconnect":
                await cancellation.wait()
                cancellation.raise_if_cancelled()
            if outcome in {"cancelled", "hidden"}:
                raise asyncio.CancelledError
            if outcome in {"failed", "replaced"}:
                raise ValueError("generation interrupted")

    monkeypatch.setattr(SearchContextTool, "invoke", lookup)
    stream = _stream(chat, plan, Model())
    if disconnected:
        async for event in stream:
            if event.type != "message.delta":
                continue
            if outcome == "disconnect_tool":
                await asyncio.wait_for(tool_started.wait(), timeout=5)
                break
            if event.data["payload"]["delta"] == model_body:
                break
        await stream.aclose()
    else:
        events = [event async for event in stream]
        payload = events[-1].data["payload"]
        assert "_image_sources" not in str(events) and str(chat.image) not in str(events)
    saved = (await chat.session.scalars(select(Message).where(
        Message.thread_id == chat.thread.id, Message.role == MessageRole.ASSISTANT,
    ))).one()
    assert saved.run_id == plan.run_id and saved.reply_to_id == plan.user_message_id
    assert saved.asked_by_id == "owner"
    if not disconnected:
        assert payload.get("partial_output", payload.get("output")) == saved.content
        assert payload["citations"] == saved.citations and payload["message_id"] == saved.id
    assert saved.status.value == {
        "hidden": "cancelled", "generation": "ok", "replaced": "failed",
        "disconnect": "cancelled", "disconnect_tool": "cancelled", "missing_link": "ok",
    }.get(outcome, outcome)
    if stale:
        assert payload["image_sources_invalidated"]
        assert "失效" in saved.content and url not in saved.content
        assert not saved.citations and not saved.steps and not saved.prompt_preview
    elif outcome == "disconnect_tool":
        assert not saved.content and not saved.citations
    elif outcome == "missing_link":
        assert payload["image_source_missing"] and payload["image_source_count"] == 0
        assert saved.content == "只写了图号" and not saved.citations
    else:
        if not disconnected:
            assert payload["image_source_count"] == 1
        assert saved.content == body
        citation, = saved.citations
        assert citation["chunk_id"] == "B" and not citation["mapped"]
        assert citation["image_refs"] == [{"image_url": url, "match_kind": "similar"}]
