"""补充需求：首次访问设置密码 + 登录保护 + 并发初始化。"""
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import Harness  # noqa: E402
from app import auth  # noqa: E402


class SetupFlowTests(unittest.TestCase):
    def test_first_visit_redirects_to_setup(self):
        with Harness(admin_password=None) as h:
            self.assertEqual(h.client.get("/", follow_redirects=False).status_code, 303)
            self.assertEqual(h.client.get("/", follow_redirects=False).headers.get("location"), "/setup")
            for path in ("/tasks", "/profiles", "/wizard", "/login"):
                resp = h.client.get(path, follow_redirects=False)
                self.assertIn(resp.status_code, (302, 303, 307))
                self.assertEqual(resp.headers.get("location"), "/setup")

    def test_setup_flow_creates_admin_and_login(self):
        with Harness(admin_password=None) as h:
            r = h.client.post("/api/setup", json={
                "username": "admin", "password": "goodpass123", "confirm": "goodpass123",
            })
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIn("csrf_token", r.json())
            session = h.client.get("/api/session").json()
            self.assertTrue(session["initialized"])
            self.assertTrue(session["authenticated"])
            self.assertEqual(h.client.get("/tasks").status_code, 200)

            h.client.post("/api/auth/logout")
            bad = h.client.post("/api/auth/login", json={"username": "admin", "password": "wrongpass"})
            self.assertEqual(bad.status_code, 401)
            good = h.client.post("/api/auth/login", json={"username": "admin", "password": "goodpass123"})
            self.assertEqual(good.status_code, 200)

    def test_setup_closed_after_initialized(self):
        with Harness(admin_password="testpass123") as h:
            h.client.cookies.clear()
            resp = h.client.get("/setup", follow_redirects=False)
            self.assertIn(resp.status_code, (302, 303, 307))
            self.assertEqual(resp.headers.get("location"), "/login")

    def test_setup_rejects_weak_and_mismatch(self):
        with Harness(admin_password=None) as h:
            weak = h.client.post("/api/setup", json={"username": "admin", "password": "123", "confirm": "123"})
            self.assertEqual(weak.status_code, 400)
            self.assertEqual(weak.json()["error"], "weak_password")
            mismatch = h.client.post("/api/setup", json={
                "username": "admin", "password": "goodpass123", "confirm": "different123",
            })
            self.assertEqual(mismatch.status_code, 400)
            self.assertEqual(mismatch.json()["error"], "password_mismatch")

    def test_concurrent_setup_only_one_success(self):
        with Harness(admin_password=None) as h:
            results = []
            lock = threading.Lock()

            def attempt(i):
                ok = auth.setup_admin(h.db, "admin", "concurrent-pass-{}".format(i))
                with lock:
                    results.append(ok)

            threads = [threading.Thread(target=attempt, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sum(1 for r in results if r), 1)
            self.assertEqual(h.db.one("SELECT COUNT(*) AS c FROM users")["c"], 1)

    def test_env_admin_password_initializes(self):
        with Harness(admin_password="envpass123") as h:
            self.assertEqual(h.client.get("/login").status_code, 200)
            root = h.client.get("/", follow_redirects=False)
            self.assertEqual(root.headers.get("location"), "/login")
            login = h.client.post("/api/auth/login", json={"username": "admin", "password": "envpass123"})
            self.assertEqual(login.status_code, 200)
            self.assertTrue(h.client.get("/api/session").json()["authenticated"])

    def test_password_stored_hashed(self):
        with Harness(admin_password=None) as h:
            h.client.post("/api/setup", json={
                "username": "admin", "password": "goodpass123", "confirm": "goodpass123",
            })
            row = h.db.one("SELECT password_hash FROM users WHERE username='admin'")
            self.assertTrue(row["password_hash"].startswith("pbkdf2_sha256$"))
            self.assertNotIn("goodpass123", row["password_hash"])


if __name__ == "__main__":
    unittest.main()
