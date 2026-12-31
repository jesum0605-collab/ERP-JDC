# HANDOFF.md — Relevos Antigravity ↔ Codex

- **Último agente:** Antigravity
- **Estado:** Listo en `main` (mensajería exclusiva Correo/SMS + envíos masivos a colaboradores verificados).
- **Rama y commit:** `main` (sobre merge `d9095fc`; ver último commit en `git log -1 --oneline`).
- **Qué se cambió:**
  - `app/templates/admin/integrations.html`: agregados 5 botones de plantillas rápidas en 1 clic (*Turno*, *Corte / Nómina*, *Jornada SST*, *Dotación / EPP*, *Reunión*) con `{nombre}` en el formulario de envío masivo/individual.
  - (Sobre `5bd1b0a`: mensajería exclusiva Correo/SMS + `POST /api/v1/messages/broadcast` + panel `/admin/integraciones`).
- **Tests ejecutados:**
  - Compilación de plantillas Jinja2: **59/59 OK** (`exit=0`)
  - `unittest tests.test_api_v1 -v`: **8/8 OK** (`exit=0`)
- **Siguiente paso:** Reiniciar Waitress (`Ctrl + C` → `N` en `start_erp.cmd`) y, cuando quieras enviar en real, completar `SMTP_*` y `TWILIO_*` en `.env`.
- **No tocar:** `.env`, `instance/`, `__pycache__/`, ni contaminar la base de datos PostgreSQL 16 en vivo (`jardines`).
