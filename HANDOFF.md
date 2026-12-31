# HANDOFF.md — Relevos Antigravity ↔ Codex

- **Último agente:** Antigravity
- **Estado:** Listo para iniciar desarrollo en la rama `feat/api-erp` (protocolo de relevo configurado).
- **Rama y commit:** `feat/api-erp` (basada en `main` @ `f4e89f9`; commit de configuración de protocolo y `HANDOFF.md`).
- **Qué se cambió:**
  - Se creó la rama `feat/api-erp` a partir de `main` (`f4e89f9`).
  - Se agregó la sección `7. Protocolo de comunicación entre Antigravity y Codex` al final de `AGENTS.md`.
  - Se creó `HANDOFF.md` en la raíz del repositorio con la plantilla de campos fijos para relevos.
- **Tests ejecutados:** Sin cambios de código Python en este commit; última batería completa verificada sobre la base `f4e89f9`: `compileall -q app` OK, `50/50` tests unitarios (`tests/`) OK y `6/6` `test_core.py` OK.
- **Siguiente paso:** Definir e implementar los endpoints/cambios solicitados para la API del ERP en `feat/api-erp`, siguiendo `AGENTS.md` y el protocolo de relevo.
- **No tocar:** `.env`, `instance/`, `__pycache__/`, ni contaminar la base de datos PostgreSQL 16 en vivo (`jardines`).
