# HANDOFF.md — Relevos Antigravity ↔ Codex

- **Último agente:** Antigravity
- **Estado:** Listo en `main` (mensajería exclusiva Correo/SMS + envíos masivos a colaboradores verificados).
- **Rama y commit:** `main` (sobre merge `d9095fc`; ver último commit en `git log -1 --oneline`).
- **Qué se cambió:**
  - `app/api.py`: mensajería API restringida exclusivamente a `email` (SMTP) y `sms` (Twilio); eliminados `whatsapp` y `notification`. Se implementó envío real de SMS vía Twilio REST (`urllib.request`), envío SMTP por lote reutilizando una conexión (`_dispatch_smtp_batch`), normalización automática de celulares colombianos (`+57`), personalización segura `{nombre}`/`{colaborador}` y nuevo endpoint masivo `POST /api/v1/messages/broadcast` (`all_active`, `project`, `crew`, `selected`, máx. 500 por lote, deduplicación, lista de omitidos y auditoría consolidada).
  - `app/admin.py`: `/admin/integraciones` actualizado para mostrar solo `Correo SMTP`, `SMS (Twilio)` y `Webhook HMAC`, junto con conteo de colaboradores con correo/celular y listas de colaboradores, proyectos y cuadrillas activas.
  - `app/templates/admin/integrations.html`: formulario unificado de envío masivo e individual (Correo y SMS), buscador en vivo con checkboxes para selección manual, botón para insertar `{nombre}`, contador de caracteres (480 para SMS / 2000 para correo) y resumen de lote procesado.
  - `.env.example`: removidas variables de WhatsApp y añadida `DEFAULT_SMS_COUNTRY_CODE=+57` (`.env` intacto).
  - `tests/test_api_v1.py`: pruebas actualizadas y ampliadas cubriendo rechazo de canales eliminados (`400`), envío real Twilio mockeado, normalización `+57`, masivos por todos/cuadrilla/proyecto/selección, `no_valid_recipients` (`400`), `provider_not_configured` (`503`) y verificación del panel `/admin/integraciones`.
  - `AGENTS.md`: documentación actualizada.
- **Tests ejecutados:**
  - `compileall -q app`: OK (`exit=0`)
  - Compilación de plantillas Jinja2: **59/59 OK** (`exit=0`)
  - `unittest tests.test_api_v1 tests.test_security_hardening tests.test_permissions_audit tests.test_postgres_migration -v`: **26/26 OK** (`exit=0`)
  - `test_core.py`: **6/6 OK** (`exit=0`)
- **Siguiente paso:** Reiniciar Waitress (`Ctrl + C` → `N` en `start_erp.cmd`) y, cuando quieras enviar en real, completar `SMTP_*` y `TWILIO_*` en `.env`.
- **No tocar:** `.env`, `instance/`, `__pycache__/`, ni contaminar la base de datos PostgreSQL 16 en vivo (`jardines`).
