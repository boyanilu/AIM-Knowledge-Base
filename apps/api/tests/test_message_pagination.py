"""消息历史的有界 keyset 分页与 Agent 上下文装载上限。"""

from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from sag_api.core.config import settings
from sag_api.core.db import SessionLocal
from sag_api.core.errors import ValidationError
from sag_api.db.models import Message, Thread
from sag_api.enums import MessageRole
from sag_api.services import agent_domain
from sag_api.services.agent_domain import _encode_message_cursor, _history, list_messages_page


def test_message_history_declares_keyset_index():
    index = next(
        item for item in Message.__table__.indexes if item.name == "ix_messages_thread_created_id"
    )
    assert tuple(column.name for column in index.columns) == ("thread_id", "created_at", "id")


async def _register(client: httpx.AsyncClient) -> dict[str, str]:
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": "message-pagination@t.com", "password": "password123"},
    )
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.mark.asyncio
async def test_messages_use_signed_bounded_keyset_pages(monkeypatch):
    from sag_api.main import app

    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            headers = await _register(client)
            agent = (await client.get("/api/v1/agents/default", headers=headers)).json()
            thread = (
                await client.post(
                    f"/api/v1/agents/{agent['id']}/threads",
                    headers=headers,
                    json={"title": "消息分页"},
                )
            ).json()
            other_thread = (
                await client.post(
                    f"/api/v1/agents/{agent['id']}/threads",
                    headers=headers,
                    json={"title": "其他会话"},
                )
            ).json()

            # 所有消息共用时间戳，强制分页依赖 id 作稳定的第二排序键。
            created_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
            async with SessionLocal() as session:
                session.add_all(
                    [
                        Message(
                            id=f"{10_000 + index:032x}",
                            thread_id=thread["id"],
                            role=(
                                MessageRole.USER if index % 2 == 0 else MessageRole.ASSISTANT
                            ),
                            content=f"message-{index:03d}",
                            citations=[],
                            attachments=[],
                            steps=[],
                            created_at=created_at,
                        )
                        for index in range(105)
                    ]
                )
                await session.commit()

            base = f"/api/v1/agents/{agent['id']}/threads/{thread['id']}/messages"
            first_response = await client.get(base, headers=headers)
            assert first_response.status_code == 200, first_response.text
            first = first_response.json()
            assert set(first) == {"items", "next_cursor", "has_more"}
            assert [item["content"] for item in first["items"]] == [
                f"message-{index:03d}" for index in range(65, 105)
            ]
            assert first["has_more"] is True
            assert isinstance(first["next_cursor"], str)

            second = (
                await client.get(
                    base,
                    headers=headers,
                    params={"cursor": first["next_cursor"]},
                )
            ).json()
            third = (
                await client.get(
                    base,
                    headers=headers,
                    params={"cursor": second["next_cursor"]},
                )
            ).json()
            assert [item["content"] for item in second["items"]] == [
                f"message-{index:03d}" for index in range(25, 65)
            ]
            assert [item["content"] for item in third["items"]] == [
                f"message-{index:03d}" for index in range(25)
            ]
            assert second["has_more"] is True
            assert third["has_more"] is False
            assert third["next_cursor"] is None
            ids = [
                item["id"]
                for page in (third, second, first)
                for item in page["items"]
            ]
            assert len(ids) == len(set(ids)) == 105

            max_page = (await client.get(base, headers=headers, params={"limit": 100})).json()
            assert len(max_page["items"]) == 100
            assert max_page["has_more"] is True

            cursor = first["next_cursor"]
            tampered = f"{'A' if cursor[0] != 'A' else 'B'}{cursor[1:]}"
            invalid = await client.get(base, headers=headers, params={"cursor": tampered})
            assert invalid.status_code == 422
            assert invalid.json()["error"]["code"] == "invalid_cursor"

            wrong_scope = await client.get(
                f"/api/v1/agents/{agent['id']}/threads/{other_thread['id']}/messages",
                headers=headers,
                params={"cursor": cursor},
            )
            assert wrong_scope.status_code == 422
            assert wrong_scope.json()["error"]["code"] == "invalid_cursor"

            assert (await client.get(base, headers=headers, params={"limit": 0})).status_code == 422
            assert (await client.get(base, headers=headers, params={"limit": 101})).status_code == 422
            assert (
                await client.get(base, headers=headers, params={"cursor": "unsigned.invalid"})
            ).status_code == 422

            # 提示词历史是另一条有界查询：只装载最近 N 条，并保持正向顺序。
            monkeypatch.setattr(settings, "history_load_limit", 5)
            async with SessionLocal() as session:
                history = await _history(
                    session,
                    thread["id"],
                    exclude_id=f"{10_000 + 104:032x}",
                )
            assert [item["content"] for item in history] == [
                f"message-{index:03d}" for index in range(99, 104)
            ]


@pytest.fixture
async def message_session():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Thread.__table__.create)
            await connection.run_sync(Message.__table__.create)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("page_size", [1, 2])
async def test_sqlite_history_keeps_fast_turns_in_order_across_pages(message_session, page_size):
    session = message_session
    # CURRENT_TIMESTAMP has no fractional part. Force the same storage
    # format for two turns, with UUIDs in reverse insertion order.
    for i, content in enumerate(("Q1", "A1", "Q2", "A2")):
        session.add(Message(
            thread_id="fast", id=f"{100 - i:032x}", content=content,
            role=MessageRole.ASSISTANT if i % 2 else MessageRole.USER,
            reply_to_id=f"{101 - i:032x}" if i % 2 else None,
            created_at=func.datetime("2026-01-02 03:04:05"),
        ))
        await session.flush()
    # ORM timestamps use six digits even for exact seconds.
    session.add(Message(
        thread_id="fast", id=f"{1:032x}", content="Q3", role=MessageRole.USER,
        created_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
    ))
    await session.commit()
    history = await _history(session, "fast", exclude_id=f"{1:032x}")
    page = await list_messages_page(session, "fast", limit=page_size)
    seen = [item.content for item in page.items]
    while page.has_more:
        assert page.next_cursor
        # Deleting the boundary must not make the previous page reappear.
        await session.delete(page.items[0])
        await session.commit()
        page = await list_messages_page(session, "fast", limit=page_size, cursor=page.next_cursor)
        assert not set(seen).intersection(item.content for item in page.items)
        seen[:0] = [item.content for item in page.items]
    assert seen == ["Q1", "A1", "Q2", "A2", "Q3"]
    assert [item["content"] for item in history] == ["Q1", "A1", "Q2", "A2"]


@pytest.mark.asyncio
async def test_sqlite_cursor_issued_before_upgrade_keeps_uuid_order(message_session):
    session = message_session
    for i, key in enumerate((94, 11, 91, 10)):
        session.add(Message(
            thread_id="upgrade", id=f"{key:032x}", content=("Q1", "A1", "Q2", "A2")[i],
            role=MessageRole.ASSISTANT if i % 2 else MessageRole.USER,
            created_at=func.datetime("2026-01-02 03:04:05"),
        ))
        await session.flush()
    await session.commit()
    # Read the first page using the previous release's query and cursor format.
    anchor = await session.scalar(
        select(Message)
        .where(Message.thread_id == "upgrade")
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(1)
    )
    original = cursor = _encode_message_cursor("upgrade", anchor)
    seen = [anchor.content]
    for _ in range(3):
        assert cursor
        page = await list_messages_page(session, "upgrade", limit=1, cursor=cursor)
        seen.extend(item.content for item in page.items)
        cursor = page.next_cursor
    assert seen == ["Q1", "Q2", "A1", "A2"]
    assert cursor is None and not page.has_more
    await session.delete(anchor)
    await session.commit()
    with pytest.raises(ValidationError, match="消息游标无效"):
        await list_messages_page(session, "upgrade", cursor=original)


@pytest.mark.asyncio
async def test_replacing_last_sqlite_row_does_not_move_a_new_question_behind_the_cursor(message_session):
    session = message_session

    def message(key, role):
        return Message(
            thread_id="replace", id=f"{key:032x}", role=role,
            created_at=func.datetime("2026-01-02 03:04:05"),
        )

    first = message(11, MessageRole.USER)
    answer = message(22, MessageRole.ASSISTANT)
    session.add_all([first, answer])
    await session.commit()
    latest = await list_messages_page(session, "replace", limit=1)
    assert latest.items == [answer]
    await session.delete(answer)
    await session.commit()
    # SQLite reuses the deleted rowid. The new UUID sorts before the old one.
    session.add(message(1, MessageRole.USER))
    await session.commit()
    older = await list_messages_page(session, "replace", limit=1, cursor=latest.next_cursor)
    assert older.items == [first] and not older.has_more


@pytest.mark.asyncio
async def test_new_sqlite_messages_advance_even_with_a_coarse_clock(message_session, monkeypatch):
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 2, 3, 4, 5, tzinfo=tz)

    monkeypatch.setattr(agent_domain, "datetime", FrozenClock)
    question = Message(thread_id="clock", role=MessageRole.USER, id=f"{2:032x}")
    answer = Message(thread_id="clock", role=MessageRole.ASSISTANT, id=f"{1:032x}")
    for message in (question, answer):
        await agent_domain._append_message(message_session, message)
        await message_session.commit()
    assert question.created_at < answer.created_at
    page = await list_messages_page(message_session, "clock")
    assert page.items == [question, answer]
