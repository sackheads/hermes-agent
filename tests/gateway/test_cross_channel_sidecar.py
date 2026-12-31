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
    user_id: str | None = "user-1",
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
        assert runner._cross_channel_sidecar_note(
            SimpleNamespace(internal=False, text="my door code is 1234"),
            _make_source(user_id=None, chat_id="group-a", chat_name="group-a", chat_type="group"),
            "sess-3",
            "my door code is 1234",
        ) is None
        assert runner._cross_channel_sidecar_note(
            SimpleNamespace(internal=False, text="hi"),
            _make_source(user_id="", chat_id="group-b", chat_name="group-b", chat_type="group"),
            "sess-4",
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


def test_repeat_switch_reannounces_after_new_origin_activity(tmp_path):
    """romar#704 / hermes-agent#9: new activity in origin clears announced_switch_from/announced_at."""
    tracker = UserContextTracker(
        db_path=tmp_path / "tracker.db",
        config={"injection_mode": "on-switch", "window_minutes": 30, "budget_minutes": 0},
    )
    runner = _DummyRunner()
    try:
        voice_src = _make_source(chat_id="chan-voice", chat_name="general-voice", chat_type="group")
        dm_src = _make_source(chat_id="chan-dm", chat_name="dm-user-1", chat_type="dm")
        with (
            patch("hermes_cli.config.load_config", return_value={"memory": {"cross_channel_awareness": True}}),
            patch("gateway.user_context_tracker.get_user_context_tracker", return_value=tracker),
        ):
            runner._cross_channel_sidecar_note(SimpleNamespace(internal=False, text="fact ONE"), voice_src, "sess-voice", "fact ONE")
            _flush_tracker(tracker)
            note1 = runner._cross_channel_sidecar_note(SimpleNamespace(internal=False, text="check"), dm_src, "sess-dm", "check")
            assert note1 is not None and "fact ONE" in note1

            # New activity in the same voice session must make the next switch announce again.
            runner._cross_channel_sidecar_note(SimpleNamespace(internal=False, text="fact TWO"), voice_src, "sess-voice", "fact TWO")
            _flush_tracker(tracker)
            note2 = runner._cross_channel_sidecar_note(SimpleNamespace(internal=False, text="check again"), dm_src, "sess-dm", "check again")
            assert note2 is not None and "fact TWO" in note2
    finally:
        tracker.shutdown()


def test_recency_beats_message_count(tmp_path):
    """hermes-agent#9: most recent eligible session wins over an older chatty one."""
    tracker = UserContextTracker(
        db_path=tmp_path / "tracker.db",
        config={"injection_mode": "on-switch", "window_minutes": 30, "budget_minutes": 0},
    )
    try:
        now = time.time()
        tracker._conn.execute(
            """INSERT INTO user_activity
               (user_id, session_key, platform, guild_id, channel_name,
                chat_type, sensitivity, last_active, message_count, recency_hint)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("user-1", "sess-old", "discord", "guild-1", "old-chat", "group", "public", now - 20 * 60, 5, "stale topic"),
        )
        tracker._conn.execute(
            """INSERT INTO user_activity
               (user_id, session_key, platform, guild_id, channel_name,
                chat_type, sensitivity, last_active, message_count, recency_hint)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("user-1", "sess-voice", "discord", "guild-1", "voice-lounge", "group", "public", now - 60, 1, "recent voice note"),
        )
        tracker._conn.commit()

        evt = tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        )
        assert evt is not None
        assert evt.previous_session_key == "sess-voice"
        assert "recent voice note" in evt.previous_hint
    finally:
        tracker.shutdown()


def test_shared_thread_mark_announced_is_per_user(tmp_path):
    """hermes-agent#9: user A's switch from a shared thread must not consume user B's switch."""
    tracker = UserContextTracker(
        db_path=tmp_path / "tracker.db",
        config={"injection_mode": "on-switch", "window_minutes": 30, "budget_minutes": 0},
    )
    try:
        now = time.time()
        for uid, hint in (("user-A", "A note"), ("user-B", "B note")):
            tracker._conn.execute(
                """INSERT INTO user_activity
                   (user_id, session_key, platform, guild_id, channel_name,
                    chat_type, sensitivity, last_active, message_count, recency_hint)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (uid, "sess-thread", "discord", "guild-1", "shared-thread", "group", "public", now - 30, 1, hint),
            )
        tracker._conn.commit()

        evt_a = tracker.detect_switch(
            user_id="user-A", session_key="sess-dm-a", platform="discord",
            guild_id="guild-1", chat_type="dm", sensitivity="restricted",
        )
        evt_b = tracker.detect_switch(
            user_id="user-B", session_key="sess-dm-b", platform="discord",
            guild_id="guild-1", chat_type="dm", sensitivity="restricted",
        )
        assert evt_a is not None and evt_a.previous_hint == "A note"
        assert evt_b is not None and evt_b.previous_hint == "B note"
    finally:
        tracker.shutdown()


def test_get_user_context_tracker_is_scoped_by_hermes_home(tmp_path):
    """hermes-agent#9: multiplexed profiles must not share a single tracker DB."""
    import gateway.user_context_tracker as uct

    home_a = tmp_path / "home-a"
    home_b = tmp_path / "home-b"
    home_a.mkdir()
    home_b.mkdir()
    saved = dict(uct._trackers)
    uct._trackers.clear()
    try:
        with (
            patch("hermes_cli.config.load_config", return_value={"memory": {"cross_channel_awareness": True}}),
            patch("hermes_constants.get_hermes_home", return_value=home_a),
        ):
            t_a = uct.get_user_context_tracker()
        with (
            patch("hermes_cli.config.load_config", return_value={"memory": {"cross_channel_awareness": True}}),
            patch("hermes_constants.get_hermes_home", return_value=home_b),
        ):
            t_b = uct.get_user_context_tracker()

        assert t_a is not None and t_b is not None
        assert t_a is not t_b
        assert t_a._db_path != t_b._db_path
        assert t_a._db_path.parent == home_a.resolve()
        assert t_b._db_path.parent == home_b.resolve()
    finally:
        for t in uct._trackers.values():
            t.shutdown()
        uct._trackers.clear()
        uct._trackers.update(saved)


def test_hmwa_prepare_turn_stages_cross_channel_sidecar_note():
    """hermes-agent#9: exercise _hmwa_prepare_turn directly so dead call sites fail."""
    import asyncio

    staged: dict[str, list[str]] = {}

    class _PrepareRunner(GatewayTurnPrepareMixin):
        config = SimpleNamespace()
        async_session_store = SimpleNamespace()

        async def _hmwa_open_session(self, *a, **kw):
            return False, False

        def _set_session_env(self, context):
            return ()

        def _pinned_session_context_prompt(self, *a, **kw):
            return "ctx"

        async def _hmwa_acquire_turn_lease(self, *a, **kw):
            return None

        async def _mark_durable_active_turn(self, *a, **kw):
            return True

        async def _hmwa_run_session_hygiene(self, event, source, session_entry, session_key, history, _quick_key, run_generation):
            return history

        async def _hmwa_first_contact_notes(self, *a, **kw):
            return None

        def _voice_channel_sidecar_note(self, *a, **kw):
            return None

        async def _prepare_profile_scoped_inbound_message_text(self, **kw):
            return "hello"

        def _hmwa_apply_message_timestamp(self, event, message_text):
            return message_text, message_text, None

        def _cross_channel_sidecar_note(self, event, source, session_key, message_text):
            return "[Cross-channel context: voice-lounge (discord, 1m ago: blue pelican)]"

        def _set_pending_turn_sidecar_notes(self, session_key, notes):
            staged[session_key] = list(notes)

        def _bind_adapter_run_generation(self, *a, **kw):
            return None

        def _delivery_adapter_for(self, source):
            return None

    async def _load_transcript(sid):
        return []

    runner = _PrepareRunner()
    runner.async_session_store.load_transcript = _load_transcript
    source = _make_source(chat_id="chan-dm", chat_name="dm-user-1", chat_type="dm")
    event = SimpleNamespace(internal=False, text="hello", message_id="msg-1")
    entry = SimpleNamespace(session_id="sid-1", session_key="sess-dm", yolo=None)

    with (
        patch("gateway.run._load_gateway_config", return_value={}),
        patch("approval.yolo.restore_gateway_yolo"),
        patch("gateway.run_turn_prepare.build_session_context", return_value=SimpleNamespace()),
        patch("gateway.response_filters.display_kind_for_event", return_value=None),
    ):
        result, _ = asyncio.run(
            runner._hmwa_prepare_turn(event, source, entry, "sess-dm", "qk-1", 1)
        )

    assert result is not None
    assert staged.get("sess-dm") == [
        "[Cross-channel context: voice-lounge (discord, 1m ago: blue pelican)]"
    ]


def test_second_turn_does_not_fall_through_to_older_session(tmp_path):
    """romar#707: once the most recent eligible row is announced, later turns return None."""
    tracker = UserContextTracker(
        db_path=tmp_path / "tracker.db",
        config={"injection_mode": "on-switch", "window_minutes": 30, "budget_minutes": 5},
    )
    try:
        now = time.time()
        tracker._conn.execute(
            """INSERT INTO user_activity
               (user_id, session_key, platform, guild_id, channel_name,
                chat_type, sensitivity, last_active, message_count, recency_hint)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("user-1", "sess-older", "discord", "guild-1", "older", "group", "public", now - 120, 1, "OLD topic"),
        )
        tracker._conn.execute(
            """INSERT INTO user_activity
               (user_id, session_key, platform, guild_id, channel_name,
                chat_type, sensitivity, last_active, message_count, recency_hint)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("user-1", "sess-voice", "discord", "guild-1", "voice", "group", "public", now - 30, 1, "voice thing"),
        )
        tracker._conn.commit()

        evt1 = tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        )
        assert evt1 is not None
        assert evt1.previous_session_key == "sess-voice"
        assert "voice thing" in evt1.previous_hint

        # Subsequent turns in the same DM session without a switch must not fall
        # through to the older session.
        evt2 = tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        )
        assert evt2 is None

        evt3 = tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        )
        assert evt3 is None
    finally:
        tracker.shutdown()


def test_budget_suppression_does_not_fall_through_to_older_session(tmp_path):
    """romar#707/#709: budget is per (origin, destination), never falls through to older."""
    tracker = UserContextTracker(
        db_path=tmp_path / "tracker.db",
        config={"injection_mode": "on-switch", "window_minutes": 30, "budget_minutes": 5},
    )
    try:
        now = time.time()
        tracker._conn.execute(
            """INSERT INTO user_activity
               (user_id, session_key, platform, guild_id, channel_name,
                chat_type, sensitivity, last_active, message_count, recency_hint)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("user-1", "sess-older", "discord", "guild-1", "older", "group", "public", now - 120, 1, "OLD topic"),
        )
        tracker._conn.execute(
            """INSERT INTO user_activity
               (user_id, session_key, platform, guild_id, channel_name,
                chat_type, sensitivity, last_active, message_count, recency_hint,
                announced_switch_from, announced_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("user-1", "sess-voice", "discord", "guild-1", "voice", "group", "public", now - 30, 1, "voice thing",
             "sess-other-dm", now - 10),
        )
        tracker._conn.commit()

        # Announcing sess-voice to sess-other-dm 10s ago must NOT suppress a
        # real switch into sess-dm (romar#709).
        evt1 = tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        )
        assert evt1 is not None
        assert evt1.previous_session_key == "sess-voice"

        # Now sess-voice IS announced to sess-dm: a subsequent turn in sess-dm
        # must return None rather than fall through to sess-older (romar#707).
        evt2 = tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        )
        assert evt2 is None
    finally:
        tracker.shutdown()


def test_per_destination_budget_allows_immediate_switch_and_no_delayed_repeat(tmp_path):
    """romar#709: announcing to dm1 must not suppress dm2 or delay it to a later turn."""
    tracker = UserContextTracker(
        db_path=tmp_path / "tracker.db",
        config={"injection_mode": "on-switch", "window_minutes": 30, "budget_minutes": 5},
    )
    try:
        tracker.record_message(
            user_id="user-1",
            session_key="sess-voice",
            platform="discord",
            guild_id="guild-1",
            channel_name="voice",
            chat_type="group",
            sensitivity="public",
            message_text="voice topic",
        )
        _flush_tracker(tracker)

        evt_dm1 = tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm1",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        )
        assert evt_dm1 is not None and evt_dm1.previous_session_key == "sess-voice"

        # Immediately inside budget_minutes, a real switch into dm2/thread
        # must STILL receive the voice note (not None).
        evt_dm2 = tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm2",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        )
        assert evt_dm2 is not None and evt_dm2.previous_session_key == "sess-voice"

        # After budget expires, a later turn in dm2 with no switch gets None.
        tracker._conn.execute("UPDATE user_activity SET announced_at = announced_at - 400")
        tracker._conn.execute("UPDATE switch_announcements SET announced_at = announced_at - 400")
        tracker._conn.commit()

        evt_dm2_later = tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm2",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        )
        assert evt_dm2_later is None
    finally:
        tracker.shutdown()


def test_two_destinations_do_not_reannounce_first_after_budget_expires(tmp_path):
    """romar#708: telling dm2 about voice must not erase the record that dm1 was told."""
    tracker = UserContextTracker(
        db_path=tmp_path / "tracker.db",
        config={"injection_mode": "on-switch", "window_minutes": 30, "budget_minutes": 5},
    )
    try:
        tracker.record_message(
            user_id="user-1",
            session_key="sess-voice",
            platform="discord",
            guild_id="guild-1",
            channel_name="voice",
            chat_type="group",
            sensitivity="public",
            message_text="voice topic one",
        )
        _flush_tracker(tracker)

        evt1 = tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm1",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        )
        assert evt1 is not None and evt1.previous_session_key == "sess-voice"

        # Simulate budget expiring (age announced_at by 400s).
        tracker._conn.execute("UPDATE user_activity SET announced_at = announced_at - 400")
        tracker._conn.execute("UPDATE switch_announcements SET announced_at = announced_at - 400")
        tracker._conn.commit()

        evt2 = tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm2",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        )
        assert evt2 is not None and evt2.previous_session_key == "sess-voice"

        # Simulate budget expiring again.
        tracker._conn.execute("UPDATE user_activity SET announced_at = announced_at - 400")
        tracker._conn.execute("UPDATE switch_announcements SET announced_at = announced_at - 400")
        tracker._conn.commit()

        # dm1 must NOT be told about the same unchanged voice session again.
        evt3 = tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm1",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        )
        assert evt3 is None

        # New activity in voice clears per-destination announcements, so dm1 hears it again.
        tracker.record_message(
            user_id="user-1",
            session_key="sess-voice",
            platform="discord",
            guild_id="guild-1",
            channel_name="voice",
            chat_type="group",
            sensitivity="public",
            message_text="voice topic two",
        )
        _flush_tracker(tracker)

        evt4 = tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm1",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        )
        assert evt4 is not None and evt4.previous_session_key == "sess-voice"
        assert "voice topic two" in evt4.previous_hint
    finally:
        tracker.shutdown()


def test_ttl_sweep_prunes_old_switch_announcements(tmp_path):
    """romar#708: ttl_sweep removes stale rows from switch_announcements."""
    tracker = UserContextTracker(
        db_path=tmp_path / "tracker.db",
        config={"injection_mode": "on-switch", "window_minutes": 30, "stale_threshold_hours": 1},
    )
    try:
        now = time.time()
        tracker._conn.execute(
            """INSERT INTO switch_announcements
               (user_id, origin_session_key, dest_session_key, announced_at)
               VALUES (?, ?, ?, ?)""",
            ("user-1", "sess-old", "sess-dm1", now - 4 * 3600),
        )
        tracker._conn.execute(
            """INSERT INTO switch_announcements
               (user_id, origin_session_key, dest_session_key, announced_at)
               VALUES (?, ?, ?, ?)""",
            ("user-1", "sess-fresh", "sess-dm1", now - 60),
        )
        tracker._conn.commit()

        tracker.ttl_sweep()

        rows = tracker._conn.execute(
            "SELECT origin_session_key FROM switch_announcements"
        ).fetchall()
        assert [r["origin_session_key"] for r in rows] == ["sess-fresh"]
    finally:
        tracker.shutdown()


def test_malformed_cross_channel_config_falls_back_without_leaking_threads(tmp_path, caplog):
    """romar#714: malformed cross_channel config values fall back to defaults."""
    import logging
    import threading
    import gateway.user_context_tracker as uct

    home = tmp_path / "home-bad-cfg"
    home.mkdir()
    saved = dict(uct._trackers)
    uct._trackers.clear()
    before = sum(1 for t in threading.enumerate() if t.name == "uctx-writer")
    try:
        bad_cfg = {
            "memory": {
                "cross_channel_awareness": True,
                "cross_channel": {
                    "budget_minutes": "5m",
                    "window_minutes": "10m",
                    "stale_threshold_hours": True,
                    "recency_hint_length": -5,
                    "read_timeout_sec": "fast",
                    "venue_aware": "false",
                },
            }
        }
        with (
            caplog.at_level(logging.WARNING, logger="gateway.user_context_tracker"),
            patch("hermes_cli.config.load_config", return_value=bad_cfg),
            patch("hermes_constants.get_hermes_home", return_value=home),
        ):
            results = [uct.get_user_context_tracker() for _ in range(5)]

        assert all(t is not None for t in results)
        assert len({id(t) for t in results}) == 1
        tracker = results[0]
        assert tracker is not None
        assert not hasattr(tracker, "_budget_sec")
        assert tracker._window_sec == 30 * 60
        assert tracker._stale_sec == 2 * 3600
        assert tracker._hint_len == 200
        assert tracker._read_timeout == 0.05
        assert tracker._venue_aware is True

        after = sum(1 for t in threading.enumerate() if t.name == "uctx-writer")
        assert after - before == 1

        warn_text = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
        for key in ("window_minutes", "stale_threshold_hours", "recency_hint_length", "read_timeout_sec", "venue_aware"):
            assert key in warn_text
    finally:
        for t in uct._trackers.values():
            t.shutdown()
        uct._trackers.clear()
        uct._trackers.update(saved)


@pytest.mark.parametrize("bad_section", ["shadow", ["a", "b"], 42])
def test_non_mapping_cross_channel_config_falls_back_with_warning(tmp_path, caplog, bad_section):
    """romar#715: non-mapping cross_channel config falls back to defaults."""
    import logging

    with caplog.at_level(logging.WARNING, logger="gateway.user_context_tracker"):
        tracker = UserContextTracker(db_path=tmp_path / "tracker.db", config=bad_section)
    try:
        assert tracker._window_sec == 30 * 60
        assert tracker._stale_sec == 2 * 3600
        assert tracker._hint_len == 200
        assert tracker._read_timeout == 0.05
        assert tracker._venue_aware is True
        warn_text = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
        assert "cross_channel config" in warn_text
    finally:
        tracker.shutdown()


def test_non_finite_cross_channel_config_falls_back_with_warning(tmp_path, caplog):
    """romar#715: inf and nan numeric config values fall back to defaults."""
    import logging

    bad_cfg = {
        "window_minutes": float("inf"),
        "stale_threshold_hours": float("nan"),
        "recency_hint_length": float("inf"),
        "read_timeout_sec": float("nan"),
    }
    with caplog.at_level(logging.WARNING, logger="gateway.user_context_tracker"):
        tracker = UserContextTracker(db_path=tmp_path / "tracker.db", config=bad_cfg)
    try:
        assert tracker._window_sec == 30 * 60
        assert tracker._stale_sec == 2 * 3600
        assert tracker._hint_len == 200
        assert tracker._read_timeout == 0.05
        warn_text = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
        for key in bad_cfg:
            assert key in warn_text
    finally:
        tracker.shutdown()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="gateway.user_context_tracker"):
        tracker2 = UserContextTracker(
            db_path=tmp_path / "tracker2.db",
            config={"read_timeout_sec": float("inf")},
        )
    try:
        assert tracker2._read_timeout == 0.05
        warn_text = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
        assert "read_timeout_sec" in warn_text
    finally:
        tracker2.shutdown()


@pytest.mark.parametrize(
    "bad_cfg",
    [
        {"stale_threshold_hours": 1e308},
        {"window_minutes": 10**400},
        {"stale_threshold_hours": 10**400},
        {"recency_hint_length": 10**400},
        {"read_timeout_sec": 1e308},
    ],
)
def test_out_of_range_cross_channel_config_falls_back_with_warning(tmp_path, caplog, bad_cfg):
    """romar#718: oversized finite numeric config values fall back to defaults."""
    import logging

    with caplog.at_level(logging.WARNING, logger="gateway.user_context_tracker"):
        tracker = UserContextTracker(db_path=tmp_path / "tracker.db", config=bad_cfg)
    try:
        assert tracker._window_sec == 30 * 60
        assert tracker._stale_sec == 2 * 3600
        assert tracker._hint_len == 200
        assert tracker._read_timeout == 0.05
        # Verify detect_switch() and ttl_sweep() run without OverflowError
        assert tracker.detect_switch(
            user_id="user-1",
            session_key="sess-dm",
            platform="discord",
            guild_id="guild-1",
            chat_type="dm",
            sensitivity="restricted",
        ) is None
        tracker.ttl_sweep()
        warn_text = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
        for key in bad_cfg:
            assert key in warn_text
    finally:
        tracker.shutdown()


@pytest.mark.parametrize(
    "key,limit,over,attr,scale,default",
    [
        ("window_minutes", 365 * 24 * 60, 365 * 24 * 60 + 1, "_window_sec", 60, 30 * 60),
        ("stale_threshold_hours", 365 * 24, 365 * 24 + 1, "_stale_sec", 3600, 2 * 3600),
        ("recency_hint_length", 10_000, 10_001, "_hint_len", 1, 200),
        ("read_timeout_sec", 60.0, 61.0, "_read_timeout", 1.0, 0.05),
    ],
)
def test_cross_channel_numeric_bounds_exact(tmp_path, caplog, key, limit, over, attr, scale, default):
    """romar#720: exact max limit is accepted; limit+1 falls back to default with warning."""
    import logging

    with caplog.at_level(logging.WARNING, logger="gateway.user_context_tracker"):
        ok_tracker = UserContextTracker(db_path=tmp_path / "ok.db", config={key: limit})
    try:
        assert getattr(ok_tracker, attr) == limit * scale
        assert not [r for r in caplog.records if r.levelno == logging.WARNING]
    finally:
        ok_tracker.shutdown()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="gateway.user_context_tracker"):
        over_tracker = UserContextTracker(db_path=tmp_path / "over.db", config={key: over})
    try:
        assert getattr(over_tracker, attr) == default
        warn_text = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
        assert key in warn_text
    finally:
        over_tracker.shutdown()
