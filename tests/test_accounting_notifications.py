import tempfile
import unittest
from pathlib import Path

from werkzeug.security import generate_password_hash

from app import create_app
from app.db import execute, fetch_all, fetch_one


class AccountingAndNotificationsTestCase(unittest.TestCase):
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

    def test_payroll_accounting_entry_and_csv_export(self):
        self.login_admin()
        with self.app.app_context():
            emp_id = execute(
                "INSERT INTO employees (identification_number, first_name, last_name, status) VALUES (%s, %s, %s, 'active') RETURNING id",
                ("1001", "Laura", "Gómez"),
            ).lastrowid
            period_id = execute(
                "INSERT INTO payroll_periods (period_start, period_end, status) VALUES (%s, %s, 'calculated') RETURNING id",
                ("2026-11-01", "2026-11-15"),
            ).lastrowid
            execute(
                "INSERT INTO payroll_items (payroll_period_id, employee_id, gross_amount, deductions, net_amount) VALUES (%s, %s, %s, %s, %s)",
                (period_id, emp_id, 2000000, 160000, 1840000),
            )
            execute(
                "INSERT INTO social_security_contributions (period_start, period_end, employee_id, eps_amount, pension_amount, arl_amount, caja_amount) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                ("2026-11-01", "2026-11-15", emp_id, 80000, 80000, 10440, 80000),
            )

        token = self.csrf()
        res = self.client.post(f"/contabilidad/generar-nomina/{period_id}", data={"csrf_token": token})
        self.assertEqual(res.status_code, 302)

        with self.app.app_context():
            entry = fetch_one("SELECT * FROM accounting_entries WHERE source_module = 'payroll' AND source_id = %s", (period_id,))
            self.assertIsNotNone(entry)
            self.assertEqual(round(float(entry["total_debit"]), 2), round(float(entry["total_credit"]), 2))
            self.assertEqual(entry["status"], "draft")
            entry_id = entry["id"]

        token = self.csrf()
        post_res = self.client.post(f"/contabilidad/asientos/{entry_id}/contabilizar", data={"csrf_token": token})
        self.assertEqual(post_res.status_code, 302)

        csv_res = self.client.get(f"/contabilidad/asientos/{entry_id}/exportar.csv")
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("Comprobante,Fecha,Modulo", csv_res.get_data(as_text=True))
        with self.app.app_context():
            updated = fetch_one("SELECT status FROM accounting_entries WHERE id = %s", (entry_id,))
            self.assertEqual(updated["status"], "exported")

    def test_unbalanced_manual_entry_cannot_be_posted(self):
        self.login_admin()
        token = self.csrf()
        res = self.client.post(
            "/contabilidad/asientos/nuevo",
            data={
                "csrf_token": token,
                "entry_date": "2026-12-01",
                "description": "Asiento descuadrado",
                "account_code[]": ["510506", "250505"],
                "line_description[]": ["Débito", "Crédito"],
                "third_party_name[]": ["", ""],
                "third_party_id[]": ["", ""],
                "debit[]": ["100000", "0"],
                "credit[]": ["0", "80000"],
            },
        )
        self.assertEqual(res.status_code, 302)
        with self.app.app_context():
            entry = fetch_one("SELECT id, status FROM accounting_entries WHERE description = 'Asiento descuadrado'")
            self.assertIsNotNone(entry)
            entry_id = entry["id"]

        token = self.csrf()
        self.client.post(f"/contabilidad/asientos/{entry_id}/contabilizar", data={"csrf_token": token})
        with self.app.app_context():
            after = fetch_one("SELECT status FROM accounting_entries WHERE id = %s", (entry_id,))
            self.assertEqual(after["status"], "draft")

    def test_automatic_notifications_and_deduplication(self):
        self.login_admin()
        with self.app.app_context():
            execute(
                "INSERT INTO materials (sku, name, unit, minimum_stock, current_stock, unit_cost) VALUES (%s, %s, %s, %s, %s, %s)",
                ("MAT-01", "Abono orgánico", "kg", 20, 5, 12000),
            )
            execute(
                "INSERT INTO sst_incidents (incident_type, severity, occurred_at, description, status) VALUES (%s, %s, %s, %s, 'open')",
                ("accident", "critical", "2026-12-01T10:00:00", "Caída en obra"),
            )

        token = self.csrf()
        res1 = self.client.post("/notificaciones/evaluar", data={"csrf_token": token})
        self.assertEqual(res1.status_code, 302)
        with self.app.app_context():
            count_1 = fetch_all("SELECT id FROM notifications WHERE is_read = 0")
            self.assertGreaterEqual(len(count_1), 2)

        # Segunda evaluación no debe duplicar alertas activas
        token = self.csrf()
        self.client.post("/notificaciones/evaluar", data={"csrf_token": token})
        with self.app.app_context():
            count_2 = fetch_all("SELECT id FROM notifications WHERE is_read = 0")
            self.assertEqual(len(count_1), len(count_2))

        api_res = self.client.get("/api/notifications")
        self.assertEqual(api_res.status_code, 200)
        self.assertEqual(api_res.json["unread_count"], len(count_2))

        token = self.csrf()
        self.client.post("/notificaciones/leer-todas", data={"csrf_token": token})
        with self.app.app_context():
            remaining = fetch_one("SELECT COUNT(*) AS total FROM notifications WHERE is_read = 0")["total"]
            self.assertEqual(remaining, 0)

    def test_accounting_reports_csv_and_pdf(self):
        self.login_admin()
        with self.app.app_context():
            proj_id = execute(
                "INSERT INTO projects (code, name, status) VALUES ('PR-CONT', 'Obra Norte', 'active') RETURNING id"
            ).lastrowid
        token = self.csrf()
        self.client.post(
            "/contabilidad/asientos/nuevo",
            data={
                "csrf_token": token,
                "entry_date": "2026-12-01",
                "description": "Compra abono obra",
                "project_id": str(proj_id),
                "account_code[]": ["613505", "220505"],
                "line_description[]": ["Abono", "Proveedor"],
                "third_party_name[]": ["Vivero Caribe", "Vivero Caribe"],
                "third_party_id[]": ["900111222", "900111222"],
                "debit[]": ["500000", "0"],
                "credit[]": ["0", "500000"],
            },
        )
        rep = self.client.get(f"/contabilidad/reportes?project_id={proj_id}&tercero=Vivero")
        self.assertEqual(rep.status_code, 200)
        self.assertIn("Vivero Caribe", rep.get_data(as_text=True))

        csv_cc = self.client.get("/contabilidad/reportes/exportar.csv?tipo=centros_costo")
        self.assertEqual(csv_cc.status_code, 200)
        self.assertIn("PR-CONT", csv_cc.get_data(as_text=True))

        pdf_rep = self.client.get("/contabilidad/reportes/pdf")
        self.assertIn(pdf_rep.status_code, (200, 503))
        if pdf_rep.status_code == 200:
            self.assertTrue(pdf_rep.data.startswith(b"%PDF"))
