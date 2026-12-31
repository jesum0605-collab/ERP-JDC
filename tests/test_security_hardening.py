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
        from app.api import _csv_export_value
        from app.utils import csv_safe

        self.assertEqual(csv_safe("=CMD|' /C calc'!A0"), "'=CMD|' /C calc'!A0")
        self.assertEqual(csv_safe("+SUM(A1:A2)"), "'+SUM(A1:A2)")
        self.assertEqual(csv_safe("@IMPORTXML()"), "'@IMPORTXML()")
        self.assertEqual(csv_safe("-1+2"), "'-1+2")
        self.assertEqual(csv_safe("-1250.50"), "-1250.50")
        self.assertEqual(csv_safe("+123"), "'+123")
        self.assertEqual(csv_safe(-450), -450)
        self.assertEqual(_csv_export_value("  =1+1"), "'  =1+1")
        self.assertEqual(_csv_export_value("\t+2"), "'\t+2")
        self.assertEqual(_csv_export_value("-1250.50"), "-1250.50")
        self.assertEqual(_csv_export_value(None), "")

    def _create_user_with_role(self, username, role_name, password="ClaveSegura2026!"):
        with self.app.app_context():
            user_id = execute(
                """
                INSERT INTO users (email, username, password_hash, full_name, must_change_password, is_active)
                VALUES (%s, %s, %s, %s, 0, 1) RETURNING id
                """,
                (f"{username}@jdc.local", username, generate_password_hash(password), f"Usuario {username}"),
            ).lastrowid
            role_id = fetch_one("SELECT id FROM roles WHERE name = %s", (role_name,))["id"]
            execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (user_id, role_id))
            from app.db import get_db
            get_db().commit()
            return user_id

    def _login_as(self, username, password="ClaveSegura2026!"):
        client = self.app.test_client()
        client.get("/login")
        with client.session_transaction() as sess:
            csrf = sess["csrf_token"]
        resp = client.post(
            "/login",
            data={"csrf_token": csrf, "email": username, "password": password},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        return client

    def test_project_document_download_enforces_role_and_project_scope(self):
        from pathlib import Path
        from app.db import get_db

        stored_name = "test_sec_scope_doc.pdf"
        docs_dir = Path(self.app.instance_path) / "project_documents"
        docs_dir.mkdir(parents=True, exist_ok=True)
        doc_path = docs_dir / stored_name
        doc_path.write_bytes(b"%PDF-1.4\n%test-content\n")

        try:
            with self.app.app_context():
                project_a = execute(
                    "INSERT INTO projects (code, name, client_name, status) VALUES (%s, %s, %s, 'active') RETURNING id",
                    ("JDC-SEC-A", "Proyecto A", "Cliente A"),
                ).lastrowid
                project_b = execute(
                    "INSERT INTO projects (code, name, client_name, status) VALUES (%s, %s, %s, 'active') RETURNING id",
                    ("JDC-SEC-B", "Proyecto B", "Cliente B"),
                ).lastrowid
                doc_id = execute(
                    """
                    INSERT INTO project_documents
                        (project_id, category, title, original_name, stored_name, mime_type, file_size, uploaded_by)
                    VALUES (%s, 'factura', 'Factura confidencial', 'factura.pdf', %s, 'application/pdf', 22, %s)
                    RETURNING id
                    """,
                    (project_a, stored_name, self.user_id),
                ).lastrowid

                emp_sup_a = execute(
                    """
                    INSERT INTO employees (identification_number, first_name, last_name, position, status)
                    VALUES ('900001', 'Sup', 'ProyectoA', 'Supervisor', 'active') RETURNING id
                    """
                ).lastrowid
                emp_sup_b = execute(
                    """
                    INSERT INTO employees (identification_number, first_name, last_name, position, status)
                    VALUES ('900002', 'Sup', 'ProyectoB', 'Supervisor', 'active') RETURNING id
                    """
                ).lastrowid
                emp_cond_a = execute(
                    """
                    INSERT INTO employees (identification_number, first_name, last_name, position, status)
                    VALUES ('900003', 'Cond', 'ProyectoA', 'Conductor', 'active') RETURNING id
                    """
                ).lastrowid
                emp_cond_b = execute(
                    """
                    INSERT INTO employees (identification_number, first_name, last_name, position, status)
                    VALUES ('900004', 'Cond', 'ProyectoB', 'Conductor', 'active') RETURNING id
                    """
                ).lastrowid

                execute(
                    "INSERT INTO crews (name, project_id, supervisor_employee_id) VALUES ('Cuadrilla A', %s, %s)",
                    (project_a, emp_sup_a),
                )
                execute(
                    "INSERT INTO crews (name, project_id, supervisor_employee_id) VALUES ('Cuadrilla B', %s, %s)",
                    (project_b, emp_sup_b),
                )
                execute(
                    "INSERT INTO project_assignments (project_id, employee_id, role) VALUES (%s, %s, 'conductor')",
                    (project_a, emp_cond_a),
                )
                execute(
                    "INSERT INTO project_assignments (project_id, employee_id, role) VALUES (%s, %s, 'conductor')",
                    (project_b, emp_cond_b),
                )
                get_db().commit()

            self._create_user_with_role("900001", "supervisor_operaciones")
            self._create_user_with_role("900002", "supervisor_operaciones")
            self._create_user_with_role("900003", "conductor")
            self._create_user_with_role("900004", "conductor")
            self._create_user_with_role("900005", "jardinero")
            self._create_user_with_role("900006", "contabilidad")

            url = f"/proyectos/{project_a}/documentos/{doc_id}/descargar"

            # Jardinero no tiene acceso a documentación de proyecto
            resp_jar = self._login_as("900005").get(url)
            self.assertEqual(resp_jar.status_code, 403)

            # Supervisor de otro proyecto bloqueado (403) y auditado
            resp_sup_b = self._login_as("900002").get(url)
            self.assertEqual(resp_sup_b.status_code, 403)

            # Conductor de otro proyecto bloqueado (403)
            resp_cond_b = self._login_as("900004").get(url)
            self.assertEqual(resp_cond_b.status_code, 403)

            # Supervisor del mismo proyecto autorizado (200)
            resp_sup_a = self._login_as("900001").get(url)
            try:
                self.assertEqual(resp_sup_a.status_code, 200)
                self.assertIn(b"%PDF-1.4", resp_sup_a.data)
            finally:
                resp_sup_a.close()

            # Conductor asignado al mismo proyecto autorizado (200)
            resp_cond_a = self._login_as("900003").get(url)
            try:
                self.assertEqual(resp_cond_a.status_code, 200)
            finally:
                resp_cond_a.close()

            # Contabilidad tiene acceso global a documentación de proyecto (200)
            resp_cont = self._login_as("900006").get(url)
            try:
                self.assertEqual(resp_cont.status_code, 200)
            finally:
                resp_cont.close()

            with self.app.app_context():
                denied = fetch_one(
                    "SELECT * FROM audit_log WHERE action = 'authorization_denied' AND entity_type = 'project_documents' ORDER BY id DESC LIMIT 1"
                )
                self.assertIsNotNone(denied)
        finally:
            if doc_path.exists():
                doc_path.unlink()

    def test_attendance_csv_export_neutralizes_formulas(self):
        from datetime import date
        from app.db import get_db

        today = date.today().isoformat()
        with self.app.app_context():
            emp_id = execute(
                """
                INSERT INTO employees (identification_number, first_name, last_name, position, status)
                VALUES ('800001', 'Carlos', 'Formula', '  +SUM(1,2)', 'active') RETURNING id
                """
            ).lastrowid
            execute(
                """
                INSERT INTO attendance_records (attendance_date, employee_id, status, notes, recorded_by_user_id)
                VALUES (%s, %s, 'present', %s, %s)
                """,
                (today, emp_id, "=CMD|' /C calc'!A0", self.user_id),
            )
            get_db().commit()

        admin_client = self._login_as("secadmin")
        resp = admin_client.get(f"/asistencia/exportar.csv?desde={today}&hasta={today}")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("'=CMD|' /C calc'!A0", body)
        self.assertIn("'  +SUM(1,2)", body)
        self.assertNotIn(",=CMD|", body)


if __name__ == "__main__":
    unittest.main()
