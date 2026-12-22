import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import Harness  # noqa: E402


class ProfilesUploadTests(unittest.TestCase):
    def test_profiles_page_has_pem_file_upload_control(self):
        with Harness(admin_password="testpass123") as h:
            h.login()
            resp = h.client.get("/profiles")
            self.assertEqual(resp.status_code, 200, resp.text)
            html = resp.text
            self.assertIn('type="file"', html)
            self.assertIn('id="pem-file"', html)
            self.assertIn('accept=".pem,.key,.crt,application/x-pem-file,text/plain"', html)
            self.assertIn(".pem", html)
            # 保留手动粘贴方式：textarea[name="pem"] 仍然存在
            self.assertIn('name="pem"', html)
            self.assertIn("本地读取后填入", html)

    def test_pem_file_reader_logic_present_in_js(self):
        js_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "app", "static", "app.js")
        with open(js_path, "r", encoding="utf-8") as fh:
            js = fh.read()
        self.assertIn("FileReader", js)
        self.assertIn("readAsText", js)
        self.assertIn("-----BEGIN", js)
        self.assertIn("PRIVATE KEY", js)
        self.assertIn("不是有效的 PEM 私钥", js)


if __name__ == "__main__":
    unittest.main()
