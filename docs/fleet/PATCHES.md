# Fleet Patches — what we carry on top of upstream Hermes

This branch (`fleet-port`) is the fleet's divergence from upstream
`NousResearch/hermes-agent`, **ported onto current upstream `main`** — one commit per
feature, sentinel-marked where it touches a hook file, so a post-upgrade `grep`
finds every one of our edits. It is the deploy/test target. The faithful
extraction of the *original* deployed state (Sept-10 base) lives on the
`sackheads/hermes-agent:fleet-patches` branch alongside the re-apply procedure.

**Base:** upstream `679ef59795` (2026-12-18).

## Patch inventory

| # | Patch | Files | Why it's not upstream |
|---|-------|-------|----------------------|
| 1 | **cross-channel awareness** | `gateway/user_context_tracker.py`, `gateway/run_turn_prepare.py`, `hermes_cli/commands.py`, `hermes_cli/config_defaults.py` | Detects session switches, records per-turn user activity, and injects cross-channel context notes as per-turn user-message sidecars (leaving the system prompt cached). Upstream has no `user_context_tracker` module. |
| 2 | **vibecop Guardian mode** | `tools/vibecop_guardian.py`, `hermes_cli/vibecop_cmd.py`, `hermes_cli/subcommands/vibecop.py`, `hermes_cli/main.py`, `hermes_cli/config_defaults.py`, `tools/approval_smart.py` | scromp's **vibecop Guardian mode** (project-aware smart approvals), ported to Python. Upstream has its *own* guardian concept (`tools/approval_smart.py`, `hermes_cli/subcommands/approvals.py`) — a different design, not a replacement. Ours lives in a standalone module (`vibecop_guardian.py`) so it never entangles with upstream's rewrite, exposes `hermes vibecop {status,init,refine}`, and reads `approvals.vibecop.*`. |
| 3 | **relax reboot blocklist** | `tools/approval_detection.py` | Comments out the hardline `shutdown`/`reboot`/`halt`/`poweroff` patterns so Rune can legitimately reboot hosts. |
| 4 | **cross-platform delivery router** | `gateway/platforms/base.py` | `set_session_store()` / `set_delivery_router()` on the base adapter, so the nats-inbox plugin can check active sessions and route outbound messages cross-platform. |
| 5 | **nats extra** | `pyproject.toml`, `uv.lock`, `docs/fleet/POST_UPGRADE.md` | Declares `nats-py` as a `nats` extra (folded into `all`) so `uv sync` keeps the nats-inbox plugin's dependency. Absent upstream. |
| 6 | **nats-inbox unattended unknown** | `gateway/session_unattended_unknown.py`, `tests/gateway/test_unknown_automation_settles.py` | Recognizes `nats_inbox` admissions (`native_text_v1.source.platform == 'nats_inbox'`) in `is_unattended()` so lost inter-agent/automation turns settle `interrupted` instead of fencing the FIFO (`romar#528`). |
| 7 | **email IMAP timeout configurable** | `plugins/platforms/email/adapter.py`, `tests/gateway/test_email_robustness.py`, `tests/gateway/test_email_secret_scope.py` | Makes the IMAP socket read timeout configurable via `EMAIL_IMAP_TIMEOUT` (default `90s`, raised from the hardcoded `30s`; non-positive/invalid values clamp back to `90`) and bounds the synchronous `connect()` probe to the `30s` platform-connect budget so a stalled server can't freeze the event loop. Upstream hardcodes `30`. |
| 8 | **voice name gate** | `gateway/run_voice.py`, `tests/gateway/test_voice_name_gate.py` | In a multi-bot Discord voice channel, drops transcribed utterances that exclusively address a peer bot before transcript echo or agent turn start (including STT variants for Clomp/Rune), preventing silence-marker fallback speech (`romar#705`). When neither fleet bot is named and Rune is present, only Rune replies (`romar#716`). |

## Dropped (already upstream — do not re-apply)

- **delegation per-task model/provider override** — upstream `tools/delegate_tool.py`
  already carries `override_provider` / `override_model`. Our PR #107717 was closed as a
  duplicate of #41843, which landed.
- **title-gen fix (romar#317, "clomp has a json problem")** — upstream `agent/title_generator.py`
  independently fixed the same bug class via `_is_truncated_structured_output` (#83903),
  `_extract_json_title`, and `reasoning_config={"enabled": False}` (#91927).

## Sentinel markers

`grep -rn "=== .* START" --include="*.py" gateway/ hermes_cli/ tools/ plugins/` lists every
marked site. The sentinel is part of the patch, not decoration.

- **cross-channel awareness** — `# === CROSS-CHANNEL START/END ===` in `run_turn_prepare.py`,
  `commands.py`, and the `cross_channel` config block.
- **vibecop Guardian mode** — `# === VIBECOP START/END ===` at the two hooks in
  `tools/approval_smart.py` (`_smart_approve` prompt selection, `_smart_verdict`
  activity recording). The bulk of the logic is isolated in `tools/vibecop_guardian.py`.
- **nats-inbox unattended unknown** — `# === NATS-INBOX UNATTENDED START/END ===` in
  `gateway/session_unattended_unknown.py` (`is_unattended`).
- **email IMAP timeout configurable** — `# === EMAIL IMAP TIMEOUT START/END ===` in
  `plugins/platforms/email/adapter.py` (module constant, `__init__` config read, `_connect_imap`,
  `_inbox`, `_probe_imap`).
- **voice name gate** — `# === VOICE NAME GATE START/END ===` in
  `gateway/run_voice.py` (helper functions and pre-echo / pre-turn check in `_handle_voice_channel_input`).
- Remaining patches (reboot blocklist, delivery router, nats) are **not yet**
  sentinel-marked — a gap inherited from the original capture commit.

## Port notes (what changed vs the Sept-10 extraction)

The port re-located hooks to their upstream-refactored call sites (facade →
`*_sibling` split) and fixed two defects in the original guardian extraction:

1. **`record_activity` was dead** — defined but never called, so the recent-verdict
   buffer never filled. Now wired into `_smart_verdict` (best-effort, never blocks the verdict).
2. **The CLI was unreachable** — `approvals_cmd.py` shipped but was never registered in
   `main.py`. The renamed `hermes vibecop` command is now wired through
   `hermes_cli/subcommands/vibecop.py`.

## Re-apply / upgrade checklist

1. Rebase this branch onto current upstream `main`; re-locate each hook at its (possibly
   re-refactored) call site rather than forcing the old line.
2. `uv sync --extra all --extra exa --extra anthropic --extra messaging --extra edge-tts`
   (see `POST_UPGRADE.md`) — bare `uv sync` drops the optional extras.
3. Verify sentinels survive: `grep -rn "CROSS-CHANNEL START" gateway/` → expect ≥ 2;
   `grep -rn "VIBECOP START" tools/approval_smart.py` → expect 2.
4. Test on one host before fleet rollout: vibecop approvals, cross-channel gist injection,
   nats-inbox delivery (`POST_UPGRADE.md`).
