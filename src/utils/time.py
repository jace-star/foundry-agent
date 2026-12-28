"""统一的 UTC 时间。"""

from __future__ import annotations

from datetime import datetime, timezone


def utcnow() -> datetime:
    """返回带时区的 UTC 时间，满足 SQLModel 对 DateTime 的要求。"""
    return datetime.now(tz=timezone.utc)


def as_utc(value: datetime) -> datetime:
    """把无时区时间按 UTC 补齐；已有时区则转到 UTC。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
