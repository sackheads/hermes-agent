"""Tests for the multi-bot Discord voice name gate (romar#705)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform
from gateway.run_voice import GatewayVoiceMixin, _voice_name_gate_allows
from gateway.session import SessionSource


def _member(member_id: int, display_name: str, *, bot: bool = True, name: str | None = None):
    return SimpleNamespace(
        id=member_id,
        display_name=display_name,
        name=name or display_name,
        global_name=None,
        bot=bot,
    )


def _adapter_for(self_bot, members, *, guild_id: int = 111, text_ch_id: int = 222):
    channel = SimpleNamespace(members=members)
    vc = SimpleNamespace(channel=channel, user=self_bot)
    text_ch = SimpleNamespace(send=AsyncMock())
    client = SimpleNamespace(
        user=self_bot,
        get_guild=lambda gid: None,
        get_channel=lambda cid: text_ch if cid == text_ch_id else None,
    )
    adapter = MagicMock()
    adapter._voice_clients = {guild_id: vc}
    adapter._voice_text_channels = {guild_id: text_ch_id}
    adapter._voice_sources = {}
    adapter._client = client
    adapter._owner_profile = None
    adapter._allowed_role_ids = set()
    adapter._resolve_channel_prompt = None
    adapter._resolve_channel_skills = None
    adapter._refresh_live_gates = None
    adapter._thread_id_and_chat_for_channel = None
    adapter._guild_channel_labels = None
    adapter.build_source = lambda **kw: SessionSource(
        platform=Platform.DISCORD,
        chat_id=kw["chat_id"],
        chat_type=kw.get("chat_type", "group"),
        user_id=kw["user_id"],
        user_name=kw.get("user_name"),
        thread_id=kw.get("thread_id"),
        parent_chat_id=kw.get("parent_chat_id"),
    )
    adapter.handle_message = AsyncMock()
    return adapter, text_ch


class _DummyRunner(GatewayVoiceMixin):
    def __init__(self, adapter):
        self.adapters = {Platform.DISCORD: adapter}
        self._recent_voice_transcripts = {}

    def _canonicalize(self, source, transport_profile=None):
        return source

    def _is_user_authorized_for_source(self, source):
        return True


def _two_bot_room():
    clomp = _member(1001, "Clomp", bot=True)
    rune = _member(1002, "Rune", bot=True)
    human = _member(2001, "scromp", bot=False)
    return clomp, rune, [human, clomp, rune]


@pytest.mark.parametrize(
    "utterance",
    [
        "Clomp, check the pods",
        "Hey Clomp what time is it?",
        "Ask clomp about the deploy",
        "Thanks, Clomp!",
        "Hey Klomp, check the logs",
        "klump can you read that",
        "clomb, status please",
        "plomp what happened",
        "glomp check disk",
        "Hey clump, check the pods",
        "check the pods, clump!",
        "clom, are you there?",
    ],
)
def test_clomp_addressed_only_clomp_replies(utterance):
    clomp, rune, members = _two_bot_room()
    clomp_adapter, _ = _adapter_for(clomp, members)
    rune_adapter, _ = _adapter_for(rune, members)
    assert _voice_name_gate_allows(clomp_adapter, 111, utterance) is True
    assert _voice_name_gate_allows(rune_adapter, 111, utterance) is False


@pytest.mark.parametrize(
    "utterance",
    [
        "Rune, check the pods",
        "Hey Rune what time is it?",
        "Ask rune about the deploy",
        "Thanks, Rune!",
        "Hey roon, check the logs",
        "ruen can you read that",
        "roone, status please",
        "Hey ruin, check the logs",
        "check the logs, ruin?",
        "runes, are you there?",
    ],
)
def test_rune_addressed_only_rune_replies(utterance):
    clomp, rune, members = _two_bot_room()
    clomp_adapter, _ = _adapter_for(clomp, members)
    rune_adapter, _ = _adapter_for(rune, members)
    assert _voice_name_gate_allows(rune_adapter, 111, utterance) is True
    assert _voice_name_gate_allows(clomp_adapter, 111, utterance) is False


@pytest.mark.parametrize(
    "utterance",
    [
        "What's the weather like tomorrow?",
        "Can someone check the build status?",
        "Don't ruin the deploy with a hasty change.",
        "There is a clump of errors in the log.",
    ],
)
def test_unaddressed_and_common_words_defer_to_rune(utterance):
    """romar#716: with both agents present and neither named, only Rune replies."""
    clomp, rune, members = _two_bot_room()
    clomp_adapter, _ = _adapter_for(clomp, members)
    rune_adapter, _ = _adapter_for(rune, members)
    assert _voice_name_gate_allows(rune_adapter, 111, utterance) is True
    assert _voice_name_gate_allows(clomp_adapter, 111, utterance) is False


def test_both_named_allows_both():
    clomp, rune, members = _two_bot_room()
    clomp_adapter, _ = _adapter_for(clomp, members)
    rune_adapter, _ = _adapter_for(rune, members)
    utterance = "Rune and Clomp, both report status."
    assert _voice_name_gate_allows(clomp_adapter, 111, utterance) is True
    assert _voice_name_gate_allows(rune_adapter, 111, utterance) is True


def test_single_bot_channel_allows_everything():
    clomp = _member(1001, "Clomp", bot=True)
    human = _member(2001, "scromp", bot=False)
    adapter, _ = _adapter_for(clomp, [human, clomp])
    assert _voice_name_gate_allows(adapter, 111, "Hey Rune, check the pods") is True
    assert _voice_name_gate_allows(adapter, 111, "What's the weather like tomorrow?") is True


def test_display_name_with_suffix_matches_first_token():
    clomp = _member(1001, "Clomp (bot)", bot=True)
    rune = _member(1002, "Rune (bot)", bot=True)
    human = _member(2001, "scromp", bot=False)
    members = [human, clomp, rune]
    clomp_adapter, _ = _adapter_for(clomp, members)
    rune_adapter, _ = _adapter_for(rune, members)
    assert _voice_name_gate_allows(clomp_adapter, 111, "Hey Clomp, hello") is True
    assert _voice_name_gate_allows(rune_adapter, 111, "Hey Clomp, hello") is False


@pytest.mark.asyncio
async def test_handle_voice_channel_input_drops_before_echo_and_turn():
    clomp, rune, members = _two_bot_room()
    rune_adapter, rune_text_ch = _adapter_for(rune, members)
    clomp_adapter, clomp_text_ch = _adapter_for(clomp, members)

    rune_runner = _DummyRunner(rune_adapter)
    clomp_runner = _DummyRunner(clomp_adapter)

    await rune_runner._handle_voice_channel_input(111, 2001, "Hey Clomp, check the gateway logs")
    await clomp_runner._handle_voice_channel_input(111, 2001, "Hey Clomp, check the gateway logs")

    rune_text_ch.send.assert_not_awaited()
    rune_adapter.handle_message.assert_not_awaited()
    clomp_text_ch.send.assert_awaited_once()
    clomp_adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_voice_channel_input_consult_bypasses_gate():
    clomp, rune, members = _two_bot_room()
    rune_adapter, _ = _adapter_for(rune, members)
    rune_runner = _DummyRunner(rune_adapter)

    await rune_runner._handle_voice_channel_input(
        111, 2001, "Ask Clomp about the deploy", consult=True
    )

    rune_adapter.handle_message.assert_awaited_once()


def test_non_fleet_third_bot_does_not_gate_utterances():
    """hermes-agent#10 + romar#716: 'The DJ' neither gates nor overrides default Rune."""
    clomp, rune, members = _two_bot_room()
    members.append(_member(3001, "The DJ", bot=True))
    clomp_adapter, _ = _adapter_for(clomp, members)
    rune_adapter, _ = _adapter_for(rune, members)
    assert _voice_name_gate_allows(rune_adapter, 111, "check the pods") is True
    assert _voice_name_gate_allows(clomp_adapter, 111, "check the pods") is False
    # Single fleet bot + non-fleet third bot still allows unaddressed utterances.
    human = members[0]
    solo_clomp_adapter, _ = _adapter_for(clomp, [human, clomp, members[-1]])
    assert _voice_name_gate_allows(solo_clomp_adapter, 111, "check the pods") is True
    # Fleet peer gating still works with the third bot present.
    assert _voice_name_gate_allows(clomp_adapter, 111, "Clomp, check the pods") is True
    assert _voice_name_gate_allows(rune_adapter, 111, "Clomp, check the pods") is False


@pytest.mark.asyncio
async def test_handle_voice_channel_input_unaddressed_only_rune_handles():
    """romar#716: unaddressed utterance drops before echo/turn on Clomp, runs on Rune."""
    clomp, rune, members = _two_bot_room()
    rune_adapter, rune_text_ch = _adapter_for(rune, members)
    clomp_adapter, clomp_text_ch = _adapter_for(clomp, members)

    rune_runner = _DummyRunner(rune_adapter)
    clomp_runner = _DummyRunner(clomp_adapter)

    await rune_runner._handle_voice_channel_input(111, 2001, "Check the gateway logs")
    await clomp_runner._handle_voice_channel_input(111, 2001, "Check the gateway logs")

    clomp_text_ch.send.assert_not_awaited()
    clomp_adapter.handle_message.assert_not_awaited()
    rune_text_ch.send.assert_awaited_once()
    rune_adapter.handle_message.assert_awaited_once()


def test_exact_peer_name_outranks_own_vocative_variant():
    """hermes-agent#10: 'Clomp, clean up that ruin' addresses Clomp only, not Rune."""
    clomp, rune, members = _two_bot_room()
    clomp_adapter, _ = _adapter_for(clomp, members)
    rune_adapter, _ = _adapter_for(rune, members)
    assert _voice_name_gate_allows(clomp_adapter, 111, "Clomp, clean up that ruin") is True
    assert _voice_name_gate_allows(rune_adapter, 111, "Clomp, clean up that ruin") is False
