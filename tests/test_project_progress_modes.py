import os
import re
import tempfile
import unittest
from datetime import date, timedelta

from werkzeug.security import generate_password_hash

from app import create_app
from app.db import execute, fetch_one


class ProjectProgressModesTestCase(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.app = create_app({"TESTING": True, "DATABASE": self.db_path, "SECRET_KEY": "test-secret"})
        self.client = self.app.test_client()
        self._seed_users()

    def tearDown(self):
        try:
            os.remove(self.db_path)
        except OSError:
            pass

    def _seed_users(self):
        self.user_ids = {}
        with self.app.app_context():
            for username, full_name, role_name in [
                ("admin_pm", "Admin Proyectos", "admin"),
                ("coord_pm", "Coordinador Proyectos", "coordinador_operativo"),
                ("gerente_pm", "Gerente Proyectos", "gerencia"),
            ]:
                uid = execute(
                    """
                    INSERT INTO users (email, username, full_name, password_hash, must_change_password, is_active)
                    VALUES (%s, %s, %s, %s, 0, 1) RETURNING id
                    """,
                    (f"{username}@jdc.local", username, full_name, generate_password_hash("ClaveSegura123!")),
                ).lastrowid
                role = fetch_one("SELECT id FROM roles WHERE name = %s", (role_name,))
                execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (uid, role["id"]))
                self.user_ids[username] = uid

    def _get_csrf(self, html):
        match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
        self.assertIsNotNone(match, "No se encontró csrf_token en el HTML")
        return match.group(1)

    def _login(self, username):
        with self.client.session_transaction() as sess:
            sess["user_id"] = self.user_ids[username]
            sess["csrf_token"] = "test-csrf-pm"

    def _create_project(self, code, name, progress_mode):
        page = self.client.get("/proyectos/nuevo")
        self.assertEqual(page.status_code, 200)
        token = self._get_csrf(page.get_data(as_text=True))
        resp = self.client.post(
            "/proyectos/nuevo",
            data={
                "csrf_token": token,
                "code": code,
                "name": name,
                "status": "active",
                "progress_mode": progress_mode,
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            row = fetch_one("SELECT id, progress_mode FROM projects WHERE code = %s", (code,))
            self.assertIsNotNone(row)
            self.assertEqual(row["progress_mode"], progress_mode)
            return row["id"]

    def test_quantity_mode_exclusive_and_updates(self):
        self._login("coord_pm")
        project_id = self._create_project("PRJ-QTY-01", "Paisajismo Norte", "quantity")

        detail = self.client.get(f"/proyectos/{project_id}")
        self.assertEqual(detail.status_code, 200)
        html = detail.get_data(as_text=True)
        self.assertIn("Cantidades ejecutadas", html)
        token = self._get_csrf(html)

        # Rechaza mezclar método 'time' en proyecto configurado por 'quantity'
        mix_resp = self.client.post(
            f"/proyectos/{project_id}/fases",
            data={
                "csrf_token": token,
                "name": "Fase mixta inválida",
                "progress_method": "time",
                "planned_start": "2026-01-01",
                "planned_end": "2026-01-10",
            },
            follow_redirects=True,
        )
        self.assertIn("No se pueden combinar ambos métodos", mix_resp.get_data(as_text=True))
        with self.app.app_context():
            phase_count = fetch_one("SELECT COUNT(*) AS c FROM project_phases WHERE project_id = %s", (project_id,))["c"]
            self.assertEqual(phase_count, 0)

        # Crea fase válida por cantidades: 125 / 500 = 25%
        ok_resp = self.client.post(
            f"/proyectos/{project_id}/fases",
            data={
                "csrf_token": token,
                "name": "Siembra de grama",
                "progress_method": "quantity",
                "unit": "m²",
                "planned_quantity": "500",
                "executed_quantity": "125",
            },
            follow_redirects=False,
        )
        self.assertEqual(ok_resp.status_code, 302)
        with self.app.app_context():
            phase = fetch_one("SELECT * FROM project_phases WHERE project_id = %s", (project_id,))
            self.assertIsNotNone(phase)
            self.assertEqual(phase["progress_method"], "quantity")
            self.assertAlmostEqual(float(phase["progress_percent"]), 25.0, places=2)
            phase_id = phase["id"]

        # Actualiza avance en línea a 400 / 500 = 80%
        upd_resp = self.client.post(
            f"/proyectos/{project_id}/fases/{phase_id}/avance",
            data={
                "csrf_token": token,
                "planned_quantity": "500",
                "executed_quantity": "400",
            },
            follow_redirects=False,
        )
        self.assertEqual(upd_resp.status_code, 302)
        with self.app.app_context():
            phase = fetch_one("SELECT * FROM project_phases WHERE id = %s", (phase_id,))
            self.assertAlmostEqual(float(phase["progress_percent"]), 80.0, places=2)

    def test_time_mode_exclusive_and_auto_elapsed(self):
        self._login("coord_pm")
        project_id = self._create_project("PRJ-TIME-01", "Mantenimiento Trimestral", "time")

        detail = self.client.get(f"/proyectos/{project_id}")
        self.assertEqual(detail.status_code, 200)
        html = detail.get_data(as_text=True)
        self.assertIn("Tiempo pactado", html)
        token = self._get_csrf(html)

        # Rechaza mezclar método 'quantity' en proyecto de 'time'
        mix_resp = self.client.post(
            f"/proyectos/{project_id}/fases",
            data={
                "csrf_token": token,
                "name": "Fase mixta inválida",
                "progress_method": "quantity",
                "planned_quantity": "100",
                "executed_quantity": "50",
            },
            follow_redirects=True,
        )
        self.assertIn("No se pueden combinar ambos métodos", mix_resp.get_data(as_text=True))

        # Crea fase por tiempo pactado: 10 días totales (inclusivo), 5 ejecutados = 50%
        start_d = date.today() - timedelta(days=2)
        end_d = start_d + timedelta(days=9)  # 10 días inclusivos
        ok_resp = self.client.post(
            f"/proyectos/{project_id}/fases",
            data={
                "csrf_token": token,
                "name": "Mantenimiento fase 1",
                "progress_method": "time",
                "planned_start": start_d.isoformat(),
                "planned_end": end_d.isoformat(),
                "executed_days": "5",
            },
            follow_redirects=False,
        )
        self.assertEqual(ok_resp.status_code, 302)
        with self.app.app_context():
            phase = fetch_one("SELECT * FROM project_phases WHERE project_id = %s", (project_id,))
            self.assertIsNotNone(phase)
            self.assertEqual(phase["progress_method"], "time")
            self.assertEqual(phase["unit"], "días")
            self.assertAlmostEqual(float(phase["progress_percent"]), 50.0, places=2)
            phase_id = phase["id"]

        # Actualiza dejando executed_days vacío -> calcula automáticamente días transcurridos (3 de 10 = 30%)
        auto_resp = self.client.post(
            f"/proyectos/{project_id}/fases/{phase_id}/avance",
            data={
                "csrf_token": token,
                "planned_start": start_d.isoformat(),
                "planned_end": end_d.isoformat(),
                "executed_days": "",
            },
            follow_redirects=False,
        )
        self.assertEqual(auto_resp.status_code, 302)
        with self.app.app_context():
            phase = fetch_one("SELECT * FROM project_phases WHERE id = %s", (phase_id,))
            self.assertAlmostEqual(float(phase["progress_percent"]), 30.0, places=2)

    def test_only_admin_can_change_progress_mode(self):
        self._login("coord_pm")
        project_id = self._create_project("PRJ-LOCK-01", "Obra Condominio", "quantity")

        detail = self.client.get(f"/proyectos/{project_id}")
        html = detail.get_data(as_text=True)
        token = self._get_csrf(html)
        self.assertNotIn("Cambiar método de avance (solo admin)", html)

        # Coordinador intenta cambiar modo por endpoint dedicado -> 403
        r1 = self.client.post(
            f"/proyectos/{project_id}/metodo-avance",
            data={"csrf_token": token, "progress_mode": "time"},
        )
        self.assertEqual(r1.status_code, 403)

        # Coordinador intenta cambiar modo por formulario de edición -> 403
        r2 = self.client.post(
            f"/proyectos/{project_id}/editar",
            data={
                "csrf_token": token,
                "code": "PRJ-LOCK-01",
                "name": "Obra Condominio",
                "status": "active",
                "progress_mode": "time",
            },
        )
        self.assertEqual(r2.status_code, 403)

        # Coordinador sí puede editar otros campos sin cambiar el modo
        r3 = self.client.post(
            f"/proyectos/{project_id}/editar",
            data={
                "csrf_token": token,
                "code": "PRJ-LOCK-01",
                "name": "Obra Condominio Actualizada",
                "status": "active",
            },
            follow_redirects=False,
        )
        self.assertEqual(r3.status_code, 302)

        # Gerencia también recibe 403 al intentar cambiar el modo
        self._login("gerente_pm")
        g_detail = self.client.get(f"/proyectos/{project_id}")
        g_token = self._get_csrf(g_detail.get_data(as_text=True))
        r4 = self.client.post(
            f"/proyectos/{project_id}/metodo-avance",
            data={"csrf_token": g_token, "progress_mode": "time"},
        )
        self.assertEqual(r4.status_code, 403)

        with self.app.app_context():
            rejected = fetch_one(
                "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'progress_mode_change_rejected' AND entity_id = %s",
                (project_id,),
            )["c"]
            self.assertGreaterEqual(rejected, 3)

        # Admin SÍ puede cambiar el modo
        self._login("admin_pm")
        a_detail = self.client.get(f"/proyectos/{project_id}")
        a_html = a_detail.get_data(as_text=True)
        self.assertIn("Cambiar método de avance (solo admin)", a_html)
        a_token = self._get_csrf(a_html)

        r5 = self.client.post(
            f"/proyectos/{project_id}/metodo-avance",
            data={"csrf_token": a_token, "progress_mode": "time"},
            follow_redirects=False,
        )
        self.assertEqual(r5.status_code, 302)
        with self.app.app_context():
            row = fetch_one("SELECT progress_mode FROM projects WHERE id = %s", (project_id,))
            self.assertEqual(row["progress_mode"], "time")
            changed = fetch_one(
                "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'change_progress_mode' AND entity_id = %s",
                (project_id,),
            )["c"]
            self.assertEqual(changed, 1)

    def test_client_project_contract_phase_hierarchy_and_history_preservation(self):
        self._login("coord_pm")

        # 1. Crear cliente en el maestro
        clients_page = self.client.get("/proyectos/clientes")
        self.assertEqual(clients_page.status_code, 200)
        token = self._get_csrf(clients_page.get_data(as_text=True))
        c_resp = self.client.post(
            "/proyectos/clientes",
            data={
                "csrf_token": token,
                "name": "Constructora Costa Verde S.A.S.",
                "tax_id": "900987654-1",
                "contact_name": "Ing. María López",
                "contact_phone": "3001234567",
            },
            follow_redirects=False,
        )
        self.assertEqual(c_resp.status_code, 302)
        with self.app.app_context():
            client_row = fetch_one("SELECT id, name FROM clients WHERE tax_id = '900987654-1'")
            self.assertIsNotNone(client_row)
            client_id = client_row["id"]

        # 2. Crear proyecto vinculado al cliente + contrato inicial
        p_resp = self.client.post(
            "/proyectos/nuevo",
            data={
                "csrf_token": token,
                "client_id": str(client_id),
                "code": "CCV-2026-01",
                "name": "Parque Central Costa Verde",
                "status": "active",
                "budget": "250000000",
                "progress_mode": "quantity",
                "initial_contract_number": "CTO-CCV-001",
                "initial_contract_name": "Contrato principal de obra verde",
                "initial_contract_type": "main",
            },
            follow_redirects=False,
        )
        self.assertEqual(p_resp.status_code, 302)
        with self.app.app_context():
            proj = fetch_one("SELECT id, client_id, client_name FROM projects WHERE code = 'CCV-2026-01'")
            self.assertEqual(proj["client_id"], client_id)
            self.assertEqual(proj["client_name"], "Constructora Costa Verde S.A.S.")
            project_id = proj["id"]
            main_cto = fetch_one(
                "SELECT id, contract_number, progress_mode FROM project_contracts WHERE project_id = %s",
                (project_id,),
            )
            self.assertEqual(main_cto["contract_number"], "CTO-CCV-001")
            self.assertEqual(main_cto["progress_mode"], "quantity")
            main_cto_id = main_cto["id"]

        # 3. Agregar un segundo contrato (Otrosí por tiempo pactado) bajo el mismo proyecto
        add_resp = self.client.post(
            f"/proyectos/{project_id}/contratos",
            data={
                "csrf_token": token,
                "contract_number": "OTROSI-01",
                "name": "Mantenimiento 30 días",
                "contract_type": "addendum",
                "progress_mode": "time",
                "contract_value": "45000000",
                "status": "active",
            },
            follow_redirects=False,
        )
        self.assertEqual(add_resp.status_code, 302)
        with self.app.app_context():
            add_cto = fetch_one(
                "SELECT id, progress_mode FROM project_contracts WHERE project_id = %s AND contract_number = 'OTROSI-01'",
                (project_id,),
            )
            self.assertIsNotNone(add_cto)
            self.assertEqual(add_cto["progress_mode"], "time")
            add_cto_id = add_cto["id"]

        # 4. Crear fase por cantidades en contrato principal y fase por tiempo en otrosí
        f1 = self.client.post(
            f"/proyectos/{project_id}/fases",
            data={
                "csrf_token": token,
                "contract_id": str(main_cto_id),
                "name": "Frente A - Arborización",
                "progress_method": "quantity",
                "unit": "und",
                "planned_quantity": "200",
                "executed_quantity": "100",
            },
            follow_redirects=False,
        )
        self.assertEqual(f1.status_code, 302)
        f2 = self.client.post(
            f"/proyectos/{project_id}/fases",
            data={
                "csrf_token": token,
                "contract_id": str(add_cto_id),
                "name": "Frente B - Mantenimiento pactado",
                "progress_method": "time",
                "planned_start": "2026-05-01",
                "planned_end": "2026-05-10",
                "executed_days": "4",
            },
            follow_redirects=False,
        )
        self.assertEqual(f2.status_code, 302)

        with self.app.app_context():
            ph1 = fetch_one("SELECT contract_id, progress_percent FROM project_phases WHERE name = 'Frente A - Arborización'")
            ph2 = fetch_one("SELECT contract_id, progress_percent FROM project_phases WHERE name = 'Frente B - Mantenimiento pactado'")
            self.assertEqual(ph1["contract_id"], main_cto_id)
            self.assertAlmostEqual(float(ph1["progress_percent"]), 50.0, places=2)
            self.assertEqual(ph2["contract_id"], add_cto_id)
            self.assertAlmostEqual(float(ph2["progress_percent"]), 40.0, places=2)

        # 5. Solo admin puede cambiar método de avance de un contrato específico
        deny = self.client.post(
            f"/proyectos/{project_id}/contratos/{add_cto_id}/metodo-avance",
            data={"csrf_token": token, "progress_mode": "quantity"},
        )
        self.assertEqual(deny.status_code, 403)

        self._login("admin_pm")
        allow = self.client.post(
            f"/proyectos/{project_id}/contratos/{add_cto_id}/metodo-avance",
            data={"csrf_token": token, "progress_mode": "quantity"},
            follow_redirects=False,
        )
        self.assertEqual(allow.status_code, 302)
        with self.app.app_context():
            updated = fetch_one("SELECT progress_mode FROM project_contracts WHERE id = %s", (add_cto_id,))
            self.assertEqual(updated["progress_mode"], "quantity")

    def test_crew_links_directly_to_phase_inside_project(self):
        self._login("coord_pm")
        p1_id = self._create_project("PRJ-CREW-1", "Obra Frente 1", "quantity")
        p2_id = self._create_project("PRJ-CREW-2", "Obra Frente 2", "quantity")

        detail = self.client.get(f"/proyectos/{p1_id}")
        token = self._get_csrf(detail.get_data(as_text=True))

        # Crear frente en p1 y frente en p2
        self.client.post(
            f"/proyectos/{p1_id}/fases",
            data={"csrf_token": token, "name": "Frente Jardín Sur", "progress_method": "quantity", "unit": "m²", "planned_quantity": "100", "executed_quantity": "20"},
        )
        self.client.post(
            f"/proyectos/{p2_id}/fases",
            data={"csrf_token": token, "name": "Frente Parque Norte", "progress_method": "quantity", "unit": "m²", "planned_quantity": "100", "executed_quantity": "10"},
        )
        with self.app.app_context():
            ph1_id = fetch_one("SELECT id FROM project_phases WHERE project_id = %s", (p1_id,))["id"]
            ph2_id = fetch_one("SELECT id FROM project_phases WHERE project_id = %s", (p2_id,))["id"]

        # Rechaza si proyecto y frente no coinciden
        bad = self.client.post(
            "/rrhh/cuadrillas/nueva",
            data={"csrf_token": token, "name": "Cuadrilla Inválida", "project_id": str(p1_id), "project_phase_id": str(ph2_id), "status": "active"},
            follow_redirects=True,
        )
        self.assertIn("El frente seleccionado no pertenece al proyecto indicado", bad.get_data(as_text=True))

        # Crea cuadrilla vinculada al frente ph1 (sin pasar project_id -> lo deduce automáticamente)
        ok = self.client.post(
            "/rrhh/cuadrillas/nueva",
            data={"csrf_token": token, "name": "Cuadrilla Sur A", "project_phase_id": str(ph1_id), "status": "active"},
            follow_redirects=False,
        )
        self.assertEqual(ok.status_code, 302)
        with self.app.app_context():
            crew = fetch_one("SELECT id, project_id, project_phase_id FROM crews WHERE name = 'Cuadrilla Sur A'")
            self.assertIsNotNone(crew)
            self.assertEqual(crew["project_id"], p1_id)
            self.assertEqual(crew["project_phase_id"], ph1_id)
            crew_id = crew["id"]

        # Verificar que aparece en listado de cuadrillas y en el detalle del proyecto
        crews_html = self.client.get("/rrhh/cuadrillas").get_data(as_text=True)
        self.assertIn("Frente Jardín Sur", crews_html)
        proj_html = self.client.get(f"/proyectos/{p1_id}").get_data(as_text=True)
        self.assertIn("Cuadrilla Sur A", proj_html)

        # Mover la cuadrilla directamente desde el frente ph2 en p2
        move = self.client.post(
            f"/proyectos/{p2_id}/fases/{ph2_id}/vincular-cuadrilla",
            data={"csrf_token": token, "crew_id": str(crew_id)},
            follow_redirects=False,
        )
        self.assertEqual(move.status_code, 302)
        with self.app.app_context():
            crew_after = fetch_one("SELECT project_id, project_phase_id FROM crews WHERE id = %s", (crew_id,))
            self.assertEqual(crew_after["project_id"], p2_id)
            self.assertEqual(crew_after["project_phase_id"], ph2_id)


if __name__ == "__main__":
    unittest.main()
