import os
import tempfile
import unittest

from werkzeug.security import generate_password_hash

from app import create_app
from app.db import execute, fetch_one


class CutoffNoveltiesConsolidationTestCase(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.app = create_app({"TESTING": True, "DATABASE": self.db_path, "SECRET_KEY": "test-cutoff-secret"})
        self.client = self.app.test_client()
        with self.app.app_context():
            self.rrhh_id = execute(
                "INSERT INTO users (email, username, full_name, password_hash, must_change_password, is_active) VALUES (%s, %s, %s, %s, 0, 1) RETURNING id",
                ("rrhh@jdc.local", "rrhh_cut", "RRHH Corte", generate_password_hash("Clave123!")),
            ).lastrowid
            role = fetch_one("SELECT id FROM roles WHERE name = 'rrhh'")
            execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (self.rrhh_id, role["id"]))

            # Empleado 1: ingreso dentro del corte + inasistencia e incapacidad en asistencia
            self.emp1 = execute(
                """
                INSERT INTO employees (identification_number, first_name, last_name, position, hire_date, status, base_salary)
                VALUES ('101010', 'Juan', 'Pérez', 'Jardinero', '2026-12-03', 'active', 1500000) RETURNING id
                """
            ).lastrowid
            # Empleado 2: retiro/renuncia dentro del corte
            self.emp2 = execute(
                """
                INSERT INTO employees (identification_number, first_name, last_name, position, hire_date, contract_end_date, status, base_salary)
                VALUES ('202020', 'María', 'Gómez', 'Operaria', '2025-01-10', '2026-12-10', 'inactive', 1500000) RETURNING id
                """
            ).lastrowid

            # Asistencia dentro del corte 2026-12-01 -> 2026-12-15
            execute(
                "INSERT INTO attendance_records (employee_id, attendance_date, status, notes) VALUES (%s, '2026-12-05', 'absent', 'Falta sin aviso')",
                (self.emp1,),
            )
            execute(
                "INSERT INTO attendance_records (employee_id, attendance_date, status, notes) VALUES (%s, '2026-12-06', 'incapacity', 'Incapacidad EPS')",
                (self.emp1,),
            )

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.rrhh_id
            sess["csrf_token"] = "csrf-cut-test"

    def tearDown(self):
        try:
            os.remove(self.db_path)
        except OSError:
            pass

    def test_consolidation_merges_auto_and_manual_novelties_and_exports_csv(self):
        # Registrar horas extra, vacaciones y reembolso de días laborados manualmente
        for payload in [
            {"employee_id": str(self.emp1), "novelty_type": "horas_extra", "start_date": "2026-12-08", "quantity": "6", "unit": "horas", "amount": "72000", "notes": "Horas extra diurnas"},
            {"employee_id": str(self.emp1), "novelty_type": "reembolso_dias", "start_date": "2026-12-09", "quantity": "2", "unit": "días", "amount": "110000", "notes": "Reembolso domingo y festivo"},
            {"employee_id": str(self.emp2), "novelty_type": "vacaciones", "start_date": "2026-12-02", "end_date": "2026-12-04", "quantity": "3", "unit": "días", "amount": "0", "notes": "Vacaciones disfrutadas"},
        ]:
            resp = self.client.post(
                "/rrhh/novedades-corte",
                data={"csrf_token": "csrf-cut-test", "filter_start": "2026-12-01", "filter_end": "2026-12-15", **payload},
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 302)

        # Aprobar la primera novedad manual
        with self.app.app_context():
            first_id = fetch_one("SELECT id FROM hr_cutoff_novelties WHERE novelty_type = 'horas_extra'")["id"]
        st = self.client.post(
            f"/rrhh/novedades-corte/{first_id}/estado",
            data={"csrf_token": "csrf-cut-test", "status": "approved", "start_date": "2026-12-01", "end_date": "2026-12-15"},
            follow_redirects=False,
        )
        self.assertEqual(st.status_code, 302)

        # Consultar pantalla consolidada del corte
        page = self.client.get("/rrhh/novedades-corte?start_date=2026-12-01&end_date=2026-12-15")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("Juan Pérez", html)
        self.assertIn("María Gómez", html)
        self.assertIn("182,000", html)  # 72,000 + 110,000
        self.assertIn("Ingreso", html)
        self.assertIn("Renuncia", html)

        # Verificar exportación CSV
        csv_resp = self.client.get("/rrhh/novedades-corte/exportar.csv?start_date=2026-12-01&end_date=2026-12-15")
        self.assertEqual(csv_resp.status_code, 200)
        csv_text = csv_resp.get_data(as_text=True)
        self.assertIn("Juan Pérez", csv_text)
        self.assertIn("182000.0", csv_text)
        self.assertIn("María Gómez", csv_text)

        # Verificar reporte corporativo en PDF
        pdf_resp = self.client.get("/rrhh/novedades-corte/reporte.pdf?start_date=2026-12-01&end_date=2026-12-15")
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp.mimetype, "application/pdf")
        self.assertTrue(pdf_resp.data.startswith(b"%PDF"))
        self.assertGreater(len(pdf_resp.data), 1500)

    def test_sst_incapacity_validation_support_upload_resignation_offboarding_and_gender_label(self):
        from io import BytesIO

        with self.app.app_context():
            # Crear empleado hombre y mujer para asistente_administrativa + SST + Coordinador + trabajador
            asist_m_emp = execute(
                "INSERT INTO employees (identification_number, first_name, last_name, position, sex, status, base_salary) VALUES ('7001', 'Luis', 'Asistente', 'Asistente Administrativo', 'M', 'active', 1800000) RETURNING id"
            ).lastrowid
            asist_f_emp = execute(
                "INSERT INTO employees (identification_number, first_name, last_name, position, sex, status, base_salary) VALUES ('7002', 'Laura', 'Asistente', 'Asistente Administrativa', 'F', 'active', 1800000) RETURNING id"
            ).lastrowid
            worker_user_id = execute(
                "INSERT INTO users (email, username, full_name, password_hash, employee_id, must_change_password, is_active) VALUES ('emp1@jdc.local', '101010', 'Juan Pérez', %s, %s, 0, 1) RETURNING id",
                (generate_password_hash("Clave123!"), self.emp1),
            ).lastrowid
            crew_id = execute("INSERT INTO crews (name, status) VALUES ('Cuadrilla Test Retiro', 'active') RETURNING id").lastrowid
            execute("INSERT INTO crew_members (crew_id, employee_id) VALUES (%s, %s)", (crew_id, self.emp1))

            def mk_user(uname, full, role_name, emp_id=None):
                uid = execute(
                    "INSERT INTO users (email, username, full_name, password_hash, employee_id, must_change_password, is_active) VALUES (%s, %s, %s, %s, %s, 0, 1) RETURNING id",
                    (f"{uname}@jdc.local", uname, full, generate_password_hash("Clave123!"), emp_id),
                ).lastrowid
                rid = fetch_one("SELECT id FROM roles WHERE name = %s", (role_name,))["id"]
                execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (uid, rid))
                return uid

            asist_m_uid = mk_user("asist_m", "Luis Asistente", "asistente_administrativa", asist_m_emp)
            asist_f_uid = mk_user("asist_f", "Laura Asistente", "asistente_administrativa", asist_f_emp)
            sst_uid = mk_user("sst_val", "SST Validador", "sst")
            coord_uid = mk_user("coord_val", "Coord Validador", "coordinador_operativo")

            # Incapacidad pendiente en asistencia
            att_inc_id = execute(
                "INSERT INTO attendance_records (employee_id, attendance_date, status, validation_status, notes) VALUES (%s, '2026-12-11', 'incapacity', 'pending', 'Incapacidad 3 días') RETURNING id",
                (self.emp1,),
            ).lastrowid

            # Renuncia pendiente en hr_cutoff_novelties
            resign_id = execute(
                "INSERT INTO hr_cutoff_novelties (employee_id, novelty_type, start_date, quantity, unit, status, notes) VALUES (%s, 'renuncia', '2026-12-12', 1, 'registro', 'pending', 'Renuncia voluntaria') RETURNING id",
                (self.emp1,),
            ).lastrowid

        def switch(uid):
            with self.client.session_transaction() as sess:
                sess["user_id"] = uid
                sess["csrf_token"] = "csrf-cut-test"

        # 1. Etiqueta de rol dinámica según sexo: M -> Asistente Administrativo, F -> Asistente Administrativa
        switch(asist_m_uid)
        html_m = self.client.get("/sst").get_data(as_text=True)
        self.assertIn("Asistente Administrativo", html_m)
        self.assertNotIn("Asistente Administrativa", html_m)

        # Asistente Administrativo sube el soporte PDF de la incapacidad
        up = self.client.post(
            f"/asistencia/{att_inc_id}/soporte",
            data={"csrf_token": "csrf-cut-test", "support_file": (BytesIO(b"%PDF-1.4 soporte"), "incapacidad_eps.pdf")},
            content_type="multipart/form-data",
            follow_redirects=False,
        )
        self.assertEqual(up.status_code, 302)
        with self.app.app_context():
            rec = fetch_one("SELECT support_document_name, support_stored_name FROM attendance_records WHERE id = %s", (att_inc_id,))
            self.assertEqual(rec["support_document_name"], "incapacidad_eps.pdf")
            stored_file = rec["support_stored_name"]

        switch(asist_f_uid)
        html_f = self.client.get("/sst").get_data(as_text=True)
        self.assertIn("Asistente Administrativa", html_f)

        # 2. SST visualiza la incapacidad y el soporte en /sst, y la valida
        switch(sst_uid)
        sst_html = self.client.get("/sst").get_data(as_text=True)
        self.assertIn("Incapacidades por validar", sst_html)
        self.assertIn("Ver soporte", sst_html)
        dl = self.client.get(f"/rrhh/soportes/{stored_file}")
        self.assertEqual(dl.status_code, 200)
        dl.close()

        val = self.client.post(
            f"/asistencia/{att_inc_id}/validar",
            data={"csrf_token": "csrf-cut-test", "decision": "validated"},
            follow_redirects=False,
        )
        self.assertEqual(val.status_code, 302)
        with self.app.app_context():
            self.assertEqual(fetch_one("SELECT validation_status FROM attendance_records WHERE id = %s", (att_inc_id,))["validation_status"], "validated")

        # 3. RRHH NO puede aprobar renuncia (403); Coordinación SÍ la aprueba y dispara retiro automático
        switch(self.rrhh_id)
        deny = self.client.post(
            f"/rrhh/novedades-corte/{resign_id}/estado",
            data={"csrf_token": "csrf-cut-test", "status": "approved"},
        )
        self.assertEqual(deny.status_code, 403)

        # Coordinación intenta aprobar renuncia SIN carta -> bloqueado, sigue activo
        switch(coord_uid)
        no_res_doc = self.client.post(
            f"/rrhh/novedades-corte/{resign_id}/estado",
            data={"csrf_token": "csrf-cut-test", "status": "approved"},
            follow_redirects=True,
        )
        self.assertIn("carta de renuncia", no_res_doc.get_data(as_text=True))
        with self.app.app_context():
            self.assertNotEqual(fetch_one("SELECT status FROM employees WHERE id = %s", (self.emp1,))["status"], "inactive")

        # Subir carta de renuncia y validar -> retiro automático completo
        self.client.post(
            f"/rrhh/novedades-corte/{resign_id}/soporte",
            data={"csrf_token": "csrf-cut-test", "support_file": (BytesIO(b"%PDF-1.4 carta renuncia"), "carta_renuncia.pdf")},
            content_type="multipart/form-data",
            follow_redirects=False,
        )
        ok_res = self.client.post(
            f"/rrhh/novedades-corte/{resign_id}/estado",
            data={"csrf_token": "csrf-cut-test", "status": "approved"},
            follow_redirects=False,
        )
        self.assertEqual(ok_res.status_code, 302)
        with self.app.app_context():
            emp = fetch_one("SELECT status, contract_end_date FROM employees WHERE id = %s", (self.emp1,))
            self.assertEqual(emp["status"], "inactive")
            self.assertEqual(emp["contract_end_date"], "2026-12-12")
            self.assertEqual(fetch_one("SELECT COUNT(*) AS c FROM crew_members WHERE employee_id = %s", (self.emp1,))["c"], 0)
            self.assertEqual(fetch_one("SELECT is_active FROM users WHERE id = %s", (worker_user_id,))["is_active"], 0)

    def test_vacations_require_support_and_approval_updates_employee_status_and_incapacity_status(self):
        from io import BytesIO

        with self.app.app_context():
            # Crear empleado activo para vacaciones + reemplazo + usuarios de coordinación y SST
            vac_emp = execute(
                "INSERT INTO employees (identification_number, first_name, last_name, position, status, base_salary) VALUES ('8001', 'Carlos', 'Vacaciones', 'Jardinero', 'active', 1500000) RETURNING id"
            ).lastrowid
            repl_emp = execute(
                "INSERT INTO employees (identification_number, first_name, last_name, position, status, base_salary) VALUES ('8002', 'Diego', 'Reemplazo', 'Jardinero', 'active', 1500000) RETURNING id"
            ).lastrowid
            coord_uid = execute(
                "INSERT INTO users (email, username, full_name, password_hash, must_change_password, is_active) VALUES ('coord_v@jdc.local', 'coord_v', 'Coord Vac', %s, 0, 1) RETURNING id",
                (generate_password_hash("Clave123!"),),
            ).lastrowid
            coord_rid = fetch_one("SELECT id FROM roles WHERE name = 'coordinador_operativo'")["id"]
            execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (coord_uid, coord_rid))

            sst_uid = execute(
                "INSERT INTO users (email, username, full_name, password_hash, must_change_password, is_active) VALUES ('sst_v@jdc.local', 'sst_v', 'SST Inc', %s, 0, 1) RETURNING id",
                (generate_password_hash("Clave123!"),),
            ).lastrowid
            sst_rid = fetch_one("SELECT id FROM roles WHERE name = 'sst'")["id"]
            execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (sst_uid, sst_rid))

            # Verificar que los 3 permisos existen en la matriz de permisos
            perms = {
                r["code"]
                for r in fetch_one("SELECT 1") and []
            }
            for code in ("hr.validate_resignations", "hr.validate_vacations", "sst.validate_incapacities"):
                self.assertIsNotNone(fetch_one("SELECT id FROM permissions WHERE code = %s", (code,)))

        def switch(uid):
            with self.client.session_transaction() as sess:
                sess["user_id"] = uid
                sess["csrf_token"] = "csrf-cut-test"

        # 1. RRHH registra vacaciones con inicio/fin y reemplazo, SIN carta aún
        switch(self.rrhh_id)
        r_vac = self.client.post(
            "/rrhh/novedades-corte",
            data={
                "csrf_token": "csrf-cut-test",
                "employee_id": str(vac_emp),
                "novelty_type": "vacaciones",
                "start_date": "2026-12-10",
                "end_date": "2026-12-24",
                "requires_replacement": "1",
                "replacement_employee_id": str(repl_emp),
                "notes": "Vacaciones periodo 2026",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_vac.status_code, 302)
        with self.app.app_context():
            vac_row = fetch_one("SELECT id, quantity, requires_replacement, replacement_employee_id FROM hr_cutoff_novelties WHERE employee_id = %s AND novelty_type = 'vacaciones'", (vac_emp,))
            self.assertIsNotNone(vac_row)
            self.assertAlmostEqual(float(vac_row["quantity"]), 15.0, places=1)
            self.assertEqual(vac_row["requires_replacement"], 1)
            self.assertEqual(vac_row["replacement_employee_id"], repl_emp)
            vac_id = vac_row["id"]

        # Editar fechas de vacaciones antes de aprobar (10 al 20 = 11 días)
        r_ed = self.client.post(
            f"/rrhh/novedades-corte/{vac_id}/editar",
            data={
                "csrf_token": "csrf-cut-test",
                "start_date": "2026-12-10",
                "end_date": "2026-12-20",
                "requires_replacement": "1",
                "replacement_employee_id": str(repl_emp),
                "notes": "Fechas ajustadas",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_ed.status_code, 302)
        with self.app.app_context():
            ed_row = fetch_one("SELECT start_date, end_date, quantity FROM hr_cutoff_novelties WHERE id = %s", (vac_id,))
            self.assertEqual(ed_row["end_date"], "2026-12-20")
            self.assertAlmostEqual(float(ed_row["quantity"]), 11.0, places=1)

        # RRHH NO puede aprobar vacaciones (403)
        self.assertEqual(
            self.client.post(f"/rrhh/novedades-corte/{vac_id}/estado", data={"csrf_token": "csrf-cut-test", "status": "approved"}).status_code,
            403,
        )

        # Coordinación intenta aprobar SIN carta -> bloqueado con advertencia, estatus sigue 'active'
        switch(coord_uid)
        no_doc = self.client.post(
            f"/rrhh/novedades-corte/{vac_id}/estado",
            data={"csrf_token": "csrf-cut-test", "status": "approved"},
            follow_redirects=True,
        )
        self.assertIn("carta de vacaciones", no_doc.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(fetch_one("SELECT status FROM employees WHERE id = %s", (vac_emp,))["status"], "active")

        # Subir carta de vacaciones y aprobar -> estatus del colaborador cambia a 'vacation'
        up = self.client.post(
            f"/rrhh/novedades-corte/{vac_id}/soporte",
            data={"csrf_token": "csrf-cut-test", "support_file": (BytesIO(b"%PDF-1.4 carta vacaciones"), "carta_vacaciones.pdf")},
            content_type="multipart/form-data",
            follow_redirects=False,
        )
        self.assertEqual(up.status_code, 302)

        ok = self.client.post(
            f"/rrhh/novedades-corte/{vac_id}/estado",
            data={"csrf_token": "csrf-cut-test", "status": "approved"},
            follow_redirects=False,
        )
        self.assertEqual(ok.status_code, 302)
        with self.app.app_context():
            self.assertEqual(fetch_one("SELECT status FROM employees WHERE id = %s", (vac_emp,))["status"], "vacation")

        # 2. SST valida incapacidad: sin soporte se bloquea; con soporte actualiza estatus a 'incapacitated'
        switch(sst_uid)
        with self.app.app_context():
            inc_id = execute(
                "INSERT INTO hr_cutoff_novelties (employee_id, novelty_type, start_date, quantity, unit, status) VALUES (%s, 'incapacidad', '2026-12-11', 3, 'días', 'pending') RETURNING id",
                (repl_emp,),
            ).lastrowid
        no_inc_doc = self.client.post(
            f"/rrhh/novedades-corte/{inc_id}/estado",
            data={"csrf_token": "csrf-cut-test", "status": "approved"},
            follow_redirects=True,
        )
        self.assertIn("incapacidad médica", no_inc_doc.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(fetch_one("SELECT status FROM employees WHERE id = %s", (repl_emp,))["status"], "active")

        self.client.post(
            f"/rrhh/novedades-corte/{inc_id}/soporte",
            data={"csrf_token": "csrf-cut-test", "support_file": (BytesIO(b"%PDF-1.4 incapacidad"), "incapacidad.pdf")},
            content_type="multipart/form-data",
        )
        ok_inc = self.client.post(
            f"/rrhh/novedades-corte/{inc_id}/estado",
            data={"csrf_token": "csrf-cut-test", "status": "approved"},
            follow_redirects=False,
        )
        self.assertEqual(ok_inc.status_code, 302)
        with self.app.app_context():
            self.assertEqual(fetch_one("SELECT status FROM employees WHERE id = %s", (repl_emp,))["status"], "incapacitated")

        # 2b. Solicitud de cambio a Suspendido desde /rrhh/empleados exige soporte + validación
        switch(self.rrhh_id)
        no_sup_emp = self.client.post(
            f"/rrhh/empleados/{vac_emp}/estado",
            data={"csrf_token": "csrf-cut-test", "status": "suspended"},
            follow_redirects=True,
        )
        self.assertIn("documento soporte", no_sup_emp.get_data(as_text=True))
        # Ahora con notificación firmada adjunta -> crea solicitud pendiente, y al validar pasa a 'suspended'
        self.client.post(
            f"/rrhh/empleados/{vac_emp}/estado",
            data={
                "csrf_token": "csrf-cut-test",
                "status": "suspended",
                "start_date": "2026-12-21",
                "end_date": "2026-12-23",
                "notes": "Suspensión 3 días acta descargos",
                "support_file": (BytesIO(b"%PDF-1.4 suspension"), "JDC-GH-SUS-001.pdf"),
            },
            content_type="multipart/form-data",
        )
        with self.app.app_context():
            sus_row = fetch_one("SELECT id FROM hr_cutoff_novelties WHERE employee_id=%s AND novelty_type='suspension' ORDER BY id DESC LIMIT 1", (vac_emp,))
            self.assertIsNotNone(sus_row)
            # Antes de validar, aún NO está 'suspended'
            self.assertNotEqual(fetch_one("SELECT status FROM employees WHERE id = %s", (vac_emp,))["status"], "suspended")
        self.client.post(
            f"/rrhh/novedades-corte/{sus_row['id']}/estado",
            data={"csrf_token": "csrf-cut-test", "status": "approved"},
        )
        with self.app.app_context():
            self.assertEqual(fetch_one("SELECT status FROM employees WHERE id = %s", (vac_emp,))["status"], "suspended")
            # Restaurar a 'vacation' para probar el punto 3 de auto-reintegro de vacaciones
            execute("UPDATE employees SET status='vacation' WHERE id=%s", (vac_emp,))

        # 3. Establecer fechas inline y reintegro automático al día siguiente del fin de vacaciones
        from datetime import date, timedelta
        today = date.today()
        yesterday = (today - timedelta(days=1)).isoformat()
        week_ago = (today - timedelta(days=7)).isoformat()
        switch(self.rrhh_id)

        # Fecha fin = hoy -> sigue 'vacation'
        r_today = self.client.post(
            f"/rrhh/novedades-corte/vacaciones/{vac_emp}/fechas",
            data={"csrf_token": "csrf-cut-test", "start_date": week_ago, "end_date": today.isoformat()},
            follow_redirects=False,
        )
        self.assertEqual(r_today.status_code, 302)
        with self.app.app_context():
            self.assertEqual(fetch_one("SELECT status FROM employees WHERE id = %s", (vac_emp,))["status"], "vacation")

        # Fecha fin = ayer (hoy es el día después de terminar) -> reintegra automáticamente a 'active'
        r_past = self.client.post(
            f"/rrhh/novedades-corte/vacaciones/{vac_emp}/fechas",
            data={"csrf_token": "csrf-cut-test", "start_date": week_ago, "end_date": yesterday},
            follow_redirects=False,
        )
        self.assertEqual(r_past.status_code, 302)
        with self.app.app_context():
            self.assertEqual(fetch_one("SELECT status FROM employees WHERE id = %s", (vac_emp,))["status"], "active")


if __name__ == "__main__":
    unittest.main()
