# HANDOFF.md — Relevos Antigravity ↔ Codex

- **Último agente:** Antigravity
- **Estado:** Integrado en `main` (API REST v1 + panel `/admin/integraciones` verificados y fusionados).
- **Rama y commit:** `feat/api-erp` → fusionada en `main` con `--no-ff` (ver `git log -2 --oneline`).
- **Qué se cambió:**
  - `app/api.py`: validación booleana estricta en `dry_run` (`POST /api/v1/messages/send`) e `is_active` (`POST /api/v1/integrations/webhooks`) para rechazar strings como `"false"` con HTTP `400`.
  - `app/admin.py`: nueva vista `GET /admin/integraciones` (`admin` y `gerencia`) mostrando estado booleano de conectores (sin exponer secretos), webhooks registrados, últimos 20 envíos y roles disponibles.
  - `app/templates/admin/integrations.html`: panel interactivo Stitch/RAÍZ con estado de proveedores, explorador de consultas REST en vivo, formulario de mensajería (`notification`/`email`/`whatsapp`/`sms` con `dry_run` por defecto), gestión de webhooks y guía técnica plegable.
  - `app/templates/base.html`: enlace **API e integraciones** en el grupo *Administración* del menú lateral (visible solo para `admin` y `gerencia`).
  - `.env.example`: referencia comentada de variables opcionales para SMTP, WhatsApp, Twilio SMS y `ERP_WEBHOOK_SECRET` (no se tocó `.env`).
  - `tests/test_api_v1.py`: pruebas adicionales para booleanos inválidos (`400`) y control de acceso en `/admin/integraciones` (`200` admin, `403` jardinero).
  - `AGENTS.md`: documentación actualizada con `app/api.py`, `/admin/integraciones` y métricas de verificación vigentes.
- **Tests ejecutados:**
  - `compileall -q app`: OK (`exit=0`)
  - Compilación de plantillas Jinja2: **59/59 OK** (`exit=0`)
  - `unittest discover -s tests -v`: **57/57 OK** (`exit=0`)
  - `test_core.py`: **6/6 OK** (`exit=0`)
- **Siguiente paso:** Reiniciar Waitress (`Ctrl + C` → `N` en `start_erp.cmd`) para cargar las nuevas rutas en vivo; opcionalmente configurar credenciales reales en `.env` (`SMTP_*`, `WHATSAPP_API_*`, `TWILIO_*`, `ERP_WEBHOOK_SECRET`) cuando se activen proveedores externos.
- **No tocar:** `.env`, `instance/`, `__pycache__/`, ni contaminar la base de datos PostgreSQL 16 en vivo (`jardines`).
