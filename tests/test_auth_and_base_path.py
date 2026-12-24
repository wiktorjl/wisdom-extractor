"""Sign-in, sessions, and serving the app under a path prefix such as /wisdom/."""

import http.client
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import quote, urlencode
import zipfile
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auth  # noqa: E402
import pages  # noqa: E402
import server_urls  # noqa: E402
import web_ui  # noqa: E402

SECRET = b"s" * 32


class BasePathTests(unittest.TestCase):
    def test_normalizes_prefixes(self):
        for value, expected in (
            (None, "/"), ("", "/"), ("/", "/"), ("/wisdom", "/wisdom/"),
            ("wisdom/", "/wisdom/"), ("/apps/wisdom-x_1", "/apps/wisdom-x_1/"),
        ):
            with self.subTest(value=value):
                self.assertEqual(server_urls.normalize_base_path(value), expected)

    def test_rejects_bad_or_ambiguous_prefixes(self):
        for value in ("/a b", "/wis.dom", "/../x", "//x", "/x?y", "/api", "/API/x",
                      "/healthz", "/login", "/types", "/extension", "/settings"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    server_urls.normalize_base_path(value)

    def test_strips_only_whole_prefix_segments(self):
        strip = server_urls.strip_base_path
        self.assertEqual(strip("/wisdom/api/x?y=1", "/wisdom/"), "/api/x?y=1")
        self.assertEqual(strip("/wisdom", "/wisdom/"), "/")
        self.assertEqual(strip("/wisdom?x", "/wisdom/"), "/?x")
        self.assertEqual(strip("/wisdom-other/api", "/wisdom/"), "/wisdom-other/api")
        self.assertEqual(strip("/api/x", "/wisdom/"), "/api/x")
        self.assertEqual(strip("/api/x", "/"), "/api/x")

    def test_server_urls_may_carry_a_path(self):
        self.assertEqual(server_urls.valid_server_url("https://h.ts.net/wisdom/"),
                         "https://h.ts.net/wisdom")
        self.assertEqual(server_urls.valid_server_url("http://127.0.0.1:4000"),
                         "http://127.0.0.1:4000")
        for value in ("https://h/wis dom", "https://h/a?b", "javascript:x",
                      "https://u:p@h/x", "https://h/a/../b"):
            with self.subTest(value=value):
                self.assertIsNone(server_urls.valid_server_url(value))


class AuthTokenTests(unittest.TestCase):
    def setUp(self):
        self.auth = auth.Auth("reader", "correct horse", SECRET, ttl=100)

    def test_checks_both_username_and_password(self):
        self.assertTrue(self.auth.check("reader", "correct horse"))
        self.assertFalse(self.auth.check("reader", "wrong"))
        self.assertFalse(self.auth.check("other", "correct horse"))
        self.assertFalse(self.auth.check("", ""))

    def test_tokens_expire_and_resist_tampering(self):
        token, expires = self.auth.issue(now=1000)
        self.assertEqual(expires, 1100)
        self.assertTrue(self.auth.verify(token, now=1099))
        self.assertFalse(self.auth.verify(token, now=1100))
        body, _, sig = token.rpartition(".")
        later = body.replace("1100", "9999", 1)
        self.assertFalse(self.auth.verify(f"{later}.{sig}", now=1000))
        for junk in (None, "", "abc", "1.2.3", "ż" * 5, "x" * 300):
            with self.subTest(junk=junk):
                self.assertFalse(self.auth.verify(junk, now=1000))

    def test_changing_credentials_or_secret_signs_everyone_out(self):
        token, _ = self.auth.issue(now=1000)
        self.assertFalse(auth.Auth("reader", "new pass", SECRET, ttl=100).verify(token, now=1000))
        self.assertFalse(auth.Auth("reader", "correct horse", b"t" * 32, ttl=100)
                         .verify(token, now=1000))
        self.assertTrue(auth.Auth("reader", "correct horse", SECRET, ttl=100)
                        .verify(token, now=1000))

    def test_rate_limits_failures_per_client(self):
        for _ in range(auth.LOGIN_MAX_FAILURES):
            self.assertEqual(self.auth.retry_after("a", now=0), 0)
            self.auth.record_failure("a", now=0)
        self.assertGreater(self.auth.retry_after("a", now=1), 0)
        self.assertEqual(self.auth.retry_after("b", now=1), 0)
        self.assertEqual(self.auth.retry_after("a", now=auth.LOGIN_WINDOW_SECONDS + 1), 0)
        self.auth.record_failure("c", now=0)
        self.auth.clear_failures("c")
        self.assertEqual(self.auth._failures.get("c"), None)

    def test_one_ipv6_network_counts_as_one_client(self):
        for host in range(auth.LOGIN_MAX_FAILURES):
            self.auth.record_failure(f"2001:db8::{host:x}", now=0)
        self.assertGreater(self.auth.retry_after("2001:db8::ffff", now=1), 0)
        self.assertEqual(self.auth.retry_after("2001:db8:0:1::1", now=1), 0)

    def test_revoked_tokens_stay_revoked_after_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "revoked-sessions.json")
            first = auth.Auth("reader", "correct horse", SECRET, ttl=100, revoked_path=path)
            token, _ = first.issue(now=1000)
            other, _ = first.issue(now=1000)
            first.revoke("junk", now=1000)
            self.assertFalse(path.exists())
            first.revoke(token, now=1000)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            second = auth.Auth("reader", "correct horse", SECRET, ttl=100, revoked_path=path)
            self.assertFalse(second.verify(token, now=1000))
            self.assertTrue(second.verify(other, now=1000))
            # Expired ones are forgotten.
            later, _ = second.issue(now=2000)
            second.revoke(later, now=2000)
            self.assertEqual(len(json.loads(path.read_text())), 1)

    def test_requires_both_settings(self):
        with mock.patch.dict(os.environ, {"WISDOM_USERNAME": "reader"}, clear=True):
            with self.assertRaises(ValueError):
                auth.auth_from_env()
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(auth.auth_from_env())

    def test_session_key_file_is_created_private_and_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"WISDOM_EXTRACTOR_HISTORY": os.path.join(tmp, "data", "history.json")}
            with mock.patch.dict(os.environ, env, clear=True):
                first = auth.load_session_secret()
                second = auth.load_session_secret()
            key_file = Path(tmp, "data", "session.key")
            self.assertEqual(first, second)
            self.assertEqual(len(first), 32)
            self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)
            with mock.patch.dict(os.environ, {**env, "WISDOM_SESSION_SECRET": "abc"}, clear=True):
                self.assertEqual(auth.load_session_secret(), b"abc")


class MainTests(unittest.TestCase):
    def run_main(self, argv, env):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        # main() writes beside the history file; keep it out of the real home directory.
        env = {"WISDOM_EXTRACTOR_HISTORY": os.path.join(data.name, "history.json"), **env}
        with mock.patch.object(web_ui.summarize_article, "load_dotenv"), \
                mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(web_ui, "Server") as server, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            server.return_value.serve_forever.side_effect = KeyboardInterrupt
            try:
                code = web_ui.main(argv)
            except SystemExit as exc:
                code = exc.code
        return code, stderr.getvalue(), server

    def test_refuses_network_address_without_sign_in(self):
        code, err, server = self.run_main(["--host", "0.0.0.0"], {})
        self.assertEqual(code, 2)
        self.assertIn("WISDOM_USERNAME", err)
        server.assert_not_called()

    def test_network_address_allowed_with_sign_in_or_no_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"WISDOM_USERNAME": "u", "WISDOM_PASSWORD": "p", "WISDOM_BASE_PATH": "/wisdom",
                   "WISDOM_EXTRACTOR_HISTORY": os.path.join(tmp, "history.json")}
            code, _, server = self.run_main(["--host", "0.0.0.0"], env)
        self.assertEqual(code, 0)
        handler = server.call_args.args[1]
        self.assertEqual(handler.base_path, "/wisdom/")
        self.assertEqual(handler.auth.username, "u")
        code, _, _ = self.run_main(["--host", "0.0.0.0", "--no-auth"], {})
        self.assertEqual(code, 0)

    def test_invalid_base_path_is_an_error(self):
        code, err, _ = self.run_main(["--base-path", "/api"], {})
        self.assertEqual(code, 2)
        self.assertIn("base path", err)


class AuthServerTests(unittest.TestCase):
    """A server under /wisdom/ that requires sign-in, as behind Tailscale Serve."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.env = mock.patch.dict(os.environ, {
            "WISDOM_EXTRACTOR_HISTORY": os.path.join(cls.tmp.name, "history.json")})
        cls.env.start()
        cls.handler = type("TestHandler", (web_ui.Handler,), {
            "base_path": "/wisdom/",
            "auth": auth.Auth("reader", "correct horse", SECRET),
            "trust_proxy": True,
        })
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), cls.handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.host = f"127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.env.stop()
        cls.tmp.cleanup()

    def setUp(self):
        self.handler.auth._failures.clear()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(self.host, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def login(self, username="reader", password="correct horse", next_path="", headers=None):
        body = urlencode({"username": username, "password": password, "next": next_path})
        return self.request("POST", "/wisdom/login", body, {
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": f"http://{self.host}",
            **(headers or {}),
        })

    def session_cookie(self):
        status, headers, _ = self.login()
        self.assertEqual(status, 303)
        return headers["Set-Cookie"].split(";", 1)[0]

    def test_health_check_is_public_with_and_without_prefix(self):
        for path in ("/healthz", "/wisdom/healthz"):
            with self.subTest(path=path):
                status, _, body = self.request("GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body), {"status": "ok"})

    def test_pages_redirect_to_sign_in_and_api_returns_401(self):
        status, headers, _ = self.request("GET", "/wisdom/types")
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/wisdom/login?next=types")
        status, headers, _ = self.request("GET", "/wisdom/settings")
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/wisdom/login?next=settings")
        status, headers, _ = self.request("GET", "/")
        self.assertEqual(headers["Location"], "/wisdom/login")
        for method, path in (("GET", "/wisdom/api/history"), ("GET", "/api/config"),
                             ("GET", "/wisdom/api/settings"),
                             ("GET", "/wisdom/api/settings/export-history"),
                             ("POST", "/wisdom/api/settings"),
                             ("POST", "/wisdom/api/settings/reset"),
                             ("POST", "/wisdom/api/settings/clear-history"),
                             ("DELETE", "/wisdom/api/history/x"),
                             ("POST", "/wisdom/api/history/x/tags"),
                             ("POST", "/wisdom/api/history/x/chat"),
                             ("GET", "/wisdom/extension/download")):
            with self.subTest(path=path):
                status, _, body = self.request(method, path)
                self.assertIn(status, (303, 401))
                if path.startswith("/wisdom/api") or path.startswith("/api"):
                    self.assertEqual(status, 401)
                    self.assertTrue(json.loads(body)["sign_in_required"])
        status, _, _ = self.request(
            "POST", "/wisdom/api/summarize", json.dumps({"text": "x"}),
            {"Content-Type": "application/json"})
        self.assertEqual(status, 401)

    def test_login_page_is_served_under_the_prefix(self):
        status, _, body = self.request("GET", "/wisdom/login?next=types")
        self.assertEqual(status, 200)
        page = body.decode("utf-8")
        self.assertIn('<base href="/wisdom/">', page)
        self.assertIn('action="login"', page)
        self.assertIn('name="next" value="types"', page)
        self.assertIn('href="favicon.svg"', page)
        self.assertNotIn("__BRAND_MARK__", page)
        self.assertIn(pages.BRAND_MARK_SVG, page)
        for asset in ("/wisdom/theme.css", "/wisdom/favicon.svg", "/wisdom/apple-touch-icon.png"):
            status, _, _ = self.request("GET", asset)
            self.assertEqual(status, 200, asset)

    def test_sign_in_sets_a_scoped_http_only_cookie(self):
        status, headers, _ = self.login(next_path="types")
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/wisdom/types")
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertIn("Path=/wisdom;", cookie)
        self.assertNotIn("Secure", cookie)
        _, headers, _ = self.login(headers={"X-Forwarded-Proto": "https"})
        self.assertIn("Secure", headers["Set-Cookie"])

    def test_session_cookie_opens_pages_and_api_with_or_without_prefix(self):
        cookie = {"Cookie": self.session_cookie()}
        status, _, body = self.request("GET", "/wisdom/", headers=cookie)
        self.assertEqual(status, 200)
        page = body.decode("utf-8")
        self.assertIn('<base href="/wisdom/">', page)
        self.assertIn('action="logout"', page)
        self.assertIn("Sign out", page)
        for path in ("/wisdom/api/history", "/api/history"):
            with self.subTest(path=path):
                status, _, body = self.request("GET", path, headers=cookie)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body), {"entries": []})
        status, _, body = self.request("GET", "/wisdom/types", headers=cookie)
        self.assertIn("Sign out", body.decode("utf-8"))
        status, _, body = self.request("GET", "/wisdom/settings", headers=cookie)
        self.assertEqual(status, 200)
        self.assertIn("Sign out", body.decode("utf-8"))
        self.assertIn('<base href="/wisdom/">', body.decode("utf-8"))
        status, _, body = self.request("GET", "/wisdom/api/settings", headers=cookie)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["status"]["auth_enabled"])
        status, headers, _ = self.request("GET", "/wisdom/login?next=types", headers=cookie)
        self.assertEqual((status, headers["Location"]), (303, "/wisdom/types"))

    def test_wrong_password_is_rejected_and_rate_limited(self):
        status, headers, body = self.login(password="nope")
        self.assertEqual(status, 401)
        self.assertNotIn("Set-Cookie", headers)
        self.assertIn("Wrong username or password", body.decode("utf-8"))
        for _ in range(auth.LOGIN_MAX_FAILURES - 1):
            self.login(password="nope")
        status, _, body = self.login()  # even the right password waits
        self.assertEqual(status, 429)
        self.assertIn("Too many failed sign-ins", body.decode("utf-8"))
        # Behind a trusted proxy each forwarded client has its own budget.
        status, _, _ = self.login(headers={"X-Forwarded-For": "100.64.0.9"})
        self.assertEqual(status, 303)

    def test_sign_in_rejects_other_sites_and_unsafe_redirects(self):
        status, _, _ = self.login(headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        for next_path in ("//evil.example", "/x", "https://evil.example", "../x", "logout"):
            with self.subTest(next_path=next_path):
                status, headers, _ = self.login(next_path=next_path)
                self.assertEqual(status, 303)
                self.assertEqual(headers["Location"], "/wisdom/")

    def test_proxy_forwarded_host_counts_as_same_origin(self):
        status, _, _ = self.login(headers={
            "Origin": "https://box.tail.ts.net", "X-Forwarded-Host": "box.tail.ts.net"})
        self.assertEqual(status, 303)

    def test_sign_out_clears_the_cookie(self):
        cookie = {"Cookie": self.session_cookie(), "Origin": f"http://{self.host}"}
        status, headers, _ = self.request("POST", "/wisdom/logout", headers=cookie)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/wisdom/login")
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        status, _, _ = self.request("POST", "/wisdom/logout",
                                    headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_extension_signs_in_with_json_and_uses_a_bearer_token(self):
        status, _, body = self.request(
            "POST", "/wisdom/api/login",
            json.dumps({"username": "reader", "password": "correct horse"}),
            {"Content-Type": "application/json", "Origin": "chrome-extension://abcdef"})
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertIn("expires_at", data)
        bearer = {"Authorization": f"Bearer {data['token']}"}
        status, _, _ = self.request("GET", "/wisdom/api/config", headers=bearer)
        self.assertEqual(status, 200)
        status, _, _ = self.request("GET", "/wisdom/api/config",
                                    headers={"Authorization": "Bearer nope"})
        self.assertEqual(status, 401)
        status, _, body = self.request(
            "POST", "/wisdom/api/login", json.dumps({"username": "reader", "password": "x"}),
            {"Content-Type": "application/json", "Origin": "chrome-extension://abcdef"})
        self.assertEqual(status, 401)

    def test_signing_out_ends_the_session_everywhere(self):
        cookie = self.session_cookie()
        self.assertEqual(self.request("GET", "/wisdom/api/config", headers={"Cookie": cookie})[0], 200)
        self.request("POST", "/wisdom/logout", headers={"Cookie": cookie, "Origin": f"http://{self.host}"})
        self.assertEqual(self.request("GET", "/wisdom/api/config", headers={"Cookie": cookie})[0], 401)

        token, _ = self.handler.auth.issue()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                   "Origin": "chrome-extension://abcdef"}
        self.assertEqual(self.request("POST", "/wisdom/api/logout", "{}", headers)[0], 200)
        self.assertEqual(self.request("POST", "/wisdom/api/logout", "{}", headers)[0], 401)

    def test_sign_in_bodies_are_small(self):
        status, _, _ = self.request("POST", "/wisdom/api/login", "[" + "{}," * 20_000 + "{}]",
                                    {"Content-Type": "application/json"})
        self.assertEqual(status, 413)

    def test_failed_sign_in_keeps_the_username(self):
        status, _, body = self.login(username='re"ader', password="wrong")
        self.assertEqual(status, 401)
        self.assertNotIn('re"ader', body.decode("utf-8"))
        self.assertIn("re&quot;ader", body.decode("utf-8"))

    def test_extension_download_points_at_the_prefixed_server(self):
        cookie = {"Cookie": self.session_cookie()}
        status, _, body = self.request("GET", "/wisdom/extension", headers=cookie)
        self.assertIn(f"http://{self.host}/wisdom", body.decode("utf-8"))
        status, _, archive = self.request("GET", "/wisdom/extension/download", headers=cookie)
        self.assertEqual(status, 200)
        expected = f"http://{self.host}/wisdom"
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            background = bundle.read("wisdom-extractor-chrome/background.js").decode("utf-8")
            options = bundle.read("wisdom-extractor-chrome/options.js").decode("utf-8")
            manifest = json.loads(bundle.read("wisdom-extractor-chrome/manifest.json"))
        self.assertIn(f'const SERVER_ORIGIN = "{expected}";', background)
        self.assertIn(f'const FALLBACK_ORIGIN = "{expected}";', options)
        # Host permissions are origins; the path prefix is not part of them.
        self.assertIn(f"http://{self.host}/*", manifest["host_permissions"])

        requested = "https://box.tail.ts.net/wisdom/"
        status, _, archive = self.request(
            "GET", "/wisdom/extension/download?origin=" + quote(requested, safe=""),
            headers={**cookie, "Sec-Fetch-Site": "same-origin"})
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            background = bundle.read("wisdom-extractor-chrome/background.js").decode("utf-8")
            manifest = json.loads(bundle.read("wisdom-extractor-chrome/manifest.json"))
        self.assertIn('const SERVER_ORIGIN = "https://box.tail.ts.net/wisdom";', background)
        self.assertIn("https://box.tail.ts.net/*", manifest["host_permissions"])


if __name__ == "__main__":
    unittest.main()
