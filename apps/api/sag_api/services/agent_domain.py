"""Agent 领域逻辑：CRUD、绑定（信源/MCP）、上下文解析、多源 fan-out 对话。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Integer, String, case, func, literal, literal_column, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased, undefer, with_expression

from sag_api import __version__
from sag_api.branding import DEFAULT_AGENT_AVATAR, DEFAULT_AGENT_NAME
from sag_api.core import chatbot_runtime
from sag_api.core.attachments import ATTACHMENT_ID_RE, attachment_path, media_type_for_attachment
from sag_api.core.chatbot_runtime import query_operation
from sag_api.core.config import settings
from sag_api.core.error_taxonomy import ErrorCode
from sag_api.core.errors import ConfigurationError, ConflictError, NotFoundError, ValidationError
from sag_api.db.base import new_id
from sag_api.db.models import Agent, AgentBinding, Message, Source, Thread, User
from sag_api.enums import BindingTargetType, MessageRole, MessageStatus
from sag_api.generation import build_agent_messages, build_prompt_preview
from sag_api.generation.prompt import estimate_tokens, prepare_image_input
from sag_api.sag import EngineManager
from sag_api.services.source_service import search_source_candidates

_DEFAULT_TITLES = {"新会话", "New chat"}
THREAD_PAGE_DEFAULT = 6
THREAD_PAGE_MAX = 100
MESSAGE_PAGE_DEFAULT = 40
MESSAGE_PAGE_MAX = 100
MESSAGE_CURSOR_MAX_LENGTH = 2048
_MESSAGE_CURSOR_ID = re.compile(r"[0-9a-f]{32}\Z")


@dataclass(frozen=True, slots=True)
class MessagePage:
    items: list[Message]
    next_cursor: str | None
    has_more: bool


def _message_cursor_scope(thread_id: str) -> str:
    return hashlib.sha256(thread_id.encode("utf-8")).hexdigest()[:24]


def _urlsafe_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _urlsafe_decode(value: str) -> bytes:
    if not value:
        raise ValueError("empty base64 value")
    padded = f"{value}{'=' * (-len(value) % 4)}".encode("ascii")
    decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
    if _urlsafe_encode(decoded) != value:
        raise ValueError("non-canonical base64 value")
    return decoded


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _encode_message_cursor(thread_id: str, message: Message, sqlite_rowid: int | None = None) -> str:
    payload = {
        "v": 1,
        "kind": "messages",
        "scope": _message_cursor_scope(thread_id),
        "created_at": message.created_at.astimezone(UTC).isoformat(timespec="microseconds"),
        "id": message.id,
    }
    if sqlite_rowid is not None and not message.created_at.microsecond:
        # Keep the original position even if the user deletes the boundary message.
        payload["sqlite_rowid"] = sqlite_rowid
    raw = json.dumps(
        payload,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    signature = hmac.new(settings.secret_key.encode("utf-8"), raw, hashlib.sha256).digest()
    return f"{_urlsafe_encode(raw)}.{_urlsafe_encode(signature)}"


def _decode_message_cursor(thread_id: str, value: str) -> tuple[datetime, str, int | None]:
    def invalid() -> ValidationError:
        return ValidationError("消息游标无效", code=ErrorCode.INVALID_CURSOR)

    if not value or len(value) > MESSAGE_CURSOR_MAX_LENGTH or value.count(".") != 1:
        raise invalid()
    try:
        encoded_payload, encoded_signature = value.split(".", 1)
        raw = _urlsafe_decode(encoded_payload)
        signature = _urlsafe_decode(encoded_signature)
        if len(raw) > 512 or len(signature) != hashlib.sha256().digest_size:
            raise ValueError("invalid cursor size")
        expected = hmac.new(settings.secret_key.encode("utf-8"), raw, hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("invalid cursor signature")
        payload = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        expected_keys = {"v", "kind", "scope", "created_at", "id"}
        if not isinstance(payload, dict) or set(payload) not in (expected_keys, expected_keys | {"sqlite_rowid"}):
            raise ValueError("invalid cursor payload")
        rowid = payload.get("sqlite_rowid")
        if "sqlite_rowid" in payload and (
            not isinstance(rowid, int) or isinstance(rowid, bool) or not 0 <= rowid < 2**63
        ):
            raise ValueError("invalid SQLite position")
        if (
            not isinstance(payload["v"], int)
            or isinstance(payload["v"], bool)
            or payload["v"] != 1
            or payload["kind"] != "messages"
            or payload["scope"] != _message_cursor_scope(thread_id)
            or not isinstance(payload["created_at"], str)
            or not isinstance(payload["id"], str)
            or _MESSAGE_CURSOR_ID.fullmatch(payload["id"]) is None
        ):
            raise ValueError("invalid cursor scope or values")
        created_at = datetime.fromisoformat(payload["created_at"])
        if created_at.tzinfo is None or created_at.utcoffset() is None:
            raise ValueError("cursor timestamp must include a timezone")
        return created_at.astimezone(UTC), payload["id"], rowid
    except (
        UnicodeEncodeError,
        UnicodeDecodeError,
        binascii.Error,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ) as error:
        raise invalid() from error


# ── CRUD ────────────────────────────────────────────────────────────
async def list_agents(session: AsyncSession) -> list[Agent]:
    rows = await session.execute(select(Agent).order_by(Agent.created_at.desc()))
    return list(rows.scalars().all())


async def get_agent(session: AsyncSession, agent_id: str) -> Agent:
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise NotFoundError("Agent 不存在")
    return agent


async def create_agent(session: AsyncSession, *, name: str, avatar: str = "", persona: dict | None = None) -> Agent:
    name = name.strip()
    if not name:
        raise ValidationError("Agent 名称不能为空")
    if persona is not None and persona.get("search_strategy") == "multi_jev":
        await EngineManager.require_jev_capabilities(settings)
    agent = Agent(name=name, avatar=avatar or name[:1], persona=persona or {})
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    return agent


async def update_agent(
    session: AsyncSession,
    agent_id: str,
    *,
    name: str | None = None,
    avatar: str | None = None,
    persona: dict | None = None,
) -> Agent:
    agent = await get_agent(session, agent_id)
    if persona is not None and persona.get("search_strategy") == "multi_jev":
        await EngineManager.require_jev_capabilities(settings)
    custom_name = bool((agent.persona or {}).get("custom_name"))
    if name is not None:
        agent.name = name
    if avatar is not None:
        agent.avatar = avatar
    if persona is not None:
        agent.persona = persona
    # 用户在设置中主动改回旧名称时，保留选择，避免下次读取误判为升级前的默认值。
    if agent.is_default and (
        custom_name or _is_legacy_default_agent(agent) or (settings.edition is None and agent.name == "AIMworker")
    ):
        agent.persona = {**(agent.persona or {}), "custom_name": True}
    await session.commit()
    await session.refresh(agent)
    return agent


_DEFAULT_GREETING = "我在。上传资料到知识库，或直接问我任何问题。"
_DEFAULT_PERSONA = {"greeting": _DEFAULT_GREETING, "system_prompt": ""}


def _is_legacy_default_agent(agent: Agent) -> bool:
    """仅识别旧版本完全未自定义的默认助手，避免覆盖用户修改。"""
    if agent.name == DEFAULT_AGENT_NAME or agent.persona != _DEFAULT_PERSONA:
        return False
    if (agent.name, agent.avatar) in {("sag", "s"), ("sag", "S"), ("Zleap", "AI")}:
        return True
    # Earlier editions used the DSH display name for Web and desktop as well.
    return (
        settings.edition is not None
        and agent.avatar == DEFAULT_AGENT_AVATAR
        and agent.name in {settings.edition.agent, "AIDesigner", "AIMworker"}
    )


async def get_default_agent(session: AsyncSession) -> Agent:
    """默认 agent（开箱即用的主对话入口）：get-or-create，幂等。"""
    agent = await session.scalar(select(Agent).where(Agent.is_default.is_(True)))
    if agent is not None:
        if (agent.persona or {}).get("custom_name"):
            return agent
        if settings.edition is None and agent.name == "AIMworker":
            agent.name = DEFAULT_AGENT_NAME
        elif _is_legacy_default_agent(agent):
            agent.name = DEFAULT_AGENT_NAME
            agent.avatar = DEFAULT_AGENT_AVATAR
        else:
            return agent
        await session.commit()
        await session.refresh(agent)
        return agent
    agent = Agent(
        name=DEFAULT_AGENT_NAME,
        avatar=DEFAULT_AGENT_AVATAR,
        is_default=True,
        persona=dict(_DEFAULT_PERSONA),
    )
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    return agent


async def delete_agent(session: AsyncSession, agent_id: str) -> None:
    agent = await get_agent(session, agent_id)
    await session.delete(agent)
    await session.commit()


# ── 绑定（信源 / MCP server）────────────────────────────────────────
async def list_bindings(session: AsyncSession, agent: Agent) -> list[AgentBinding]:
    rows = await session.execute(select(AgentBinding).where(AgentBinding.agent_id == agent.id))
    return list(rows.scalars().all())


async def add_binding(
    session: AsyncSession,
    agent: Agent,
    *,
    target_type: BindingTargetType,
    target_id: str,
    config: dict | None = None,
) -> AgentBinding:
    config = config or {}
    if target_type == BindingTargetType.SOURCE:
        if await session.get(Source, target_id) is None:
            raise NotFoundError("信源不存在")
    elif target_type == BindingTargetType.MCP_SERVER:
        if not (config.get("url") or config.get("command")):
            raise ValidationError("MCP server 需提供 url 或 command")
        target_id = target_id or (config.get("name") or config.get("url") or "mcp")
    exists = await session.scalar(
        select(AgentBinding).where(
            AgentBinding.agent_id == agent.id,
            AgentBinding.target_type == target_type,
            AgentBinding.target_id == target_id,
        )
    )
    if exists is not None:
        raise ConflictError("已绑定该目标")
    binding = AgentBinding(agent_id=agent.id, target_type=target_type, target_id=target_id, config=config)
    session.add(binding)
    await session.commit()
    await session.refresh(binding)
    return binding


async def remove_binding(session: AsyncSession, agent: Agent, binding_id: str) -> None:
    binding = await session.get(AgentBinding, binding_id)
    if binding is None or binding.agent_id != agent.id:
        raise NotFoundError("绑定不存在")
    await session.delete(binding)
    await session.commit()


async def resolve_sources(
    session: AsyncSession,
    agent: Agent,
    source_ids: list[str] | None = None,
) -> list[Source]:
    """解析本轮可见信源。

    显式 `source_ids` 来自输入框的 @ 范围，优先于持久绑定；所有入口共用同一
    候选上限，避免默认 Agent 或大量绑定造成无界 fan-out。持久绑定属于配置，
    不是本轮显式范围，因此隐藏信源不会参与；只有本轮 @ 指定才会检索隐藏信源。
    """
    if source_ids:
        return await search_source_candidates(session, source_ids)
    if agent.is_default:
        return await search_source_candidates(session)
    bindings = await list_bindings(session, agent)
    src_ids = [b.target_id for b in bindings if b.target_type == BindingTargetType.SOURCE]
    if not src_ids:
        return []
    return await search_source_candidates(session, src_ids, include_hidden=False)


async def resolve_mcp_specs(session: AsyncSession, agent: Agent) -> list[tuple[str, dict]]:
    """展开外部 MCP server 绑定 → `[(label, config), …]`，供 agent 作 MCP 客户端挂载。"""
    bindings = await list_bindings(session, agent)
    specs: list[tuple[str, dict]] = []
    for b in bindings:
        if b.target_type != BindingTargetType.MCP_SERVER:
            continue
        cfg = b.config or {}
        specs.append((cfg.get("name") or b.target_id or "mcp", cfg))
    return specs


# ── 会话 ────────────────────────────────────────────────────────────
# Older rows used the last metadata edit as updated_at. Read the indexed
# message timestamp for those conversations too, without a migration.
_THREAD_ACTIVITY = func.coalesce(
    select(Message.created_at)
    .where(Message.thread_id == Thread.id)
    .order_by(Message.created_at.desc())
    .limit(1)
    .scalar_subquery(),
    Thread.created_at,
).label("last_activity")


def _conversation_threads():
    return (
        select(Thread)
        .options(with_expression(Thread.updated_at, _THREAD_ACTIVITY))
        .execution_options(populate_existing=True)
    )


async def list_threads(
    session: AsyncSession,
    agent_id: str,
    *,
    archived: bool = False,
    limit: int = THREAD_PAGE_DEFAULT,
    offset: int = 0,
) -> list[Thread]:
    statement = (
        _conversation_threads()
        .where(Thread.agent_id == agent_id, Thread.archived.is_(archived))
        .order_by(_THREAD_ACTIVITY.desc(), Thread.id.desc())
    )
    if offset:
        statement = statement.offset(offset)
    statement = statement.limit(max(1, min(int(limit), THREAD_PAGE_MAX)))
    rows = await session.execute(statement)
    return list(rows.scalars().all())


async def update_thread(
    session: AsyncSession,
    agent_id: str,
    thread_id: str,
    *,
    title: str | None = None,
    archived: bool | None = None,
) -> Thread:
    thread = await get_thread(session, agent_id, thread_id)
    if title is not None and title.strip():
        thread.title = title.strip()[:200]
    if archived is not None:
        thread.archived = archived
    await session.commit()
    return await get_thread(session, agent_id, thread_id)


async def create_thread(session: AsyncSession, agent: Agent, title: str = "新会话") -> Thread:
    now = datetime.now(UTC)
    thread = Thread(agent_id=agent.id, title=title or "新会话", created_at=now, updated_at=now)
    session.add(thread)
    await session.commit()
    await session.refresh(thread)
    return thread


async def get_thread(session: AsyncSession, agent_id: str, thread_id: str) -> Thread:
    thread = await session.scalar(_conversation_threads().where(Thread.id == thread_id, Thread.agent_id == agent_id))
    if thread is None:
        raise NotFoundError("会话不存在")
    return thread


async def delete_thread(session: AsyncSession, agent_id: str, thread_id: str) -> None:
    thread = await get_thread(session, agent_id, thread_id)
    await session.delete(thread)
    await session.commit()


async def _append_message(session: AsyncSession, message: Message) -> None:
    now = datetime.now(UTC)
    if session.get_bind().dialect.name == "sqlite":
        # Use a precise timestamp for new turns, even on low-resolution clocks.
        latest = await session.scalar(
            select(Message.created_at)
            .where(Message.thread_id == message.thread_id)
            .order_by(Message.created_at.desc())
            .limit(1)
        )
        if latest is not None and latest >= now:
            now = latest + timedelta(microseconds=1)
    message.created_at = message.updated_at = now
    await session.execute(
        update(Thread)
        .where(Thread.id == message.thread_id, Thread.updated_at < now)
        .values(updated_at=now)
    )
    session.add(message)


def _message_order(session: AsyncSession):
    if session.get_bind().dialect.name != "sqlite":
        return (Message.created_at, Message.id), None

    # Older SQLite CURRENT_TIMESTAMP values have no fractional part.
    # For those rows only, insertion order breaks ties between random UUIDs.
    # Explicit ORM timestamps retain their original (created_at, id) ordering.
    ordinal = case(
        (func.length(Message.created_at) == 19, literal_column("messages.rowid", Integer)),
        else_=0,
    )
    return (Message.created_at, ordinal, Message.id), ordinal


async def list_messages_page(
    session: AsyncSession,
    thread_id: str,
    *,
    limit: int = MESSAGE_PAGE_DEFAULT,
    cursor: str | None = None,
) -> MessagePage:
    """返回最近一页消息，页内保持正向时间顺序。

    数据库按与模型历史一致的顺序倒序做 keyset 读取，只取 `limit + 1`
    判断是否还有更旧消息；不做 COUNT 扫描。
    """
    if limit < 1 or limit > MESSAGE_PAGE_MAX:
        raise ValidationError(
            f"消息页大小必须在 1 到 {MESSAGE_PAGE_MAX} 之间",
            code=ErrorCode.INVALID_PAGE_LIMIT,
        )

    order, ordinal = _message_order(session)
    statement = select(Message).where(Message.thread_id == thread_id)
    if cursor:
        created_at, message_id, rowid = _decode_message_cursor(thread_id, cursor)
        is_sqlite = ordinal is not None
        if is_sqlite and rowid is None and not created_at.microsecond:
            # Pre-upgrade pages broke ties by UUID. Keep that order and cursor
            # format while advancing through the same second, without overlap.
            rowid = await session.scalar(
                select(ordinal).where(Message.thread_id == thread_id, Message.id == message_id)
            )
            if rowid is None:
                # Old tokens alone cannot distinguish seconds from .000000.
                raise ValidationError("消息游标无效", code=ErrorCode.INVALID_CURSOR)
            order, ordinal = (Message.created_at, Message.id), None
        if is_sqlite and rowid:
            # Bind the original seconds-only text. Exclude reused rowids even
            # when the replacement has a lexically smaller UUID.
            stored = created_at.replace(tzinfo=None).isoformat(" ", timespec="seconds")
            key, value = (ordinal, rowid) if ordinal is not None else (Message.id, message_id)
            statement = statement.where(tuple_(Message.created_at, key) < tuple_(literal(stored, String), value))
        else:
            statement = statement.where(tuple_(Message.created_at, Message.id) < tuple_(created_at, message_id))
    statement = statement.add_columns(ordinal if ordinal is not None else literal(None))
    rows = await session.execute(statement.order_by(*(key.desc() for key in order)).limit(limit + 1))
    candidates = rows.all()
    has_more = len(candidates) > limit
    page_desc = candidates[:limit]
    next_cursor = _encode_message_cursor(thread_id, *page_desc[-1]) if has_more else None
    return MessagePage(
        items=[message for message, _ in reversed(page_desc)],
        next_cursor=next_cursor,
        has_more=has_more,
    )


async def _history(session: AsyncSession, thread_id: str, exclude_id: str) -> list[dict[str, str]]:
    order, _ = _message_order(session)
    rows = await session.execute(
        select(Message)
        .where(
            Message.thread_id == thread_id,
            Message.id != exclude_id,
            Message.role.in_((MessageRole.USER, MessageRole.ASSISTANT)),
        )
        .order_by(*(key.desc() for key in order))
        .limit(settings.history_load_limit)
    )
    messages = list(reversed(rows.scalars().all()))
    return [{"role": m.role.value, "content": m.content} for m in messages]


def _history_tokens(history: list[dict[str, str]]) -> int:
    return sum(estimate_tokens(m["content"]) for m in history)


def _clip_text(text: str, budget: int, *, tail: bool = False) -> str:
    """Fit a single oversized message with the same CJK-aware estimate as the budget."""
    if budget <= 0:
        return ""
    if estimate_tokens(text) <= budget:
        return text
    low, high = 0, min(len(text), budget * 4)
    while low < high:
        size = (low + high + 1) // 2
        if estimate_tokens(text[-size:] if tail else text[:size]) <= budget:
            low = size
        else:
            high = size - 1
    return text[-low:] if tail else text[:low]


def _trim_history(history: list[dict[str, str]], budget: int) -> list[dict[str, str]]:
    if budget <= 0:
        return []
    kept = []
    for message in reversed(history):
        cost = estimate_tokens(message["content"])
        if cost > budget:
            if not kept:
                kept.append({**message, "content": _clip_text(message["content"], budget, tail=True)})
            break
        kept.append(message)
        budget -= cost
    return kept[::-1]


async def compress_history(history: list[dict[str, str]], *, llm=None, budget_tokens: int) -> list[dict[str, str]]:
    """上下文阈值压缩：超预算时把较早消息压成一段摘要，仅保留最近 N 条原文。

    有 LLM → 摘要旧段（保留事实/结论/称呼/待办）；无 LLM/失败 → 按预算从尾部裁剪。
    """
    if _history_tokens(history) <= budget_tokens:
        return history

    recent = _trim_history(history[-max(2, settings.history_keep_recent):], budget_tokens)
    older = history[:len(history) - len(recent)]
    label = "（此前对话摘要，供参考）\n"
    available = budget_tokens - _history_tokens(recent) - estimate_tokens(label)
    if older and available > 0 and getattr(llm, "configured", False):
        transcript = "\n".join(f"{'用户' if m['role'] == 'user' else '助手'}：{m['content']}" for m in older)
        try:
            summary = await llm.complete(
                [
                    {
                        "role": "system",
                        "content": (
                            "把以下对话压缩为要点摘要（≤400字）：保留事实、结论、数字、人物称呼与未决事项；不要评论。"
                        ),
                    },
                    {"role": "user", "content": _clip_text(transcript[-12000:], budget_tokens, tail=True)},
                ]
            )
            if summary.strip():
                return [{"role": "user", "content": label + _clip_text(summary.strip(), available)}, *recent]
        except Exception:  # noqa: BLE001
            pass

    return _trim_history(history, budget_tokens)


# ── 问答计划 ─────────────────────────────────────────────────────────
@dataclass
class AskPlan:
    """一次问答的提示词计划（agent-first：检索由循环内工具按需完成，不预置资料区）。"""

    query: str = ""
    messages: list[dict[str, Any]] = field(default_factory=list)
    citations: list[dict] = field(default_factory=list)
    prompt_preview: str = ""
    source_ids: list[str] | None = None  # @范围：限定循环内检索工具可见的信源
    source_scope: list[dict[str, str]] | None = None
    user_message_id: str | None = None
    run_id: str | None = None
    request_id: str | None = None
    asked_by_id: str | None = None
    run_config: dict = field(default_factory=dict)
    attachments: list[dict[str, Any]] = field(default_factory=list)


def build_ask_context(
    *,
    agent: Agent,
    query: str,
    history: list[dict[str, str]] | None = None,
    attachments: list[dict] | None = None,
    image_input: str | list[dict] | None = None,
    source_ids: list[str] | None = None,
) -> AskPlan:
    """组装带系统提示的消息（不落库，对话与 OpenAI 端点复用）。是否检索由模型经工具决定。"""
    if attachments and image_input is None:
        image_input, attachments = prepare_image_input(query, attachments)
    messages = build_agent_messages(
        agent.name,
        agent.persona or {},
        query if image_input is None else image_input,
        history=history,
        language=settings.sag_language,
        timezone=settings.timezone,
    )
    if history:
        # The stateless compatibility endpoint also supplies history here.
        # A long query or custom system prompt can further reduce the allowance.
        active = chatbot_runtime.operation.get() or chatbot_runtime.manager.snapshot()
        window = active.settings.llm_context_window
        fixed = estimate_tokens(messages[0]["content"]) + estimate_tokens(query)
        messages[1:-1] = _trim_history(history, min(int(window * 0.4), int(window * 0.8) - fixed))
    return AskPlan(
        query=query,
        messages=messages,
        prompt_preview=build_prompt_preview(messages),
        source_ids=source_ids or None,
        attachments=list(attachments or []),
    )


@query_operation
async def prepare_ask(
    session: AsyncSession,
    *,
    agent: Agent,
    thread: Thread,
    query: str,
    request_id: str | None = None,
    attachments: list[str] | None = None,
    user_id: str | None = None,
    history_message_id: str | None = None,
    source_ids: list[str] | None = None,
    llm=None,
) -> AskPlan:
    """落库用户消息（含图片附件 meta）、解析历史（超上下文阈值时主动压缩），组装计划。"""
    requested_ids = attachments or []
    if history_message_id:
        previous = await session.scalar(
            select(Message.attachments).where(
                Message.id == history_message_id,
                Message.thread_id == thread.id,
                Message.role == MessageRole.USER,
            )
        )
        # Older single-user conversations did not record the sender. Do not
        # assume an owner when multiple local identities exist.
        selected = [a for a in previous or [] if isinstance(a, dict) and a.get("id") in requested_ids]
        legacy = any(not a.get("owner_id") for a in selected)
        single_owner = legacy and list(await session.scalars(select(User.id).limit(2))) == [user_id]
        allowed = {
            a["id"] for a in selected
            if (a.get("owner_id") == user_id or (not a.get("owner_id") and single_owner))
            and str(a.get("media_type", "")).startswith("image/")
        }
        if not user_id or not requested_ids or not set(requested_ids).issubset(allowed):
            raise ValidationError("请选择本会话中自己上传的历史图片", code=ErrorCode.HISTORY_IMAGE_FORBIDDEN)

    resolved: list[dict] = []
    for aid in requested_ids:
        if not ATTACHMENT_ID_RE.fullmatch(aid):
            raise ValidationError("图片附件标识无效")
        resolved.append({
            "id": aid,
            "media_type": media_type_for_attachment(aid),
            "path": attachment_path(aid),
        })

    image_input = None
    if resolved:
        image_input, resolved = await asyncio.to_thread(prepare_image_input, query, resolved)
        if history_message_id and any(not item["path"] for item in resolved):
            if any(item.get("decoder_unavailable") for item in resolved):
                raise ConfigurationError("缺少图片解码组件，暂时无法处理图片", code=ErrorCode.IMAGE_DECODER_UNAVAILABLE)
            raise ValidationError("历史图片已过期或无法读取，请重新上传", code=ErrorCode.HISTORY_IMAGE_UNAVAILABLE)

    selected_ids = list(dict.fromkeys(source_ids or []))
    selected_sources = await search_source_candidates(session, selected_ids) if selected_ids else []
    names_by_id = {source.id: source.name for source in selected_sources}
    # Retain unavailable IDs too: a retry must never widen an explicit scope to default.
    source_scope = [{"id": source_id, "name": names_by_id.get(source_id) or source_id} for source_id in selected_ids]
    user_msg = Message(
        thread_id=thread.id,
        run_id=new_id(),
        request_id=request_id,
        asked_by_id=user_id,
        role=MessageRole.USER,
        content=query,
        citations=[],
        attachments=[{"id": a["id"], "media_type": a["media_type"], "owner_id": user_id} for a in resolved],
        source_scope=source_scope,
    )
    await _append_message(session, user_msg)
    if thread.title in _DEFAULT_TITLES:
        thread.title = query[:40] or "图片对话"
    await session.commit()
    await session.refresh(user_msg)

    history = await _history(session, thread.id, exclude_id=user_msg.id)
    # 历史预算 = 上下文窗口的 40%（其余留给工具轮/回答）
    active = chatbot_runtime.operation.get() or chatbot_runtime.manager.snapshot()
    history = await compress_history(history, llm=llm, budget_tokens=int(active.settings.llm_context_window * 0.4))
    plan = build_ask_context(
        agent=agent,
        query=query,
        history=history,
        attachments=resolved or None,
        image_input=image_input,
        source_ids=source_ids,
    )
    plan.user_message_id = user_msg.id
    plan.run_id = user_msg.run_id
    plan.request_id = request_id
    plan.asked_by_id = user_id
    # Snapshot only the settings needed for diagnosis, never connection credentials.
    plan.run_config = {
        "version": __version__,
        "llm_provider": active.settings.llm_provider,
        "llm_model": active.settings.llm_model,
        "context_window": active.settings.llm_context_window,
        "embedding_model": active.settings.embedding_model,
    }
    plan.source_scope = source_scope
    return plan


async def get_run_messages(session: AsyncSession, run_id: str, user_id: str) -> tuple[str, Message, Message]:
    """Resolve one owned pair. Request IDs are client supplied and may be reused."""
    question = aliased(Message)
    result = await session.execute(
        select(Thread.agent_id, question, Message)
        .options(undefer(Message.run_config))
        .join_from(Message, Thread, Thread.id == Message.thread_id)
        .join_from(Message, question, question.id == Message.reply_to_id)
        .where(
            Message.run_id == run_id,
            Message.role == MessageRole.ASSISTANT,
            Message.asked_by_id == user_id,
            question.run_id == run_id,
            question.role == MessageRole.USER,
            question.asked_by_id == user_id,
            question.thread_id == Message.thread_id,
        )
    )
    pair = result.tuples().one_or_none()
    if pair is None:
        raise NotFoundError("问答记录不存在")
    return pair


async def delete_message(session: AsyncSession, agent_id: str, thread_id: str, message_id: str) -> None:
    thread = await get_thread(session, agent_id, thread_id)
    message = await session.get(Message, message_id)
    if message is None or message.thread_id != thread.id:
        raise NotFoundError("消息不存在")
    await session.delete(message)
    await session.commit()


async def persist_answer(
    session_factory: async_sessionmaker,
    thread_id: str,
    answer: str,
    citations: list[dict],
    steps: list[dict] | None = None,
    prompt_preview: str = "",
    *,
    plan: AskPlan,
    status: MessageStatus = MessageStatus.OK,
    error: dict | None = None,
) -> str:
    """写入一条 assistant 消息。失败/取消时 answer 传部分已生成文本（可为 ""），
    并附带结构化 error {code, message, retryable, details}。"""
    async with session_factory() as session:
        message = Message(
            thread_id=thread_id,
            run_id=plan.run_id,
            request_id=plan.request_id,
            asked_by_id=plan.asked_by_id,
            reply_to_id=plan.user_message_id,
            run_config=plan.run_config,
            role=MessageRole.ASSISTANT,
            content=answer,
            citations=citations,
            steps=steps or [],
            prompt_preview=prompt_preview,
            status=status,
            error=error,
        )
        await _append_message(session, message)
        await session.commit()
        await session.refresh(message)
        return message.id
