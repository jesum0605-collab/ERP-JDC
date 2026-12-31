import hashlib
import hmac
import json
import os
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from app import create_app
from app.db import execute, fetch_one, get_db


class ApiV1TestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "api_v1_test.db")
        self.webhook_secret = "test-webhook-hmac-secret-2026"
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": self.db_path,
                "SECRET_KEY": "test-api-v1-secret-key-0123456789abcdef",
                "ERP_WEBHOOK_SECRET": self.webhook_secret,
            }
        )
        with self.app.app_context():
            self.admin_id = self._insert_user("apiadmin", "admin")
            self.coord_id = self._insert_user("apicoord", "coordinador_operativo")
            self.jar_id = self._insert_user("apijar", "jardinero")
            self.sup_user_id = self._insert_user("700100", "supervisor_operaciones")

            self.emp_sup_id = execute(
                """
                INSERT INTO employees (identification_number, first_name, last_name, position, status)
                VALUES ('700100', 'Ana', 'Supervisora', 'Supervisor de Operaciones', 'active') RETURNING id
                """
            ).lastrowid
            self.emp_worker_id = execute(
                """
                INSERT INTO employees (identification_number, first_name, last_name, position, status, email, phone)
                VALUES ('700101', 'Luis', 'Campo', 'Jardinero', 'active', 'luis@jdc.local', '+573001112233') RETURNING id
                """
            ).lastrowid
            self.emp_other_id = execute(
                """
                INSERT INTO employees (identification_number, first_name, last_name, position, status)
                VALUES ('700102', 'Pedro', 'Externo', 'Jardinero', 'active') RETURNING id
                """
            ).lastrowid

            self.project_a_id = execute(
                "INSERT INTO projects (code, name, client_name, status) VALUES ('JDC-API-A', 'Parque Norte', 'Cliente A', 'active') RETURNING id"
            ).lastrowid
            self.project_b_id = execute(
                "INSERT INTO projects (code, name, client_name, status) VALUES ('JDC-API-B', 'Parque Sur', 'Cliente B', 'active') RETURNING id"
            ).lastrowid

            self.crew_a_id = execute(
                "INSERT INTO crews (name, project_id, supervisor_employee_id) VALUES ('Cuadrilla Norte', %s, %s) RETURNING id",
                (self.project_a_id, self.emp_sup_id),
            ).lastrowid
            execute("INSERT INTO crew_members (crew_id, employee_id) VALUES (%s, %s)", (self.crew_a_id, self.emp_worker_id))

            today = date.today().isoformat()
            execute(
                "INSERT INTO attendance_records (attendance_date, employee_id, crew_id, status, notes, recorded_by_user_id) VALUES (%s, %s, %s, 'present', 'A tiempo', %s)",
                (today, self.emp_worker_id, self.crew_a_id, self.admin_id),
            )
            execute(
                """
                INSERT INTO hr_cutoff_novelties (employee_id, project_id, novelty_type, start_date, quantity, unit, amount, notes)
                VALUES (%s, %s, 'horas_extra', %s, 4, 'horas', 45000, 'Jornada extendida')
                """,
                (self.emp_worker_id, self.project_a_id, today),
            )
            execute(
                """
                INSERT INTO quotations (doc_code, title, client_name, issue_date, valid_until, status, subtotal, iva_total, total, created_by)
                VALUES ('JDC-COT-2026-0099', 'Mantenimiento anual', 'Cliente A', %s, %s, 'approved', 1000000, 190000, 1190000, %s)
                """,
                (today, today, self.admin_id),
            )
            execute(
                """
                INSERT INTO accounting_entries (entry_number, entry_date, source_module, description, status, total_debit, total_credit, created_by)
                VALUES ('AS-2026-0001', %s, 'manual', 'Causación prueba API', 'posted', 500000, 500000, %s)
                """,
                (today, self.admin_id),
            )
            execute(
                """
                INSERT INTO payroll_periods (period_start, period_end, status, approval_status)
                VALUES (%s, %s, 'calculated', 'approved')
                """,
                (today, today),
            )
            get_db().commit()

    def tearDown(self):
        self.temp_dir.cleanup()

    def _insert_user(self, username, role_name, password="ClaveSegura2026!"):
        user_id = execute(
            """
            INSERT INTO users (email, username, password_hash, full_name, must_change_password, is_active)
            VALUES (%s, %s, %s, %s, 0, 1) RETURNING id
            """,
            (f"{username}@jdc.local", username, generate_password_hash(password), f"Usuario {username}"),
        ).lastrowid
        role_id = fetch_one("SELECT id FROM roles WHERE name = %s", (role_name,))["id"]
        execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (user_id, role_id))
        return user_id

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

    def test_unauthenticated_requests_return_401_json(self):
        client = self.app.test_client()
        for path in (
            "/api/v1/employees",
            "/api/v1/projects",
            "/api/v1/crews",
            "/api/v1/attendance",
            "/api/v1/novelties",
            "/api/v1/quotations",
            "/api/v1/integrations/accounting/entries",
            "/api/v1/integrations/payroll/periods",
            "/api/v1/integrations/reports/summary",
        ):
            resp = client.get(path)
            self.assertEqual(resp.status_code, 401, path)
            payload = resp.get_json()
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["code"], "unauthorized")

    def test_forbidden_roles_and_scope_return_403_json(self):
        jar_client, jar_csrf = self._login("apijar")
        resp = jar_client.get("/api/v1/employees")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "forbidden")

        resp_msg = jar_client.post(
            "/api/v1/messages/send",
            json={"channel": "email", "recipient": "x@jdc.local", "subject": "Hola", "body": "Prueba"},
            headers={"X-CSRF-Token": jar_csrf},
        )
        self.assertEqual(resp_msg.status_code, 403)
        self.assertEqual(resp_msg.get_json()["code"], "forbidden")

        resp_bcast = jar_client.post(
            "/api/v1/messages/broadcast",
            json={"channel": "sms", "target": "all_active", "body": "Prueba"},
            headers={"X-CSRF-Token": jar_csrf},
        )
        self.assertEqual(resp_bcast.status_code, 403)
        self.assertEqual(resp_bcast.get_json()["code"], "forbidden")

        coord_client, _ = self._login("apicoord")
        self.assertEqual(coord_client.get("/api/v1/integrations/accounting/entries").status_code, 403)
        self.assertEqual(coord_client.get("/api/v1/integrations/payroll/periods").status_code, 403)
        self.assertEqual(coord_client.get("/api/v1/integrations/webhooks").status_code, 403)

        sup_client, _ = self._login("700100")
        self.assertEqual(sup_client.get(f"/api/v1/projects/{self.project_a_id}").status_code, 200)
        self.assertEqual(sup_client.get(f"/api/v1/projects/{self.project_b_id}").status_code, 403)
        self.assertEqual(sup_client.get(f"/api/v1/employees/{self.emp_other_id}").status_code, 403)

    def test_rest_queries_success_and_validation(self):
        admin_client, _ = self._login("apiadmin")

        r_emp = admin_client.get("/api/v1/employees?q=Luis&limit=10&offset=0")
        self.assertEqual(r_emp.status_code, 200)
        emp_json = r_emp.get_json()
        self.assertTrue(emp_json["ok"])
        self.assertEqual(emp_json["pagination"]["total"], 1)
        self.assertEqual(emp_json["data"][0]["identification_number"], "700101")
        self.assertNotIn("salary", emp_json["data"][0])

        self.assertEqual(admin_client.get("/api/v1/employees/999999").status_code, 404)
        self.assertEqual(admin_client.get("/api/v1/projects/999999").status_code, 404)

        self.assertEqual(admin_client.get("/api/v1/projects").status_code, 200)
        self.assertEqual(admin_client.get("/api/v1/crews").status_code, 200)
        self.assertEqual(admin_client.get("/api/v1/attendance").status_code, 200)
        self.assertEqual(admin_client.get("/api/v1/quotations?status=approved").status_code, 200)

        # Privacidad en novedades: admin ve amount, coordinador_operativo no
        admin_nov = admin_client.get("/api/v1/novelties").get_json()["data"][0]
        self.assertIn("amount", admin_nov)
        coord_client, _ = self._login("apicoord")
        coord_nov = coord_client.get("/api/v1/novelties").get_json()["data"][0]
        self.assertNotIn("amount", coord_nov)

        # Parámetros inválidos -> 400
        self.assertEqual(admin_client.get("/api/v1/employees?limit=abc").status_code, 400)
        self.assertEqual(admin_client.get("/api/v1/employees?limit=500").status_code, 400)
        self.assertEqual(admin_client.get("/api/v1/attendance?desde=31-12-2026").status_code, 400)
        self.assertEqual(admin_client.get("/api/v1/quotations?status=inexistente").status_code, 400)

    def test_messages_send_flows_and_validation(self):
        admin_client, csrf = self._login("apiadmin")

        # 1. Email y SMS en dry_run -> 201 queued (normaliza celular colombiano)
        r_email = admin_client.post(
            "/api/v1/messages/send",
            json={
                "channel": "email",
                "recipient": "cliente@empresa.com",
                "subject": "Cotización aprobada",
                "body": "Adjuntamos confirmación.",
                "dry_run": True,
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r_email.status_code, 201)
        self.assertEqual(r_email.get_json()["data"]["status"], "queued")

        r_sms = admin_client.post(
            "/api/v1/messages/send",
            json={
                "channel": "sms",
                "recipient": "300 111-2233",
                "body": "Tu turno inicia a las 07:00.",
                "dry_run": True,
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r_sms.status_code, 201)
        self.assertEqual(r_sms.get_json()["data"]["recipient"], "+573001112233")
        self.assertEqual(r_sms.get_json()["data"]["status"], "queued")

        # 2. Envío real de SMS vía Twilio mockeado
        class _FakeResp:
            status = 201
            def __enter__(self): return self
            def __exit__(self, *args): return False

        with patch.dict(
            os.environ,
            {"TWILIO_ACCOUNT_SID": "AC123", "TWILIO_AUTH_TOKEN": "tok", "TWILIO_FROM_SMS": "+15005550006"},
            clear=False,
        ), patch("app.communications.urlopen", return_value=_FakeResp()):
            r_sms_real = admin_client.post(
                "/api/v1/messages/send",
                json={"channel": "sms", "recipient": "3001112233", "body": "Aviso real"},
                headers={"X-CSRF-Token": csrf},
            )
        self.assertEqual(r_sms_real.status_code, 201)
        self.assertEqual(r_sms_real.get_json()["data"]["status"], "sent")

        # 3. Sin proveedor configurado en env (dry_run=False) -> 503 controlado
        with patch.dict(os.environ, {"SMTP_HOST": "", "TWILIO_ACCOUNT_SID": ""}, clear=False):
            r_unconf_email = admin_client.post(
                "/api/v1/messages/send",
                json={"channel": "email", "recipient": "cliente@empresa.com", "subject": "Prueba", "body": "Sin SMTP"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(r_unconf_email.status_code, 503)
            self.assertEqual(r_unconf_email.get_json()["code"], "provider_not_configured")

            r_unconf_sms = admin_client.post(
                "/api/v1/messages/send",
                json={"channel": "sms", "recipient": "+573001112233", "body": "Sin Twilio"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(r_unconf_sms.status_code, 503)
            self.assertEqual(r_unconf_sms.get_json()["code"], "provider_not_configured")

        # 4. Canales eliminados y payloads inválidos -> 400
        self.assertEqual(
            admin_client.post("/api/v1/messages/send", data="no-json", headers={"X-CSRF-Token": csrf}).status_code,
            400,
        )
        for bad_channel in ("whatsapp", "notification", "telegram"):
            self.assertEqual(
                admin_client.post(
                    "/api/v1/messages/send",
                    json={"channel": bad_channel, "recipient": "3001112233", "body": "x"},
                    headers={"X-CSRF-Token": csrf},
                ).status_code,
                400,
                bad_channel,
            )
        self.assertEqual(
            admin_client.post(
                "/api/v1/messages/send",
                json={"channel": "email", "recipient": "correo-malo", "subject": "S", "body": "B"},
                headers={"X-CSRF-Token": csrf},
            ).status_code,
            400,
        )
        self.assertEqual(
            admin_client.post(
                "/api/v1/messages/send",
                json={"channel": "sms", "recipient": "abc", "body": "B"},
                headers={"X-CSRF-Token": csrf},
            ).status_code,
            400,
        )
        self.assertEqual(
            admin_client.post(
                "/api/v1/messages/send",
                json={"channel": "sms", "recipient": "3001112233", "body": "x" * 481, "dry_run": True},
                headers={"X-CSRF-Token": csrf},
            ).status_code,
            400,
        )
        self.assertEqual(
            admin_client.post(
                "/api/v1/messages/send",
                json={"channel": "email", "recipient": "cliente@empresa.com", "subject": "S", "body": "B", "dry_run": "false"},
                headers={"X-CSRF-Token": csrf},
            ).status_code,
            400,
        )

    def test_messages_broadcast_email_and_sms(self):
        admin_client, csrf = self._login("apiadmin")

        # 1. Masivo email a todos los activos (solo Luis tiene correo -> 1 queued, 2 skipped)
        r_email = admin_client.post(
            "/api/v1/messages/broadcast",
            json={
                "channel": "email",
                "target": "all_active",
                "subject": "Hola {nombre}",
                "body": "Estimado {colaborador}, recordatorio general.",
                "dry_run": True,
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r_email.status_code, 201)
        data_e = r_email.get_json()["data"]
        self.assertEqual(data_e["queued"], 1)
        self.assertEqual(data_e["skipped_count"], 2)
        with self.app.app_context():
            row = fetch_one("SELECT * FROM api_outbound_messages WHERE channel='email' ORDER BY id DESC LIMIT 1")
            self.assertEqual(row["subject"], "Hola Luis")
            self.assertIn("Estimado Luis Campo", row["body"])

        # 2. Masivo SMS por cuadrilla
        r_sms = admin_client.post(
            "/api/v1/messages/broadcast",
            json={
                "channel": "sms",
                "target": "crew",
                "crew_id": self.crew_a_id,
                "body": "Hola {nombre}, salida 6:00 AM.",
                "dry_run": True,
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r_sms.status_code, 201)
        data_s = r_sms.get_json()["data"]
        self.assertEqual(data_s["queued"], 1)
        self.assertEqual(data_s["skipped_count"], 0)
        with self.app.app_context():
            aud = fetch_one("SELECT * FROM audit_log WHERE action='api_message_broadcast' ORDER BY id DESC LIMIT 1")
            self.assertIsNotNone(aud)

        # 3. Proyecto inexistente -> 404
        self.assertEqual(
            admin_client.post(
                "/api/v1/messages/broadcast",
                json={"channel": "email", "target": "project", "project_id": 999999, "subject": "S", "body": "B", "dry_run": True},
                headers={"X-CSRF-Token": csrf},
            ).status_code,
            404,
        )

        # 4. Selección sin contactos válidos -> 400 no_valid_recipients
        r_none = admin_client.post(
            "/api/v1/messages/broadcast",
            json={"channel": "email", "target": "selected", "employee_ids": [self.emp_other_id], "subject": "S", "body": "B", "dry_run": True},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r_none.status_code, 400)
        self.assertEqual(r_none.get_json()["code"], "no_valid_recipients")

        # 5. dry_run=False sin proveedor configurado -> 503
        with patch.dict(os.environ, {"SMTP_HOST": ""}, clear=False):
            r_unconf = admin_client.post(
                "/api/v1/messages/broadcast",
                json={"channel": "email", "target": "all_active", "subject": "S", "body": "B"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(r_unconf.status_code, 503)
            self.assertEqual(r_unconf.get_json()["code"], "provider_not_configured")

    def test_integrations_admin_panel_access_control(self):
        admin_client, _ = self._login("apiadmin")
        resp = admin_client.get("/admin/integraciones")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Configuración de API e Integraciones", html)
        self.assertIn("Servidor de Correo (SMTP)", html)
        self.assertIn("Pasarela SMS (Twilio)", html)
        self.assertNotIn("WhatsApp", html)

        jar_client, _ = self._login("apijar")
        self.assertEqual(jar_client.get("/admin/integraciones").status_code, 403)

    def test_integrations_webhooks_accounting_payroll_and_reports(self):
        admin_client, csrf = self._login("apiadmin")

        # Crear, listar y eliminar webhook
        r_create = admin_client.post(
            "/api/v1/integrations/webhooks",
            json={
                "name": "ERP Contable Externo",
                "target_url": "https://hooks.example.com/erp-jdc",
                "event_types": ["accounting.posted", "payroll.approved"],
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r_create.status_code, 201)
        webhook_id = r_create.get_json()["data"]["id"]

        r_list = admin_client.get("/api/v1/integrations/webhooks")
        self.assertEqual(r_list.status_code, 200)
        self.assertEqual(len(r_list.get_json()["data"]), 1)

        # Webhook inválido -> 400
        self.assertEqual(
            admin_client.post(
                "/api/v1/integrations/webhooks",
                json={"name": "Malo", "target_url": "ftp://invalid.host/x", "event_types": ["payroll.approved"]},
                headers={"X-CSRF-Token": csrf},
            ).status_code,
            400,
        )
        self.assertEqual(
            admin_client.post(
                "/api/v1/integrations/webhooks",
                json={"name": "Malo", "target_url": "https://hooks.example.com/x", "event_types": ["evento.falso"]},
                headers={"X-CSRF-Token": csrf},
            ).status_code,
            400,
        )
        self.assertEqual(
            admin_client.post(
                "/api/v1/integrations/webhooks",
                json={"name": "Malo", "target_url": "https://hooks.example.com/x", "event_types": ["payroll.approved"], "is_active": "false"},
                headers={"X-CSRF-Token": csrf},
            ).status_code,
            400,
        )

        # Eliminar webhook y verificar 404 al repetir
        self.assertEqual(
            admin_client.delete(f"/api/v1/integrations/webhooks/{webhook_id}", headers={"X-CSRF-Token": csrf}).status_code,
            200,
        )
        self.assertEqual(
            admin_client.delete(f"/api/v1/integrations/webhooks/{webhook_id}", headers={"X-CSRF-Token": csrf}).status_code,
            404,
        )

        # Webhook inbound con HMAC-SHA256
        anon = self.app.test_client()
        raw_payload = json.dumps({"event": "invoice.paid", "source": "dian-bridge", "payload": {"invoice": "FE-100"}}).encode("utf-8")
        # Sin firma -> 401
        self.assertEqual(
            anon.post("/api/v1/integrations/webhooks/inbound", data=raw_payload, content_type="application/json").status_code,
            401,
        )
        # Firma válida -> 202
        sig = hmac.new(self.webhook_secret.encode("utf-8"), raw_payload, hashlib.sha256).hexdigest()
        r_in = anon.post(
            "/api/v1/integrations/webhooks/inbound",
            data=raw_payload,
            content_type="application/json",
            headers={"X-Webhook-Signature": f"sha256={sig}"},
        )
        self.assertEqual(r_in.status_code, 202)
        self.assertTrue(r_in.get_json()["data"]["accepted"])

        # Feeds JSON de contabilidad, nómina y reporte ejecutivo
        r_acc = admin_client.get("/api/v1/integrations/accounting/entries?status=posted")
        self.assertEqual(r_acc.status_code, 200)
        self.assertEqual(r_acc.get_json()["pagination"]["total"], 1)

        r_pay = admin_client.get("/api/v1/integrations/payroll/periods?approval_status=approved")
        self.assertEqual(r_pay.status_code, 200)
        self.assertEqual(r_pay.get_json()["pagination"]["total"], 1)

        r_rep = admin_client.get("/api/v1/integrations/reports/summary")
        self.assertEqual(r_rep.status_code, 200)
        self.assertIn("kpis", r_rep.get_json()["data"])

    def test_internal_500_does_not_leak_traceback_or_db_error(self):
        self.app.config["PROPAGATE_EXCEPTIONS"] = False
        admin_client, _ = self._login("apiadmin")
        with patch("app.api.fetch_one", side_effect=RuntimeError("sqlite3 OperationalError: secret_table_xyz")):
            resp = admin_client.get("/api/v1/employees")
        self.assertEqual(resp.status_code, 500)
        payload = resp.get_json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "internal_error")
        self.assertNotIn("sqlite3", json.dumps(payload))
        self.assertNotIn("secret_table_xyz", json.dumps(payload))
        self.assertNotIn("Traceback", json.dumps(payload))


if __name__ == "__main__":
    unittest.main()
