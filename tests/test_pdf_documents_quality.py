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
        self.assertNotIn("JESUS ADRIAN MONSALVE", cert_text)
        self.assertNotIn("a los la fecha", cert_text)
        if sample_dir:
            (Path(sample_dir) / "sample_certificado.pdf").write_bytes(cert_data)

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


if __name__ == "__main__":
    unittest.main()
