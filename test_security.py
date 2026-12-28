"""Local session regression tests for the CuboAI workshop."""

import json
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import patch

import server


class SessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enter_patch("DB", Path(tmp.name) / "test.sqlite3")
        self.enter_patch("SESSIONS", {})

        # SQLite's context manager commits but doesn't close the file on Windows.
        connect = server.db

        @contextmanager
        def test_db():
            with closing(connect()) as conn, conn:
                yield conn

        self.enter_patch("db", test_db)
        server.reset_demo()
        self.httpd = HTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(self.httpd.server_close)
        thread = threading.Thread(target=self.httpd.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.httpd.shutdown)

    def enter_patch(self, name, value):
        change = patch.object(server, name, value)
        change.start()
        self.addCleanup(change.stop)

    def request(self, method, path, *, data=None, cookie=None):
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data)
        with closing(HTTPConnection(*self.httpd.server_address, timeout=5)) as client:
            client.request(method, path, body, headers)
            with client.getresponse() as response:
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                return response.status, json.load(response), response.getheader("Set-Cookie")

    def login(self, username):
        status, user, header = self.request(
            "POST", "/api/login", data={"username": username, "password": username + "123"}
        )
        self.assertEqual(status, 200)
        self.assertNotIn("password_hash", user)
        sid = SimpleCookie(header)["sid"]
        self.assertTrue(sid.value)
        self.assertTrue(sid["httponly"])
        self.assertEqual(sid["samesite"].lower(), "strict")
        self.assertEqual(sid["path"], "/")
        return user["id"], "sid=" + sid.value

    def test_failed_login_does_not_issue_a_session(self):
        status, body, header = self.request(
            "POST", "/api/login", data={"username": "alex", "password": "incorrect"}
        )
        self.assertEqual(status, 401)
        self.assertIn("error", body)
        self.assertIsNone(header)
        self.assertFalse(server.SESSIONS)

    def test_anonymous_grade_requests_are_denied_without_writing(self):
        def grades():
            with server.db() as conn:
                return conn.execute("SELECT id, score FROM grades ORDER BY id").fetchall()

        before = grades()
        grade = before[0]
        update = {"grade_id": grade["id"], "score": (grade["score"] + 1) % 101}
        for cookie in (None, "sid=unknown"):
            with self.subTest(cookie=cookie):
                status, body, _ = self.request("GET", "/api/grades", cookie=cookie)
                self.assertEqual(status, 401)
                self.assertIn("error", body)
                status, _, _ = self.request(
                    "POST", "/api/grades/update", data=update, cookie=cookie
                )
                self.assertEqual(status, 401)
                self.assertEqual(grades(), before)

    def test_logout_revokes_only_the_current_session(self):
        alex_id, alex = self.login("alex")
        sam_id, sam = self.login("sam")
        for user_id, cookie in ((alex_id, alex), (sam_id, sam)):
            status, rows, _ = self.request("GET", "/api/grades", cookie=cookie)
            self.assertEqual(status, 200)
            self.assertEqual({row["student_id"] for row in rows}, {user_id})

        status, _, header = self.request("POST", "/api/logout", cookie=alex)
        self.assertEqual(status, 200)
        self.assertEqual(SimpleCookie(header)["sid"]["max-age"], "0")
        # Send the old cookie again to check server-side invalidation.
        status, _, _ = self.request("GET", "/api/grades", cookie=alex)
        self.assertEqual(status, 401)
        status, rows, _ = self.request("GET", "/api/grades", cookie=sam)
        self.assertEqual(status, 200)
        self.assertEqual({row["student_id"] for row in rows}, {sam_id})
