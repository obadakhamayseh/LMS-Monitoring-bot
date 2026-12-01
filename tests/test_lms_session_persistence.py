"""Tests for encrypted persistent LMS session cookies across restarts and webapp actions."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet

_KEY = Fernet.generate_key().decode("utf-8")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:SESSION_TEST")
os.environ.setdefault("OWNER_TELEGRAM_ID", "999")
os.environ.setdefault("ENCRYPTION_KEY", _KEY)
os.environ["DATABASE_URL"] = ""
os.environ["DIRECT_URL"] = ""

import database as db  # noqa: E402
from lms_scraper import LMSScraper  # noqa: E402
from monitor import MonitorEngine  # noqa: E402
import webapp_server  # noqa: E402


@pytest.fixture
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_file = tmp_path / "session_persist.db"
    key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setenv("ENCRYPTION_KEY", key)
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("DIRECT_URL", "")
    monkeypatch.setattr(db, "DATABASE_PATH", str(db_file))
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "DIRECT_URL", "")
    db.init_db()
    return db_file


def test_lms_session_encrypted_roundtrip_and_delete_cleanup(isolated_db: Path) -> None:
    db.save_user(999, "20240001", "secret_pw", "42", "Student Name")
    state = {
        "username": "20240001",
        "cookies": [
            {
                "name": "MoodleSession",
                "value": "sess_token_abc123",
                "domain": "mulms.mutah.edu.jo",
                "path": "/",
                "secure": True,
                "expires": None,
            }
        ],
        "sesskey": "sk_xyz",
        "user_id": "42",
        "full_name": "Student Name",
    }
    assert db.save_lms_session(999, state) is True

    # Verify stored ciphertext is encrypted (enc:v1:) and does not expose cookie value
    conn = sqlite3.connect(str(isolated_db))
    try:
        raw = conn.execute("SELECT encrypted_state FROM lms_sessions WHERE telegram_id=999").fetchone()[0]
    finally:
        conn.close()
    assert raw.startswith("enc:v1:")
    assert "sess_token_abc123" not in raw

    loaded = db.load_lms_session(999)
    assert loaded == state

    # delete_user must cleanly wipe persisted LMS session
    db.delete_user(999)
    assert db.load_lms_session(999) is None


def test_scraper_export_and_restore_filters_foreign_domains_and_wrong_user() -> None:
    s1 = LMSScraper("20240001", "pw")
    s1.session.cookies.set("MoodleSession", "valid_cookie", domain="mulms.mutah.edu.jo", path="/")
    s1.session.cookies.set("evil", "bad", domain="attacker.example.com", path="/")
    s1.sesskey = "sk123"
    s1.user_id = "77"
    s1.full_name = "Ali"
    s1.logged_in = True

    exported = s1.export_session_state()
    assert len(exported["cookies"]) == 1
    assert exported["cookies"][0]["name"] == "MoodleSession"

    # Wrong username must be rejected
    s_wrong = LMSScraper("99999999", "pw")
    assert s_wrong.restore_session_state(exported) is False
    assert s_wrong.logged_in is False

    # Matching username restores cookies and marks logged_in=True
    s2 = LMSScraper("20240001", "pw")
    assert s2.restore_session_state(exported) is True
    assert s2.logged_in is True
    assert s2.sesskey == "sk123"
    assert s2.user_id == "77"
    assert s2.session.cookies.get("MoodleSession") == "valid_cookie"

    # Foreign domain cookie injected into state must be ignored
    tampered = {
        "username": "20240001",
        "cookies": [{"name": "steal", "value": "x", "domain": "evil.com", "path": "/"}],
    }
    s3 = LMSScraper("20240001", "pw")
    assert s3.restore_session_state(tampered) is False
    assert s3.logged_in is False


def test_monitor_engine_restores_persisted_session_after_restart_without_relogin(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db.save_user(999, "20240001", "secret_pw", "42", "Student Name")
    state = {
        "username": "20240001",
        "cookies": [{"name": "MoodleSession", "value": "warm_cookie", "domain": "mulms.mutah.edu.jo", "path": "/"}],
        "sesskey": "sk_warm",
        "user_id": "42",
        "full_name": "Student Name",
    }
    assert db.save_lms_session(999, state) is True

    login_calls = 0

    def _forbid_login(self):
        nonlocal login_calls
        login_calls += 1
        return True

    monkeypatch.setattr(LMSScraper, "login", _forbid_login)

    engine = MonitorEngine(MagicMock())
    user = db.get_user(999)
    assert user is not None

    async def _run():
        scraper, err = await engine._ensure_logged_in(user, force_fresh=False)
        assert err is None
        assert scraper is not None
        assert scraper.logged_in is True
        assert scraper.session.cookies.get("MoodleSession") == "warm_cookie"
        assert login_calls == 0

        # force_fresh=True must clear stale DB session and invoke login() once
        scraper2, err2 = await engine._ensure_logged_in(user, force_fresh=True)
        assert err2 is None
        assert scraper2 is not None
        assert login_calls == 1

    asyncio.run(_run())


def test_webapp_open_scraper_reuses_persisted_session_without_login(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db.save_user(999, "20240001", "secret_pw", "42", "Student Name")
    db.save_lms_session(
        999,
        {
            "username": "20240001",
            "cookies": [{"name": "MoodleSession", "value": "web_cookie", "domain": "mulms.mutah.edu.jo", "path": "/"}],
            "sesskey": "sk_web",
        },
    )

    login_mock = MagicMock(return_value=True)
    monkeypatch.setattr(LMSScraper, "login", login_mock)

    user = db.get_user(999)
    scraper, auth_ok, restored = webapp_server._open_webapp_scraper(999, user)
    try:
        assert auth_ok is True
        assert restored is True
        assert login_mock.call_count == 0
        assert scraper.session.cookies.get("MoodleSession") == "web_cookie"
    finally:
        scraper.close()


def test_password_auto_healing_in_get_user(isolated_db: Path) -> None:
    # Insert a user with legacy token (unprefixed) directly into DB
    import base64
    import hashlib
    bot_token = os.environ["TELEGRAM_BOT_TOKEN"]
    # Create legacy token with bot token
    legacy_key = base64.urlsafe_b64encode(hashlib.sha256(bot_token.encode("utf-8")).digest())
    legacy_token = Fernet(legacy_key).encrypt(b"my_plain_pass").decode("utf-8")

    conn = sqlite3.connect(str(isolated_db))
    try:
        conn.execute(
            "INSERT INTO users (telegram_id, lms_username, lms_password, is_monitoring) VALUES (?, ?, ?, ?)",
            (555, "user555", legacy_token, 1),
        )
        conn.commit()
    finally:
        conn.close()

    # get_user must succeed and auto-heal the DB row
    u = db.get_user(555)
    assert u is not None
    assert u["lms_password"] == "my_plain_pass"

    # Verify the row in DB now has enc:v1: format
    conn = sqlite3.connect(str(isolated_db))
    try:
        healed_raw = conn.execute("SELECT lms_password FROM users WHERE telegram_id=555").fetchone()[0]
    finally:
        conn.close()
    assert healed_raw.startswith("enc:v1:")


def test_monitor_engine_scheduled_keepalive(isolated_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db.save_user(888, "user888", "pass888", "888", "Student 888")
    db.set_monitoring(888, True)

    engine = MonitorEngine(MagicMock())
    engine._running = True

    mock_scraper = MagicMock()
    mock_scraper.logged_in = True
    mock_scraper.last_request_at = 0.0  # idle long enough (>600s)
    mock_scraper.keep_session_alive = MagicMock(return_value=True)
    mock_scraper.export_session_state = MagicMock(return_value={
        "username": "user888",
        "cookies": [{"name": "MoodleSession", "value": "fresh_keepalive_cookie", "domain": "mulms.mutah.edu.jo"}],
    })

    with engine._state_lock:
        engine._sessions[888] = ("user888", "pass888", mock_scraper)

    asyncio.run(engine._scheduled_keepalive())

    assert mock_scraper.keep_session_alive.call_count == 1
    # Verify session was persisted to DB
    saved = db.load_lms_session(888)
    assert saved is not None
    assert saved["cookies"][0]["value"] == "fresh_keepalive_cookie"


def test_cmd_cookie_import_and_activation(isolated_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from handlers.auth import cmd_cookie
    import config

    owner_id = int(config.OWNER_TELEGRAM_ID)
    db.save_user(owner_id, "20240001", "pass", "42", "Student Ali")
    db.set_monitoring(owner_id, False)

    keepalive_mock = MagicMock(return_value=True)
    monkeypatch.setattr(LMSScraper, "keep_session_alive", keepalive_mock)

    async def _run():
        update = MagicMock()
        update.effective_user.id = owner_id
        future_msg = asyncio.Future()
        mock_wait_msg = MagicMock()
        future_edit = asyncio.Future()
        future_edit.set_result(None)
        mock_wait_msg.edit_text = MagicMock(return_value=future_edit)
        future_msg.set_result(mock_wait_msg)
        update.message.reply_text = MagicMock(return_value=future_msg)

        ctx = MagicMock()
        ctx.args = ["valid_moodle_session_cookie_123456"]

        engine = MonitorEngine(MagicMock())
        future_resume = asyncio.Future()
        future_resume.set_result(None)
        engine.resume_user = MagicMock(return_value=future_resume)

        monkeypatch.setattr("handlers.auth.get_engine", lambda c=None: engine)

        await cmd_cookie(update, ctx)

    asyncio.run(_run())

    assert keepalive_mock.call_count == 1
    saved = db.load_lms_session(owner_id)
    assert saved is not None
    assert saved["cookies"][0]["value"] == "valid_moodle_session_cookie_123456"

    # User monitoring must be re-activated
    user = db.get_user(owner_id)
    assert user["is_monitoring"] == 1


def test_parse_cookie_input_formats() -> None:
    from handlers.auth import parse_cookie_input

    # 1. Bare token
    bare = parse_cookie_input("b4u5d8f921ks8374")
    assert bare == {"MoodleSession": "b4u5d8f921ks8374"}

    # 2. Key=value
    kv = parse_cookie_input("MoodleSession=b4u5d8f921ks8374")
    assert kv == {"MoodleSession": "b4u5d8f921ks8374"}

    # 3. Header with multiple cookies (including WAF cookies)
    hdr = parse_cookie_input("MoodleSession=b4u5; BNIS_vid=xyz; BNES_MoodleSession=abc")
    assert hdr.get("MoodleSession") == "b4u5"
    assert hdr.get("BNIS_vid") == "xyz"
    assert hdr.get("BNES_MoodleSession") == "abc"

    # 4. JSON array from extensions
    js = parse_cookie_input('[{"name": "MoodleSession", "value": "val123"}, {"name": "BNIS_vid", "value": "waf1"}]')
    assert js.get("MoodleSession") == "val123"
    assert js.get("BNIS_vid") == "waf1"

    # 5. Invalid
    assert parse_cookie_input("invalid token") == {}
    assert parse_cookie_input("") == {}


def test_scraper_keep_session_alive_sets_logged_in_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    from lms_scraper import LMSScraper

    sc = LMSScraper("stu_test", "pw_test")
    assert sc.logged_in is False

    class FakeResponse:
        status_code = 200
        headers = {"Content-Type": "text/html; charset=utf-8"}
        text = """
        <html>
          <body data-userid="999">
            <span class="usertext">Student Test Name</span>
            <a href="https://mulms.mutah.edu.jo/login/logout.php?sesskey=sk12345678">خروج</a>
          </body>
        </html>
        """
        def raise_for_status(self):
            pass

    monkeypatch.setattr(sc, "authenticated_get", MagicMock(return_value=FakeResponse()))

    result = sc.keep_session_alive()
    assert result is True
    assert sc.logged_in is True
    assert sc.user_id == "999"
    assert sc.sesskey == "sk12345678"
    assert sc.full_name == "Student Test Name"


def test_cookie_interactive_flow(isolated_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from handlers.auth import cookie_start, cookie_got_text
    from handlers.common import STATE_COOKIE
    from telegram.ext import ConversationHandler
    import config

    owner_id = int(config.OWNER_TELEGRAM_ID)
    db.save_user(owner_id, "20240001", "pass", "42", "Student Ali")

    keepalive_mock = MagicMock(return_value=True)
    monkeypatch.setattr(LMSScraper, "keep_session_alive", keepalive_mock)

    async def _run():
        # Test cookie_start
        update_start = MagicMock()
        update_start.effective_user.id = owner_id
        update_start.callback_query = None
        fut_send = asyncio.Future()
        fut_send.set_result(None)
        mock_msg_start = MagicMock()
        mock_msg_start.reply_text = MagicMock(return_value=fut_send)
        update_start.message = mock_msg_start
        update_start.effective_message = mock_msg_start

        ctx = MagicMock()
        state = await cookie_start(update_start, ctx)
        assert state == STATE_COOKIE

        # Test cookie_got_text with valid cookie header
        update_text = MagicMock()
        update_text.effective_user.id = owner_id
        mock_msg_text = MagicMock()
        mock_msg_text.text = "MoodleSession=flow_cookie_789; BNIS_vid=flow_waf_1"
        fut_wait = asyncio.Future()
        mock_wait = MagicMock()
        fut_edit = asyncio.Future()
        fut_edit.set_result(None)
        mock_wait.edit_text = MagicMock(return_value=fut_edit)
        fut_wait.set_result(mock_wait)
        mock_msg_text.reply_text = MagicMock(return_value=fut_wait)
        update_text.message = mock_msg_text
        update_text.effective_message = mock_msg_text

        engine = MonitorEngine(MagicMock())
        fut_resume = asyncio.Future()
        fut_resume.set_result(None)
        engine.resume_user = MagicMock(return_value=fut_resume)
        monkeypatch.setattr("handlers.auth.get_engine", lambda c=None: engine)

        end_state = await cookie_got_text(update_text, ctx)
        assert end_state == ConversationHandler.END

    asyncio.run(_run())

    saved = db.load_lms_session(owner_id)
    assert saved is not None
    cookie_names = [c["name"] for c in saved["cookies"]]
    assert "MoodleSession" in cookie_names
    assert "BNIS_vid" in cookie_names


def test_handle_check_session_active(isolated_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from handlers.auth import handle_check_session
    import config

    owner_id = int(config.OWNER_TELEGRAM_ID)
    db.save_user(owner_id, "20240001", "pass", "42", "Student Ali")
    db.save_lms_session(owner_id, {
        "cookies": [{"name": "MoodleSession", "value": "test_tok", "domain": "mulms.mutah.edu.jo"}],
        "full_name": "Student Ali",
        "username": "20240001",
    })

    keepalive_mock = MagicMock(return_value=True)
    monkeypatch.setattr(LMSScraper, "keep_session_alive", keepalive_mock)

    sent_messages = []

    async def _mock_send(msg_obj, text, keyboard=None, edit=True):
        sent_messages.append((text, keyboard))

    monkeypatch.setattr("handlers.auth._send", _mock_send)

    async def _run():
        mock_msg = MagicMock()
        await handle_check_session(mock_msg, owner_id, ctx=None, edit=False)

    asyncio.run(_run())

    assert len(sent_messages) == 1
    text, kb = sent_messages[0]
    assert "نشطة وتعمل" in text
    assert "Student Ali" in text
    assert "20240001" in text


def test_handle_check_session_expired(isolated_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from handlers.auth import handle_check_session
    import config

    owner_id = int(config.OWNER_TELEGRAM_ID)
    db.save_user(owner_id, "20240001", "pass", "42", "Student Ali")

    keepalive_mock = MagicMock(return_value=False)
    monkeypatch.setattr(LMSScraper, "keep_session_alive", keepalive_mock)

    sent_messages = []

    async def _mock_send(msg_obj, text, keyboard=None, edit=True):
        sent_messages.append((text, keyboard))

    monkeypatch.setattr("handlers.auth._send", _mock_send)

    async def _run():
        mock_msg = MagicMock()
        await handle_check_session(mock_msg, owner_id, ctx=None, edit=False)

    asyncio.run(_run())

    assert len(sent_messages) == 1
    text, kb = sent_messages[0]
    assert "الجلسة منتهية أو ملغاة" in text
    # Verify cookie renewal button exists
    cb_data = [btn.callback_data for row in kb for btn in row if hasattr(btn, "callback_data")]
    assert "cookie_start" in cb_data


def test_keepalive_failure_alerts_user(isolated_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import config
    owner_id = int(config.OWNER_TELEGRAM_ID)
    db.save_user(owner_id, "20240001", "pass", "42", "Student Ali")
    db.set_monitoring(owner_id, True)

    fake_bot = MagicMock()
    alerts = []

    async def _mock_send(chat_id, text, **kwargs):
        alerts.append((chat_id, text))
        return MagicMock()

    fake_bot.send_message = MagicMock(side_effect=_mock_send)

    engine = MonitorEngine(fake_bot)

    mock_scraper = MagicMock()
    mock_scraper.logged_in = True
    mock_scraper.last_request_at = 0.0  # idle > 10m
    mock_scraper.keep_session_alive = MagicMock(return_value=False)

    with engine._state_lock:
        engine._sessions[owner_id] = ("20240001", "pass", mock_scraper)

    async def _run():
        engine._running = True
        await engine._scheduled_keepalive()

    asyncio.run(_run())

    # User should have received the session expired alert
    assert len(alerts) >= 1
    chat_id, alert_text = alerts[0]
    assert chat_id == owner_id
    assert "انتهت جلسة موقع الجامعة" in alert_text


def test_parse_cookie_input_extended_formats() -> None:
    from handlers.auth import parse_cookie_input

    assert parse_cookie_input("MoodleSession: abcdef123456") == {"MoodleSession": "abcdef123456"}
    assert parse_cookie_input("MoodleSession\tabcdef123456\tmulms.mutah.edu.jo\t/") == {
        "MoodleSession": "abcdef123456"
    }
    assert parse_cookie_input("MoodleSession\nabcdef123456") == {"MoodleSession": "abcdef123456"}
    parsed = parse_cookie_input(
        "Cookie: MoodleSession=ms_val_123; BNES_MoodleSession=bnes_val; BNIS_vid=vid_val"
    )
    assert parsed["MoodleSession"] == "ms_val_123"
    assert parsed["BNES_MoodleSession"] == "bnes_val"
    assert parsed["BNIS_vid"] == "vid_val"


def test_cookie_import_new_user_persists_matching_username(
    isolated_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import config
    from handlers.auth import _apply_and_verify_cookies

    owner_id = int(config.OWNER_TELEGRAM_ID)

    def _ok_keepalive(self):
        self.logged_in = True
        self.session_expired = False
        self.waf_blocked = False
        self.user_id = "777"
        self.full_name = "طالب تجريبي"
        self.sesskey = "sk777"
        return True

    monkeypatch.setattr(LMSScraper, "keep_session_alive", _ok_keepalive)

    wait_msg = MagicMock()
    wait_msg.edit_text = MagicMock(side_effect=lambda *a, **kw: asyncio.sleep(0))

    reply_msg = MagicMock()
    reply_msg.reply_text = MagicMock(side_effect=lambda *a, **kw: asyncio.sleep(0, result=wait_msg))

    update = MagicMock()
    update.effective_user.id = owner_id
    update.message = reply_msg
    update.effective_message = reply_msg
    update.get_bot.return_value = MagicMock()

    ctx = MagicMock()
    ctx.application.bot_data = {}

    asyncio.run(_apply_and_verify_cookies(update, ctx, "MoodleSession=tok_new_user_12345"))

    saved_user = db.get_user(owner_id)
    assert saved_user is not None
    assert saved_user["lms_username"] == "student_777"

    saved_session = db.load_lms_session(owner_id)
    assert saved_session is not None
    assert saved_session["username"] == "student_777"

    # Restoring into a fresh scraper for this user must succeed
    restored = LMSScraper(saved_user["lms_username"], saved_user["lms_password"])
    assert restored.restore_session_state(saved_session) is True
    assert restored.session.cookies.get("MoodleSession") == "tok_new_user_12345"
    restored.close()


def test_cookie_import_reports_waf_block_clearly(
    isolated_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import config
    from handlers.auth import _apply_and_verify_cookies

    owner_id = int(config.OWNER_TELEGRAM_ID)

    def _waf_keepalive(self):
        self.logged_in = False
        self.waf_blocked = True
        self.session_expired = False
        self.error_message = "WAF CAPTCHA"
        return False

    monkeypatch.setattr(LMSScraper, "keep_session_alive", _waf_keepalive)

    edited_texts: list[str] = []
    wait_msg = MagicMock()

    async def _edit_text(text, **kwargs):
        edited_texts.append(text)

    wait_msg.edit_text = _edit_text

    reply_msg = MagicMock()
    reply_msg.reply_text = MagicMock(side_effect=lambda *a, **kw: asyncio.sleep(0, result=wait_msg))

    update = MagicMock()
    update.effective_user.id = owner_id
    update.message = reply_msg
    update.effective_message = reply_msg

    ctx = MagicMock()
    ctx.application.bot_data = {}

    asyncio.run(_apply_and_verify_cookies(update, ctx, "MoodleSession=tok_waf_12345"))
    assert edited_texts
    assert "WAF" in edited_texts[-1]
    assert "BNES_" in edited_texts[-1]


def test_ensure_logged_in_skips_password_login_for_cookie_only_user(
    isolated_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import config

    owner_id = int(config.OWNER_TELEGRAM_ID)
    db.save_user(owner_id, "student_99", "", "99", "Cookie Student")
    user = db.get_user(owner_id)

    login_mock = MagicMock(return_value=False)
    monkeypatch.setattr(LMSScraper, "login", login_mock)

    engine = MonitorEngine(MagicMock())
    scraper, err = asyncio.run(engine._ensure_logged_in(user, force_fresh=False, notify_on_invalid=False))
    assert scraper is None
    assert err and "/cookie" in err
    assert login_mock.call_count == 0
    assert owner_id in engine._auth_required


def test_check_user_preserves_session_when_zero_courses(isolated_db: Path) -> None:
    import config

    owner_id = int(config.OWNER_TELEGRAM_ID)
    db.save_user(owner_id, "student_10", "", "10", "Zero Course Student")
    db.set_monitoring(owner_id, True)
    user = db.get_user(owner_id)

    engine = MonitorEngine(MagicMock())
    active_scraper = MagicMock()
    active_scraper.logged_in = True
    with engine._state_lock:
        engine._sessions[owner_id] = ("student_10", "", active_scraper)

    asyncio.run(engine._check_user(user))
    assert engine.get_user_scraper(owner_id) is active_scraper


def test_scheduled_keepalive_restores_persisted_session_after_restart(
    isolated_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import config

    owner_id = int(config.OWNER_TELEGRAM_ID)
    db.save_user(owner_id, "student_55", "", "55", "Restart Student")
    db.set_monitoring(owner_id, True)
    db.save_lms_session(
        owner_id,
        {
            "username": "student_55",
            "cookies": [{"name": "MoodleSession", "value": "persisted_tok", "domain": "mulms.mutah.edu.jo", "path": "/"}],
            "sesskey": "sk55",
            "user_id": "55",
            "full_name": "Restart Student",
        },
    )

    keepalive_calls: list[str] = []

    def _ok_keepalive(self):
        keepalive_calls.append(self.session.cookies.get("MoodleSession") or "")
        return True

    monkeypatch.setattr(LMSScraper, "keep_session_alive", _ok_keepalive)

    engine = MonitorEngine(MagicMock())
    engine._running = True
    # _sessions is empty (simulating fresh process start)
    asyncio.run(engine._scheduled_keepalive())

    assert keepalive_calls == ["persisted_tok"]
    assert engine.get_user_scraper(owner_id) is not None


def test_handle_check_session_reports_waf_without_double_request(
    isolated_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import config
    import handlers.auth as auth_mod

    owner_id = int(config.OWNER_TELEGRAM_ID)
    db.save_user(owner_id, "20240001", "pass", "42", "Student Ali")

    active_scraper = MagicMock()
    active_scraper.logged_in = True
    active_scraper.waf_blocked = True
    active_scraper.session_expired = False
    active_scraper.keep_session_alive = MagicMock(return_value=False)

    fake_engine = MagicMock()
    fake_engine.get_user_scraper = MagicMock(return_value=active_scraper)

    scraper_cls_spy = MagicMock()
    monkeypatch.setattr(auth_mod, "LMSScraper", scraper_cls_spy)

    sent: list[tuple[str, list]] = []

    async def _fake_send(msg_obj, text, buttons=None, edit=False):
        sent.append((text, buttons or []))

    monkeypatch.setattr(auth_mod, "_send", _fake_send)

    ctx = MagicMock()
    ctx.bot_data = {"engine": fake_engine}

    asyncio.run(auth_mod.handle_check_session(MagicMock(), owner_id, ctx, edit=True))
    assert len(sent) == 1
    assert "WAF" in sent[0][0]
    assert scraper_cls_spy.call_count == 0




