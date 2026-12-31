import io
import os
import tempfile
import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from app import create_app
from app.db import execute, fetch_one, get_db


class CommunicationsAndContactsTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "comm_test.db")
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": self.db_path,
                "SECRET_KEY": "test-comm-secret-key-0123456789abcdef",
            }
        )
        with self.app.app_context():
            self.admin_id = self._insert_user("cadmin", "admin")
            self.jar_id = self._insert_user("cjar", "jardinero")
            self.emp_1 = execute(
                """
                INSERT INTO employees (identification_number, first_name, last_name, position, status)
                VALUES ('101010', 'Carlos', 'Mendez', 'Jardinero', 'active') RETURNING id
                """
            ).lastrowid
            self.emp_2 = execute(
                """
                INSERT INTO employees (identification_number, first_name, last_name, position, status)
                VALUES ('202020', 'Maria', 'Lopez', 'Supervisor de Operaciones', 'active') RETURNING id
                """
            ).lastrowid
            self.prj_id = execute(
                "INSERT INTO projects (code, name, client_name, status) VALUES ('JDC-COM-1', 'Bocagrande', 'Cliente X', 'active') RETURNING id"
            ).lastrowid
            self.crew_id = execute(
                "INSERT INTO crews (name, project_id, supervisor_employee_id) VALUES ('Cuadrilla Beta', %s, %s) RETURNING id",
                (self.prj_id, self.emp_2),
            ).lastrowid
            execute("INSERT INTO crew_members (crew_id, employee_id) VALUES (%s, %s)", (self.crew_id, self.emp_1))
            get_db().commit()

    def tearDown(self):
        self.temp_dir.cleanup()

    def _insert_user(self, username, role_name, password="ClaveSegura2026!"):
        uid = execute(
            """
            INSERT INTO users (email, username, password_hash, full_name, must_change_password, is_active)
            VALUES (%s, %s, %s, %s, 0, 1) RETURNING id
            """,
            (f"{username}@jdc.local", username, generate_password_hash(password), f"Usuario {username}"),
        ).lastrowid
        rid = fetch_one("SELECT id FROM roles WHERE name = %s", (role_name,))["id"]
        execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (uid, rid))
        return uid

    def _login(self, username, password="ClaveSegura2026!"):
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
        client.get("/", follow_redirects=True)
        with client.session_transaction() as sess:
            token = sess["csrf_token"]
        return client, token

    def test_bulk_employee_contacts_save_import_and_csv(self):
        client, csrf = self._login("cadmin")

        # 1. Descargar plantilla CSV
        csv_resp = client.get("/rrhh/empleados/contactos.csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("101010", csv_resp.get_data(as_text=True))

        # 2. Edición directa en tabla
        r_tbl = client.post(
            "/rrhh/empleados/contactos",
            data={
                "csrf_token": csrf,
                "mode": "table",
                f"email_{self.emp_1}": "carlos@jdc.local",
                f"phone_{self.emp_1}": "300 555-1234",
            },
            follow_redirects=True,
        )
        self.assertEqual(r_tbl.status_code, 200)
        with self.app.app_context():
            e1 = fetch_one("SELECT email, phone FROM employees WHERE id = %s", (self.emp_1,))
            self.assertEqual(e1["email"], "carlos@jdc.local")
            self.assertEqual(e1["phone"], "3005551234")

        # 3. Importación pegada desde Excel (tabulador)
        r_imp = client.post(
            "/rrhh/empleados/contactos",
            data={
                "csrf_token": csrf,
                "mode": "import",
                "paste_rows": "Cedula\tCorreo\tCelular\n202020\tmaria@jdc.local\t3112223344",
            },
            follow_redirects=True,
        )
        self.assertEqual(r_imp.status_code, 200)
        with self.app.app_context():
            e2 = fetch_one("SELECT email, phone FROM employees WHERE id = %s", (self.emp_2,))
            self.assertEqual(e2["email"], "maria@jdc.local")
            self.assertEqual(e2["phone"], "3112223344")

        # 4. Reflejado inmediatamente en Comunicaciones
        comm_resp = client.get("/comunicaciones")
        self.assertEqual(comm_resp.status_code, 200)
        self.assertIn("2/2", comm_resp.get_data(as_text=True))

        # 5. Jardinero no puede acceder a carga masiva
        jar_client, _ = self._login("cjar")
        self.assertEqual(jar_client.get("/rrhh/empleados/contactos").status_code, 403)

    def test_integrations_settings_encrypted_and_config_only(self):
        client, csrf = self._login("cadmin")

        # Verificar que /admin/integraciones guarda SMTP cifrado sin exponer la clave en HTML
        secret_pwd = "MiClaveSmtpSuperSecreta99!"
        r_save = client.post(
            "/admin/integraciones/guardar",
            data={
                "csrf_token": csrf,
                "section": "smtp",
                "SMTP_HOST": "smtp.empresa.test",
                "SMTP_PORT": "587",
                "SMTP_USER": "notificaciones@empresa.test",
                "SMTP_PASSWORD": secret_pwd,
                "SMTP_FROM": "RAIZ <notificaciones@empresa.test>",
                "SMTP_USE_TLS": "1",
            },
            follow_redirects=True,
        )
        self.assertEqual(r_save.status_code, 200)
        html = r_save.get_data(as_text=True)
        self.assertIn("smtp.empresa.test", html)
        self.assertNotIn(secret_pwd, html)
        self.assertNotIn("Envío masivo e individual", html)

        with self.app.app_context():
            from app.settings_store import get_smtp_config
            row = fetch_one("SELECT setting_value, is_secret FROM system_settings WHERE setting_key='SMTP_PASSWORD'")
            self.assertEqual(row["is_secret"], 1)
            self.assertTrue(row["setting_value"].startswith("enc:v1:"))
            self.assertNotIn(secret_pwd, row["setting_value"])
            cfg = get_smtp_config()
            self.assertEqual(cfg["password"], secret_pwd)

    def test_communications_autofill_attachments_templates_and_rbac(self):
        client, csrf = self._login("cadmin")
        with self.app.app_context():
            execute("UPDATE employees SET email='carlos@jdc.local', phone='3005551234' WHERE id=%s", (self.emp_1,))
            get_db().commit()

        # 1. Guardar plantilla reutilizable
        r_tpl = client.post(
            "/comunicaciones/plantillas/guardar",
            data={
                "csrf_token": csrf,
                "name": "Aviso de obra",
                "channel": "both",
                "subject": "Turno {proyecto}",
                "body": "Hola {nombre}, presentarte en {proyecto} ({cuadrilla}).",
            },
            follow_redirects=True,
        )
        self.assertEqual(r_tpl.status_code, 200)
        self.assertIn("Aviso de obra", r_tpl.get_data(as_text=True))

        # 2. Enviar correo con auto-relleno y adjunto en modo prueba
        r_send = client.post(
            "/comunicaciones/enviar",
            data={
                "csrf_token": csrf,
                "channel": "email",
                "audience": "selected_employees",
                "employee_ids": str(self.emp_1),
                "subject": "Cita {nombre} - {proyecto}",
                "body": "Hola {nombre_completo}, tu supervisor es {supervisor} en {cuadrilla}.",
                "cc": "copia@jdc.local",
                "dry_run": "1",
                "attachments": (io.BytesIO(b"%PDF-1.4\n%adj"), "soporte.pdf"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(r_send.status_code, 200)
        with self.app.app_context():
            msg = fetch_one("SELECT * FROM api_outbound_messages WHERE channel='email' ORDER BY id DESC LIMIT 1")
            self.assertEqual(msg["subject"], "Cita Carlos - Bocagrande")
            self.assertIn("Carlos Mendez", msg["body"])
            self.assertIn("Maria Lopez", msg["body"])
            self.assertIn("Cuadrilla Beta", msg["body"])
            self.assertIn("soporte.pdf", msg["metadata_json"])

        # 3. Correo libre externo con envío real mockeado
        with patch("app.communications.dispatch_smtp_batch", return_value=([("sent", None)], None, None)) as mock_smtp, \
             patch("app.communications.get_smtp_config", return_value={"host": "smtp.test", "port": 587, "user": "u", "password": "p", "sender": "u@t.co", "reply_to": "", "use_tls": True}):
            r_free = client.post(
                "/comunicaciones/enviar",
                data={
                    "csrf_token": csrf,
                    "channel": "email",
                    "audience": "free",
                    "free_recipients": "externo@cliente.com",
                    "free_recipient_name": "Ingeniero Gómez",
                    "subject": "Propuesta comercial",
                    "body": "Hola {nombre}, adjuntamos propuesta.",
                },
                follow_redirects=True,
            )
            self.assertEqual(r_free.status_code, 200)
            self.assertTrue(mock_smtp.called)

        # 4. Jardinero no tiene acceso a Comunicaciones
        jar_client, _ = self._login("cjar")
        self.assertEqual(jar_client.get("/comunicaciones").status_code, 403)

    def test_collaborator_self_contact_update_and_extra_recipients(self):
        # Vincular usuario cjar con emp_1
        with self.app.app_context():
            execute("UPDATE users SET employee_id=%s, username='101010' WHERE id=%s", (self.emp_1, self.jar_id))
            get_db().commit()

        jar_client, jar_csrf = self._login("101010")
        # 1. El colaborador registra su propio correo y celular
        r_self = jar_client.post(
            f"/rrhh/empleados/{self.emp_1}/mi-contacto",
            data={"csrf_token": jar_csrf, "email": "carlos.nuevo@correo.com", "phone": "3209998877"},
            follow_redirects=True,
        )
        self.assertEqual(r_self.status_code, 200)
        self.assertIn("carlos.nuevo@correo.com", r_self.get_data(as_text=True))

        # 2. No puede editar el contacto de otro colaborador (403)
        r_other = jar_client.post(
            f"/rrhh/empleados/{self.emp_2}/mi-contacto",
            data={"csrf_token": jar_csrf, "email": "hack@correo.com", "phone": "3000000000"},
        )
        self.assertEqual(r_other.status_code, 403)

        # 3. Se refleja al instante en Comunicaciones y también permite extra_recipients al vuelo
        admin_client, admin_csrf = self._login("cadmin")
        comm_html = admin_client.get("/comunicaciones").get_data(as_text=True)
        self.assertIn("carlos.nuevo@correo.com", comm_html)

        r_extra = admin_client.post(
            "/comunicaciones/enviar",
            data={
                "csrf_token": admin_csrf,
                "channel": "email",
                "audience": "selected_employees",
                "employee_ids": str(self.emp_1),
                "extra_recipients": "invitado@externo.com",
                "subject": "Aviso {nombre}",
                "body": "Hola {nombre}, prueba con correo extra.",
                "dry_run": "1",
            },
            follow_redirects=True,
        )
        self.assertEqual(r_extra.status_code, 200)
        with self.app.app_context():
            m1 = fetch_one("SELECT * FROM api_outbound_messages WHERE recipient='carlos.nuevo@correo.com'")
            m2 = fetch_one("SELECT * FROM api_outbound_messages WHERE recipient='invitado@externo.com'")
            self.assertIsNotNone(m1)
            self.assertIsNotNone(m2)

    def test_upgraded_pdf_epp_multipage_and_long_signatures(self):
        from pathlib import Path
        from pypdf import PdfReader
        from app.documents import BUILTIN_TEMPLATES, _build_builtin_template_pdf

        with self.app.app_context():
            emp = fetch_one("SELECT * FROM employees WHERE id = %s", (self.emp_1,))
            epp_path = Path(self.temp_dir.name) / "epp_many.pdf"
            many_items = "\n".join(f"Elemento de protección #{i} · Talla L · Cant: 1 · Nuevo" for i in range(1, 32))
            _build_builtin_template_pdf(
                epp_path,
                BUILTIN_TEMPLATES["builtin:JDC-SST-EPP-001"],
                emp,
                {"event_date": "2026-12-30", "epp_items": many_items, "signer_name": "Responsable SST con Nombre Muy Largo"},
                "JDC-SST-EPP-2026-0999",
            )
            reader = PdfReader(str(epp_path))
            self.assertGreaterEqual(len(reader.pages), 2)


if __name__ == "__main__":
    unittest.main()
