"""Tests for cross-channel awareness per-turn sidecar injection (romar#704)."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway.config import Platform
from gateway.run_turn_prepare import GatewayTurnPrepareMixin
from gateway.session import SessionContext, SessionSource, build_session_context_prompt
from gateway.user_context_tracker import UserContextTracker, format_switch_event


class _DummyRunner(GatewayTurnPrepareMixin):
    pass


def _make_source(
    *,
    platform: Platform = Platform.DISCORD,
    user_id: str = "user-1",
    chat_id: str = "chan-dm",
    chat_name: str = "dm-user-1",
    chat_type: str = "dm",
    guild_id: str = "guild-1",
) -> SessionSource:
    return SessionSource(
        platform=platform,
        chat_id=chat_id,
        chat_name=chat_name,
        chat_type=chat_type,
        user_id=user_id,
        guild_id=guild_id,
    )


def _flush_tracker(tracker: UserContextTracker, timeout: float = 2.0) -> None:
    """Wait until the tracker's background writer has flushed pending writes."""
    deadline = time.monotonic() + timeout
    while not tracker._write_queue.empty() and time.monotonic() < deadline:
        time.sleep(0.02)
    # Give the writer loop one more tick to commit the drained batch.
    time.sleep(0.15)


def test_group_to_dm_switch_injects_sidecar_and_dedups(tmp_path):
    tracker = UserContextTracker(
        db_path=tmp_path / "tracker.db",
        config={"injection_mode": "on-switch", "window_minutes": 30, "budget_minutes": 5},
    )
    runner = _DummyRunner()
    try:
        voice_src = _make_source(
            chat_id="chan-voice",
            chat_name="general-voice",
            chat_type="group",
        )
        voice_evt = SimpleNamespace(internal=False, text="The secret passphrase is blue pelican")
        with (
            patch("hermes_cli.config.load_config", return_value={"memory": {"cross_channel_awareness": True}}),
            patch("gateway.user_context_tracker.get_user_context_tracker", return_value=tracker),
        ):
            # First message in voice: no prior session to switch from.
            note1 = runner._cross_channel_sidecar_note(voice_evt, voice_src, "sess-voice", voice_evt.text)
            assert note1 is None
            _flush_tracker(tracker)

            # Switch to DM: should inject the voice session's hint via sidecar note.
            dm_src = _make_source(chat_id="chan-dm", chat_name="dm-user-1", chat_type="dm")
            dm_evt = SimpleNamespace(internal=False, text="What did I just mention in voice?")
            note2 = runner._cross_channel_sidecar_note(dm_evt, dm_src, "sess-dm", dm_evt.text)
            assert note2 is not None
            assert "general-voice" in note2
            assert "blue pelican" in note2

            # Second turn in the same DM session: dedup prevents re-injection.
            note3 = runner._cross_channel_sidecar_note(dm_evt, dm_src, "sess-dm", "follow up")
            assert note3 is None
    finally:
        tracker.shutdown()


@pytest.mark.parametrize("venue_aware", [True, False])
def test_dm_never_leaks_into_public_channel(tmp_path, venue_aware):
    tracker = UserContextTracker(
        db_path=tmp_path / "tracker.db",
        config={
            "injection_mode": "on-switch",
            "window_minutes": 30,
            "budget_minutes": 5,
            "venue_aware": venue_aware,
        },
    )
    runner = _DummyRunner()
    try:
        dm_src = _make_source(chat_id="chan-dm", chat_name="dm-user-1", chat_type="dm")
        dm_evt = SimpleNamespace(internal=False, text="private banking note")
        with (
            patch("hermes_cli.config.load_config", return_value={"memory": {"cross_channel_awareness": True}}),
            patch("gateway.user_context_tracker.get_user_context_tracker", return_value=tracker),
        ):
            assert runner._cross_channel_sidecar_note(dm_evt, dm_src, "sess-dm", dm_evt.text) is None
            _flush_tracker(tracker)

            group_src = _make_source(chat_id="chan-group", chat_name="team-chat", chat_type="group")
            group_evt = SimpleNamespace(internal=False, text="hey everyone")
            assert runner._cross_channel_sidecar_note(group_evt, group_src, "sess-group", group_evt.text) is None
    finally:
        tracker.shutdown()


def test_shadow_mode_records_without_injecting(tmp_path):
    tracker = UserContextTracker(
        db_path=tmp_path / "tracker.db",
        config={"injection_mode": "shadow", "window_minutes": 30, "budget_minutes": 5},
    )
    runner = _DummyRunner()
    try:
        voice_src = _make_source(chat_id="chan-voice", chat_name="general-voice", chat_type="group")
        dm_src = _make_source(chat_id="chan-dm", chat_name="dm-user-1", chat_type="dm")
        evt = SimpleNamespace(internal=False, text="shadow test message")
        with (
            patch("hermes_cli.config.load_config", return_value={"memory": {"cross_channel_awareness": True}}),
            patch("gateway.user_context_tracker.get_user_context_tracker", return_value=tracker),
        ):
            assert runner._cross_channel_sidecar_note(evt, voice_src, "sess-voice", evt.text) is None
            _flush_tracker(tracker)
            assert runner._cross_channel_sidecar_note(evt, dm_src, "sess-dm", "hi") is None
            row = tracker._conn.execute(
                "SELECT announced_switch_from FROM user_activity WHERE session_key = ?",
                ("sess-voice",),
            ).fetchone()
            assert row is not None
            assert row["announced_switch_from"] == "sess-dm"
    finally:
        tracker.shutdown()


def test_build_session_context_prompt_does_not_call_tracker():
    src = _make_source(chat_id="chan-dm", chat_name="dm-user-1", chat_type="dm")
    ctx = SessionContext(
        source=src,
        connected_platforms=[Platform.DISCORD],
        home_channels={},
        session_key="sess-dm",
    )
    with patch("gateway.user_context_tracker.get_user_context_tracker") as mock_get:
        prompt = build_session_context_prompt(ctx)
    assert prompt
    mock_get.assert_not_called()


def test_internal_and_local_turns_skipped():
    runner = _DummyRunner()
    with patch("gateway.user_context_tracker.get_user_context_tracker") as mock_get:
        assert runner._cross_channel_sidecar_note(
            SimpleNamespace(internal=True, text="hi"),
            _make_source(),
            "sess-1",
            "hi",
        ) is None
        assert runner._cross_channel_sidecar_note(
            SimpleNamespace(internal=False, text="hi"),
            _make_source(platform=Platform.LOCAL),
            "sess-2",
            "hi",
        ) is None
    mock_get.assert_not_called()


def test_format_switch_event_handles_empty_hint_and_stale():
    from gateway.user_context_tracker import SwitchEvent

    evt = SwitchEvent(
        previous_session_key="sess-v",
        previous_channel="voice-lounge",
        previous_hint="",
        elapsed_minutes=125,
        is_stale=True,
        platform="discord",
    )
    rendered = format_switch_event(evt)
    assert "voice-lounge" in rendered
    assert "125m ago, stale" in rendered
    assert rendered.endswith(".]")
