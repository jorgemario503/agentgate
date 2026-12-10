"""Tests for bots/telegram.py, bots/slack.py, bots/whatsapp.py."""
import os
import asyncio
from unittest.mock import AsyncMock, MagicMock
import pytest
from runners.base import PlatformConfig


def make_store():
    store = MagicMock()
    store.base = "/tmp/test-bots"
    store.get_session_meta.return_value = None
    return store


# ---------------------------------------------------------------------------
# bots/telegram.py
# ---------------------------------------------------------------------------

def test_telegram_bot_importable():
    from bots import telegram
    assert telegram is not None


def test_telegram_bot_has_main():
    from bots import telegram
    assert callable(getattr(telegram, "main", None))


def test_telegram_configure_bot_reads_env(monkeypatch):
    """configure_bot(None) reads TELEGRAM_BOT_TOKEN from env."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token-123")
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "111,222")
    monkeypatch.setenv("ADMIN_TELEGRAM_USER_IDS", "111")
    from bots import telegram as tbot
    token = tbot.configure_bot(None)
    assert token == "test-token-123"
    assert "111" in tbot.TELEGRAM_PLATFORM.allowed_user_ids
    assert "111" in tbot.TELEGRAM_PLATFORM.admin_user_ids


def test_telegram_configure_bot_named(monkeypatch):
    """configure_bot('work') reads TELEGRAM_BOT_TOKEN_WORK."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_WORK", "work-token-456")
    from bots import telegram as tbot
    token = tbot.configure_bot("work")
    assert token == "work-token-456"
    assert tbot.BOT_AGENT_ID == "telegram_assistant_work"


def test_telegram_configure_bot_missing_token_raises(monkeypatch):
    """configure_bot raises SystemExit when token is missing."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN_MISSING", raising=False)
    from bots import telegram as tbot
    with pytest.raises(SystemExit):
        tbot.configure_bot("missing")


def test_telegram_agent_id_derivation():
    from bots.telegram import _agent_id_for
    assert _agent_id_for(None) == "telegram_assistant"
    assert _agent_id_for("personal") == "telegram_assistant_personal"


# ---------------------------------------------------------------------------
# bots/slack.py
# ---------------------------------------------------------------------------

def test_slack_bot_importable():
    from bots import slack
    assert slack is not None


def test_slack_bot_has_main():
    from bots import slack
    assert callable(getattr(slack, "main", None))


def test_slack_make_platform_reads_env(monkeypatch):
    """make_platform() reads SLACK_BOT_TOKEN, ALLOWED_SLACK_USER_IDS."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    monkeypatch.setenv("ALLOWED_SLACK_USER_IDS", "U001,U002")
    monkeypatch.setenv("ADMIN_SLACK_USER_IDS", "U001")
    from bots import slack as sbot
    platform, store = sbot.make_platform()
    assert "U001" in platform.allowed_user_ids
    assert platform.agent_id == "slack_assistant"


# ---------------------------------------------------------------------------
# bots/whatsapp.py
# ---------------------------------------------------------------------------

def test_whatsapp_bot_importable():
    from bots import whatsapp
    assert whatsapp is not None


def test_whatsapp_bot_has_app():
    """FastAPI app should be defined at module level."""
    from bots import whatsapp
    assert whatsapp.app is not None


def test_whatsapp_handle_message_blocks_unauthorized(monkeypatch):
    """handle_message should reject users not in the allowlist."""
    monkeypatch.setenv("WPPCONNECT_SERVER_URL", "http://localhost:8082")
    monkeypatch.setenv("ALLOWED_WHATSAPP_USER_IDS", "5511999")
    from bots import whatsapp as wbot
    import importlib
    importlib.reload(wbot)

    sent = []

    async def fake_send(phone, text):
        sent.append((phone, text))

    async def run():
        wbot.send_whatsapp = fake_send
        await wbot.handle_message("9999999", "hello")

    asyncio.run(run())
    assert any("not authorized" in m[1].lower() for m in sent)


@pytest.mark.parametrize("incoming_id", ["chat-message", {"_serialized": "chat-message"}])
def test_whatsapp_webhook_forwards_the_message_id(incoming_id, monkeypatch, tmp_path):
    from bots import whatsapp
    from core.sessions import SessionStore

    sessions = SessionStore(base=str(tmp_path))
    sessions.register_session("12345", "12345", str(tmp_path))
    received = []

    class Runner:
        async def run_prompt(self, **kwargs):
            received.append(kwargs["message_id"])
            return "ok", None

    async def send(_phone, _text):
        pass

    monkeypatch.setattr(whatsapp, "_whatsapp_store", sessions)
    monkeypatch.setattr(whatsapp, "_runner", Runner())
    monkeypatch.setattr(whatsapp, "send_whatsapp", send)
    monkeypatch.setattr(whatsapp.commands, "is_allowed", lambda _platform, _user: True)
    asyncio.run(whatsapp._process_webhook({
        "event": "onmessage",
        "data": {"from": "12345@c.us", "body": "hello", "id": incoming_id},
    }))

    assert received == ["chat-message"]


def test_whatsapp_port_override_updates_derived_webhook_url(monkeypatch):
    """--port must propagate to WPPCONNECT_WEBHOOK_URL.

    The webhook URL is derived from PORT at import time, and uvicorn re-imports
    the module. Writing only uvicorn's port= would bind the server on one port
    while advertising the webhook on another, so inbound messages never arrive.
    """
    import importlib
    monkeypatch.delenv("WPPCONNECT_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("WHATSAPP_LINKED_PORT", "9090")
    from bots import whatsapp as wbot
    importlib.reload(wbot)
    assert wbot.PORT == 9090
    assert wbot.WPPCONNECT_WEBHOOK_URL == "http://localhost:9090/webhook"
    monkeypatch.delenv("WHATSAPP_LINKED_PORT", raising=False)
    importlib.reload(wbot)


def test_whatsapp_explicit_webhook_url_wins_over_port(monkeypatch):
    """An explicit WPPCONNECT_WEBHOOK_URL (e.g. an ngrok URL) is not overridden."""
    import importlib
    monkeypatch.setenv("WHATSAPP_LINKED_PORT", "9090")
    monkeypatch.setenv("WPPCONNECT_WEBHOOK_URL", "https://abc.ngrok.io/webhook")
    from bots import whatsapp as wbot
    importlib.reload(wbot)
    assert wbot.WPPCONNECT_WEBHOOK_URL == "https://abc.ngrok.io/webhook"
    monkeypatch.delenv("WHATSAPP_LINKED_PORT", raising=False)
    monkeypatch.delenv("WPPCONNECT_WEBHOOK_URL", raising=False)
    importlib.reload(wbot)


# ---------------------------------------------------------------------------
# Docstring / help-text drift
# ---------------------------------------------------------------------------

def test_bot_docstrings_list_every_supported_backend():
    """Each bot's module docstring must name every backend it accepts.

    deepinfra was missing from the telegram and slack docstrings long after
    the flag itself worked, so keep the list honest with the parser.
    """
    import importlib
    for mod_name in ("bots.telegram", "bots.slack", "bots.whatsapp"):
        doc = importlib.import_module(mod_name).__doc__ or ""
        for backend in ("deepinfra", "fireworks", "ollama", "mlx"):
            assert backend in doc, f"{mod_name} docstring omits --{backend}"


def test_model_help_lists_every_supported_backend():
    """--model help text should name the backends it applies to."""
    import inspect
    import importlib
    for mod_name in ("bots.telegram", "bots.slack", "bots.whatsapp"):
        src = inspect.getsource(importlib.import_module(mod_name))
        help_lines = [l for l in src.splitlines() if "Model name override" in l]
        assert help_lines, f"{mod_name} has no --model help string"
        for backend in ("deepinfra", "fireworks", "ollama", "mlx"):
            assert any(backend in l for l in help_lines), (
                f"{mod_name} --model help omits {backend}"
            )


def test_run_py_valid_runners_covers_all_backends():
    import run
    for backend in ("claude", "deepinfra", "fireworks", "ollama", "mlx"):
        assert backend in run.VALID_RUNNERS
