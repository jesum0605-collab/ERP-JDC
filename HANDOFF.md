# HANDOFF.md — Relevos Antigravity ↔ Codex

- **Último agente:** Antigravity
- **Estado:** Listo para auditoría
- **Rama y commit:** `feat/api-erp` (implementación de API REST v1 sobre `10e3bcf`; ver último commit en `git log -1`).
- **Qué se cambió:**
  - `app/__init__.py`: manejadores JSON unificados para errores HTTP (`400`, `401`, `403`, `404`, `405`, `413`, `500`) en rutas `/api/*` sin filtrar trazas internas ni errores de BD; exención CSRF exclusiva para `api.v1_webhook_inbound` (autenticado por HMAC-SHA256 `ERP_WEBHOOK_SECRET`).
  - `app/db.py`: tablas aditivas idempotentes compatibles con SQLite y PostgreSQL 16 (`api_webhooks` y `api_outbound_messages`).
  - `app/api.py`: endpoints REST v1 reutilizando autenticación, matriz de roles y alcance operativo del ERP, con validación estricta de JSON y parámetros:
    - **Consultas REST:** `GET /api/v1/employees`, `/api/v1/employees/<id>`, `/api/v1/projects`, `/api/v1/projects/<id>`, `/api/v1/crews`, `/api/v1/attendance`, `/api/v1/novelties` (ocultando `amount` a roles sin acceso salarial) y `/api/v1/quotations`.
    - **Mensajería:** `POST /api/v1/messages/send` (`notification`, `email`, `whatsapp`, `sms`) leyendo credenciales exclusivamente desde variables de entorno (`SMTP_*`, `WHATSAPP_API_*`, `TWILIO_*`) con soporte `dry_run` y auditoría en `audit_log`.
    - **Integraciones externas:** `GET/POST/DELETE /api/v1/integrations/webhooks`, receptor firmado `POST /api/v1/integrations/webhooks/inbound`, `GET /api/v1/integrations/accounting/entries`, `GET /api/v1/integrations/payroll/periods` y `GET /api/v1/integrations/reports/summary`.
  - `tests/test_api_v1.py`: 6 pruebas cubriendo flujo exitoso, sin autenticación (`401`), rol/alcance sin permisos (`403`), payloads/parámetros inválidos (`400`), inexistentes (`404`), proveedores sin configurar (`503`) y error interno (`500`) sin fuga de trazas/BD.
- **Tests ejecutados:**
  - `compileall -q app`: OK (`exit=0`)
  - `unittest tests.test_api_v1 tests.test_security_hardening tests.test_permissions_audit tests.test_postgres_migration -v`: **24/24 OK** (`exit=0`)
  - `test_core.py`: **6/6 OK** (`exit=0`)
- **Siguiente paso:** Auditoría de código y seguridad en `feat/api-erp` por Codex (o fusión a `main` una vez aprobada).
- **No tocar:** `.env`, `instance/`, `__pycache__/`, ni contaminar la base de datos PostgreSQL 16 en vivo (`jardines`).
