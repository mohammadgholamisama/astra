import asyncio
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.users import _users_list_chip_counts
from app.core.database import Base
from app.models.user import User
from app.services.jalali import tehran_period_starts


def test_tehran_period_starts_at_saturday_and_jalali_boundaries():
    now = datetime.fromisoformat("2026-03-21T00:01:00+03:30")
    assert {
        key: value.isoformat() for key, value in tehran_period_starts(now).items()
    } == dict.fromkeys(("today", "week", "month", "year"), "2026-03-21T00:00:00+03:30")
    now = datetime.fromisoformat("2026-12-16T13:00:00+03:30")
    assert {
        key: value.isoformat() for key, value in tehran_period_starts(now).items()
    } == {
        "today": "2026-12-16T00:00:00+03:30",
        "week": "2026-12-12T00:00:00+03:30",
        "month": "2026-11-22T00:00:00+03:30",
        "year": "2026-03-21T00:00:00+03:30",
    }


def test_board_counts_each_expiry_window_and_excludes_undated_accounts():
    async def check():
        engine = create_async_engine("sqlite+aiosqlite://")
        now = int(datetime(2026, 12, 16, 10, tzinfo=timezone.utc).timestamp())
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with async_sessionmaker(engine)() as db:
                offsets = (1, 86400, 86401, 7*86400, 14*86400, 30*86400, 30*86400+1)
                deadlines = [0, None, now, *(now+n for n in offsets), *(now-n for n in offsets)]
                db.add_all(
                    User(username=f"test_{i}", expire=expire)
                    for i, expire in enumerate(deadlines)
                )
                await db.flush()
                counts = await _users_list_chip_counts(
                    db, search="test_", group_id=None, category_id=None, now_ts=now
                )
                assert counts.expiry_windows.future == {1: 2, 7: 4, 14: 5, 30: 6}
                assert counts.expiry_windows.past == {1: 3, 7: 5, 14: 6, 30: 7}
                assert counts.expiring_soon == 4
        finally:
            await engine.dispose()

    asyncio.run(check())


def test_recently_limited_order_uses_transition_time_before_pagination():
    from sqlalchemy import select
    from app.api.users import _recently_limited_order
    from app.models.user import UserStatus

    async def check():
        engine = create_async_engine("sqlite+aiosqlite://")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                older = User(username="older")
                newer = User(username="newer", status=UserStatus.limited)
                db.add_all((older, newer))
                await db.flush()
                newer.limited_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
                older.status = UserStatus.limited
                await db.flush()
                recorded = older.limited_at
                assert recorded is not None
                older.used_traffic = 500
                await db.flush()
                assert older.limited_at == recorded
                first = await db.scalar(
                    select(User).where(User.status == UserStatus.limited)
                    .order_by(_recently_limited_order(), User.id.desc()).limit(1)
                )
                assert first is older
                older.status = UserStatus.active
                await db.flush()
                assert older.limited_at is None
        finally:
            await engine.dispose()

    asyncio.run(check())


def test_schema_upgrade_preserves_legacy_limited_users():
    from sqlalchemy import create_engine
    from app.core.schema_sync import sync_schema_sync

    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            Base.metadata.create_all(conn)
            conn.execute(User.__table__.insert().values(
                username="legacy", sub_token="legacy-token", status="limited",
            ))
            conn.exec_driver_sql("ALTER TABLE users DROP COLUMN limited_at")
            sync_schema_sync(conn)
            sync_schema_sync(conn)
            assert conn.exec_driver_sql(
                "SELECT username, status, limited_at FROM users"
            ).one() == ("legacy", "limited", None)
    finally:
        engine.dispose()


def test_limited_list_returns_quota_time_without_service_expiration():
    from app.api.users import _list_users_impl
    from app.models.user import UserStatus

    async def check():
        engine = create_async_engine("sqlite+aiosqlite://")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            async with sessions() as db:
                user = User(username="quota_date", status=UserStatus.limited, expire=0)
                db.add(user)
                await db.commit()
                expected = user.limited_at
                assert expected is not None
            for details, search in [(False, None), (True, None), (True, "quota_date")]:
                async with sessions() as db:
                    page = await _list_users_impl(
                        offset=0, limit=10, search=search, group_id=None, category_id=None,
                        filter="limited", sort="newest", refresh=False, include_counts=False,
                        details=details, db=db,
                    )
                    row, = page.users
                    assert row.expire == 0
                    assert row.limited_at.replace(tzinfo=timezone.utc) == expected
        finally:
            await engine.dispose()

    asyncio.run(check())


def test_postgres_quota_clock_in_isolated_temp_table():
    import os
    import pytest
    from sqlalchemy.ext.asyncio import create_async_engine
    from app.core.schema_sync import _install_quota_transition_clock

    url = os.environ.get("ASTRA_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("requires a temporary PostgreSQL database")

    async def check():
        engine = create_async_engine(url)
        try:
            async with engine.connect() as conn:
                run = conn.exec_driver_sql
                await run("CREATE TEMP TABLE users(id int PRIMARY KEY, status text, limited_at timestamptz)")
                await run("CREATE SCHEMA quota_transition_test")
                await run("SET LOCAL search_path = quota_transition_test, pg_temp")
                await run("INSERT INTO users VALUES (1,'limited',null)")
                for _ in range(2):
                    await conn.run_sync(_install_quota_transition_clock)
                await run("UPDATE users SET status='limited' WHERE id=1")
                assert (await run("SELECT limited_at FROM users WHERE id=1")).scalar() is None
                await run("INSERT INTO users(id,status) VALUES (2,'active'),(3,'limited')")
                assert (await run("SELECT limited_at FROM users WHERE id=3")).scalar()
                restored = await run("INSERT INTO users VALUES (4,'limited','2025-01-01 00:00:00+00') RETURNING limited_at")
                assert restored.scalar().year == 2025
                first = (await run("UPDATE users SET status='limited' WHERE id=2 RETURNING limited_at")).scalar()
                assert first
                again = await run("UPDATE users SET status='limited' WHERE id=2 RETURNING limited_at")
                assert again.scalar() == first
                clear = await run("UPDATE users SET status='active' WHERE id=2 RETURNING limited_at")
                assert clear.scalar() is None
                later = await run("UPDATE users SET status='limited' WHERE id=2 RETURNING limited_at")
                assert later.scalar() > first
                await conn.rollback()
        finally:
            await engine.dispose()

    asyncio.run(check())
