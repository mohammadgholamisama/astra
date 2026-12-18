import asyncio

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.groups import group_user_counts
from app.core.database import Base
from app.models.group import Group, GroupCategory, UserGroup
from app.models.user import User, UserStatus


def test_categories_count_unique_members_across_groups_regardless_of_original_category():
    async def check():
        engine = create_async_engine("sqlite+aiosqlite://")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with async_sessionmaker(engine)() as db:
                db.add_all([
                    GroupCategory(id=1, name="first"),
                    GroupCategory(id=2, name="second"),
                    GroupCategory(id=3, name="empty"),
                    Group(id=1, name="first-a", category_id=1),
                    Group(id=2, name="first-b", category_id=1, is_disabled=True),
                    Group(id=3, name="empty-uncategorized"),
                    Group(id=4, name="second-a", category_id=2),
                    User(id=1, username="bound_a", source_category_id=1),
                    User(id=2, username="bound_b", source_category_id=1, status=UserStatus.disabled),
                    User(id=3, username="manual"),
                    User(id=4, username="bound_other", source_category_id=2),
                ])
                await db.flush()
                db.add_all([
                    UserGroup(user_id=1, group_id=1),
                    UserGroup(user_id=1, group_id=2),
                    UserGroup(user_id=3, group_id=1),
                    UserGroup(user_id=4, group_id=1),
                    UserGroup(user_id=3, group_id=4),
                    UserGroup(user_id=4, group_id=4),
                ])
                await db.flush()
                counts = await group_user_counts(db, _admin=None)
                assert counts.targets == {1: 2, 2: 2, 3: 0, 4: 1}
                assert counts.missing == {1: 1, 2: 1, 3: 0, 4: 0}
                assert counts.categories == {1: 3, 2: 2, 3: 0}
                assert counts.groups == {1: 3, 2: 1, 3: 0, 4: 2}

                await db.delete(await db.get(UserGroup, 1))
                await db.flush()
                updated = await group_user_counts(db, _admin=None)
                assert updated.missing[1] == 2
                assert updated.categories == counts.categories
                assert updated.groups == {1: 2, 2: 1, 3: 0, 4: 2}
        finally:
            await engine.dispose()

    asyncio.run(check())


def test_remote_identity_rejects_mismatch_duplicate_or_missing():
    from app.services.group_coverage import match_accounts

    rows = [(1, "Alice", "11"), (2, "bob", "99"), (3, "old", "old"),
            (4, "shared", "13"), (5, "shared", "13"), (6, None, None)]
    assert match_accounts(rows, {"alice": "11", "bob": "12", "shared": "13", "old": "14"}) == {
        "expected": 6, "confirmed": 2, "unconfirmed": 4,
    }


def test_audit_includes_missing_target_and_manual_member_but_not_disabled_or_wrong_group():
    from unittest.mock import AsyncMock, patch
    from app.models.group import GroupPanel
    from app.models.user import PanelAccount, PanelAccountStatus
    from app.models.panel import Panel, PanelType
    from app.services.group_coverage import audit_panel

    async def check():
        engine = create_async_engine("sqlite+aiosqlite://")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                db.add_all([
                    GroupCategory(id=1, name="one"), Group(id=1, name="g", category_id=1),
                    Group(id=2, name="other"),
                    Panel(id=1, name="p", base_url="https://example.invalid", type=PanelType.pasarguard),
                    GroupPanel(group_id=1, panel_id=1),
                    User(id=1, username="target", source_category_id=1, status=UserStatus.active),
                    User(id=2, username="manual", status=UserStatus.active),
                    User(id=3, username="disabled", source_category_id=1, status=UserStatus.disabled),
                    UserGroup(user_id=2, group_id=1),
                    PanelAccount(user_id=1, group_id=2, panel_id=1, remote_username="other",
                                 status=PanelAccountStatus.active),
                    PanelAccount(user_id=2, group_id=1, panel_id=1, remote_username="manual",
                                 remote_id="12", status=PanelAccountStatus.active),
                ])
                await db.commit()
                with patch("app.services.group_coverage.inventory", new_callable=AsyncMock) as scan:
                    scan.return_value = ({"other": "11", "manual": "12"}, False)
                    assert await audit_panel(db, 1, 1) == dict(
                        expected=2, confirmed=1, unconfirmed=1, complete=False, available=True, link_ready=0)
                    with patch("app.services.group_coverage.applying", return_value=True):
                        assert await audit_panel(db, 1, 1) == {"busy": True}
                    assert scan.await_count == 1
        finally:
            await engine.dispose()

    asyncio.run(check())


def test_pasarguard_requires_membership_of_each_configured_remote_group():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch
    from app.models.panel import PanelType
    from app.services.group_coverage import inventory

    async def check():
        rows = [
            {"name": "both", "remote_id": "11", "group_ids": [1, "2", 3]},
            {"name": "wrong", "remote_id": "12", "group_ids": [1]},
            {"name": "unknown", "remote_id": "13"},
        ]
        adapter = AsyncMock()
        panel = SimpleNamespace(type=PanelType.pasarguard)
        with patch("app.adapters.factory._build_local", return_value=adapter), \
             patch("app.services.panel_account_comparison.remote_accounts", return_value=(rows, 3)):
            assert await inventory(panel, {1, 2}) == ({"both": "11"}, True)
            adapter.close.assert_awaited_once()

    asyncio.run(check())
