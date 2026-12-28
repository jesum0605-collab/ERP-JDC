import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader
from werkzeug.security import generate_password_hash

from app import create_app
from app.db import execute, fetch_one


class PdfDocumentsQualityTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "pdf_quality.db"
        self.app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "test-pdf-quality-secret-key-32bytes",
                "DATABASE": str(self.db_path),
                "DATABASE_URL": "",
            }
        )
        self.client = self.app.test_client()
        with self.app.app_context():
            role = fetch_one("SELECT id FROM roles WHERE name = 'admin'")
            uid = execute(
                "INSERT INTO users (username, email, password_hash, full_name, is_active) VALUES ('admin_pdf', 'admin_pdf@jdc.local', %s, 'Directora Ejecutiva', 1) RETURNING id",
                (generate_password_hash("ClaveSegura123!"),),
            ).lastrowid
            execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (uid, role["id"]))
            self.admin_id = uid

            self.emp_id = execute(
                """
                INSERT INTO employees (identification_number, first_name, last_name, position, hire_date, base_salary, status)
                VALUES ('73199422', 'Fredy', 'Herrera Pineda', 'Supervisor de Paisajismo', '2024-02-24', 1750905, 'active')
                RETURNING id
                """
            ).lastrowid

            self.proj_id = execute(
                "INSERT INTO projects (code, name, client_name, status, budget) VALUES ('PRJ-101', 'Jardines Hotel Caribe', 'Hotel Caribe', 'active', 85000000) RETURNING id"
            ).lastrowid

            self.period_id = execute(
                "INSERT INTO payroll_periods (period_start, period_end, payment_date, status, approval_status) VALUES ('2026-12-01', '2026-12-15', '2026-12-15', 'calculated', 'pending') RETURNING id"
            ).lastrowid
            execute(
                "INSERT INTO payroll_items (payroll_period_id, employee_id, gross_amount, deductions, net_amount) VALUES (%s, %s, 1750905, 140072, 1610833)",
                (self.period_id, self.emp_id),
            )
            execute(
                "INSERT INTO social_security_contributions (period_start, period_end, employee_id, eps_amount, pension_amount, arl_amount, caja_amount) VALUES ('2026-12-01', '2026-12-15', %s, 70036, 70036, 9140, 70036)",
                (self.emp_id,),
            )

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.admin_id
            sess["csrf_token"] = "pdf-csrf-token"

    def tearDown(self):
        self.tmpdir.cleanup()

    def _post(self, url, data=None):
        payload = dict(data or {})
        payload["csrf_token"] = "pdf-csrf-token"
        return self.client.post(url, data=payload)

    def _extract_pdf_text(self, pdf_bytes: bytes) -> str:
        import re
        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))
        reader = PdfReader(BytesIO(pdf_bytes))
        self.assertGreaterEqual(len(reader.pages), 1)
        raw = " ".join(page.extract_text() or "" for page in reader.pages)
        return re.sub(r"\s+", " ", raw).strip()

    def test_all_five_corporate_pdfs_and_html_wrapper(self):
        sample_dir = os.environ.get("JDC_PDF_SAMPLE_DIR")

        # 1. Certificado laboral oficial (con salario)
        cert_res = self._post(
            "/documentos/certificado-laboral",
            {
                "employee_id": str(self.emp_id),
                "treatment": "el señor",
                "document_type": "cédula de ciudadanía",
                "city": "Cartagena de Indias",
                "hire_date": "2024-02-24",
                "position": "Supervisor de Paisajismo",
                "salary": "1750905",
                "contract_type": "a término indefinido",
                "issue_date": "2026-12-15",
                "signer_name": "Germán Gómez Monsalve",
                "signer_role": "Jefe del Departamento de Recursos Humanos",
                "include_salary": "1",
            },
        )
        self.assertEqual(cert_res.status_code, 302)
        with self.client.get(cert_res.headers["Location"]) as dl_res:
            self.assertEqual(dl_res.status_code, 200)
            cert_data = dl_res.data
        cert_text = self._extract_pdf_text(cert_data)
        self.assertIn("FREDY HERRERA PINEDA", cert_text)
        self.assertIn("73.199.422", cert_text)
        self.assertIn("UN MILLÓN SETECIENTOS CINCUENTA MIL NOVECIENTOS CINCO PESOS M/CTE ($1.750.905)", cert_text)
        self.assertIn("JDC-GH-CER-", cert_text)
        self.assertIn("CONDICIÓN DE VALIDEZ: Este documento solo es válido si se encuentra debidamente firmado", cert_text)
        self.assertNotIn("JESUS ADRIAN MONSALVE", cert_text)
        self.assertNotIn("a los la fecha", cert_text)
        if sample_dir:
            (Path(sample_dir) / "sample_certificado.pdf").write_bytes(cert_data)

        # 1c. Las 9 plantillas oficiales SIG (incluye cotización comercial JDC-COM-COT-001)
        with self.app.app_context():
            from app.db import fetch_all
            builtin_rows = fetch_all("SELECT id, template_code, name FROM document_templates WHERE stored_name LIKE 'builtin:%' ORDER BY template_code")
            self.assertEqual(len(builtin_rows), 9)
        for tpl in builtin_rows:
            if tpl["template_code"] == "JDC-COM-COT-001":
                cot_page = self.client.get("/documentos/cotizacion")
                self.assertEqual(cot_page.status_code, 200)
                cot_res = self._post(
                    "/documentos/cotizacion",
                    {
                        "client_name": "Conjunto Bahía Verde",
                        "client_address": "Manga Calle 25 #18-40",
                        "items_json": '[{"code":"MANT-01","description":"Poda zonas verdes","unit":"m2","qty":100,"unit_price":2500,"iva_pct":19}]',
                    },
                )
                self.assertEqual(cot_res.status_code, 200)
                cot_text = self._extract_pdf_text(cot_res.data)
                cot_res.close()
                self.assertIn("COTIZACIÓN COMERCIAL", cot_text)
                self.assertIn("CONDICIÓN DE VALIDEZ", cot_text)
                continue
            if tpl["template_code"] == "JDC-GH-REL-001":
                rel_page = self.client.get("/documentos/relacion-personal")
                self.assertEqual(rel_page.status_code, 200)
                # Probar los 4 tipos de relación de personal y sus columnas/secciones dinámicas
                for rtype, expect_in, expect_out, cols in [
                    ("compromiso_social", "VERIFICACIÓN DE CUMPLIMIENTO COMPROMISO SOCIAL", None, ["entry_date", "eps", "pension", "arl", "community"]),
                    ("obra_basica", "RELACIÓN DE PERSONAL EN OBRA", "COMUNIDAD", ["entry_date", "eps", "arl"]),
                    ("seguridad_social", "RELACIÓN DE AFILIACIÓN A SEGURIDAD SOCIAL", "FECHA INGRESO", ["eps", "pension", "arl"]),
                    ("lista_interna", "LISTADO DE PERSONAL", "PENSIÓN", ["row_signature"]),
                ]:
                    payload = {
                        "relation_type": rtype,
                        "employee_ids": [str(self.emp_id)],
                        "contract_number": "NDSC-0585-2026" if rtype != "lista_interna" else "",
                        "report_date": "2026-12-24",
                        "include_cols": cols,
                        "signer1_role": "JARDINES DE LA COSTA S.A.S.",
                    }
                    if rtype == "compromiso_social":
                        payload["split_categories"] = "1"
                        payload["show_community_kpi"] = "1"
                    rel_res = self._post("/documentos/relacion-personal", payload)
                    self.assertEqual(rel_res.status_code, 302, rtype)
                    with self.client.get(rel_res.headers["Location"]) as rel_dl:
                        self.assertEqual(rel_dl.status_code, 200, rtype)
                        rel_text = self._extract_pdf_text(rel_dl.data)
                        self.assertIn(expect_in, rel_text, rtype)
                        if expect_out:
                            self.assertNotIn(expect_out, rel_text, rtype)
                continue
            tpl_res = self._post(
                f"/documentos/plantillas/{tpl['id']}/generar",
                {
                    "employee_id": str(self.emp_id),
                    "event_date": "2026-12-18",
                    "start_date": "2026-12-19",
                    "end_date": "2026-12-21",
                    "return_date": "2026-12-22",
                    "days_count": "3",
                    "reason": "Incumplimiento operativo verificado en frente de trabajo.",
                },
            )
            self.assertEqual(tpl_res.status_code, 302, tpl["template_code"])
            with self.client.get(tpl_res.headers["Location"]) as tpl_dl:
                self.assertEqual(tpl_dl.status_code, 200)
                tpl_text = self._extract_pdf_text(tpl_dl.data)
                self.assertIn(tpl["template_code"], tpl_text)
                self.assertIn("FREDY HERRERA PINEDA", tpl_text)
                if tpl["template_code"] in {"JDC-GH-SUS-001", "JDC-GH-RET-001"}:
                    self.assertIn("CONDICIÓN DE VALIDEZ: Este documento solo es válido si se encuentra debidamente firmado", tpl_text)
                else:
                    self.assertNotIn("CONDICIÓN DE VALIDEZ", tpl_text, tpl["template_code"])

            form_res = self.client.get(f"/documentos/plantillas/{tpl['id']}/generar")
            self.assertEqual(form_res.status_code, 200, tpl["template_code"])
            form_html = form_res.get_data(as_text=True)
            if tpl["template_code"] == "JDC-GH-ACT-001":
                self.assertIn("Preguntas y respuestas de la diligencia", form_html)
                act_res = self._post(
                    f"/documentos/plantillas/{tpl['id']}/generar",
                    {
                        "employee_id": str(self.emp_id),
                        "event_date": "2026-12-18",
                        "event_time": "09:00 a. m.",
                        "end_time": "09:45 a. m.",
                        "event_place": "Sala de juntas",
                        "reason": "Ausencia injustificada al frente norte.",
                        "rit_clause": "Art. 58 numeral 4 CST",
                        "qa_question": ["¿Asistió al turno?", "¿Informó la novedad?"],
                        "qa_answer": ["No pude asistir.", "No alcancé a avisar."],
                        "evidence_notes": "Planilla de asistencia del 18 de diciembre.",
                    },
                )
                self.assertEqual(act_res.status_code, 302)
                with self.client.get(act_res.headers["Location"]) as act_dl:
                    act_text = self._extract_pdf_text(act_dl.data)
                    self.assertIn("P1:", act_text)
                    self.assertIn("R1:", act_text)
                    self.assertIn("P2:", act_text)
                    self.assertIn("R2:", act_text)
                    self.assertIn("Art. 58 numeral 4 CST", act_text)
                    self.assertIn("Planilla de asistencia", act_text)
                    self.assertIn("09:45 a. m.", act_text)
                    self.assertNotIn("CONDICIÓN DE VALIDEZ", act_text)
            elif tpl["template_code"] == "JDC-SST-EPP-001":
                self.assertNotIn('name="reason"', form_html)

        # 1b. Certificado laboral sin salario
        cert_no_sal = self._post(
            "/documentos/certificado-laboral",
            {
                "employee_id": str(self.emp_id),
                "include_salary": "0",
            },
        )
        self.assertEqual(cert_no_sal.status_code, 302)
        with self.client.get(cert_no_sal.headers["Location"]) as no_sal_res:
            no_sal_text = self._extract_pdf_text(no_sal_res.data)
        self.assertNotIn("M/CTE", no_sal_text)

        # 2. Acta de aprobación de nómina
        self._post(f"/rrhh/nomina/{self.period_id}/revisar", {"notes": "Novedades y seguridad social validadas."})
        self._post(f"/rrhh/nomina/{self.period_id}/aprobar", {"notes": "Autorizada para pago quincenal."})
        acta_res = self.client.get(f"/rrhh/nomina/{self.period_id}/acta-aprobacion.pdf")
        self.assertEqual(acta_res.status_code, 200)
        acta_text = self._extract_pdf_text(acta_res.data)
        self.assertIn("Acta de Aprobación y Firma Electrónica de Nómina", acta_text)
        self.assertIn("900.657.271-4", acta_text)
        self.assertIn("Página 1 de 1", acta_text)
        if sample_dir:
            (Path(sample_dir) / "sample_acta_nomina.pdf").write_bytes(acta_res.data)

        # 3. Comprobante contable individual + 4. Reporte contable consolidado
        self._post(f"/contabilidad/generar-nomina/{self.period_id}")
        with self.app.app_context():
            entry = fetch_one("SELECT id FROM accounting_entries WHERE source_module='payroll' AND source_id=%s", (self.period_id,))
            entry_id = entry["id"]
        self._post(f"/contabilidad/asientos/{entry_id}/contabilizar")

        entry_pdf_res = self.client.get(f"/contabilidad/asientos/{entry_id}/pdf")
        self.assertEqual(entry_pdf_res.status_code, 200)
        entry_text = self._extract_pdf_text(entry_pdf_res.data)
        self.assertIn("SUMAS IGUALES", entry_text)
        self.assertIn("CONTABILIZADO", entry_text)
        if sample_dir:
            (Path(sample_dir) / "sample_comprobante.pdf").write_bytes(entry_pdf_res.data)

        rep_pdf_res = self.client.get("/contabilidad/reportes/pdf")
        self.assertEqual(rep_pdf_res.status_code, 200)
        rep_text = self._extract_pdf_text(rep_pdf_res.data)
        self.assertIn("Informe Contable Consolidado", rep_text)
        self.assertIn("SUMAS TOTALES PUC", rep_text)
        if sample_dir:
            (Path(sample_dir) / "sample_reporte_contable.pdf").write_bytes(rep_pdf_res.data)

        # 5. Reporte ejecutivo SIG de KPIs
        kpi_pdf_res = self.client.get("/reportes/kpis.pdf")
        self.assertEqual(kpi_pdf_res.status_code, 200)
        kpi_text = self._extract_pdf_text(kpi_pdf_res.data)
        self.assertIn("Informe Ejecutivo de Indicadores Clave", kpi_text)
        self.assertIn("Página 1 de 1", kpi_text)
        if sample_dir:
            (Path(sample_dir) / "sample_kpis_sig.pdf").write_bytes(kpi_pdf_res.data)

    def test_quotation_catalog_workflow_and_project_conversion(self):
        import json

        # 1. Guardar varios ítems con su código (y uno con código autogenerado) en una sola petición
        cat_res = self._post(
            "/documentos/cotizaciones/catalogo",
            {
                "code": ["POD-10", "INS-99", ""],
                "description": [
                    "Poda especializada de palmeras",
                    "Sustrato orgánico enriquecido",
                    "Limpieza de senderos peatonales",
                ],
                "category": ["servicio", "insumo", "servicio"],
                "unit": ["Unid", "Bulto", "m²"],
                "unit_price": ["85000", "38000", "1500"],
                "iva_pct": ["19", "5", "19"],
            },
        )
        self.assertEqual(cat_res.status_code, 302)
        cat_page = self.client.get("/documentos/cotizaciones?tab=catalogo")
        self.assertEqual(cat_page.status_code, 200)
        cat_html = cat_page.get_data(as_text=True)
        self.assertIn("POD-10", cat_html)
        self.assertIn("INS-99", cat_html)

        # 2. Crear cotización con varios ítems, descuento por línea, IVA 5% + 19%, guardar cliente y guardar ítem nuevo en catálogo
        items_payload = [
            {"code": "POD-10", "description": "Poda especializada de palmeras", "unit": "Unid", "qty": 10, "unit_price": 85000, "discount_pct": 10, "iva_pct": 19, "save_to_catalog": False},
            {"code": "INS-99", "description": "Sustrato orgánico enriquecido", "unit": "Bulto", "qty": 5, "unit_price": 38000, "discount_pct": 0, "iva_pct": 5, "save_to_catalog": False},
            {"code": "FUM-01", "description": "Control fitosanitario preventivo", "unit": "Global", "qty": 1, "unit_price": 250000, "discount_pct": 0, "iva_pct": 19, "save_to_catalog": True},
        ]
        create_res = self._post(
            "/documentos/cotizacion",
            {
                "title": "Mantenimiento integral zonas verdes Club Náutico",
                "client_name": "Club Náutico Cartagena",
                "client_tax_id": "800.555.999-1",
                "client_address": "Bocagrande Cra 1 #10-20",
                "save_client": "1",
                "items_json": json.dumps(items_payload),
                "submit_action": "pdf",
            },
        )
        self.assertEqual(create_res.status_code, 200)
        pdf_txt = self._extract_pdf_text(create_res.data)
        create_res.close()
        self.assertIn("Club Náutico Cartagena", pdf_txt)
        self.assertIn("POD-10", pdf_txt)
        self.assertIn("FUM-01", pdf_txt)
        self.assertIn("IVA 5%", pdf_txt)
        self.assertIn("IVA 19%", pdf_txt)
        self.assertIn("SON:", pdf_txt)

        # 3. Verificar listado, edición, duplicación, cambio de estado y conversión en Proyecto + Contrato
        with self.app.app_context():
            from app.db import fetch_one
            q_row = fetch_one("SELECT * FROM quotations WHERE client_name='Club Náutico Cartagena' ORDER BY id DESC LIMIT 1")
            self.assertIsNotNone(q_row)
            qid = q_row["id"]
            self.assertIsNotNone(fetch_one("SELECT id FROM quotation_catalog_items WHERE code='FUM-01'"))

        self.assertEqual(self.client.get("/documentos/cotizaciones").status_code, 200)
        self.assertEqual(self.client.get(f"/documentos/cotizaciones/{qid}/editar").status_code, 200)

        dup_res = self._post(f"/documentos/cotizaciones/{qid}/duplicar", {})
        self.assertEqual(dup_res.status_code, 302)

        st_res = self._post(f"/documentos/cotizaciones/{qid}/estado", {"status": "approved"})
        self.assertEqual(st_res.status_code, 302)

        conv_res = self._post(f"/documentos/cotizaciones/{qid}/convertir-proyecto", {})
        self.assertEqual(conv_res.status_code, 302)
        self.assertIn("/proyectos/", conv_res.headers.get("Location", ""))

        with self.app.app_context():
            from app.db import fetch_one
            q_after = fetch_one("SELECT project_id FROM quotations WHERE id=%s", (qid,))
            self.assertIsNotNone(q_after["project_id"])
            contract = fetch_one("SELECT * FROM project_contracts WHERE project_id=%s", (q_after["project_id"],))
            self.assertIsNotNone(contract)


if __name__ == "__main__":
    unittest.main()
