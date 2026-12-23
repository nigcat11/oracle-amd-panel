import os
import sys
import json
import unittest
from urllib.parse import urlparse, parse_qs
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import Harness, hdr, insert_smtp  # noqa: E402
from app import oauth_state  # noqa: E402
from app.notifier import (  # noqa: E402
    SmtpSendError, build_authorize_url, exchange_code_for_tokens,
)


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class AuthorizeUrlBuildTests(unittest.TestCase):
    def test_build_authorize_url_encodes_params(self):
        url = build_authorize_url(
            "https://accounts.google.com/o/oauth2/v2/auth?x=1",
            "client-123", "https://panel.example/notifications/oauth/callback",
            "https://mail.google.com/ extra scope", "STATE-ABC",
            {"access_type": "offline", "prompt": "consent"},
        )
        parsed = urlparse(url)
        self.assertEqual(parsed.netloc, "accounts.google.com")
        qs = parse_qs(parsed.query)
        self.assertEqual(qs["client_id"], ["client-123"])
        self.assertEqual(qs["response_type"], ["code"])
        self.assertEqual(qs["redirect_uri"], ["https://panel.example/notifications/oauth/callback"])
        self.assertEqual(qs["scope"], ["https://mail.google.com/ extra scope"])
        self.assertEqual(qs["state"], ["STATE-ABC"])
        self.assertEqual(qs["access_type"], ["offline"])
        self.assertEqual(qs["prompt"], ["consent"])
        self.assertEqual(qs["x"], ["1"])


class ExchangeCodeTests(unittest.TestCase):
    def test_exchange_success(self):
        body = json.dumps({
            "access_token": "AT", "refresh_token": "RT", "expires_in": 3600,
            "scope": "s", "token_type": "Bearer",
        }).encode()
        with mock.patch("app.notifier.urllib.request.urlopen", return_value=_FakeResponse(body)):
            tokens = exchange_code_for_tokens("https://t", "cid", "csec", "CODE", "https://cb")
        self.assertEqual(tokens["access_token"], "AT")
        self.assertEqual(tokens["refresh_token"], "RT")
        self.assertEqual(tokens["expires_in"], 3600)
        self.assertEqual(tokens["token_type"], "Bearer")

    def test_exchange_provider_error(self):
        body = json.dumps({"error": "invalid_grant", "error_description": "bad code"}).encode()
        with mock.patch("app.notifier.urllib.request.urlopen", return_value=_FakeResponse(body)):
            with self.assertRaises(SmtpSendError) as ctx:
                exchange_code_for_tokens("https://t", "cid", "csec", "CODE", "https://cb")
        self.assertEqual(ctx.exception.stage, "token")
        self.assertIn("invalid_grant", ctx.exception.message)

    def test_exchange_missing_access_token(self):
        body = json.dumps({"refresh_token": "RT"}).encode()
        with mock.patch("app.notifier.urllib.request.urlopen", return_value=_FakeResponse(body)):
            with self.assertRaises(SmtpSendError) as ctx:
                exchange_code_for_tokens("https://t", "cid", "csec", "CODE", "https://cb")
        self.assertEqual(ctx.exception.stage, "token")


class OAuthHelperPageTests(unittest.TestCase):
    def test_helper_page_renders(self):
        with Harness(admin_password="testpass123") as h:
            h.login()
            r = h.client.get("/notifications/oauth")
            self.assertEqual(r.status_code, 200, r.text)
            for kw in ["开始授权", "redirect_uri", "OAuth Client Secret", "OAuth2 授权助手"]:
                self.assertIn(kw, r.text)

    def test_notifications_page_has_entry(self):
        with Harness(admin_password="testpass123") as h:
            h.login()
            r = h.client.get("/notifications")
            self.assertEqual(r.status_code, 200)
            self.assertIn('href="/notifications/oauth"', r.text)

    def test_authorize_url_endpoint_hides_secret(self):
        oauth_state.reset()
        with Harness(admin_password="testpass123") as h:
            csrf = h.login()
            body = {
                "provider": "gmail", "client_id": "cid.apps.googleusercontent.com",
                "client_secret": "SUPER-SECRET-XYZ",
                "redirect_uri": "https://panel.example/notifications/oauth/callback",
                "scope": "https://mail.google.com/",
            }
            r = h.client.post("/api/notifications/oauth/authorize-url", json=body, headers=hdr(csrf))
            self.assertEqual(r.status_code, 200, r.text)
            url = r.json()["authorize_url"]
            self.assertNotIn("SUPER-SECRET-XYZ", url)
            qs = parse_qs(urlparse(url).query)
            self.assertEqual(qs["response_type"], ["code"])
            self.assertIn("state", qs)
            self.assertEqual(qs["client_id"], ["cid.apps.googleusercontent.com"])
            self.assertEqual(qs["access_type"], ["offline"])
            self.assertEqual(qs["prompt"], ["consent"])


class OAuthCallbackTests(unittest.TestCase):
    def setUp(self):
        oauth_state.reset()

    def _authorize(self, h, csrf):
        body = {
            "provider": "outlook", "client_id": "cid",
            "client_secret": "csec",
            "redirect_uri": "https://panel.example/notifications/oauth/callback",
            "scope": "https://outlook.office.com/SMTP.Send offline_access",
        }
        r = h.client.post("/api/notifications/oauth/authorize-url", json=body, headers=hdr(csrf))
        self.assertEqual(r.status_code, 200, r.text)
        return parse_qs(urlparse(r.json()["authorize_url"]).query)["state"][0]

    def test_callback_missing_state(self):
        with Harness(admin_password="testpass123") as h:
            h.login()
            r = h.client.get("/notifications/oauth/callback?code=abc")
            self.assertEqual(r.status_code, 200)
            self.assertIn("state", r.text)

    def test_callback_invalid_state(self):
        with Harness(admin_password="testpass123") as h:
            h.login()
            r = h.client.get("/notifications/oauth/callback?code=abc&state=forged-state")
            self.assertEqual(r.status_code, 200)
            self.assertIn("state", r.text)

    def test_callback_success_renders_tokens(self):
        with Harness(admin_password="testpass123") as h:
            csrf = h.login()
            state = self._authorize(h, csrf)
            fake_tokens = {
                "access_token": "ATOKEN", "refresh_token": "RTOKEN",
                "expires_in": 3600, "scope": "s", "token_type": "Bearer",
            }
            with mock.patch("app.routes.pages.exchange_code_for_tokens", return_value=fake_tokens):
                r = h.client.get("/notifications/oauth/callback?code=good&state=" + state)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIn("ATOKEN", r.text)
            self.assertIn("RTOKEN", r.text)
            self.assertIn("save-refresh-btn", r.text)

    def test_save_refresh_token_encrypts(self):
        with Harness(admin_password="testpass123") as h:
            insert_smtp(h.db, h.crypto, password="pw")
            csrf = h.login()
            r = h.client.post("/api/notifications/oauth/save-refresh-token", json={
                "refresh_token": "RT-SECRET", "provider": "gmail",
                "oauth_client_id": "cid-1", "oauth_token_url": "",
            }, headers=hdr(csrf))
            self.assertEqual(r.status_code, 200, r.text)
            row = h.db.one("SELECT * FROM smtp_configs WHERE name='default'")
            self.assertEqual(row["auth_method"], "oauth2")
            self.assertEqual(row["oauth_client_id"], "cid-1")
            self.assertEqual(h.crypto.decrypt(row["oauth_refresh_token_enc"]), "RT-SECRET")
            got = h.client.get("/api/notifications/smtp")
            self.assertNotIn("RT-SECRET", got.text)


if __name__ == "__main__":
    unittest.main()
