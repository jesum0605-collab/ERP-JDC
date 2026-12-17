import os
import tempfile
import unittest
from datetime import date

from werkzeug.security import generate_password_hash

from app import create_app
from app.db import execute, fetch_one


class AttendanceModuleTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "attendance_test.db")
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": self.db_path,
                "SECRET_KEY": "test-attendance-secret-key-0123456789",
            }
        )
        with self.app.app_context():
            # Crear empleados: supervisor, 2 jardineros (1 en su cuadrilla, 1 fuera), coordinador, contabilidad
            self.sup_emp_id = self._create_employee("1001", "Omar", "Supervisor", "Supervisor de operaciones")
            self.worker_in_id = self._create_employee("2001", "Carlos", "Jardinero", "Jardinero")
            self.worker_out_id = self._create_employee("2002", "Pedro", "Externo", "Jardinero")
            self.coord_emp_id = self._create_employee("3001", "Laura", "Coordinadora", "Coordinador operativo")
            self.acc_emp_id = self._create_employee("4001", "Ana", "Contadora", "Contabilidad")

            # Cuadrilla asignada al supervisor con worker_in
            self.crew_id = execute(
                "INSERT INTO crews (name, supervisor_employee_id, status) VALUES (%s, %s, 'active') RETURNING id",
                ("Cuadrilla Norte", self.sup_emp_id),
            ).lastrowid
            execute(
                "INSERT INTO crew_members (crew_id, employee_id) VALUES (%s, %s)",
                (self.crew_id, self.worker_in_id),
            )

            # Usuarios con sus roles
            self.sup_user_id = self._create_user("1001", "Omar Supervisor", "supervisor_operaciones", self.sup_emp_id)
            self.worker_user_id = self._create_user("2001", "Carlos Jardinero", "jardinero", self.worker_in_id)
            self.coord_user_id = self._create_user("3001", "Laura Coordinadora", "coordinador_operativo", self.coord_emp_id)
            self.acc_user_id = self._create_user("4001", "Ana Contadora", "contabilidad", self.acc_emp_id)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _create_employee(self, doc, first, last, position):
        return execute(
            """
            INSERT INTO employees (identification_number, first_name, last_name, position, status, base_salary)
            VALUES (%s, %s, %s, %s, 'active', 1500000) RETURNING id
            """,
            (doc, first, last, position),
        ).lastrowid

    def _create_user(self, username, full_name, role_name, employee_id):
        uid = execute(
            """
            INSERT INTO users (email, username, password_hash, full_name, employee_id, must_change_password, is_active)
            VALUES (%s, %s, %s, %s, %s, 0, 1) RETURNING id
            """,
            (f"{username}@jdc.local", username, generate_password_hash("ClaveSegura2026!"), full_name, employee_id),
        ).lastrowid
        role_id = fetch_one("SELECT id FROM roles WHERE name = %s", (role_name,))["id"]
        execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (uid, role_id))
        return uid

    def _client_as(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = user_id
            sess["csrf_token"] = "test-csrf-token"
        return client

    def test_supervisor_marks_attendance_triggers_worker_warning_and_coordinator_alert(self):
        today_iso = date.today().isoformat()

        # 1. Supervisor ve solo su cuadrilla y marca inasistencia a worker_in (e intenta marcar a worker_out)
        sup_client = self._client_as(self.sup_user_id)
        page = sup_client.get("/asistencia/")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("Carlos Jardinero", html)
        self.assertNotIn("Pedro Externo", html)

        res = sup_client.post(
            "/asistencia/registrar",
            data={
                "csrf_token": "test-csrf-token",
                "attendance_date": today_iso,
                "employee_ids": [str(self.worker_in_id), str(self.worker_out_id)],
                f"status_{self.worker_in_id}": "absent",
                f"notes_{self.worker_in_id}": "No se presentó a frente de obra",
                f"crew_{self.worker_in_id}": str(self.crew_id),
                f"status_{self.worker_out_id}": "absent",
            },
            follow_redirects=True,
        )
        self.assertEqual(res.status_code, 200)

        with self.app.app_context():
            rec_in = fetch_one("SELECT * FROM attendance_records WHERE employee_id = %s", (self.worker_in_id,))
            rec_out = fetch_one("SELECT * FROM attendance_records WHERE employee_id = %s", (self.worker_out_id,))
            self.assertIsNotNone(rec_in)
            self.assertEqual(rec_in["status"], "absent")
            self.assertIsNone(rec_out)  # Supervisor no pudo marcar fuera de su cuadrilla

        # 2. Colaborador es redirigido a /asistencia/mi-asistencia, ve advertencia y tiene notificación
        worker_client = self._client_as(self.worker_user_id)
        redir = worker_client.get("/asistencia/", follow_redirects=False)
        self.assertEqual(redir.status_code, 302)
        self.assertIn("/asistencia/mi-asistencia", redir.headers["Location"])

        my_att = worker_client.get("/asistencia/mi-asistencia")
        self.assertEqual(my_att.status_code, 200)
        my_html = my_att.get_data(as_text=True)
        self.assertIn("Advertencia de asistencia", my_html)
        self.assertIn("No se presentó a frente de obra", my_html)

        worker_home = worker_client.get("/mi-operacion")
        self.assertEqual(worker_home.status_code, 200)
        self.assertIn("Advertencia de asistencia", worker_home.get_data(as_text=True))

        worker_notifs = worker_client.get("/notificaciones")
        self.assertIn("Advertencia: inasistencia registrada", worker_notifs.get_data(as_text=True))

        # 3. Coordinador operativo ve el panel de alertas y recibe la notificación de inasistencia
        coord_client = self._client_as(self.coord_user_id)
        coord_page = coord_client.get(f"/asistencia/?fecha={today_iso}")
        self.assertEqual(coord_page.status_code, 200)
        coord_html = coord_page.get_data(as_text=True)
        self.assertIn("Alertas de asistencia y novedades", coord_html)
        self.assertIn("inasistencia(s) sin justificar", coord_html)
        self.assertIn("Pedro Externo", coord_html)  # Coordinador sí ve a todos

        coord_notifs = coord_client.get("/notificaciones")
        self.assertIn("Inasistencia sin justificar: Carlos Jardinero", coord_notifs.get_data(as_text=True))

    def test_accounting_is_readonly_and_can_export_csv(self):
        acc_client = self._client_as(self.acc_user_id)
        page = acc_client.get("/asistencia/")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("Guardar asistencia", page.get_data(as_text=True))

        post_res = acc_client.post(
            "/asistencia/registrar",
            data={"csrf_token": "test-csrf-token", "attendance_date": date.today().isoformat()},
        )
        self.assertEqual(post_res.status_code, 403)

        csv_res = acc_client.get("/asistencia/exportar.csv")
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("Colaborador", csv_res.get_data(as_text=True))

    def test_schedules_tolerance_rule_permission_matrix_and_auto_late(self):
        with self.app.app_context():
            proj_id = execute(
                "INSERT INTO projects (code, name, status) VALUES ('PRJ-7AM', 'Obra 7 AM', 'active') RETURNING id"
            ).lastrowid
            execute("UPDATE crews SET project_id = %s WHERE id = %s", (proj_id, self.crew_id))
            rrhh_emp_id = self._create_employee("5001", "Rosa", "RRHH", "RRHH")
            rrhh_user_id = self._create_user("5001", "Rosa RRHH", "rrhh", rrhh_emp_id)

        coord_client = self._client_as(self.coord_user_id)
        rrhh_client = self._client_as(rrhh_user_id)

        # 1. Crear horario 07:00 sin margen manual -> aplica 20 min automáticamente
        coord_client.post(
            "/asistencia/horarios",
            data={"csrf_token": "test-csrf-token", "name": "Turno 7AM", "project_id": str(proj_id), "entry_time": "07:00"},
        )
        # 2. Crear horario 07:30 sin margen manual -> aplica 10 min automáticamente
        coord_client.post(
            "/asistencia/horarios",
            data={"csrf_token": "test-csrf-token", "name": "Turno 7:30AM", "project_id": "", "entry_time": "07:30"},
        )
        with self.app.app_context():
            sch_7 = fetch_one("SELECT * FROM work_schedules WHERE name = 'Turno 7AM'")
            sch_730 = fetch_one("SELECT * FROM work_schedules WHERE name = 'Turno 7:30AM'")
            self.assertEqual(sch_7["grace_minutes"], 20)
            self.assertEqual(sch_730["grace_minutes"], 10)
            perm = fetch_one("SELECT * FROM permissions WHERE code = 'attendance.manage_tolerance'")
            self.assertIsNotNone(perm)

        # 3. RRHH NO puede modificar el margen de tolerancia (403); Coordinador SÍ puede
        deny_res = rrhh_client.post(
            f"/asistencia/horarios/{sch_7['id']}/tolerancia",
            data={"csrf_token": "test-csrf-token", "grace_minutes": "30"},
        )
        self.assertEqual(deny_res.status_code, 403)

        ok_res = coord_client.post(
            f"/asistencia/horarios/{sch_7['id']}/tolerancia",
            data={"csrf_token": "test-csrf-token", "grace_minutes": "20"},
            follow_redirects=False,
        )
        self.assertEqual(ok_res.status_code, 302)

        # 4. Supervisor marca 'present' a las 07:25 (límite 07:20) -> se reclasifica automáticamente a 'late'
        today_iso = date.today().isoformat()
        sup_client = self._client_as(self.sup_user_id)
        sup_client.post(
            "/asistencia/registrar",
            data={
                "csrf_token": "test-csrf-token",
                "attendance_date": today_iso,
                "employee_ids": [str(self.worker_in_id)],
                f"status_{self.worker_in_id}": "present",
                f"time_{self.worker_in_id}": "07:25",
                f"crew_{self.worker_in_id}": str(self.crew_id),
                f"project_{self.worker_in_id}": str(proj_id),
            },
        )
        with self.app.app_context():
            rec = fetch_one("SELECT * FROM attendance_records WHERE employee_id = %s", (self.worker_in_id,))
            self.assertEqual(rec["status"], "late")
            self.assertIn("límite 07:20", rec["notes"])


if __name__ == "__main__":
    unittest.main()
