"""Unit tests for ScheduleService (backlog T-SCH)."""

from __future__ import annotations

from datetime import date, datetime, time as dt_time, timezone

import pytest

from dsign.models import PlaybackStatus, Playlist, ScheduleException, ScheduleRule
from dsign.services.schedule_service import ScheduleService, ScheduleValidationError, playlist_color


def _weekly_rule_payload(playlist_id: int, **overrides):
    base = {
        "playlist_id": playlist_id,
        "days_of_week": 0b0111110,  # Mon–Fri
        "start_time": "09:00",
        "end_time": "18:00",
        "repeat_type": "weekly",
        "priority": 5,
    }
    base.update(overrides)
    return base


def test_parse_rule_data_monthly_requires_valid_from(schedule_db):
    _app, session, _user, playlist = schedule_db
    svc = ScheduleService(session)

    with pytest.raises(ScheduleValidationError, match="valid_from is required"):
        svc.parse_rule_data(
            _weekly_rule_payload(playlist.id, repeat_type="monthly"),
            partial=False,
        )


def test_monthly_matches_anchor_day_of_month(schedule_db):
    _app, session, _user, playlist = schedule_db
    svc = ScheduleService(session)
    rule = ScheduleRule(
        playlist_id=playlist.id,
        days_of_week=127,
        start_time=dt_time(9, 0),
        end_time=dt_time(18, 0),
        repeat_type="monthly",
        valid_from=date(2026, 1, 15),
        enabled=True,
    )

    assert svc._monthly_matches(rule, date(2026, 7, 15)) is True
    assert svc._monthly_matches(rule, date(2026, 7, 14)) is False
    assert svc._monthly_matches(rule, date(2026, 2, 15)) is True


def test_expand_week_includes_weekly_rule(schedule_db, monkeypatch):
    _app, session, _user, playlist = schedule_db
    svc = ScheduleService(session)
    monkeypatch.setattr(
        "dsign.services.schedule_service.local_now",
        lambda _ss=None: datetime(2026, 7, 8, 12, 0, tzinfo=timezone.utc),
    )

    rule = svc.create_rule(_weekly_rule_payload(playlist.id))
    payload = svc.expand_week("2026-07-07")

    assert payload["week_start"] == "2026-07-06"  # Monday of ISO week containing 2026-07-07
    dates = {inst["date"] for inst in payload["instances"] if inst["rule_id"] == rule.id}
    assert "2026-07-08" in dates  # Wednesday in that ISO week
    assert "2026-07-12" not in dates  # Sunday not in Mon–Fri mask


def test_expand_month_includes_monthly_rule(schedule_db, monkeypatch):
    _app, session, _user, playlist = schedule_db
    svc = ScheduleService(session)
    monkeypatch.setattr(
        "dsign.services.schedule_service.local_now",
        lambda _ss=None: datetime(2026, 7, 8, 12, 0, tzinfo=timezone.utc),
    )

    rule = svc.create_rule(
        _weekly_rule_payload(
            playlist.id,
            repeat_type="monthly",
            valid_from="2026-07-15",
            days_of_week=127,
        )
    )
    payload = svc.expand_month("2026-07-01")

    assert payload["month_start"] == "2026-07-01"
    month_dates = {inst["date"] for inst in payload["instances"] if inst["rule_id"] == rule.id}
    assert month_dates == {"2026-07-15"}


def test_exception_skips_rule_instance(schedule_db, monkeypatch):
    _app, session, _user, playlist = schedule_db
    svc = ScheduleService(session)
    monkeypatch.setattr(
        "dsign.services.schedule_service.local_now",
        lambda _ss=None: datetime(2026, 7, 8, 12, 0, tzinfo=timezone.utc),
    )

    rule = svc.create_rule(_weekly_rule_payload(playlist.id))
    skip_day = "2026-07-08"
    svc.add_exception(rule.id, skip_day)

    payload = svc.expand_week("2026-07-07")
    dates = {inst["date"] for inst in payload["instances"] if inst["rule_id"] == rule.id}
    assert skip_day not in dates

    assert svc.remove_exception(rule.id, skip_day) is True
    payload2 = svc.expand_week("2026-07-07")
    dates2 = {inst["date"] for inst in payload2["instances"] if inst["rule_id"] == rule.id}
    assert skip_day in dates2


def test_batch_mutate_create_update_archive(schedule_db):
    _app, session, _user, playlist = schedule_db
    svc = ScheduleService(session)

    result = svc.batch_mutate(
        create=[_weekly_rule_payload(playlist.id, start_time="08:00", end_time="12:00")],
    )
    assert result["success"] is True
    assert len(result["created"]) == 1
    rule_id = result["created"][0]["id"]

    result2 = svc.batch_mutate(
        update=[{"id": rule_id, "start_time": "10:00"}],
        archive=[rule_id],
    )
    assert result2["success"] is True
    assert result2["updated"][0]["start_time"] == "10:00"
    assert rule_id in result2["archived"]
    assert svc.get_rule(rule_id) is None


def test_add_exception_idempotent(schedule_db):
    _app, session, _user, playlist = schedule_db
    svc = ScheduleService(session)
    rule = svc.create_rule(_weekly_rule_payload(playlist.id))

    row1 = svc.add_exception(rule.id, "2026-07-10")
    row2 = svc.add_exception(rule.id, "2026-07-10")

    assert row1.id == row2.id
    count = session.query(ScheduleException).filter_by(rule_id=rule.id).count()
    assert count == 1


def test_overnight_and_end_of_day_validation(schedule_db):
    _app, session, _user, playlist = schedule_db
    svc = ScheduleService(session)

    overnight = svc.create_rule(
        _weekly_rule_payload(playlist.id, days_of_week=1, start_time="22:00", end_time="02:00")
    )
    assert svc.rule_to_dict(overnight)["overnight"] is True

    until_midnight = svc.create_rule(
        _weekly_rule_payload(playlist.id, days_of_week=1, start_time="20:00", end_time="00:00")
    )
    assert svc.rule_to_dict(until_midnight)["overnight"] is False

    until_2359 = svc.create_rule(
        _weekly_rule_payload(playlist.id, days_of_week=1, start_time="09:00", end_time="23:59")
    )
    assert svc.rule_to_dict(until_2359)["end_time"] == "23:59"

    # Resizing a 00:00–23:00 slot to the bottom of the grid sends 00:00–00:00 (full 24h).
    full_day = svc.create_rule(
        _weekly_rule_payload(playlist.id, days_of_week=16, start_time="00:00", end_time="23:00")
    )
    updated = svc.update_rule(full_day.id, {"start_time": "00:00", "end_time": "00:00"})
    assert updated.end_time == dt_time(0, 0)
    assert svc.find_active_rule(datetime(2026, 7, 10, 0, 0, 0, tzinfo=timezone.utc)).id == full_day.id
    assert svc.find_active_rule(datetime(2026, 7, 10, 23, 59, 59, tzinfo=timezone.utc)).id == full_day.id
    assert svc.find_active_rule(datetime(2026, 7, 11, 0, 0, 0, tzinfo=timezone.utc)) is None
    inst = next(i for i in svc.expand_week("2026-07-06")["instances"] if i["rule_id"] == full_day.id)
    assert inst["overnight"] is False
    assert inst["has_conflict"] is False


def test_midnight_handoff_and_2359_has_no_dead_minute(schedule_db):
    _app, session, _user, playlist = schedule_db
    svc = ScheduleService(session)

    evening = svc.create_rule(
        _weekly_rule_payload(playlist.id, days_of_week=1, start_time="20:00", end_time="00:00")
    )
    morning = svc.create_rule(
        _weekly_rule_payload(playlist.id, days_of_week=2, start_time="00:00", end_time="06:00")
    )
    until_2359 = svc.create_rule(
        _weekly_rule_payload(playlist.id, days_of_week=4, start_time="18:00", end_time="23:59")
    )

    # Monday 2026-07-06 23:59:59 -> evening slot still on air
    assert svc.find_active_rule(datetime(2026, 7, 6, 23, 59, 59, tzinfo=timezone.utc)).id == evening.id
    # Tuesday 2026-07-07 00:00:00 -> exact handoff, no idle gap
    assert svc.find_active_rule(datetime(2026, 7, 7, 0, 0, 0, tzinfo=timezone.utc)).id == morning.id
    assert svc.find_active_rule(datetime(2026, 7, 7, 5, 59, 59, tzinfo=timezone.utc)).id == morning.id
    assert svc.find_active_rule(datetime(2026, 7, 7, 6, 0, 0, tzinfo=timezone.utc)) is None
    # Wednesday 23:59:45 -> 23:59 means end of day, not 23:59:00 cutoff
    assert svc.find_active_rule(datetime(2026, 7, 8, 23, 59, 45, tzinfo=timezone.utc)).id == until_2359.id
    assert svc.find_active_rule(datetime(2026, 7, 9, 0, 0, 0, tzinfo=timezone.utc)) is None


def test_overnight_weekly_rule_plays_on_next_day_without_restart(schedule_db, monkeypatch):
    app, session, _user, playlist = schedule_db
    svc = ScheduleService(session)

    rule = svc.create_rule(
        _weekly_rule_payload(playlist.id, days_of_week=1, start_time="22:00", end_time="02:00")
    )
    session.add(
        PlaybackStatus(
            id=1,
            playlist_id=playlist.id,
            status="playing",
            source="schedule",
            rule_id=rule.id,
        )
    )
    session.commit()

    tue_night = datetime(2026, 7, 7, 0, 30, tzinfo=timezone.utc)
    assert svc.find_active_rule(datetime(2026, 7, 6, 22, 0, tzinfo=timezone.utc)).id == rule.id
    assert svc.find_active_rule(tue_night).id == rule.id
    assert svc.find_active_rule(datetime(2026, 7, 7, 1, 59, 59, tzinfo=timezone.utc)).id == rule.id
    assert svc.find_active_rule(datetime(2026, 7, 7, 2, 0, 0, tzinfo=timezone.utc)) is None

    # ScheduleEngine must not re-enqueue play across midnight for the same rule.
    from dsign.services.schedule_engine import ScheduleEngine
    from unittest.mock import MagicMock

    playback = MagicMock()
    playback._app = app
    playback.db_session = session
    engine = ScheduleEngine(playback, svc, logger=MagicMock())
    monkeypatch.setattr("dsign.services.schedule_engine.local_now", lambda _ss=None: tue_night)
    assert engine.plan_action(ignore_manual=True) is None

    monkeypatch.setattr("dsign.services.schedule_service.local_now", lambda _ss=None: tue_night)
    payload = svc.expand_week("2026-07-06")
    inst = next(i for i in payload["instances"] if i["rule_id"] == rule.id)
    assert inst["date"] == "2026-07-06"
    assert inst["overnight"] is True
    assert inst["is_playing_now"] is True
    assert inst["progress_percent"] == 62  # 2.5h of 4h = 62.5% (round-half-to-even)


def test_overnight_conflicts_detected_across_days(schedule_db, monkeypatch):
    _app, session, _user, playlist = schedule_db
    svc = ScheduleService(session)
    monkeypatch.setattr(
        "dsign.services.schedule_service.local_now",
        lambda _ss=None: datetime(2026, 7, 6, 12, 0, tzinfo=timezone.utc),
    )

    svc.create_rule(_weekly_rule_payload(playlist.id, days_of_week=1, start_time="22:00", end_time="02:00"))
    svc.create_rule(_weekly_rule_payload(playlist.id, days_of_week=2, start_time="01:00", end_time="03:00"))
    svc.create_rule(_weekly_rule_payload(playlist.id, days_of_week=1, start_time="20:00", end_time="22:00"))
    svc.create_rule(_weekly_rule_payload(playlist.id, days_of_week=2, start_time="03:00", end_time="04:00"))

    payload = svc.expand_week("2026-07-06")
    by_start = {i["start_time"]: i["has_conflict"] for i in payload["instances"]}
    assert by_start["22:00"] is True
    assert by_start["01:00"] is True
    assert by_start["20:00"] is False
    assert by_start["03:00"] is False


def test_find_next_rule_includes_midnight_start(schedule_db):
    _app, session, _user, playlist = schedule_db
    svc = ScheduleService(session)
    svc.create_rule(_weekly_rule_payload(playlist.id, days_of_week=2, start_time="00:00", end_time="06:00"))

    nxt = svc.find_next_rule(datetime(2026, 7, 6, 23, 0, tzinfo=timezone.utc))
    assert nxt is not None
    assert nxt["date"] == "2026-07-07"
    assert nxt["start_time"] == "00:00"


def test_playlist_color_stable_and_exposed(schedule_db):
    _app, session, _user, playlist = schedule_db
    svc = ScheduleService(session)

    first = playlist_color(playlist.id)
    assert first == playlist_color(playlist.id)
    assert {"accent", "bg", "text"} <= set(first)
    accents = {playlist_color(i)["accent"] for i in range(1, 11)}
    assert len(accents) == 10

    rule = svc.create_rule(_weekly_rule_payload(playlist.id))
    assert svc.rule_to_dict(rule)["color"] == first
    inst = svc.expand_week("2026-07-06")["instances"][0]
    assert inst["color"] == first