import json
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from app import create_application


class AccessTest(unittest.TestCase):
    admin_password = "test-administrator-password"
    operator_password = "test-operator-password"

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "draw.sqlite3"
        self.app = create_application(self.db, self.admin_password)

    def request(self, path, data=None, cookie="", csrf=True, **transport):
        payload = b"" if data is None else json.dumps(data).encode()
        environ = {
            "REQUEST_METHOD": "GET" if data is None else "POST",
            "PATH_INFO": path,
            "CONTENT_TYPE": "application/json",
            "CONTENT_LENGTH": str(len(payload)),
            "HTTP_COOKIE": cookie,
            "REMOTE_ADDR": "127.0.0.1",
            "wsgi.input": BytesIO(payload),
            **transport,
        }
        if csrf:
            environ["HTTP_X_KINGS_DRAW"] = "1"
        response = []
        body = b"".join(self.app(environ, lambda status, headers: response.extend((status, dict(headers)))))
        status, headers = response
        if headers["Content-Type"].startswith("application/json"):
            body = json.loads(body)
        return int(status[:3]), headers, body

    def sign_in(self, username, password):
        status, headers, _ = self.request("/api/login", {"username":username,"password":password})
        self.assertEqual(status, 200)
        value = headers["Set-Cookie"]
        for attribute in ("__Host-kings_session=", "Path=/", "Secure", "HttpOnly", "SameSite=Strict"):
            self.assertIn(attribute, value)
        return value.split(";", 1)[0]

    def test_login_and_operator_lifecycle(self):
        status, headers, _ = self.request("/admin")
        self.assertEqual((status,headers["Location"]), (303,"/login"))
        self.assertNotIn("WWW-Authenticate", headers)
        self.assertIn(b"<h1>Sign in</h1>", self.request("/login")[2])
        self.assertEqual(self.request("/api/state")[0], 401)
        self.assertEqual(self.request("/api/login", {"username":"admin","password":"wrong"})[0], 401)
        admin = self.sign_in("admin", self.admin_password)
        payload = {"action":"create","username":"stage.operator","password":self.operator_password}
        self.assertEqual(self.request("/api/users", payload, admin, csrf=False)[0], 403)
        status, _, body = self.request("/api/users", payload, admin)
        self.assertEqual((status, body), (200, {"users":[{"username":"stage.operator","enabled":1}]}))
        self.assertEqual(self.request("/api/users", payload, admin)[0], 409)
        self.app = create_application(self.db, self.admin_password)
        operator = self.sign_in("Stage.Operator", self.operator_password)
        self.assertIn(b"const accountRole = 'operator';", self.request("/admin", cookie=operator)[2])
        self.assertEqual(self.request("/api/state", cookie=operator)[0], 200)
        self.assertEqual(self.request("/api/users", cookie=operator)[0], 403)
        self.assertEqual(self.request("/api/reset", {"revision":0,"password":self.admin_password}, operator)[0], 403)
        disable = {"action":"disable","username":"stage.operator"}
        self.assertEqual(self.request("/api/users", disable, admin)[0], 200)
        self.assertEqual(self.request("/api/state", cookie=operator)[0], 401)
        self.assertEqual(self.request("/api/login", {"username":"stage.operator","password":self.operator_password})[0], 401)
        self.assertEqual(self.request("/api/logout", {}, admin)[0], 200)
        self.assertEqual(self.request("/api/state", cookie=admin)[0], 401)

    def test_public_dashboard_only_returns_award_details(self):
        admin = self.sign_in("admin", self.admin_password)
        updates = [
            ("staff", {"staff":[{"id":"PRIVATE-1","name":"Sample Winner","dept":"Test Dept","campus":"Test Campus"}]}),
            ("prizes", {"prizes":[{"id":"gift","name":"Sample Prize","qty":1}]}),
            ("shortlist", {}), ("prize", {}), ("winner", {}),
        ]
        for revision, (action, data) in enumerate(updates):
            status, _, body = self.request("/api/" + action, {"revision":revision,**data}, admin)
            self.assertEqual(status, 200, body)
        self.assertEqual(self.request("/winners")[0], 200)
        status, headers, board = self.request("/api/winners")
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Robots-Tag"], "noindex")
        self.assertEqual(board, {"winners":[{"name":"Sample Winner","prizeName":"Sample Prize"}],"prizes":[]})
        self.assertEqual(self.request("/api/winners",cookie=admin)[2], board)
        status, _, body = self.request("/api/reset", {"revision":5,"password":self.admin_password}, admin)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.request("/api/winners")[2], {"winners":[],"prizes":[]})

    def test_lan_http_sign_in_is_opt_in_and_scoped(self):
        host = "172.20.4.100:5173"
        transport = {"HTTP_HOST":host,"REMOTE_ADDR":"172.20.4.50","wsgi.url_scheme":"http"}
        marker = b'data-lan-http="enabled"'
        self.assertNotIn(marker, self.request("/login", **transport)[2])
        self.app = create_application(self.db, self.admin_password, lan_http_host=host)
        self.assertIn(marker, self.request("/login", **transport)[2])
        for changed in (
            {"HTTP_HOST":"draw.example.org"},
            {"REMOTE_ADDR":"203.0.113.1"},
            {"HTTP_X_FORWARDED_PROTO":"https"},
            {"wsgi.url_scheme":"https"},
        ):
            self.assertNotIn(marker, self.request("/login", **(transport | changed))[2])
        body = {"username":"admin","password":self.admin_password}
        status, headers, _ = self.request("/api/login", body, **transport)
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"]
        self.assertTrue(cookie.startswith("kings_lan_session="))
        self.assertNotIn("; Secure", cookie)
        self.assertIn("; HttpOnly; SameSite=Strict", cookie)
        session = cookie.split(";", 1)[0]
        self.assertEqual(self.request("/api/state", cookie=session, **transport)[0], 200)
        forged = session.replace("kings_lan_session=", "__Host-kings_session=", 1)
        self.assertEqual(self.request("/api/state", cookie=forged)[0], 401)
        self.assertEqual(self.request("/api/state", cookie=session, **(transport | {"REMOTE_ADDR":"203.0.113.1"}))[0], 401)
        secure = self.sign_in("admin", self.admin_password)
        self.assertEqual(self.request("/api/state", cookie=secure, **transport)[0], 401)
        self.assertEqual(self.request("/api/logout", {}, session, **transport)[0], 200)
        self.assertEqual(self.request("/api/state", cookie=session, **transport)[0], 401)


if __name__ == "__main__":
    unittest.main()
