#!/usr/bin/env python3
"""test_tools.py - 도구 창고(site_inspect.py, watch_urls.py, tools.json) 테스트

네트워크 없이 돌아간다: 로컬 127.0.0.1 에 진짜 HTTP 서버를 띄우고, 도구를 실제 CLI 로
서브프로세스에서 실행해 stdout 의 JSON 을 검사한다.

Usage:
    python3 tests/test_tools.py
    python3 tests/test_tools.py -v
    python3 -m unittest tests.test_tools -v
"""

import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SITE_INSPECT = os.path.join(ROOT, "scripts", "site_inspect.py")
WATCH_URLS = os.path.join(ROOT, "scripts", "watch_urls.py")
TOOLS_JSON = os.path.join(ROOT, "tools.json")

PAGE_HTML = """<!doctype html>
<html><head>
<title>Mock 사이트 - 조사용</title>
<!-- build: 42 / cache-bust 2026-11 -->
<script src="/app.js"></script>
<script src="/lib/vendor.js"></script>
<script src="/lib/extra.js"></script>
<script>const r = await fetch('/api/users?page=1'); axios.get('/api/me');
const cdn = 'https://api.example.com/v1/items';</script>
<link rel="stylesheet" href="/style.css">
<link rel="preload" as="script" href="/app.js">
</head><body><!-- footer note --><h1>hello</h1></body></html>
""".encode("utf-8")

APP_JS = (
    b"fetch(\"/api/v2/list\"); axios.post('/api/v2/save', {});\n"
    b"const u = 'https://cdn.example.net/data.json';\n"
)
VENDOR_JS = b"axios.get('/api/vendor');\n"
EXTRA_JS = b"console.log('nothing here');\n"
ROBOTS_TXT = (
    b"User-agent: *\n"
    b"Disallow: /admin\n"
    b"Disallow: /private\n"
    b"Allow: /\n"
    b"Crawl-delay: 5\n"
    b"Sitemap: http://127.0.0.1/sitemap.xml\n"
)

ROUTES = {
    "/": (
        200,
        [
            ("Content-Type", "text/html; charset=utf-8"),
            ("X-Powered-By", "MockFramework 9"),
            ("Set-Cookie", "session=SECRETCOOKIEVALUE; Path=/; HttpOnly"),
            ("Set-Cookie", "theme=dark; Path=/"),
        ],
        PAGE_HTML,
    ),
    "/app.js": (200, [("Content-Type", "application/javascript")], APP_JS),
    "/lib/vendor.js": (200, [("Content-Type", "application/javascript")], VENDOR_JS),
    "/lib/extra.js": (200, [("Content-Type", "application/javascript")], EXTRA_JS),
    "/robots.txt": (200, [("Content-Type", "text/plain; charset=utf-8")], ROBOTS_TXT),
}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mock-server/1.0"
    sys_version = ""

    def log_message(self, *args):  # 테스트 출력을 조용하게
        pass

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        status, headers, body = ROUTES.get(
            path,
            (404, [("Content-Type", "text/html; charset=utf-8")], b"<title>not found</title>nope"),
        )
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class MockSite:
    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base = "http://%s:%d" % (host, port)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _child_env():
    env = dict(os.environ)
    for name in (
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    ):
        env.pop(name, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run_cli(script, args):
    completed = subprocess.run(
        [sys.executable, script] + list(args),
        cwd=ROOT,
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=90,
    )
    return completed.returncode, completed.stdout, completed.stderr


def free_port():
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


class ToolTestBase(unittest.TestCase):
    site = None

    @classmethod
    def setUpClass(cls):
        cls.site = MockSite()

    @classmethod
    def tearDownClass(cls):
        cls.site.close()

    def url(self, path="/"):
        return self.site.base + path

    def raw_body(self, path):
        with urllib.request.urlopen(self.url(path), timeout=10) as response:
            return response.read()

    def inspect(self, *args):
        code, out, err = run_cli(SITE_INSPECT, args)
        self.assertEqual(code, 0, "site_inspect exited %d: %s" % (code, err[-500:]))
        return json.loads(out)

    def watch(self, *args, expect=0):
        code, out, err = run_cli(WATCH_URLS, args)
        self.assertEqual(code, expect, "watch_urls exited %d: %s" % (code, err[-500:]))
        return (json.loads(out) if code == 0 else None), out, err


class SiteInspectTests(ToolTestBase):
    def test_collects_headers_page_and_js(self):
        report = self.inspect(self.url("/"))
        self.assertTrue(report["ok"])
        self.assertEqual(report["tool"], "site_inspect")
        self.assertEqual(report["status"], 200)
        self.assertEqual(report["url"], self.url("/"))
        self.assertFalse(report["redirected"])
        self.assertIsInstance(report["response_time_ms"], int)
        self.assertGreaterEqual(report["response_time_ms"], 0)

        headers = report["headers"]
        self.assertEqual(headers["server"].strip(), "mock-server/1.0")
        self.assertEqual(headers["x-powered-by"], "MockFramework 9")
        self.assertEqual(headers["set-cookie_names"], ["session", "theme"])

        page = report["page"]
        self.assertEqual(page["title"], "Mock 사이트 - 조사용")
        self.assertTrue(any("build: 42" in comment for comment in page["comments"]))
        self.assertTrue(any("footer note" in comment for comment in page["comments"]))
        self.assertEqual(len(page["scripts"]), 3)
        self.assertIn(self.url("/app.js"), page["scripts"])
        self.assertEqual(page["inline_scripts"], 1)
        self.assertGreater(page["inline_bytes"], 0)

        rels = {(link["href"], link["rel"]) for link in page["links"]}
        self.assertIn((self.url("/style.css"), "stylesheet"), rels)
        self.assertIn((self.url("/app.js"), "preload"), rels)

        js = report["js"]
        self.assertEqual(len(js["files"]), 3)
        self.assertTrue(all(entry["status"] == 200 for entry in js["files"]))
        self.assertIn("/api/users?page=1", js["api_paths"])
        self.assertIn("/api/me", js["api_paths"])
        self.assertIn("/api/v2/list", js["api_paths"])
        self.assertIn("/api/v2/save", js["api_paths"])
        self.assertIn("/api/vendor", js["api_paths"])
        self.assertIn("/api/users?page=1", js["fetch_targets"])
        self.assertIn("/api/v2/list", js["fetch_targets"])
        self.assertIn("GET /api/me", js["axios_targets"])
        self.assertIn("POST /api/v2/save", js["axios_targets"])
        self.assertIn("GET /api/vendor", js["axios_targets"])
        self.assertIn("https://cdn.example.net/data.json", js["http_urls"])
        self.assertEqual(report["notes"], [])

    def test_cookie_values_are_never_printed(self):
        code, out, err = run_cli(SITE_INSPECT, [self.url("/")])
        self.assertEqual(code, 0, err[-300:])
        self.assertNotIn("SECRETCOOKIEVALUE", out)
        self.assertNotIn("HttpOnly", json.loads(out)["headers"]["set-cookie_names"])

    def test_robots_summary(self):
        robots = self.inspect(self.url("/"))["robots"]
        self.assertTrue(robots["found"])
        self.assertEqual(robots["status"], 200)
        self.assertIn("/admin", robots["disallow"])
        self.assertIn("/private", robots["disallow"])
        self.assertFalse(robots["blocks_everything"])
        self.assertTrue(robots["sitemaps"])
        self.assertIn("*", robots["user_agents"])

    def test_max_js_limits_external_analysis(self):
        report = self.inspect(self.url("/"), "--max-js", "1")
        js = report["js"]
        self.assertEqual(js["max_js"], 1)
        self.assertEqual(len(js["files"]), 1)
        self.assertEqual(js["files"][0]["url"], self.url("/app.js"))
        self.assertEqual(js["files_skipped"], 2)
        self.assertIn("/api/v2/list", js["api_paths"])
        self.assertNotIn("/api/vendor", js["api_paths"])

    def test_max_js_zero_keeps_inline_only(self):
        report = self.inspect(self.url("/"), "--max-js", "0")
        js = report["js"]
        self.assertEqual(js["files"], [])
        self.assertEqual(js["files_skipped"], 3)
        self.assertIn("/api/me", js["api_paths"])
        self.assertNotIn("/api/vendor", js["api_paths"])

    def test_404_page_is_reported_not_crashed(self):
        report = self.inspect(self.url("/missing"))
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], 404)
        self.assertTrue(report["http_error"])
        self.assertTrue(any("HTTP 404" in note for note in report["notes"]))
        self.assertEqual(report["page"]["title"], "not found")

    def test_unreachable_host_reports_error(self):
        target = "http://127.0.0.1:%d/" % free_port()
        report = self.inspect(target, "--timeout", "2")
        self.assertFalse(report["ok"])
        self.assertIsNone(report["status"])
        self.assertTrue(report["error"])
        self.assertIsNone(report["page"]["title"])

    def test_compact_output_is_single_line(self):
        code, out, err = run_cli(SITE_INSPECT, [self.url("/"), "--compact"])
        self.assertEqual(code, 0, err[-300:])
        self.assertEqual(len(out.strip().splitlines()), 1)
        json.loads(out)

    def test_usage_errors_exit_2(self):
        for args in ([], ["ftp://example.com/x"], [self.url("/"), "--max-js", "99"]):
            code, out, err = run_cli(SITE_INSPECT, args)
            self.assertEqual(code, 2, "args=%r out=%r err=%r" % (args, out[:200], err[:300]))
            self.assertEqual(out.strip(), "")


class WatchUrlsTests(ToolTestBase):
    def test_status_title_and_hash(self):
        report, _, _ = self.watch(self.url("/"), self.url("/app.js"))
        self.assertTrue(report["ok"])
        self.assertEqual(report["tool"], "watch_urls")
        self.assertEqual(report["count"], 2)
        self.assertEqual([item["url"] for item in report["results"]], [self.url("/"), self.url("/app.js")])

        page = report["results"][0]
        self.assertEqual(page["status"], 200)
        self.assertTrue(page["ok"])
        self.assertEqual(page["title"], "Mock 사이트 - 조사용")
        self.assertEqual(page["hash"], hashlib.sha256(self.raw_body("/")).hexdigest()[:12])
        self.assertEqual(page["bytes"], len(PAGE_HTML))
        self.assertIsNone(page["error"])

        script = report["results"][1]
        self.assertIsNone(script["title"])
        self.assertEqual(script["hash"], hashlib.sha256(APP_JS).hexdigest()[:12])

        self.assertEqual(report["summary"]["ok_count"], 2)
        self.assertEqual(report["summary"]["error_count"], 0)
        self.assertIsNone(report["summary"]["changed_count"])

    def test_mixed_results_keep_order(self):
        dead = "http://127.0.0.1:%d/" % free_port()
        report, _, _ = self.watch(self.url("/missing"), dead, self.url("/"))
        self.assertFalse(report["ok"])
        first, second, third = report["results"]
        self.assertEqual(first["status"], 404)
        self.assertFalse(first["ok"])
        self.assertIsNone(first["error"])
        self.assertTrue(second["error"])
        self.assertIsNone(second["status"])
        self.assertTrue(third["ok"])
        self.assertEqual(report["summary"]["http_error_count"], 1)
        self.assertEqual(report["summary"]["error_count"], 1)
        self.assertEqual(report["summary"]["ok_count"], 1)

    def test_baseline_change_detection(self):
        current = hashlib.sha256(self.raw_body("/")).hexdigest()[:12]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "prev.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        self.url("/"): "000000000000",
                        self.url("/app.js"): hashlib.sha256(APP_JS).hexdigest()[:12],
                    },
                    handle,
                )
            report, _, _ = self.watch(self.url("/"), self.url("/app.js"), self.url("/lib/extra.js"), "--baseline", path)
        changed = {item["url"]: item["changed"] for item in report["results"]}
        self.assertIs(changed[self.url("/")], True)
        self.assertIs(changed[self.url("/app.js")], False)
        self.assertIsNone(changed[self.url("/lib/extra.js")])
        self.assertEqual(report["summary"]["changed_count"], 1)
        self.assertTrue(report["summary"]["baseline_supplied"])

    def test_baseline_hashes_wrapper(self):
        current = hashlib.sha256(PAGE_HTML).hexdigest()[:12]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "prev.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"hashes": {self.url("/"): current}}, handle)
            report, _, _ = self.watch(self.url("/"), "--baseline", path)
        self.assertIs(report["results"][0]["changed"], False)

    def test_url_limit_and_usage_errors(self):
        error_cases = [
            [],
            [self.url("/")] * 16,
            ["ftp://example.com/x"],
            [self.url("/"), "--baseline", "/nonexistent/baseline.json"],
        ]
        for args in error_cases:
            report, out, err = self.watch(*args, expect=2)
            self.assertIsNone(report)
            self.assertIn("error:", err.lower())

    def test_compact_output(self):
        code, out, err = run_cli(WATCH_URLS, [self.url("/"), "--compact"])
        self.assertEqual(code, 0, err[-300:])
        self.assertEqual(len(out.strip().splitlines()), 1)
        json.loads(out)


class ToolsJsonTests(unittest.TestCase):
    def load(self):
        with open(TOOLS_JSON, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def test_schema_and_paths(self):
        data = self.load()
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["repo"], "https://github.com/buriburiyj/strawberry-runner")
        tools = data["tools"]
        self.assertGreaterEqual(len(tools), 4)
        names = [tool["name"] for tool in tools]
        self.assertEqual(len(names), len(set(names)), "tool names must be unique")
        for tool in tools:
            self.assertTrue(tool["summary"])
            self.assertTrue(tool["command"].startswith("python3 scripts/"))
            self.assertIn(tool["path"], tool["command"])
            self.assertTrue(os.path.isfile(os.path.join(ROOT, tool["path"])), tool["path"])
            self.assertTrue(tool["output"])
        self.assertIn("site_inspect", names)
        self.assertIn("watch_urls", names)
        self.assertIn("collect_deals", names)
        self.assertIn("daily_seed", names)

    def test_index_covers_every_script(self):
        data = self.load()
        listed = {tool["path"] for tool in data["tools"]}
        skipped = {entry["path"] for entry in data.get("not_listed", [])}
        on_disk = {
            os.path.join("scripts", name)
            for name in os.listdir(os.path.join(ROOT, "scripts"))
            if name.endswith(".py") and not name.startswith("_")
        }
        self.assertEqual(on_disk - listed - skipped, set(), "scripts/ 도구가 tools.json 에 빠졌다")
        self.assertEqual(listed - on_disk, set(), "tools.json 에 없는 파일을 가리킨다")

    def test_new_tools_are_listed_first_and_documented(self):
        data = self.load()
        first_two = [tool["name"] for tool in data["tools"][:2]]
        self.assertEqual(first_two, ["site_inspect", "watch_urls"])
        self.assertIn("via_exec", data["call"])
        self.assertTrue(data["call"]["via_exec"][0].endswith("/exec"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
