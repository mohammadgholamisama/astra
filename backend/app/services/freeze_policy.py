"""Only explicit administrative blocks may freeze a fully unlimited subscription."""
from app.models.user import UserStatus


def may_freeze(user):
    if user.status == UserStatus.disabled:
        return True
    if user.status == UserStatus.limited:
        return int(user.data_limit or 0) > 0
    if user.status == UserStatus.expired:
        return int(user.expire or 0) > 0
    return False
