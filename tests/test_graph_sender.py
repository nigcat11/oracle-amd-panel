import io
import os
import sys
import json
import sqlite3
import tempfile
import unittest
import urllib.error
from urllib.parse import parse_qs
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import (  # noqa: E402
    Harness, hdr, new_memory_db, insert_smtp,
)
from app.crypto import Crypto  # noqa: E402
from app.db import Database, iso  # noqa: E402
from app.notifier import (  # noqa: E402
    SmtpSendError, GraphSender, FakeSender, Notifier,
    get_oauth_access_token, GRAPH_SENDMAIL_URL,
)
from app.routes import notifications as notif_routes  # noqa: E402


class _Resp:
    def __init__(self, body=b""):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


GRAPH_CFG = {
    "oauth_token_url": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
    "oauth_client_id": "cid", "oauth_client_secret": "sec", "oauth_refresh_token": "ref",
    "from_addr": "me@contoso.com", "to_addrs": ["a@example.com", "b@example.com"],
}


class TokenScopeTests(unittest.TestCase):
    def test_scope_included_when_provided(self):
        captured = {}

        def fake(req, timeout=None):
            captured["data"] = req.data
            return _Resp(b'{"access_token": "AT"}')

        with mock.patch("app.notifier.urllib.request.urlopen", side_effect=fake):
            get_oauth_access_token("https://t", "cid", "sec", "ref",
                                   scope="https://graph.microsoft.com/.default")
        form = parse_qs(captured["data"].decode())
        self.assertEqual(form["scope"], ["https://graph.microsoft.com/.default"])
        self.assertEqual(form["grant_type"], ["refresh_token"])

    def test_scope_absent_when_not_provided(self):
        captured = {}

        def fake(req, timeout=None):
            captured["data"] = req.data
            return _Resp(b'{"access_token": "AT"}')

        with mock.patch("app.notifier.urllib.request.urlopen", side_effect=fake):
            get_oauth_access_token("https://t", "cid", "sec", "ref")
        form = parse_qs(captured["data"].decode())
        self.assertNotIn("scope", form)


class GraphSenderTests(unittest.TestCase):
    def test_graph_send_payload(self):
        captured = {}

        def fake(req, timeout=None):
            captured["req"] = req
            return _Resp(b"")

        with mock.patch("app.notifier.get_oauth_access_token", return_value="AT-GRAPH"), \
                mock.patch("app.notifier.urllib.request.urlopen", side_effect=fake):
            GraphSender().send(GRAPH_CFG, "主题Subj", "text", "<b>Hi</b>")

        req = captured["req"]
        self.assertEqual(req.full_url, GRAPH_SENDMAIL_URL)
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.headers.get("Authorization"), "Bearer AT-GRAPH")
        body = json.loads(req.data.decode())
        msg = body["message"]
        self.assertEqual(msg["subject"], "主题Subj")
        self.assertEqual(msg["body"]["contentType"], "HTML")
        self.assertEqual(msg["body"]["content"], "<b>Hi</b>")
        self.assertEqual([r["emailAddress"]["address"] for r in msg["toRecipients"]],
                         ["a@example.com", "b@example.com"])
        self.assertTrue(body["saveToSentItems"])

    def test_graph_401_403_auth_and_500_send(self):
        for code, stage in [(401, "auth"), (403, "auth"), (500, "send")]:
            err = urllib.error.HTTPError(GRAPH_SENDMAIL_URL, code, "err", {}, io.BytesIO(b"detail"))
            with mock.patch("app.notifier.get_oauth_access_token", return_value="AT"), \
                    mock.patch("app.notifier.urllib.request.urlopen", side_effect=err):
                with self.assertRaises(SmtpSendError) as ctx:
                    GraphSender().send(GRAPH_CFG, "s", "t", "<b>h</b>")
            self.assertEqual(ctx.exception.stage, stage, "HTTP {}".format(code))

    def test_graph_network_error_is_send(self):
        with mock.patch("app.notifier.get_oauth_access_token", return_value="AT"), \
                mock.patch("app.notifier.urllib.request.urlopen", side_effect=Exception("boom")):
            with self.assertRaises(SmtpSendError) as ctx:
                GraphSender().send(GRAPH_CFG, "s", "t", "<b>h</b>")
        self.assertEqual(ctx.exception.stage, "send")


class NotifierDispatchTests(unittest.TestCase):
    def _notifier(self, delivery_method):
        db = new_memory_db()
        crypto = Crypto(b"k" * 32)
        insert_smtp(db, crypto, delivery_method=delivery_method)
        smtp_fake = FakeSender()
        graph_fake = FakeSender()
        notifier = Notifier(db, crypto, sender=smtp_fake, graph_sender=graph_fake)
        notifier.enqueue(1, "task_created", {"task_id": 1, "display_name": "x"})
        return notifier, smtp_fake, graph_fake

    def test_graph_delivery_uses_graph_sender(self):
        notifier, smtp_fake, graph_fake = self._notifier("graph")
        notifier.process_pending()
        self.assertEqual(len(graph_fake.sent), 1)
        self.assertEqual(len(smtp_fake.sent), 0)

    def test_smtp_delivery_uses_smtp_sender(self):
        notifier, smtp_fake, graph_fake = self._notifier("smtp")
        notifier.process_pending()
        self.assertEqual(len(smtp_fake.sent), 1)
        self.assertEqual(len(graph_fake.sent), 0)


class GraphRoutesTests(unittest.TestCase):
    def _graph_body(self, **over):
        body = {
            "name": "default", "delivery_method": "graph",
            "from_addr": "me@contoso.com", "to_addrs": "to@example.com", "enabled": True,
            "oauth_client_id": "cid-g", "oauth_client_secret": "SEC-G",
            "oauth_refresh_token": "REF-G", "oauth_token_url": "",
        }
        body.update(over)
        return body

    def test_save_graph_encrypts_and_defaults(self):
        with Harness(admin_password="testpass123") as h:
            csrf = h.login()
            r = h.client.post("/api/notifications/smtp", json=self._graph_body(), headers=hdr(csrf))
            self.assertEqual(r.status_code, 200, r.text)
            row = h.db.one("SELECT * FROM smtp_configs WHERE name='default'")
            self.assertEqual(row["delivery_method"], "graph")
            self.assertEqual(row["host"], "graph.microsoft.com")
            self.assertEqual(row["port"], 443)
            self.assertEqual(row["encryption"], "none")
            self.assertEqual(row["oauth_token_url"], notif_routes.OUTLOOK_TOKEN_URL)
            self.assertNotEqual(row["oauth_client_secret_enc"], "SEC-G")
            self.assertEqual(h.crypto.decrypt(row["oauth_client_secret_enc"]), "SEC-G")
            self.assertEqual(h.crypto.decrypt(row["oauth_refresh_token_enc"]), "REF-G")

            got = h.client.get("/api/notifications/smtp")
            self.assertNotIn("SEC-G", got.text)
            self.assertNotIn("REF-G", got.text)
            self.assertEqual(got.json()["configs"][0]["delivery_method"], "graph")

    def test_graph_missing_credentials(self):
        with Harness(admin_password="testpass123") as h:
            csrf = h.login()
            cases = [
                ({"oauth_client_id": ""}, "missing_oauth_client_id"),
                ({"oauth_client_secret": ""}, "missing_oauth_client_secret"),
                ({"oauth_refresh_token": ""}, "missing_oauth_refresh_token"),
            ]
            for over, expected in cases:
                r = h.client.post("/api/notifications/smtp", json=self._graph_body(**over), headers=hdr(csrf))
                self.assertEqual(r.status_code, 400, r.text)
                self.assertEqual(r.json().get("error"), expected)

    def test_test_endpoint_uses_graph_sender(self):
        calls = []

        class _FakeGraphSender:
            def send(self, config, subject, text, html):
                calls.append({"config": config, "subject": subject})

        with Harness(admin_password="testpass123") as h:
            csrf = h.login()
            with mock.patch.object(notif_routes, "GraphSender", _FakeGraphSender):
                r = h.client.post("/api/notifications/smtp/test", json=self._graph_body(), headers=hdr(csrf))
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json().get("ok"))
            self.assertEqual(len(calls), 1)
            self.assertIn("Graph", calls[0]["subject"])


class GraphMigrationTests(unittest.TestCase):
    def test_old_smtp_table_gets_delivery_method(self):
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
        self.assertIn("delivery_method", cols)
        row = db.one("SELECT delivery_method FROM smtp_configs WHERE name='old'")
        self.assertEqual(row["delivery_method"], "smtp")


if __name__ == "__main__":
    unittest.main()
