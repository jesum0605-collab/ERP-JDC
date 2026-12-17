import tempfile
import unittest
from pathlib import Path

from werkzeug.security import generate_password_hash

from app import create_app
from app.db import execute, fetch_one


class RoleAccessMatrixTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "roles_test.db"
        self.app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "test-secret-roles-matrix-key-32bytes",
                "DATABASE": str(self.db_path),
                "DATABASE_URL": "",
                "WTF_CSRF_ENABLED": False,
            }
        )
        self.client = self.app.test_client()
        self._seed_fixture_data()

    def tearDown(self):
        self.tmpdir.cleanup()

    def _create_user_with_role(self, username, role_name, full_name=None, employee_id=None):
        user_id = execute(
            """
            INSERT INTO users (username, email, password_hash, full_name, employee_id, is_active)
            VALUES (%s, %s, %s, %s, %s, 1)
            RETURNING id
            """,
            (
                username,
                f"{username}@jardines.local",
                generate_password_hash("ClaveSegura123!"),
                full_name or f"Usuario {role_name}",
                employee_id,
            ),
        ).lastrowid
        role = fetch_one("SELECT id FROM roles WHERE name = %s", (role_name,))
        self.assertIsNotNone(role, f"El rol {role_name} debe existir")
        execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (user_id, role["id"]))
        return user_id

    def _seed_fixture_data(self):
        with self.app.app_context():
            self.sup_emp_id = execute(
                """
                INSERT INTO employees (identification_number, first_name, last_name, position, base_salary, eps, arl, pension_fund, blood_type, status)
                VALUES ('90001', 'Carlos', 'Supervisor', 'Supervisor Operativo', 2800000, 'Sura', 'Sura ARL', 'Porvenir', 'O+', 'active')
                RETURNING id
                """
            ).lastrowid
            self.worker1_emp_id = execute(
                """
                INSERT INTO employees (identification_number, first_name, last_name, position, base_salary, eps, arl, pension_fund, blood_type, emergency_contact_name, emergency_contact_phone, status)
                VALUES ('90002', 'Pedro', 'Jardinero', 'Jardinero', 1423500, 'Sanitas', 'Positiva', 'Colpensiones', 'A+', 'Maria Perez', '3001234567', 'active')
                RETURNING id
                """
            ).lastrowid
            self.worker2_emp_id = execute(
                """
                INSERT INTO employees (identification_number, first_name, last_name, position, base_salary, eps, arl, pension_fund, status)
                VALUES ('90003', 'Luis', 'Externo', 'Jardinero', 1500000, 'Nueva EPS', 'Sura ARL', 'Proteccion', 'active')
                RETURNING id
                """
            ).lastrowid
            self.driver_emp_id = execute(
                """
                INSERT INTO employees (identification_number, first_name, last_name, position, base_salary, status)
                VALUES ('90004', 'Jorge', 'Conductor', 'Conductor', 1800000, 'active')
                RETURNING id
                """
            ).lastrowid

            self.project_id = execute(
                """
                INSERT INTO projects (code, name, client_name, status, budget)
                VALUES ('PRJ-ROL-1', 'Parque Central', 'Alcaldía', 'active', 50000000)
                RETURNING id
                """
            ).lastrowid
            self.crew_id = execute(
                """
                INSERT INTO crews (name, supervisor_employee_id, project_id, status)
                VALUES ('Cuadrilla Norte', %s, %s, 'active')
                RETURNING id
                """,
                (self.sup_emp_id, self.project_id),
            ).lastrowid
            execute("INSERT INTO crew_members (crew_id, employee_id) VALUES (%s, %s)", (self.crew_id, self.worker1_emp_id))
            execute("INSERT INTO crew_members (crew_id, employee_id) VALUES (%s, %s)", (self.crew_id, self.driver_emp_id))

            self.period_id = execute(
                """
                INSERT INTO payroll_periods (period_start, period_end, status, approval_status)
                VALUES ('2026-11-01', '2026-11-15', 'calculated', 'reviewed')
                RETURNING id
                """
            ).lastrowid
            execute(
                """
                INSERT INTO payroll_items (payroll_period_id, employee_id, gross_amount, deductions, net_amount)
                VALUES (%s, %s, 750000, 60000, 690000)
                """,
                (self.period_id, self.worker1_emp_id),
            )

            self.users = {
                "admin": self._create_user_with_role("u_admin", "admin"),
                "gerencia": self._create_user_with_role("u_gerencia", "gerencia"),
                "rrhh": self._create_user_with_role("u_rrhh", "rrhh"),
                "contabilidad": self._create_user_with_role("u_contab", "contabilidad"),
                "asistente_administrativa": self._create_user_with_role("u_asist", "asistente_administrativa"),
                "coordinador_operativo": self._create_user_with_role("u_coord", "coordinador_operativo"),
                "supervisor_operaciones": self._create_user_with_role("90001", "supervisor_operaciones", employee_id=self.sup_emp_id),
                "sst": self._create_user_with_role("u_sst", "sst"),
                "supervisor_sst": self._create_user_with_role("u_supsst", "supervisor_sst"),
                "conductor": self._create_user_with_role("90004", "conductor", employee_id=self.driver_emp_id),
                "jardinero": self._create_user_with_role("90002", "jardinero", employee_id=self.worker1_emp_id),
            }

    def _login_as(self, role_key):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["user_id"] = self.users[role_key]

    def _csrf_post(self, url, data=None, **kwargs):
        with self.client.session_transaction() as sess:
            token = sess.get("csrf_token")
            if not token:
                token = "csrf-test-token"
                sess["csrf_token"] = token
        payload = dict(data or {})
        payload.setdefault("csrf_token", token)
        return self.client.post(url, data=payload, **kwargs)

    def test_gerencia_full_executive_visibility_and_payroll_approval(self):
        self._login_as("gerencia")
        res = self.client.get("/dashboard")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        for expected in ("/proyectos", "/recursos/materiales", "/sst", "/recursos/auditorias", "/rrhh/nomina", "/contabilidad", "/admin/auditoria"):
            self.assertIn(expected, html)
        self.assertEqual(self.client.get("/admin/auditoria").status_code, 200)

        approve_res = self._csrf_post(f"/rrhh/nomina/{self.period_id}/aprobar", {"notes": "Aprobado por Gerencia"})
        self.assertIn(approve_res.status_code, (302, 200))
        with self.app.app_context():
            period = fetch_one("SELECT approval_status FROM payroll_periods WHERE id=%s", (self.period_id,))
            self.assertEqual(period["approval_status"], "approved")

    def test_rrhh_separation_from_accounting_and_payroll_approval(self):
        self._login_as("rrhh")
        self.assertEqual(self.client.get("/rrhh/empleados").status_code, 200)
        self.assertEqual(self.client.get("/rrhh/nomina").status_code, 200)
        self.assertEqual(self.client.get("/documentos/certificado-laboral").status_code, 200)

        prof = self.client.get(f"/rrhh/empleados/{self.worker1_emp_id}")
        self.assertEqual(prof.status_code, 200)
        self.assertIn("Salario base", prof.get_data(as_text=True))

        self.assertEqual(self.client.get("/contabilidad").status_code, 403)
        self.assertEqual(self._csrf_post(f"/rrhh/nomina/{self.period_id}/aprobar").status_code, 403)
        self.assertEqual(self._csrf_post(f"/rrhh/empleados/{self.worker2_emp_id}/eliminar", {"confirm": "1"}).status_code, 403)

    def test_contabilidad_role_separation(self):
        self._login_as("contabilidad")
        self.assertEqual(self.client.get("/contabilidad").status_code, 200)
        self.assertEqual(self.client.get("/rrhh/nomina").status_code, 200)
        detail = self.client.get(f"/rrhh/nomina/{self.period_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertNotIn("Calcular nómina", detail.get_data(as_text=True))

        self.assertEqual(self.client.get("/rrhh/nomina/nueva").status_code, 403)
        self.assertEqual(self.client.get("/documentos/certificado-laboral").status_code, 403)
        self.assertEqual(self.client.get("/rrhh/empleados/nuevo").status_code, 403)

    def test_asistente_administrativa_support_without_accounting_or_closures(self):
        self._login_as("asistente_administrativa")
        self.assertEqual(self.client.get("/rrhh/empleados").status_code, 200)
        self.assertEqual(self.client.get("/documentos/certificado-laboral").status_code, 200)
        self.assertEqual(self.client.get("/proyectos").status_code, 200)
        self.assertEqual(self.client.get("/proyectos/nuevo").status_code, 403)
        self.assertEqual(self.client.get("/contabilidad").status_code, 403)
        self.assertEqual(self._csrf_post(f"/rrhh/nomina/{self.period_id}/cerrar").status_code, 403)
        self.assertEqual(self._csrf_post(f"/rrhh/empleados/{self.worker2_emp_id}/eliminar", {"confirm": "1"}).status_code, 403)

    def test_coordinador_operativo_cannot_see_salaries_or_payroll_or_accounting(self):
        self._login_as("coordinador_operativo")
        self.assertEqual(self.client.get("/proyectos").status_code, 200)
        self.assertEqual(self.client.get("/rrhh/cuadrillas").status_code, 200)
        self.assertEqual(self.client.get("/recursos/materiales").status_code, 200)
        self.assertEqual(self.client.get("/sst").status_code, 200)

        prof = self.client.get(f"/rrhh/empleados/{self.worker1_emp_id}")
        self.assertEqual(prof.status_code, 200)
        html = prof.get_data(as_text=True)
        self.assertNotIn("Salario base", html)
        self.assertNotIn("Volantes de pago", html)
        self.assertNotIn("1,423,500", html)

        ctx = self.client.get(f"/rrhh/api/empleados/{self.worker1_emp_id}/contexto").get_json()
        self.assertIsNone(ctx["base_salary"])

        self.assertEqual(self.client.get(f"/rrhh/empleados/{self.worker1_emp_id}/editar").status_code, 403)
        self.assertEqual(self.client.get("/rrhh/nomina").status_code, 403)
        self.assertEqual(self.client.get("/contabilidad").status_code, 403)
        self.assertEqual(self.client.get("/documentos").status_code, 403)

    def test_supervisor_operaciones_scoped_crews_and_9box(self):
        self._login_as("supervisor_operaciones")
        # Redirected away from global HR directory
        emp_res = self.client.get("/rrhh/empleados")
        self.assertEqual(emp_res.status_code, 302)

        eval_form = self.client.get("/rrhh/evaluaciones-9box/nueva")
        self.assertEqual(eval_form.status_code, 200)

        lookup_res = self.client.get("/api/lookups/employees").get_json()
        labels = [item["label"] for item in lookup_res["items"]]
        self.assertIn("Pedro Jardinero", labels)
        self.assertNotIn("Luis Externo", labels)

        # Attempting to submit 9-Box for an employee outside their crews returns 403
        post_data = {"employee_id": str(self.worker2_emp_id)}
        for i in range(1, 11):
            post_data[f"question_{i}"] = "2"
        self.assertEqual(self._csrf_post("/rrhh/evaluaciones-9box/nueva", post_data).status_code, 403)

    def test_sst_and_supervisor_sst_privacy_and_audits_access(self):
        for role_name in ("sst", "supervisor_sst"):
            self._login_as(role_name)
            self.assertEqual(self.client.get("/sst").status_code, 200)
            self.assertEqual(self.client.get("/recursos/auditorias").status_code, 200)

            prof = self.client.get(f"/rrhh/empleados/{self.worker1_emp_id}")
            self.assertEqual(prof.status_code, 200)
            html = prof.get_data(as_text=True)
            self.assertIn("Sanitas", html)
            self.assertIn("Positiva", html)
            self.assertIn("Maria Perez", html)
            self.assertNotIn("Salario base", html)
            self.assertNotIn("Volantes de pago", html)

            self.assertEqual(self.client.get(f"/rrhh/empleados/{self.worker1_emp_id}/editar").status_code, 403)
            self.assertEqual(self.client.get("/rrhh/nomina").status_code, 403)
            self.assertEqual(self.client.get("/contabilidad").status_code, 403)

    def test_conductor_focused_scope(self):
        self._login_as("conductor")
        self.assertEqual(self.client.get("/inicio-conductor").status_code, 200)
        self.assertEqual(self.client.get("/conductor").status_code, 200)
        self.assertEqual(self.client.get("/sst/incidentes/nuevo").status_code, 200)
        self.assertEqual(self.client.get("/recursos/materiales").status_code, 403)
        self.assertEqual(self.client.get("/rrhh/nomina").status_code, 403)

    def test_jardinero_strict_isolation_and_notifications(self):
        with self.app.app_context():
            from app.notifications import create_notification
            create_notification("system", "Alerta global administrativa", "Solo gestión", target_role=None)
            create_notification("projects", "Turno asignado jardinero", "Mensaje para campo", user_id=self.users["jardinero"])

        self._login_as("jardinero")
        self.assertEqual(self.client.get("/mi-operacion").status_code, 200)
        own_prof = self.client.get(f"/rrhh/empleados/{self.worker1_emp_id}")
        self.assertEqual(own_prof.status_code, 200)
        self.assertIn("Salario base", own_prof.get_data(as_text=True))

        self.assertEqual(self.client.get(f"/rrhh/empleados/{self.worker2_emp_id}").status_code, 403)
        self.assertEqual(self.client.get("/proyectos").status_code, 403)
        self.assertEqual(self.client.get("/sst").status_code, 403)

        notifs = self.client.get("/api/notifications").get_json()
        titles = [item["title"] for item in notifs["items"]]
        self.assertIn("Turno asignado jardinero", titles)
        self.assertNotIn("Alerta global administrativa", titles)


if __name__ == "__main__":
    unittest.main()
