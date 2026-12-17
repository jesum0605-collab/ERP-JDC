import tempfile
import unittest
from pathlib import Path

from werkzeug.security import generate_password_hash

from app import create_app
from app.db import execute, fetch_all, fetch_one


class PayrollApprovalAndAtomicityTestCase(unittest.TestCase):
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
            execute(
                "INSERT INTO users (email, password_hash, full_name) VALUES (%s, %s, %s)",
                ("admin@test.local", generate_password_hash("admin-password-123"), "Admin Test"),
            )
            admin_id = fetch_one("SELECT id FROM users WHERE email = 'admin@test.local'")["id"]
            execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (admin_id, admin_role["id"]))

    def tearDown(self):
        self.temp_dir.cleanup()

    def csrf(self):
        self.client.get("/login", follow_redirects=True)
        with self.client.session_transaction() as session:
            return session["csrf_token"]

    def login_admin(self):
        token = self.csrf()
        res = self.client.post(
            "/login",
            data={"email": "admin@test.local", "password": "admin-password-123", "csrf_token": token},
        )
        self.assertEqual(res.status_code, 302)

    def test_payroll_approval_signature_and_close_guard(self):
        self.login_admin()
        with self.app.app_context():
            emp_id = execute(
                "INSERT INTO employees (identification_number, first_name, last_name, status) VALUES ('9001', 'Ana', 'Pérez', 'active') RETURNING id"
            ).lastrowid
            period_id = execute(
                "INSERT INTO payroll_periods (period_start, period_end, status) VALUES ('2026-12-01', '2026-12-15', 'calculated') RETURNING id"
            ).lastrowid
            execute(
                "INSERT INTO payroll_items (payroll_period_id, employee_id, gross_amount, deductions, net_amount) VALUES (%s, %s, 1500000, 120000, 1380000)",
                (period_id, emp_id),
            )

        token = self.csrf()
        self.client.post(f"/rrhh/nomina/{period_id}/cerrar", data={"csrf_token": token})
        with self.app.app_context():
            p = fetch_one("SELECT status, approval_status FROM payroll_periods WHERE id = %s", (period_id,))
            self.assertEqual(p["status"], "calculated")
            self.assertEqual(p["approval_status"], "pending")

        token = self.csrf()
        self.client.post(f"/rrhh/nomina/{period_id}/revisar", data={"csrf_token": token, "notes": "OK RRHH"})
        token = self.csrf()
        self.client.post(f"/rrhh/nomina/{period_id}/aprobar", data={"csrf_token": token, "notes": "Firmado Gerencia"})
        with self.app.app_context():
            p = fetch_one("SELECT approval_status, approval_signature FROM payroll_periods WHERE id = %s", (period_id,))
            self.assertEqual(p["approval_status"], "approved")
            self.assertEqual(len(p["approval_signature"]), 64)
            approvals = fetch_all("SELECT * FROM payroll_approvals WHERE payroll_period_id = %s", (period_id,))
            self.assertEqual(len(approvals), 2)

        token = self.csrf()
        self.client.post(f"/rrhh/nomina/{period_id}/cerrar", data={"csrf_token": token})
        with self.app.app_context():
            p = fetch_one("SELECT status FROM payroll_periods WHERE id = %s", (period_id,))
            self.assertEqual(p["status"], "closed")

        pdf_res = self.client.get(f"/rrhh/nomina/{period_id}/acta-aprobacion.pdf")
        self.assertIn(pdf_res.status_code, (200, 503))
        if pdf_res.status_code == 200:
            self.assertTrue(pdf_res.data.startswith(b"%PDF"))

    def test_payroll_rejection_resets_approval_and_notifies(self):
        self.login_admin()
        with self.app.app_context():
            period_id = execute(
                "INSERT INTO payroll_periods (period_start, period_end, status) VALUES ('2026-12-16', '2026-12-31', 'calculated') RETURNING id"
            ).lastrowid
        token = self.csrf()
        self.client.post(
            f"/rrhh/nomina/{period_id}/rechazar",
            data={"csrf_token": token, "notes": "Falta soporte de horas extras"},
        )
        with self.app.app_context():
            p = fetch_one("SELECT approval_status FROM payroll_periods WHERE id = %s", (period_id,))
            self.assertEqual(p["approval_status"], "rejected")
            notif = fetch_one("SELECT title FROM notifications WHERE entity_type = 'payroll_periods' AND entity_id = %s", (period_id,))
            self.assertIsNotNone(notif)

    def test_payroll_calculate_when_pay_stub_missing(self):
        self.login_admin()
        with self.app.app_context():
            execute(
                "INSERT INTO employees (identification_number, first_name, last_name, status) VALUES ('9002', 'Carlos', 'Ruiz', 'active')"
            )
            execute(
                "INSERT INTO employees (identification_number, first_name, last_name, status) VALUES ('9003', 'María', 'Díaz', 'active')"
            )
            period_id = execute(
                "INSERT INTO payroll_periods (period_start, period_end, status) VALUES ('2026-11-16', '2026-11-30', 'draft') RETURNING id"
            ).lastrowid
        token = self.csrf()
        res = self.client.post(
            f"/rrhh/nomina/{period_id}/calcular",
            data={"csrf_token": token},
            follow_redirects=True,
        )
        self.assertEqual(res.status_code, 200)
        with self.app.app_context():
            items = fetch_all("SELECT * FROM payroll_items WHERE payroll_period_id = %s", (period_id,))
            self.assertEqual(len(items), 2)
