import tempfile
import unittest
from pathlib import Path

from werkzeug.security import generate_password_hash

from app import create_app
from app.db import execute, fetch_one


class PermissionsAndRejectionAuditTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = str(Path(self.temp_dir.name) / "test.db")
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": self.database,
                "SECRET_KEY": "test-secret-key",
                "TELEMETRY_API_KEY": "test-telemetry-key",
            }
        )
        self.client = self.app.test_client()
        with self.app.app_context():
            admin_role = fetch_one("SELECT id FROM roles WHERE name = 'admin'")
            rrhh_role = fetch_one("SELECT id FROM roles WHERE name = 'rrhh'")
            execute(
                "INSERT INTO users (email, password_hash, full_name) VALUES (%s, %s, %s)",
                ("admin@test.local", generate_password_hash("admin-password-123"), "Admin Test"),
            )
            admin_id = fetch_one("SELECT id FROM users WHERE email = 'admin@test.local'")["id"]
            execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (admin_id, admin_role["id"]))

            execute(
                "INSERT INTO users (email, password_hash, full_name) VALUES (%s, %s, %s)",
                ("rrhh@test.local", generate_password_hash("rrhh-password-123"), "RRHH Test"),
            )
            rrhh_id = fetch_one("SELECT id FROM users WHERE email = 'rrhh@test.local'")["id"]
            execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (rrhh_id, rrhh_role["id"]))

    def tearDown(self):
        self.temp_dir.cleanup()

    def csrf(self):
        self.client.get("/login", follow_redirects=True)
        with self.client.session_transaction() as session:
            return session["csrf_token"]

    def login_as(self, email, password):
        token = self.csrf()
        res = self.client.post("/login", data={"email": email, "password": password, "csrf_token": token})
        self.assertEqual(res.status_code, 302)

    def test_authorization_rejection_is_audited(self):
        self.login_as("rrhh@test.local", "rrhh-password-123")
        res = self.client.get("/admin/permisos")
        self.assertEqual(res.status_code, 403)
        with self.app.app_context():
            ev = fetch_one("SELECT * FROM audit_log WHERE action = 'authorization_denied' AND result = 'rejected'")
            self.assertIsNotNone(ev)

    def test_csrf_rejection_is_audited(self):
        self.login_as("admin@test.local", "admin-password-123")
        res = self.client.post("/contabilidad/cuentas/nueva", data={"code": "9999", "name": "Test"})
        self.assertEqual(res.status_code, 400)
        with self.app.app_context():
            ev = fetch_one("SELECT * FROM audit_log WHERE action = 'csrf_rejected' AND result = 'rejected'")
            self.assertIsNotNone(ev)

    def test_permissions_matrix_update_by_admin(self):
        self.login_as("admin@test.local", "admin-password-123")
        with self.app.app_context():
            rrhh_role = fetch_one("SELECT id FROM roles WHERE name = 'rrhh'")
            perm = fetch_one("SELECT id FROM permissions WHERE code = 'payroll.approve'")
        token = self.csrf()
        res = self.client.post(
            "/admin/permisos",
            data={"csrf_token": token, f"perm_{rrhh_role['id']}": str(perm["id"])},
        )
        self.assertEqual(res.status_code, 302)
        with self.app.app_context():
            row = fetch_one(
                "SELECT 1 FROM role_permissions WHERE role_id = %s AND permission_id = %s",
                (rrhh_role["id"], perm["id"]),
            )
            self.assertIsNotNone(row)

    def test_individual_user_permission_overrides_and_functions_matrix(self):
        from app.utils import has_permission
        from flask import g

        self.login_as("admin@test.local", "admin-password-123")
        with self.app.app_context():
            rrhh_user = fetch_one("SELECT id FROM users WHERE email = 'rrhh@test.local'")
            vac_perm = fetch_one("SELECT id FROM permissions WHERE code = 'hr.validate_vacations'")
            emp_id = execute(
                "INSERT INTO employees (identification_number, first_name, last_name, position, status, base_salary) VALUES ('99001', 'Elena', 'Campo', 'Jardinero', 'active', 1500000) RETURNING id"
            ).lastrowid

        token = self.csrf()

        # 1. Conceder permiso individual a rrhh@test.local (aunque su cargo no lo tiene)
        r_up = self.client.post(
            f"/admin/permisos/usuario/{rrhh_user['id']}",
            data={"csrf_token": token, f"uperm_{vac_perm['id']}": "allow"},
            follow_redirects=False,
        )
        self.assertEqual(r_up.status_code, 302)

        # Verificar que has_permission devuelve True para rrhh@test.local
        with self.app.test_request_context("/"):
            g.user = {"id": rrhh_user["id"]}
            g.user_roles = [{"name": "rrhh"}]
            self.assertTrue(has_permission("hr.validate_vacations"))

        # Ahora denegar individualmente un permiso que su rol sí tiene (payroll.calculate)
        with self.app.app_context():
            calc_perm = fetch_one("SELECT id FROM permissions WHERE code = 'payroll.calculate'")
        r_deny = self.client.post(
            f"/admin/permisos/usuario/{rrhh_user['id']}",
            data={"csrf_token": token, f"uperm_{calc_perm['id']}": "deny"},
            follow_redirects=False,
        )
        self.assertEqual(r_deny.status_code, 302)
        with self.app.test_request_context("/"):
            g.user = {"id": rrhh_user["id"]}
            g.user_roles = [{"name": "rrhh"}]
            self.assertFalse(has_permission("payroll.calculate"))

        # 2. Matriz de funciones: crear función, asignar a rol y asignar a colaborador específico
        r_fn = self.client.post(
            "/admin/funciones/nueva",
            data={"csrf_token": token, "area": "Operación", "name": "Control de vivero", "description": "Supervisar riego y propagación"},
            follow_redirects=False,
        )
        self.assertEqual(r_fn.status_code, 302)
        with self.app.app_context():
            fn_row = fetch_one("SELECT id FROM job_functions WHERE name = 'Control de vivero'")
            self.assertIsNotNone(fn_row)
            fn_id = fn_row["id"]

        r_emp_fn = self.client.post(
            f"/admin/funciones/colaborador/{emp_id}",
            data={"csrf_token": token, "function_ids": [str(fn_id)]},
            follow_redirects=False,
        )
        self.assertEqual(r_emp_fn.status_code, 302)
        with self.app.app_context():
            assigned = fetch_one("SELECT 1 FROM employee_functions WHERE employee_id = %s AND function_id = %s", (emp_id, fn_id))
            self.assertIsNotNone(assigned)

        fn_page = self.client.get(f"/admin/funciones?tab=individual&employee_id={emp_id}")
        self.assertEqual(fn_page.status_code, 200)
        self.assertIn("Control de vivero", fn_page.get_data(as_text=True))
