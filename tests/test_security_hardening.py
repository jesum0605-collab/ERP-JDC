import os
import tempfile
import unittest
from datetime import timedelta

from werkzeug.security import generate_password_hash

from app import create_app
from app.db import execute, fetch_one


class SecurityHardeningTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "security_test.db")
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": self.db_path,
                "SECRET_KEY": "test-security-hardening-secret-key-0123456789",
            }
        )
        self.client = self.app.test_client()
        with self.app.app_context():
            user_id = execute(
                """
                INSERT INTO users (email, username, password_hash, full_name, must_change_password, is_active)
                VALUES (%s, %s, %s, %s, 0, 1) RETURNING id
                """,
                ("secadmin@jdc.local", "secadmin", generate_password_hash("ClaveSegura2026!"), "Admin Seguridad"),
            ).lastrowid
            role_id = fetch_one("SELECT id FROM roles WHERE name = 'admin'")["id"]
            execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (user_id, role_id))
            self.user_id = user_id

    def tearDown(self):
        self.temp_dir.cleanup()

    def _get_csrf(self):
        self.client.get("/login")
        with self.client.session_transaction() as sess:
            return sess["csrf_token"]

    def test_security_headers_and_https_hsts_behind_proxy(self):
        resp = self.client.get("/login")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(resp.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin")
        self.assertIn("camera=()", resp.headers.get("Permissions-Policy", ""))
        self.assertIsNone(resp.headers.get("Strict-Transport-Security"))

        https_resp = self.client.get("/login", headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(
            https_resp.headers.get("Strict-Transport-Security"),
            "max-age=31536000; includeSubDomains",
        )

    def test_session_lifetime_upload_limit_and_auth_audit_trail(self):
        self.assertEqual(self.app.config["PERMANENT_SESSION_LIFETIME"], timedelta(hours=8))
        self.assertEqual(self.app.config["MAX_CONTENT_LENGTH"], 25 * 1024 * 1024)

        csrf = self._get_csrf()
        bad = self.client.post(
            "/login",
            data={"csrf_token": csrf, "email": "secadmin", "password": "wrong-password"},
            headers={"CF-Connecting-IP": "203.0.113.42"},
        )
        self.assertEqual(bad.status_code, 200)

        csrf = self._get_csrf()
        ok = self.client.post(
            "/login",
            data={"csrf_token": csrf, "email": "secadmin", "password": "ClaveSegura2026!"},
            headers={"CF-Connecting-IP": "203.0.113.42"},
            follow_redirects=False,
        )
        self.assertEqual(ok.status_code, 302)

        admin_page = self.client.get("/admin")
        self.assertEqual(admin_page.status_code, 200)
        self.assertEqual(admin_page.headers.get("Cache-Control"), "no-store, max-age=0")

        with self.client.session_transaction() as sess:
            logout_csrf = sess["csrf_token"]
        self.client.post("/logout", data={"csrf_token": logout_csrf})

        with self.app.app_context():
            failed = fetch_one("SELECT * FROM audit_log WHERE action = 'login_failed' ORDER BY id DESC LIMIT 1")
            success = fetch_one("SELECT * FROM audit_log WHERE action = 'login_success' ORDER BY id DESC LIMIT 1")
            logout = fetch_one("SELECT * FROM audit_log WHERE action = 'logout' ORDER BY id DESC LIMIT 1")
            self.assertIsNotNone(failed)
            self.assertIsNotNone(success)
            self.assertIsNotNone(logout)
            self.assertIn("203.0.113.42", success["metadata_json"] or "")

    def test_untrusted_peer_cannot_spoof_cf_ip_or_forwarded_proto(self):
        untrusted_env = {"REMOTE_ADDR": "198.51.100.77"}
        resp = self.client.get(
            "/login",
            headers={"X-Forwarded-Proto": "https", "CF-Connecting-IP": "1.2.3.4"},
            environ_base=untrusted_env,
        )
        self.assertIsNone(resp.headers.get("Strict-Transport-Security"))

        csrf = self._get_csrf()
        self.client.post(
            "/login",
            data={"csrf_token": csrf, "email": "secadmin", "password": "wrong-password"},
            headers={"CF-Connecting-IP": "203.0.113.99"},
            environ_base=untrusted_env,
        )
        with self.app.app_context():
            failed = fetch_one("SELECT * FROM audit_log WHERE action = 'login_failed' ORDER BY id DESC LIMIT 1")
            self.assertIn("198.51.100.77", failed["metadata_json"] or "")
            self.assertNotIn("203.0.113.99", failed["metadata_json"] or "")

    def test_session_revoked_immediately_when_password_changes(self):
        csrf = self._get_csrf()
        ok = self.client.post(
            "/login",
            data={"csrf_token": csrf, "email": "secadmin", "password": "ClaveSegura2026!"},
            follow_redirects=False,
        )
        self.assertEqual(ok.status_code, 302)
        self.assertEqual(self.client.get("/admin").status_code, 200)

        # Simula restablecimiento de contraseña desde otro dispositivo/admin
        with self.app.app_context():
            execute(
                "UPDATE users SET password_hash = %s WHERE id = %s",
                (generate_password_hash("OtraClaveDistinta2027!"), self.user_id),
            )
            from app.db import get_db
            get_db().commit()

        after_reset = self.client.get("/admin", follow_redirects=False)
        self.assertEqual(after_reset.status_code, 302)
        self.assertIn("/login", after_reset.headers.get("Location", ""))

    def test_csv_formula_injection_neutralized_preserving_negative_numbers(self):
        from app.utils import csv_safe

        self.assertEqual(csv_safe("=CMD|' /C calc'!A0"), "'=CMD|' /C calc'!A0")
        self.assertEqual(csv_safe("+SUM(A1:A2)"), "'+SUM(A1:A2)")
        self.assertEqual(csv_safe("@IMPORTXML()"), "'@IMPORTXML()")
        self.assertEqual(csv_safe("-1+2"), "'-1+2")
        self.assertEqual(csv_safe("-1250.50"), "-1250.50")
        self.assertEqual(csv_safe(-450), -450)


if __name__ == "__main__":
    unittest.main()
