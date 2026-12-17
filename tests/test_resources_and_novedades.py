import os
import tempfile
import unittest

from werkzeug.security import generate_password_hash

from app import create_app
from app.db import execute, fetch_one


class ResourcesAndNovedadesTestCase(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.app = create_app({"TESTING": True, "DATABASE": self.db_path, "SECRET_KEY": "test-res-nov-secret"})
        self.client = self.app.test_client()
        with self.app.app_context():
            self.coord_id = execute(
                "INSERT INTO users (email, username, full_name, password_hash, must_change_password, is_active) VALUES (%s, %s, %s, %s, 0, 1) RETURNING id",
                ("coord@jdc.local", "coord_res", "Coordinador Recursos", generate_password_hash("Clave123!")),
            ).lastrowid
            role = fetch_one("SELECT id FROM roles WHERE name = 'coordinador_operativo'")
            execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (self.coord_id, role["id"]))

            self.project_id = execute(
                "INSERT INTO projects (code, name, status) VALUES ('OBRA-RES-1', 'Obra Jardín Central', 'active') RETURNING id"
            ).lastrowid

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.coord_id
            sess["csrf_token"] = "csrf-res-test"

    def tearDown(self):
        try:
            os.remove(self.db_path)
        except OSError:
            pass

    def test_materials_crud_kardex_and_csv(self):
        # Crear material con categoría
        r_create = self.client.post(
            "/recursos/materiales/nuevo",
            data={
                "csrf_token": "csrf-res-test",
                "sku": "FERT-001",
                "name": "Abono Triple 15",
                "category": "fertilizantes",
                "unit": "bulto",
                "minimum_stock": "5",
                "current_stock": "20",
                "unit_cost": "95000",
                "supplier": "AgroCosta",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_create.status_code, 302)
        with self.app.app_context():
            mat = fetch_one("SELECT * FROM materials WHERE sku = 'FERT-001'")
            self.assertIsNotNone(mat)
            self.assertEqual(mat["category"], "fertilizantes")
            mat_id = mat["id"]

        # Editar material
        r_edit = self.client.post(
            f"/recursos/materiales/{mat_id}/editar",
            data={
                "csrf_token": "csrf-res-test",
                "sku": "FERT-001",
                "name": "Abono Triple 15 x 50kg",
                "category": "fertilizantes",
                "unit": "bulto",
                "minimum_stock": "6",
                "unit_cost": "100000",
                "supplier": "AgroCosta SAS",
                "status": "active",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_edit.status_code, 302)

        # Registrar salida a proyecto con remisión
        r_mv = self.client.post(
            f"/recursos/materiales/{mat_id}/movimiento",
            data={
                "csrf_token": "csrf-res-test",
                "movement_type": "out",
                "quantity": "15",
                "project_id": str(self.project_id),
                "reference": "REM-2026-88",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_mv.status_code, 302)
        with self.app.app_context():
            mat = fetch_one("SELECT current_stock FROM materials WHERE id = %s", (mat_id,))
            self.assertAlmostEqual(float(mat["current_stock"]), 5.0, places=2)

        # Verificar vista principal (KPIs + Kárdex) y CSV
        page = self.client.get("/recursos/materiales")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("REM-2026-88", html)
        self.assertIn("OBRA-RES-1", html)

        csv_resp = self.client.get("/recursos/materiales/exportar.csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("FERT-001", csv_resp.get_data(as_text=True))

    def test_equipment_crud_maintenance_lifecycle_and_csv(self):
        # Crear guadaña asignada a proyecto
        r_create = self.client.post(
            "/recursos/maquinaria/nueva",
            data={
                "csrf_token": "csrf-res-test",
                "asset_code": "GUA-01",
                "name": "Guadaña STIHL FS 280",
                "equipment_type": "Guadaña",
                "brand": "STIHL",
                "model": "FS 280",
                "status": "assigned",
                "project_id": str(self.project_id),
            },
            follow_redirects=False,
        )
        self.assertEqual(r_create.status_code, 302)
        with self.app.app_context():
            eq = fetch_one("SELECT * FROM equipment WHERE asset_code = 'GUA-01'")
            self.assertIsNotNone(eq)
            eq_id = eq["id"]

        # Programar mantenimiento -> pasa a 'maintenance'
        r_prog = self.client.post(
            f"/recursos/maquinaria/{eq_id}/mantenimiento",
            data={
                "csrf_token": "csrf-res-test",
                "maintenance_type": "preventive",
                "scheduled_date": "2026-12-20",
                "provider": "Taller STIHL",
                "cost": "120000",
                "description": "Cambio de bujía y filtro",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_prog.status_code, 302)
        with self.app.app_context():
            eq_m = fetch_one("SELECT status FROM equipment WHERE id = %s", (eq_id,))
            self.assertEqual(eq_m["status"], "maintenance")
            maint_id = fetch_one("SELECT id FROM equipment_maintenance WHERE equipment_id = %s", (eq_id,))["id"]

        # Cerrar mantenimiento -> vuelve automáticamente a 'assigned' (tiene proyecto)
        r_close = self.client.post(
            f"/recursos/maquinaria/mantenimiento/{maint_id}/completar",
            data={
                "csrf_token": "csrf-res-test",
                "completed_date": "2026-12-21",
                "cost": "135000",
                "next_service_date": "2027-03-21",
                "description": "Mantenimiento finalizado OK",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_close.status_code, 302)
        with self.app.app_context():
            eq_after = fetch_one("SELECT status, next_service_date FROM equipment WHERE id = %s", (eq_id,))
            self.assertEqual(eq_after["status"], "assigned")
            self.assertEqual(eq_after["next_service_date"], "2027-03-21")
            m_after = fetch_one("SELECT status, cost FROM equipment_maintenance WHERE id = %s", (maint_id,))
            self.assertEqual(m_after["status"], "completed")
            self.assertAlmostEqual(float(m_after["cost"]), 135000.0, places=2)

        csv_resp = self.client.get("/recursos/maquinaria/exportar.csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("GUA-01", csv_resp.get_data(as_text=True))

    def test_novedades_panel_workflow_filters_and_csv(self):
        # Reportar novedad
        r_new = self.client.post(
            "/sst/incidentes/nuevo",
            data={
                "csrf_token": "csrf-res-test",
                "report_type": "maintenance",
                "severity": "high",
                "project_id": str(self.project_id),
                "incident_type": "unsafe_condition",
                "description": "Guadaña GUA-01 presenta vibración excesiva en cabezal",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_new.status_code, 302)
        self.assertIn("/novedades", r_new.location)

        with self.app.app_context():
            inc = fetch_one("SELECT id, status FROM sst_incidents ORDER BY id DESC LIMIT 1")
            self.assertIsNotNone(inc)
            self.assertEqual(inc["status"], "open")
            inc_id = inc["id"]

        # Consultar panel con filtro
        panel = self.client.get("/novedades?severity=high&report_type=maintenance")
        self.assertEqual(panel.status_code, 200)
        self.assertIn("vibración excesiva", panel.get_data(as_text=True))

        # Gestionar y cerrar novedad con responsable y resolución
        r_mng = self.client.post(
            f"/novedades/{inc_id}/gestionar",
            data={
                "csrf_token": "csrf-res-test",
                "status": "closed",
                "assigned_to_user_id": str(self.coord_id),
                "resolution_notes": "Se reemplazó el cabezal y se probó en campo.",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_mng.status_code, 302)
        with self.app.app_context():
            closed = fetch_one("SELECT status, assigned_to_user_id, resolved_by_user_id, resolution_notes FROM sst_incidents WHERE id = %s", (inc_id,))
            self.assertEqual(closed["status"], "closed")
            self.assertEqual(closed["assigned_to_user_id"], self.coord_id)
            self.assertEqual(closed["resolved_by_user_id"], self.coord_id)
            self.assertIn("reemplazó el cabezal", closed["resolution_notes"])

        csv_resp = self.client.get("/novedades/exportar.csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("vibración excesiva", csv_resp.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
