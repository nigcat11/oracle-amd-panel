#!/usr/bin/env python3
"""一键自检：编译、单测、禁用文件、外链、防绕过字段、保留公网 IP。"""
import os
import re
import sys
import subprocess

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(BASE, "app")
SKIP_DIRS = {".venv", ".git", "__pycache__", ".codeartsdoer", "data", ".mypy_cache"}

FORBIDDEN_TOKENS = (
    "force", "override", "skip_validation", "ignore_quota", "ignore_free_tier",
    "allow_paid", "confirm_paid", "bypass", "unsafe",
)
FORBIDDEN_ARTIFACTS = ("Dockerfile", "docker-compose.yml", "package.json")
FORBIDDEN_CONFIG_PREFIX = ("vite.config", "webpack.config")
CDN_PATTERN = re.compile(r"(cdn|unpkg|jsdelivr)", re.IGNORECASE)
RESERVED_IP_TOKENS = ("create_public_ip", "CreatePublicIpDetails")

results = []


def record(name, ok, detail=""):
    results.append((name, ok, detail))
    print("[{}] {}{}".format("PASS" if ok else "FAIL", name, (" - " + detail) if detail else ""))


def run_cmd(args):
    proc = subprocess.run(args, cwd=BASE, capture_output=True, text=True)
    tail = (proc.stdout + proc.stderr).strip().splitlines()[-12:]
    return proc.returncode == 0, "\n".join(tail)


def check_compile():
    ok, detail = run_cmd([sys.executable, "-m", "compileall", "-q", "app"])
    record("python -m compileall app", ok, "" if ok else detail)


def check_unittest():
    ok, detail = run_cmd([sys.executable, "-m", "unittest", "discover", "-s", "tests"])
    record("python -m unittest discover -s tests", ok, detail if not ok else "ok")


def iter_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            yield os.path.join(dirpath, name)


def check_artifacts():
    found = []
    for dirpath, dirnames, filenames in os.walk(BASE):
        rel = os.path.relpath(dirpath, BASE)
        top = rel.split(os.sep)[0]
        if top in SKIP_DIRS:
            dirnames[:] = []
            continue
        if "node_modules" in dirnames:
            found.append(os.path.join(dirpath, "node_modules"))
        for name in filenames:
            if name in FORBIDDEN_ARTIFACTS or name.startswith(FORBIDDEN_CONFIG_PREFIX):
                found.append(os.path.relpath(os.path.join(dirpath, name), BASE))
    record("无 Docker / Node 构建链配置", not found, ", ".join(found))


def check_cdn():
    hits = []
    for path in iter_files(APP_DIR):
        if not path.endswith((".html", ".js", ".css", ".jinja", ".j2")):
            continue
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for lineno, line in enumerate(fh, 1):
                if CDN_PATTERN.search(line):
                    hits.append("{}:{}".format(os.path.relpath(path, BASE), lineno))
    record("模板/静态资源无 CDN 外链", not hits, ", ".join(hits))


def check_forbidden_tokens():
    hits = []
    for path in iter_files(APP_DIR):
        if not path.endswith(".py"):
            continue
        if os.path.basename(path) == "forbidden.py":
            continue
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
        for token in FORBIDDEN_TOKENS:
            if re.search(r"(?<![A-Za-z0-9_])" + re.escape(token) + r"(?![A-Za-z0-9_])", text):
                hits.append("{}:{}".format(os.path.relpath(path, BASE), token))
    record("代码无防绕过参数/开关", not hits, ", ".join(hits))


def check_reserved_ip():
    hits = []
    for path in iter_files(APP_DIR):
        if not path.endswith((".py", ".js", ".html")):
            continue
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
        for token in RESERVED_IP_TOKENS:
            if token in text:
                hits.append("{}:{}".format(os.path.relpath(path, BASE), token))
    record("无保留公网 IP 调用", not hits, ", ".join(hits))


def main():
    print("=== Oracle AMD Panel selfcheck ===")
    check_compile()
    check_unittest()
    check_artifacts()
    check_cdn()
    check_forbidden_tokens()
    check_reserved_ip()

    failed = [r for r in results if not r[1]]
    print("\n=== 摘要 ===")
    print("通过 {} / 失败 {}".format(len(results) - len(failed), len(failed)))
    if failed:
        for name, _ok, detail in failed:
            print("  FAIL: {} {}".format(name, detail))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
