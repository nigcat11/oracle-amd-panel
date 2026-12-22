import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import Harness  # noqa: E402


class ProfilesGuideTests(unittest.TestCase):
    def test_profiles_guide_renders_when_logged_in(self):
        with Harness(admin_password="testpass123") as h:
            h.login()
            resp = h.client.get("/profiles/guide")
            self.assertEqual(resp.status_code, 200, resp.text)
            html = resp.text
            keywords = [
                "如何创建并添加 OCI Profile",
                "第一步：登录 OCI 控制台",
                "我的概要信息",
                "API 密钥",
                "生成 API 密钥对",
                "User OCID",
                "home region",
                "AES-GCM",
                "Console Session Token",
                "https://cloud.oracle.com/",
                "https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm",
                "https://www.oracle.com/cloud/free/",
                'class="btn-link"',
                'target="_blank"',
                'rel="noopener noreferrer"',
            ]
            for keyword in keywords:
                self.assertIn(keyword, html, "教程缺少关键内容：{}".format(keyword))

    def test_profiles_page_has_guide_entry(self):
        with Harness(admin_password="testpass123") as h:
            h.login()
            resp = h.client.get("/profiles")
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertIn('href="/profiles/guide"', resp.text)
            self.assertIn("如何创建并添加 OCI Profile", resp.text)

    def test_profiles_guide_redirects_when_anonymous(self):
        with Harness(admin_password="testpass123") as h:
            h.client.cookies.clear()
            resp = h.client.get("/profiles/guide", follow_redirects=False)
            self.assertIn(resp.status_code, (302, 303, 307))
            self.assertEqual(resp.headers.get("location"), "/login")


if __name__ == "__main__":
    unittest.main()
