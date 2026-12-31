# HANDOFF.md — Relevos Antigravity ↔ Codex

- **Último agente:** Antigravity
- **Estado:** Listo en `main` (carga masiva de contactos, consola de configuración `/admin/integraciones`, módulo `/comunicaciones` y mejoras de PDFs verificados).
- **Rama y commit:** `main` (sobre `a99f6e2`; ver último commit en `git log -1 --oneline`).
- **Qué se cambió:**
  - `app/employees.py` + `app/templates/employees/profile.html`: nuevo endpoint `POST /rrhh/empleados/<id>/mi-contacto` para que el propio colaborador (o RR.HH./admin) registre o actualice su correo y celular desde **Mi perfil** (bloque visible automáticamente cuando falta alguno), reflejándose al instante en Comunicaciones y auditado en `audit_log`.
  - `app/communications.py` + `app/templates/communications/index.html`: campo siempre visible **También enviar a otro(s) correo(s) o celular(es) al momento** (`extra_recipients`) para añadir destinos libres sin cambiar de audiencia.
  - `tests/test_communications_and_contacts.py`: nueva prueba `test_collaborator_self_contact_update_and_extra_recipients` (auto-registro, bloqueo `403` para terceros, reflejo en `/comunicaciones` y envío con `extra_recipients`).
  - (Sobre `e14e2e5`: carga masiva de contactos, consola de configuración `/admin/integraciones`, módulo `/comunicaciones` y mejoras PDF).
- **Tests ejecutados:**
  - `compileall -q app`: OK (`exit=0`)
  - Compilación de plantillas Jinja2: **61/61 OK** (`exit=0`)
  - `unittest tests.test_communications_and_contacts -v`: **5/5 OK** (`exit=0`)
- **Siguiente paso:** Reiniciar Waitress (`Ctrl + C` → `N` en `start_erp.cmd`), cargar correos/celulares en **Personal → Correos y celulares** y configurar SMTP/SMS directamente desde **Administración → API e integraciones**.
- **No tocar:** `.env`, `instance/`, `__pycache__/`, ni contaminar la base de datos PostgreSQL 16 en vivo (`jardines`).
