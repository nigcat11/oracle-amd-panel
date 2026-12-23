import os
import sys
import base64
import sqlite3
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import Harness, hdr  # noqa: E402
from app.crypto import Crypto  # noqa: E402
from app.db import Database, iso  # noqa: E402
from app.notifier import (  # noqa: E402
    SmtpSender, SmtpSendError, build_xoauth2_string, get_oauth_access_token,
)
from app.routes import notifications as notif_routes  # noqa: E402


class XOAuth2StringTests(unittest.TestCase):
    def test_build_xoauth2_string_format(self):
        encoded = build_xoauth2_string("u@gmail.com", "TOKEN123")
        # 必须是 str（smtplib.auth 内部会 .encode('ascii')）
        self.assertIsInstance(encoded, str)
        encoded.encode("ascii")  # 复刻 smtplib 行为，不应报错
        decoded = base64.b64decode(encoded).decode("utf-8")
        self.assertEqual(decoded, "user=u@gmail.com\x01auth=Bearer TOKEN123\x01\x01")


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class GetTokenTests(unittest.TestCase):
    def test_get_access_token_success(self):
        with mock.patch("app.notifier.urllib.request.urlopen",
                        return_value=_FakeResponse(b'{"access_token": "AT-1"}')):
            token = get_oauth_access_token("https://x/token", "cid", "sec", "ref")
        self.assertEqual(token, "AT-1")

    def test_get_access_token_error(self):
        with mock.patch("app.notifier.urllib.request.urlopen", side_effect=Exception("boom")):
            with self.assertRaises(SmtpSendError) as ctx:
                get_oauth_access_token("https://x/token", "cid", "sec", "ref")
        self.assertEqual(ctx.exception.stage, "token")

    def test_get_access_token_missing_field(self):
        with mock.patch("app.notifier.urllib.request.urlopen",
                        return_value=_FakeResponse(b'{"error": "invalid_grant"}')):
            with self.assertRaises(SmtpSendError) as ctx:
                get_oauth_access_token("https://x/token", "cid", "sec", "ref")
        self.assertEqual(ctx.exception.stage, "token")


class _FakeSMTP:
    instances = []

    def __init__(self, *args, **kwargs):
        self.auth_calls = []
        self.login_calls = []
        self.sent = []
        _FakeSMTP.instances.append(self)

    def ehlo(self):
        pass

    def starttls(self, context=None):
        pass

    def auth(self, mechanism, callback):
        self.auth_calls.append((mechanism, callback))

    def login(self, *args):
        self.login_calls.append(args)

    def send_message(self, msg):
        self.sent.append(msg)

    def quit(self):
        pass


class SmtpSenderOauthTests(unittest.TestCase):
    def test_oauth2_uses_xoauth2_not_login(self):
        _FakeSMTP.instances = []
        cfg = {
            "host": "smtp.gmail.com", "port": 587, "encryption": "starttls",
            "username": "u@gmail.com", "password": "",
            "auth_method": "oauth2", "oauth_client_id": "cid",
            "oauth_client_secret": "sec", "oauth_refresh_token": "ref",
            "oauth_token_url": "https://oauth2.googleapis.com/token",
            "from_addr": "u@gmail.com", "to_addrs": ["to@example.com"],
        }
        with mock.patch("app.notifier.smtplib.SMTP", _FakeSMTP), \
                mock.patch("app.notifier.get_oauth_access_token", return_value="ATOKEN"), \
                mock.patch("app.notifier.ssl.create_default_context", return_value=object()):
            SmtpSender().send(cfg, "subj", "text", "<b>html</b>")
        inst = _FakeSMTP.instances[-1]
        self.assertEqual(len(inst.auth_calls), 1)
        self.assertEqual(inst.auth_calls[0][0], "XOAUTH2")
        self.assertEqual(inst.login_calls, [])
        callback = inst.auth_calls[0][1]
        auth_value = callback()
        self.assertIsInstance(auth_value, str)
        auth_value.encode("ascii")  # 复刻 smtplib，不应报错
        decoded = base64.b64decode(auth_value).decode("utf-8")
        self.assertIn("auth=Bearer ATOKEN", decoded)
        # 被再次带 challenge 调用时返回空串（触发 SMTPAuthenticationError，避免重复发送）
        self.assertEqual(callback("challenge"), "")


class _StrictAuthSMTP:
    """复刻真实 smtplib.SMTP.auth 的行为：对回调返回值执行 .encode("ascii")。"""

    instances = []

    def __init__(self, *args, **kwargs):
        self.encoded = None
        self.login_calls = []
        _StrictAuthSMTP.instances.append(self)

    def ehlo(self):
        pass

    def starttls(self, context=None):
        pass

    def auth(self, mechanism, authobj):
        self.encoded = authobj().encode("ascii")

    def login(self, *args):
        self.login_calls.append(args)

    def send_message(self, msg):
        pass

    def quit(self):
        pass


class SmtpSenderSmtplibRegressionTests(unittest.TestCase):
    def test_oauth2_authobj_str_survives_smtplib_encode(self):
        _StrictAuthSMTP.instances = []
        cfg = {
            "host": "smtp.gmail.com", "port": 587, "encryption": "starttls",
            "username": "u@gmail.com", "password": "",
            "auth_method": "oauth2", "oauth_client_id": "cid",
            "oauth_client_secret": "sec", "oauth_refresh_token": "ref",
            "oauth_token_url": "https://oauth2.googleapis.com/token",
            "from_addr": "u@gmail.com", "to_addrs": ["to@example.com"],
        }
        with mock.patch("app.notifier.smtplib.SMTP", _StrictAuthSMTP), \
                mock.patch("app.notifier.get_oauth_access_token", return_value="ATOKEN"), \
                mock.patch("app.notifier.ssl.create_default_context", return_value=object()):
            SmtpSender().send(cfg, "subj", "text", "<b>html</b>")
        inst = _StrictAuthSMTP.instances[-1]
        self.assertEqual(inst.login_calls, [])
        self.assertIsNotNone(inst.encoded)
        decoded = base64.b64decode(inst.encoded).decode("utf-8")
        self.assertIn("auth=Bearer ATOKEN", decoded)


class SmtpRoutesTests(unittest.TestCase):
    def _oauth_body(self, **over):
        body = {
            "name": "default", "host": "smtp.gmail.com", "port": 465, "encryption": "ssl",
            "username": "u@gmail.com", "auth_method": "oauth2",
            "oauth_client_id": "cid-123", "oauth_client_secret": "SECRET-XYZ",
            "oauth_refresh_token": "REFRESH-XYZ",
            "from_addr": "u@gmail.com", "to_addrs": "to@example.com", "enabled": True,
        }
        body.update(over)
        return body

    def test_save_oauth2_encrypts_and_get_hides_secrets(self):
        with Harness(admin_password="testpass123") as h:
            csrf = h.login()
            r = h.client.post("/api/notifications/smtp", json=self._oauth_body(), headers=hdr(csrf))
            self.assertEqual(r.status_code, 200, r.text)
            row = h.db.one("SELECT * FROM smtp_configs WHERE name='default'")
            self.assertEqual(row["auth_method"], "oauth2")
            self.assertEqual(row["oauth_token_url"], notif_routes.GMAIL_TOKEN_URL)
            self.assertEqual(row["password_enc"], "")
            self.assertNotEqual(row["oauth_client_secret_enc"], "SECRET-XYZ")
            self.assertEqual(h.crypto.decrypt(row["oauth_client_secret_enc"]), "SECRET-XYZ")
            self.assertEqual(h.crypto.decrypt(row["oauth_refresh_token_enc"]), "REFRESH-XYZ")

            got = h.client.get("/api/notifications/smtp")
            text = got.text
            self.assertNotIn("SECRET-XYZ", text)
            self.assertNotIn("REFRESH-XYZ", text)
            cfg = got.json()["configs"][0]
            self.assertEqual(cfg["auth_method"], "oauth2")
            self.assertEqual(cfg["oauth_client_id"], "cid-123")
            self.assertEqual(cfg["oauth_token_url"], notif_routes.GMAIL_TOKEN_URL)
            self.assertNotIn("oauth_client_secret", cfg)
            self.assertNotIn("oauth_refresh_token", cfg)

    def test_password_first_save_requires_password(self):
        with Harness(admin_password="testpass123") as h:
            csrf = h.login()
            body = {
                "name": "default", "host": "smtp.qq.com", "port": 465, "encryption": "ssl",
                "username": "u@qq.com", "auth_method": "password",
                "from_addr": "u@qq.com", "to_addrs": "to@example.com", "enabled": True,
            }
            r = h.client.post("/api/notifications/smtp", json=body, headers=hdr(csrf))
            self.assertEqual(r.status_code, 400, r.text)
            self.assertEqual(r.json().get("error"), "missing_password")

    def test_get_smtp_never_returns_password(self):
        with Harness(admin_password="testpass123") as h:
            csrf = h.login()
            body = {
                "name": "default", "host": "smtp.qq.com", "port": 465, "encryption": "ssl",
                "username": "u@qq.com", "password": "PW-PLAINTEXT", "auth_method": "password",
                "from_addr": "u@qq.com", "to_addrs": "to@example.com", "enabled": True,
            }
            r = h.client.post("/api/notifications/smtp", json=body, headers=hdr(csrf))
            self.assertEqual(r.status_code, 200, r.text)
            got = h.client.get("/api/notifications/smtp")
            self.assertNotIn("PW-PLAINTEXT", got.text)
            self.assertNotIn("password", got.json()["configs"][0])


class SmtpMigrationTests(unittest.TestCase):
    def test_old_smtp_table_is_migrated(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "old.db")
        conn = sqlite3.connect(path)
        conn.execute("""CREATE TABLE smtp_configs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL, host TEXT NOT NULL,
            port INTEGER NOT NULL, encryption TEXT NOT NULL, username TEXT NOT NULL,
            password_enc TEXT NOT NULL, from_addr TEXT NOT NULL, to_addrs TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0, last_result TEXT, last_error TEXT,
            updated_at TEXT NOT NULL)""")
        conn.execute("INSERT INTO smtp_configs(name,host,port,encryption,username,password_enc,"
                     "from_addr,to_addrs,enabled,updated_at) VALUES('old','smtp.x',465,'ssl','u','enc',"
                     "'f@x','t@x',1,?)", (iso(),))
        conn.commit()
        conn.close()
        db = Database(path)
        db.init_schema()
        cols = [r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(smtp_configs)")]
        for need in ("auth_method", "oauth_client_id", "oauth_client_secret_enc",
                     "oauth_refresh_token_enc", "oauth_token_url"):
            self.assertIn(need, cols)
        row = db.one("SELECT auth_method, password_enc FROM smtp_configs WHERE name='old'")
        self.assertEqual(row["auth_method"], "password")
        self.assertEqual(row["password_enc"], "enc")


if __name__ == "__main__":
    unittest.main()
