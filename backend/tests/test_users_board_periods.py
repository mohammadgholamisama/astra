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
