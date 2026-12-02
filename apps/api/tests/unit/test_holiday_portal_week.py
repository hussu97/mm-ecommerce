"""
A holiday reaches the marketplaces as a closed weekday in the pushed week.

A portal holds one recurring week and has no idea of a date, but the seven days
from today each own exactly one weekday of it. So the week pushed out is the
weekly schedule with every weekday shut whose date in that window is a holiday —
which closes the holiday and nothing else, and gives the weekday back once the
date has passed.
"""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock

import pytest

from app.services import branch_holiday_service, branch_hours_service, branch_hours_sync

WED = date(2026, 12, 2)  # Wednesday = weekday 3 (0=Sunday)
WEEK = {d: ("08:00", "23:30") for d in range(7)}


def test_a_holiday_today_shuts_today_s_weekday():
    week = branch_holiday_service.week_without_closures(
        WEEK, frozenset({"2026-12-02"}), today=WED
    )
    assert 3 not in week
    assert len(week) == 6


def test_a_holiday_later_this_week_shuts_its_weekday():
    # Saturday 2026-12-05 is weekday 6.
    week = branch_holiday_service.week_without_closures(
        WEEK, frozenset({"2026-12-05"}), today=WED
    )
    assert set(week) == {0, 1, 2, 3, 4, 5}


def test_a_holiday_next_week_changes_nothing_yet():
    # Next Wednesday is outside the window: today's Wednesday stays open.
    week = branch_holiday_service.week_without_closures(
        WEEK, frozenset({"2026-12-09"}), today=WED
    )
    assert week == WEEK


def test_the_day_after_a_holiday_its_weekday_comes_back():
    week = branch_holiday_service.week_without_closures(
        WEEK, frozenset({"2026-12-02"}), today=date(2026, 12, 3)
    )
    assert week == WEEK


def test_the_weekly_schedule_itself_is_not_modified():
    sched = dict(WEEK)
    branch_holiday_service.week_without_closures(
        sched, frozenset({"2026-12-02"}), today=WED
    )
    assert sched == WEEK


class _Holidays:
    def __init__(self, days):
        self._days = days

    def scalars(self):
        return list(self._days)


@pytest.mark.asyncio
async def test_the_hourly_mirror_pushes_the_week_with_the_holiday_shut(monkeypatch):
    async def _schedule(db, branch_id):
        return dict(WEEK)

    monkeypatch.setattr(branch_hours_service, "schedule", _schedule)
    monkeypatch.setattr(branch_hours_sync.settings, "CATALOG_SYNC_ENABLED", True)
    pushed = {}

    async def _push(db, branch, channel, sched):
        pushed[channel] = sched

    monkeypatch.setattr(branch_hours_sync, "_push_weekly_to_channel", _push)
    monkeypatch.setattr(branch_hours_sync, "_push_foodics", AsyncMock())

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_Holidays(["2026-12-02"]))
    branch = type("B", (), {"id": "b1", "name": "Sharjah", "aggregators": ["talabat"]})

    res = await branch_hours_sync.sync_branch(db, branch, today=WED)

    assert res["status"] == "closed-today"
    assert 3 not in pushed["talabat"]
    assert pushed["talabat"][4] == ("08:00", "23:30")
