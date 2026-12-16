import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.models.user import UserStatus
from app.services import orchestrator


@pytest.mark.parametrize(
    ("remote_deadline_delta", "usage", "created_age", "start_delta", "expires_delta"),
    [
        (None, 0, 3600, None, 0),
        (None, 100, 3600, 0, 86400),
        (84600, 100, 3600, -1800, 84600),
        (84600, 100, 120, 0, 86400),
        (20, 100, 90000, -86380, 20),
    ],
)
def test_service_start_uses_the_timer_clock_without_changing_creation_or_expiry(
    remote_deadline_delta, usage, created_age, start_delta, expires_delta,
):
    now = 1765886400
    created = datetime.fromtimestamp(now - created_age, tz=timezone.utc)
    user = SimpleNamespace(
        username="test_dates",
        status=UserStatus.on_hold,
        on_hold_expire_duration=86400,
        created_at=created,
        activated_at=None,
        expire=0,
        used_traffic=usage,
        panel_accounts=[],
    )
    if remote_deadline_delta is not None:
        user._hold_remote_expire = now + remote_deadline_delta
    db = AsyncMock()

    with patch.object(orchestrator.time, "time", return_value=now):
        activated = asyncio.run(orchestrator.activate_on_hold_if_used(db, user))

    assert activated is (start_delta is not None)
    assert user.created_at == created
    if start_delta is None:
        assert user.activated_at is None
        assert user.expire == 0
        db.flush.assert_not_awaited()
    else:
        assert user.activated_at == datetime.fromtimestamp(now + start_delta, tz=timezone.utc)
        assert user.expire == now + expires_delta
        db.flush.assert_awaited_once()
