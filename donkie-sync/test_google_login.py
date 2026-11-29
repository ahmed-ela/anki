import hashlib
import http.client
import json
import secrets
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import google_login as login
import server


class GoogleLoginTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(server, "ROOT", Path(folder)))
        self.enterContext(
            patch.object(
                login,
                "config",
                return_value={
                    "client_id": "donkie-test",
                    "redirect_uris": ["https://example.org/auth/google/callback"],
                },
            )
        )
        server.initialize()
        self.db = self.enterContext(closing(server.db_open()))
        self.verifier = secrets.token_urlsafe(32)
        self.client_state = secrets.token_urlsafe(32)

    def begin(self):
        url, cookie = login.begin(
            self.db,
            dict(
                challenge=login.challenge(self.verifier),
                callback=login.IOS_CALLBACK,
                state=self.client_state,
            ),
        )
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        return {
            "state": query["state"][0],
            "code": "from-google",
        }, f"{login.COOKIE}={cookie}"

    def grant(self, subject, email):
        query, cookie = self.begin()
        with patch.object(login, "google_identity", return_value=(subject, email)):
            callback = login.finish(self.db, query, cookie)
        returned = parse_qs(urlsplit(callback).query)
        self.assertEqual(returned["state"], [self.client_state])
        return returned["code"][0]

    def redeem(self, code, verifier=None):
        return login.exchange(
            self.db, dict(code=code, verifier=verifier or self.verifier), server.device
        )

    def test_existing_library_is_reserved_once_then_follows_google_subject(self):
        email = "reader@example.com"
        with self.db:
            self.db.execute("INSERT INTO libraries(id) VALUES('existing')")
            self.db.execute(
                "INSERT INTO reserved_accounts VALUES(?, 'existing')", (email,)
            )
        first = self.redeem(self.grant("original", email))
        other = self.redeem(self.grant("other", email))
        returning = self.redeem(self.grant("original", "updated@example.com"))
        self.assertEqual(first["library"], "existing")
        self.assertNotEqual(other["library"], first["library"])
        self.assertEqual(returning["library"], first["library"])
        self.assertNotEqual(returning["token"], first["token"])

    def test_only_initiating_browser_and_app_can_finish_a_login_once(self):
        query, cookie = self.begin()
        with self.assertRaises(login.LoginError):
            login.finish(self.db, query, "")
        with patch.object(
            login, "google_identity", return_value=("reader", "reader@example.com")
        ):
            url = login.finish(self.db, query, cookie)
        with self.assertRaises(login.LoginError):
            login.finish(self.db, query, cookie)
        code = parse_qs(urlsplit(url).query)["code"][0]
        with self.assertRaises(login.LoginError):
            self.redeem(code, secrets.token_urlsafe(32))
        self.redeem(code)
        with self.assertRaises(login.LoginError):
            self.redeem(code)

    def test_expired_grant_and_nonlocal_mac_callback_are_rejected(self):
        code = self.grant("reader", "reader@example.com")
        with self.db:
            self.db.execute("UPDATE grants SET expires=0")
        with self.assertRaises(login.LoginError):
            self.redeem(code)
        self.assertTrue(
            login.callback_allowed("http://127.0.0.1:49152/donkie/callback")
        )
        self.assertFalse(login.callback_allowed("https://example.com/donkie/callback"))

    def api(self, method, path, token="", body=None, headers=None):
        if not hasattr(self, "httpd"):
            self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.API)
            thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(self.httpd.server_close)
            self.addCleanup(self.httpd.shutdown)
        with closing(
            http.client.HTTPConnection("127.0.0.1", self.httpd.server_port)
        ) as conn:
            auth = {"Authorization": "Bearer " + token, **(headers or {})}
            conn.request(method, path, body, auth)
            response = conn.getresponse()
            return response.status, response.read()

    def test_google_account_requires_live_session_and_signout_is_device_scoped(self):
        first = self.redeem(self.grant("reader", "reader@example.com"))
        second = self.redeem(self.grant("reader", "reader@example.com"))
        with self.db:
            legacy = server.device(self.db, first["library"], True)
        for token in ("", legacy):
            self.assertEqual(self.api("GET", "/v1/catalog", token)[0], 401)
        self.assertEqual(
            self.api("POST", "/v1/auth/logout", first["token"], b"{}")[0], 200
        )
        self.assertEqual(self.api("GET", "/v1/catalog", first["token"])[0], 401)
        self.assertEqual(self.api("GET", "/v1/catalog", second["token"])[0], 200)
        with self.db:
            self.db.execute("UPDATE sessions SET expires=0")
        self.assertEqual(self.api("GET", "/v1/catalog", second["token"])[0], 401)

    def test_shared_content_is_private_and_a_stale_mac_keeps_the_newer_editable_copy(
        self,
    ):
        user = self.redeem(self.grant("reader", "reader@example.com"))
        other = self.redeem(self.grant("another", "another@example.com"))
        with self.db:
            mac = server.device(self.db, user["library"], True)
            self.db.execute(
                "INSERT INTO sessions VALUES(?,?,unixepoch()+3600)",
                (server.digest(mac), "reader"),
            )

        def publish(path, body, rendered="", desktop=""):
            return self.api(
                "PUT",
                "/v1/" + path,
                mac,
                body,
                {
                    "X-Package-SHA256": hashlib.sha256(body).hexdigest(),
                    "If-Match": rendered,
                    "X-Desktop-Base": desktop,
                },
            )[0]

        self.assertEqual(publish("package", b"rendered"), 200)
        rendered = hashlib.sha256(b"rendered").hexdigest()
        self.assertEqual(publish("desktop", b"original", rendered), 200)
        original = hashlib.sha256(b"original").hexdigest()
        self.assertEqual(publish("desktop", b"new edit", rendered, original), 200)
        self.assertEqual(publish("desktop", b"stale edit", rendered, original), 409)
        self.assertEqual(self.api("GET", "/v1/desktop", mac), (200, b"new edit"))
        self.assertEqual(
            self.api("GET", "/v1/package", user["token"]), (200, b"rendered")
        )
        status, catalog = self.api("GET", "/v1/catalog", other["token"])
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(catalog)["revision"])
        self.assertEqual(self.api("GET", "/v1/package", other["token"])[0], 404)
