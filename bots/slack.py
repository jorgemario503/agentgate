"""
Slack entrypoint — @mention-only bot that remote-controls a local agent
session per thread, with runtime tool approvals relayed to Slack.

Run from a shell with `claude` on PATH (or with --deepinfra/--fireworks/--ollama/--mlx):
    python -m bots.slack
    python -m bots.slack --ollama --model qwen3:14b
"""
from __future__ import annotations

import asyncio
import os
import re
import signal

import httpx

try:
    from claude_agent_sdk._internal.transport.subprocess_cli import _kill_active_children as _sdk_kill_children
except Exception as e:
    print(f"[startup] Warning: could not import _kill_active_children: {e}")
    _sdk_kill_children = None

from slack_bolt.app.async_app import AsyncApp
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler

import core.approvals as approvals
import core.commands as commands
import core.config as config
from core.skills import skills_context_from_config, skills_startup_report
from core.sessions import (
    SessionStore, classify_session, idle_notified_at, wants_claude_settings,
)
from runners.base import PlatformConfig, TaskInterrupted, check_blocked

CHUNK = 3800  # Slack hard limit is 4000; leave headroom
THINKING_EMOJI = "hourglass_flowing_sand"

# App created at module level — token resolved in make_platform()
app: AsyncApp = None


def make_platform() -> tuple[PlatformConfig, SessionStore]:
    """Build PlatformConfig and SessionStore from env vars. Call once at startup."""
    allowed_ids = frozenset(filter(None, os.environ.get("ALLOWED_SLACK_USER_IDS", "").split(",")))
    admin_ids = frozenset(filter(None, os.environ.get("ADMIN_SLACK_USER_IDS", "").split(",")))
    store = SessionStore(base=os.environ.get("SLACK_SESSION_BASE", "agent-sessions/slack"))
    platform = PlatformConfig(
        session_store=store,
        reply_hint="`@bot yes` to allow or `@bot no` to deny",
        agent_id="slack_assistant",
        allowed_user_ids=allowed_ids,
        admin_user_ids=admin_ids,
    )
    return platform, store


# ---------------------------------------------------------------------------
# Runner selection — returns a class-based runner instance
# ---------------------------------------------------------------------------

# Set in main() so the /reasoning command can report backend + model.
REASONING_BACKEND: str = "claude"
REASONING_MODEL: str = ""


async def select_runner(backend: str, model: str | None = None):
    if backend in ("ollama", "mlx", "local"):
        from runners.local import LocalRunner
        runner = LocalRunner.from_env(backend)
        active = runner.set_model(model)
        print(f"[{backend}] active model: {active}")
        return runner

    if backend == "deepinfra":
        from runners.deepinfra import DeepInfraRunner
        runner = DeepInfraRunner.from_env(model=model)
        active = await runner.set_model(model)
        print(f"[deepinfra] active model: {active.model_id}")
        return runner

    if backend == "fireworks":
        from runners.fireworks import FireworksRunner
        runner = FireworksRunner()
        active = await runner.set_model(model)
        print(f"[fireworks] active model: {active}")
        return runner

    from runners.claude import ClaudeRunner
    return ClaudeRunner()


# ---------------------------------------------------------------------------
# Slack helpers
# ---------------------------------------------------------------------------

async def _post(channel, thread_id, text):
    await app.client.chat_postMessage(channel=channel, thread_ts=thread_id, text=text)


async def _add_reaction(channel, message_ts, name):
    try:
        await app.client.reactions_add(channel=channel, timestamp=message_ts, name=name)
    except Exception:
        pass


async def _remove_reaction(channel, message_ts, name):
    try:
        await app.client.reactions_remove(channel=channel, timestamp=message_ts, name=name)
    except Exception:
        pass


async def _slow_marker(channel, message_ts):
    try:
        await asyncio.sleep(config.SLOW_RESPONSE_SECONDS)
        await _add_reaction(channel, message_ts, config.SLOW_RESPONSE_EMOJI)
    except asyncio.CancelledError:
        raise


async def _deliver(channel, thread_id, text):
    chunks = [text[i:i + CHUNK] for i in range(0, len(text), CHUNK)] or ["✅ Done."]
    for chunk in chunks:
        await _post(channel, thread_id, chunk)


# ---------------------------------------------------------------------------
# Core flow
# ---------------------------------------------------------------------------

async def _run_and_reply(runner, platform, thread_id, channel, prompt, workspace_path, resume_session_id, message_ts):
    await _add_reaction(channel, message_ts, THINKING_EMOJI)
    watchdog = asyncio.create_task(_slow_marker(channel, message_ts))

    async def thread_post(text):
        await _post(channel, thread_id, text)

    try:
        try:
            response, session_id = await runner.run_prompt(
                thread_id=thread_id,
                workspace_path=workspace_path,
                prompt=prompt,
                resume_session_id=resume_session_id,
                post_fn=thread_post,
                message_id=message_ts,
                platform=platform,
            )
        except TaskInterrupted:
            response, status = "🛑 Cancelled.", "octagonal_sign"
        except RuntimeError as e:
            response, status = f"❌ Error: {str(e)[:1500]}", "x"
        else:
            platform.session_store.update_session_id(thread_id, session_id)
            status = "white_check_mark"

        reply_kind = status
        try:
            await _deliver(channel, thread_id, response or "")
        except Exception as exc:
            # Slack may have accepted earlier chunks (or the last one before a
            # transport failure). Reposting the reply could duplicate them.
            print(f"[slack] Reply delivery unconfirmed for message {message_ts}: {type(exc).__name__}")
            status = "warning"
        if getattr(runner, "name", None) == "deepinfra":
            try:
                platform.session_store.append_audit_log(thread_id, "reply_delivery", {
                    "message_id": message_ts,
                    "reply_kind": {"white_check_mark": "answer", "x": "error",
                                   "octagonal_sign": "cancelled"}[reply_kind],
                    "delivery": "unconfirmed" if status == "warning" else "accepted",
                })
            except Exception:
                pass
        await _add_reaction(channel, message_ts, status)
    finally:
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        await _remove_reaction(channel, message_ts, THINKING_EMOJI)
        await _remove_reaction(channel, message_ts, config.SLOW_RESPONSE_EMOJI)


# ---------------------------------------------------------------------------
# File download helper
# ---------------------------------------------------------------------------

async def _download_slack_files(files: list[dict], workspace_path: str) -> list[str]:
    """Download image and PDF attachments from a Slack message to the session
    workspace. Returns the list of saved filenames; unsupported types are skipped."""
    token = os.environ.get("SLACK_BOT_TOKEN", "")
    saved: list[str] = []
    async with httpx.AsyncClient(timeout=30) as client:
        for f in files:
            mime = f.get("mimetype", "")
            if not (mime.startswith("image/") or mime == "application/pdf"):
                continue
            url = f.get("url_private_download") or f.get("url_private")
            if not url:
                continue
            name = f.get("name") or f"slack_file_{f.get('id', 'unknown')}"
            local_path = os.path.join(workspace_path, name)
            try:
                r = await client.get(url, headers={"Authorization": f"Bearer {token}"}, follow_redirects=True)
                r.raise_for_status()
                with open(local_path, "wb") as fh:
                    fh.write(r.content)
                saved.append(name)
            except Exception as e:
                print(f"[slack] Failed to download file {name}: {e}")
    return saved


# ---------------------------------------------------------------------------
# @mention handler
# ---------------------------------------------------------------------------

def _register_handlers(platform: PlatformConfig):
    store = platform.session_store

    @app.event("app_mention")
    async def handle_mention(event, say):
        text = event["text"]
        thread_id = event.get("thread_ts") or event["ts"]
        channel = event["channel"]
        message_ts = event["ts"]
        clean_text = re.sub(r"<@[A-Z0-9]+>", "", text).strip()
        user_id = event.get("user")

        if not commands.is_allowed(platform, user_id):
            await _post(channel, thread_id, "🚫 You are not authorized to use this bot.")
            return

        if approvals.has_pending(thread_id):
            if approvals.try_resolve(thread_id, clean_text):
                await _add_reaction(channel, message_ts, "white_check_mark")
                return
            reminder = (
                "⚠️ A question is pending. Reply with your answer first."
                if approvals.pending_kind(thread_id) == "answer"
                else "⚠️ A permission request is pending. Reply `@bot yes` or `@bot no` first."
            )
            await _post(channel, thread_id, reminder)
            return

        runner = commands._require_runner()

        # Commands are defined once in core.commands.COMMANDS; Slack only
        # adapts its event into a CommandContext. Unmatched text falls through
        # to the normal agent turn below.
        command_ctx = commands.CommandContext(
            platform=platform,
            thread_id=thread_id,
            user_id=user_id,
            backend=REASONING_BACKEND,
            model_id=REASONING_MODEL,
            session_store=store,
        )
        command_reply = await commands.dispatch(clean_text, command_ctx)
        if command_reply is not None:
            await _post(channel, thread_id, command_reply)
            return

        # File attachments — download images/PDFs to workspace (Claude backend only)
        from runners.claude import ClaudeRunner
        slack_files = event.get("files", [])
        if slack_files and isinstance(runner, ClaudeRunner):
            meta_for_ws = store.get_session_meta(thread_id)
            ws_path = (meta_for_ws["workspace_path"] if meta_for_ws
                       else store.ensure_workspace(
                           thread_id, claude_settings=wants_claude_settings(runner)
                       ))
            saved_files = await _download_slack_files(slack_files, ws_path)
            if saved_files:
                note = "\n".join(f"[file saved to workspace: {f}]" for f in saved_files)
                clean_text = f"{clean_text}\n\n{note}" if clean_text else note

        blocked = check_blocked(clean_text, config.BLOCKED_PATTERNS)
        if blocked:
            await _post(channel, thread_id, f"🚫 *Blocked.* Your message matches a forbidden pattern: `{blocked}`")
            return

        meta = store.get_session_meta(thread_id)
        # A row that exists is resumable. Whether the reaper notified the user
        # about idleness is presentation, not lifecycle: it must not push
        # this turn into the start path and discard the saved session id.
        if meta:
            store.touch_session(thread_id)
            await _run_and_reply(
                runner, platform, thread_id, channel, clean_text,
                workspace_path=meta["workspace_path"],
                resume_session_id=meta.get("session_id"),
                message_ts=message_ts,
            )
            return

        if clean_text.lower() in {"stop session", "session status"}:
            await _post(channel, thread_id, "⚠️ No active session. Mention me with a task to start one.")
            return

        # Derived from registry state, not session_id: the stateless runners
        # keep session_id unset or equal to thread_id, so it cannot tell a
        # resume from a fresh start. This branch only runs when the registry has
        # no live row, so the state is a boundary: start or resume.
        start_msg = classify_session(
            meta, False,
        ).opener(idle_notified=idle_notified_at(meta) is not None)
        # The session instructions ride on the opening message instead of a
        # follow-up, so the only later post is the reply itself. A separate
        # "✅ Session active" post could not be conditional on the turn
        # succeeding, so a first turn that failed still announced success.
        #
        # This announcement is best-effort. It used to be unguarded, so a Slack
        # failure here raised out of the handler and the turn never ran: the
        # user saw no reply and no terminal reaction at all. The outcome that
        # matters is the reaction on the user's own message, applied by
        # _run_and_reply, so a failed announcement must not suppress it.
        try:
            await _post(
                channel, thread_id,
                f"{start_msg}...\n"
                f"When the agent needs permission (e.g. git commit/push), you'll be asked "
                f"`@bot yes` / `@bot no` right here.\n"
                f"Tag me in this thread to continue.\n"
                f"Commands: `@bot stop session` · `@bot session status`",
            )
        except Exception as exc:
            print(f"[slack] Could not post the session opener for message {message_ts}: "
                  f"{type(exc).__name__}")

        workspace_path = store.ensure_workspace(
            thread_id, claude_settings=wants_claude_settings(runner)
        )
        store.register_session(thread_id, channel, workspace_path)
        meta = store.get_session_meta(thread_id)
        # The terminal reaction on the user's message (✅ / ❌ / 🛑 / ⚠️) is the
        # only outcome signal for a first turn too.
        await _run_and_reply(
            runner, platform, thread_id, channel, clean_text,
            workspace_path=workspace_path,
            resume_session_id=meta.get("session_id"),
            message_ts=message_ts,
        )


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------


async def main(backend: str = "claude", model: str | None = None):
    global app, REASONING_BACKEND, REASONING_MODEL

    bot_token = os.environ.get("SLACK_BOT_TOKEN", "")
    if not bot_token:
        raise SystemExit("❌ SLACK_BOT_TOKEN is not set — check .env")
    app_token = os.environ.get("SLACK_APP_TOKEN", "")
    if not app_token:
        raise SystemExit("❌ SLACK_APP_TOKEN is not set — check .env")

    app = AsyncApp(token=bot_token)
    platform, store = make_platform()
    runner = await select_runner(backend, model)
    commands.use_runner(runner)
    REASONING_BACKEND = backend or "claude"
    REASONING_MODEL = model or runner.current_model_id or ""
    _register_handlers(platform)

    print(f"[startup] Backend: {backend}")
    os.makedirs(store.base, exist_ok=True)

    if config.AGENTDB_ENABLED:
        from core.agentdb import init_agentdb_for
        init_agentdb_for(runner, platform, config=config)
        print(f"[startup] AgentDB initialized at {config.AGENTDB_MEMORY_DIR} (agent_id=slack_assistant)")

    print(f"[startup] Blocked patterns: {len(config.BLOCKED_PATTERNS)} rules active")
    print(f"[startup] User allowlist: {platform.allowed_user_ids or 'OPEN TO ALL (set ALLOWED_SLACK_USER_IDS)'}")
    print(f"[startup] Admin allowlist: {platform.admin_user_ids or 'NONE (set ADMIN_SLACK_USER_IDS)'}")
    print(f"[startup] Additional dirs: {config.ADDITIONAL_DIRS or 'none'}")
    # A refused or dangling entry is otherwise invisible: the directory simply
    # never reaches the agent. Say why, once, at startup.
    for _line in config.additional_dirs_report():
        print(f"[startup] {_line}")
    # Skills fail quietly on purpose (an excluded skill or a fallback mode must
    # never cost a turn), which also hides a misconfiguration. Report once here.
    for _line in skills_startup_report(skills_context_from_config(config)):
        print(f"[startup] {_line}")
    print(f"[startup] Approval timeout: {config.APPROVAL_TIMEOUT_SECONDS}s")

    async def notify(channel, thread_id, text):
        await _post(channel, thread_id, text)

    reaper_task = asyncio.create_task(store.reaper(runner.close_client, notify))
    print(f"[startup] Reaper started (idle timeout: {config.IDLE_TIMEOUT_SECONDS / 3600:.1f}h)")

    stop = asyncio.Event()
    sig_count = {"n": 0}

    def _on_signal():
        sig_count["n"] += 1
        if sig_count["n"] >= 2:
            print("\n[shutdown] Force exit.")
            if _sdk_kill_children is not None:
                try:
                    _sdk_kill_children()
                except Exception as e:
                    print(f"[shutdown] Warning: could not kill subprocesses: {e}")
            os._exit(1)
        print("\n[shutdown] Stopping... (press Ctrl+C again to force)")
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _on_signal)

    handler = AsyncSocketModeHandler(app, app_token)
    await handler.connect_async()
    print("[startup] Bot running via Socket Mode. Ctrl+C to stop.")

    await stop.wait()

    reaper_task.cancel()
    print("[shutdown] Closing agent clients...")
    await runner.close_all()
    print("[shutdown] Closing Slack connection...")
    await handler.close_async()
    print("[shutdown] Done.")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Slack bot that remote-controls a local coding agent."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--claude", dest="backend", action="store_const", const="claude",
                       help="Use the Claude Agent SDK backend (default).")
    group.add_argument("--deepinfra", dest="backend", action="store_const", const="deepinfra",
                       help="Use the DeepInfra backend.")
    group.add_argument("--fireworks", dest="backend", action="store_const", const="fireworks",
                       help="Use the Fireworks backend.")
    group.add_argument("--ollama", dest="backend", action="store_const", const="ollama",
                       help="Use a local Ollama server.")
    group.add_argument("--mlx", dest="backend", action="store_const", const="mlx",
                       help="Use a local MLX server.")
    parser.add_argument("--model", dest="model", default=None,
                        help="Model name override (for --deepinfra/--fireworks/--ollama/--mlx).")
    parser.set_defaults(backend="claude")
    args = parser.parse_args()
    asyncio.run(main(args.backend, args.model))
