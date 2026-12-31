# AGENTS.md — RAÍZ ERP (Jardines de la Costa S.A.S.)

Contexto compartido para agentes de código (Codex, Antigravity, etc.). **Lee este archivo antes de hacer cambios.**

## 1. Resumen del proyecto
- **Empresa:** Jardines de la Costa S.A.S. (NIT `900.657.271-4`, Cartagena de Indias, Colombia).
- **Ruta local:** `C:\Users\Acer\OneDrive\Desktop\CDG`
- **Repositorio:** `https://github.com/jesum0605-collab/ERP-JDC.git` (rama `main`).
- **Stack:** Flask 3.1 + PostgreSQL 16 (`psycopg 3` + `psycopg-pool`) + Jinja2 + Tailwind CSS (capa visual Stitch/RAÍZ) + ReportLab + `pypdf` + Waitress (`http://localhost:5000`).
- **Python venv:** `.venv\Scripts\python.exe`
- **Arranque local:** `start_erp.cmd` (incluye bucle de reinicio de Waitress: `Ctrl + C` → `N` recarga el servidor sin cerrar la ventana ni reiniciar PG16).
- **Idioma:** Toda la UI, mensajes, documentos PDF, commits y respuestas deben estar en **español**.

## 2. Reglas clave y no negociables
- **No contaminar la base de datos en vivo** (`jardines` en PostgreSQL 16) con datos falsos de prueba.
- **No imprimir, loguear ni commitear `.env`** ni secretos (`SECRET_KEY`, `DATABASE_URL`, `GEMINI_API_KEY`, etc.).
- **Cambios de estatus laboral** (vacaciones, incapacidad, suspensión, retiro/renuncia): todos requieren soporte documental y validación manual; el **reintegro** es automático al día siguiente de vencer (y no requiere soporte adicional).
- **Horas extra (Ley 2101 de 2021):** divisor dinámico según fecha (`230` antes de `2025-07-15`, `220` desde `2025-07-15`, `210` desde `2026-07-15`) y recargos (`1.25×`, `1.75×`, `2.00×`, `2.50×`).
- **Proyectos:** jerarquía `Cliente → Proyecto → Contrato/Otrosí → Frentes/Fases`. Avance exclusivo: *cantidades ejecutadas* **o** *tiempo pactado* (nunca ambos; solo `admin` cambia el método).
- **Cuadrillas:** vinculadas a un frente dentro de un proyecto; la hora de entrada de asistencia se sincroniza automáticamente con el horario de la cuadrilla/proyecto.
- **Permisos y funciones:** usar `has_permission()`, `has_any_permission()`, `has_function()` y `access_required(roles=..., permissions=..., functions=...)` de `app/utils.py`. Tanto la matriz de permisos (por rol e individual) como la matriz de funciones (`employee_functions` + `role_functions`) habilitan módulos y acciones reales.
- **UX simple:** este ERP lo usan personas comunes y operativas; priorizar formularios cortos, valores por defecto inteligentes y opciones avanzadas dentro de `<details>` plegables.

## 3. Mapa de módulos principales (`app/`)
- `app/db.py` — esquema y migraciones idempotentes aditivas en PostgreSQL 16 (42+ tablas, incluyendo `project_documents`, `employee_history_documents` y columnas de constructor en `document_templates`).
- `app/templates/base.html` — menú lateral reorganizado en 8 grupos: *Inicio, Operación y obras, Talento humano, Documentos, SST y calidad, Finanzas y nómina, Administración, Mi cuenta*.
- `app/projects.py` — clientes, proyectos, contratos, frentes, avance exclusivo y **documentación del proyecto** (`Facturas`, `Actas`, `Dossieres`, etc.).
- `app/employees.py` — empleados, contratistas, cuadrillas, perfil, filtros (`Sin ARL`, `Sin correo o celular`), **carga masiva de correos y celulares** (`/rrhh/empleados/contactos` y plantilla `/rrhh/empleados/contactos.csv` en tabla o pegado/CSV desde Excel) e **Historia laboral del colaborador** (`employee_history_documents`: carga, vista inline, descarga y borrado lógico; 8 categorías; máx 20 MB; visible en perfil y en *Mi perfil*; carga/borrado para gestión o función `hr.soportes`).
- `app/settings_store.py` — almacén centralizado `system_settings` (con cifrado autenticado derivado de `SECRET_KEY` para secretos y respaldo automático a `.env`) usado por SMTP, Twilio SMS y HMAC de webhooks.
- `app/communications.py` — módulo operativo **Comunicaciones** (`/comunicaciones`) separado de la configuración técnica: permite redactar y enviar todo tipo de **correos electrónicos** (HTML corporativo, CC/CCO, Reply-To, adjuntos subidos hasta 15 MB, documentos oficiales o cotizaciones PDF del ERP) y **SMS** a colaboradores (todos, por proyecto, por cuadrilla o selección manual), clientes, contratistas o destinatarios externos, con **18 campos de relleno automático** (`{nombre}`, `{nombre_completo}`, `{cedula}`, `{cargo}`, `{proyecto}`, `{cuadrilla}`, `{supervisor}`, `{eps}`, `{arl}`, etc.), vista previa en vivo y **9 plantillas sembradas + guardado de plantillas propias** (`communication_templates`).
- `app/attendance.py` — asistencia rápida de 1 clic (`Asistió · Tarde · Falta · Otro…`), horarios y tolerancias por obra.
- `app/hr.py` — novedades por corte (Ley 2101), nómina, volantes PDF, evaluaciones 9-Box, auto-activación y reintegro automático.
- `app/sst.py` — panel SST, validación de incapacidades con soporte, novedades de campo.
- `app/accounting.py` — PUC, partida doble con cuadre en vivo, causación automática, reportes PDF/CSV y lector de facturas opcional con Gemini (`google-genai`, `gemini-helium`, `POST /contabilidad/asientos/leer-factura-ia`).
- `app/documents.py` — motor PDF oficial en papel membretado (`jdc-letterhead.jpg`):
  - **Zona segura medida del membrete:** tinta superior hasta `y=669` (usar `y<=616` para cintillo, `y=592` título, `y=556` cuerpo); tinta inferior desde `y=53` (mantener contenido en `y>=84`).
  - **Metadatos PDF:** `_set_pdf_metadata()` estampa autor/usuario emisor y radicado.
  - **`CONDICIÓN DE VALIDEZ` selectiva:** activa en documentos externos/legales (`CER`, `REL`, `SUS`, `RET`, `COT`); desactivada en internos (`CIT`, `ACT`, `MEM`, `VAC`, `EPP`).
  - **Formatos SIG (`builtin:*` + certificado):** `CER`, `CIT`, `ACT` (paginación fila por fila sin tope de P/R), `SUS`, `MEM`, `VAC`, `RET` (casillas vectoriales `ZapfDingbats`), `EPP` (sin tope de ítems, `repeatRows=1`), `REL` (4 tipos en `/documentos/relacion-personal`).
  - **Constructor/Editor visual de plantillas:** `/documentos/plantillas/nueva` y `/documentos/plantillas/<id>/editar` (`body_text`, `custom_fields_json`, `prefix_code`, `require_validity_notice`, `template_kind='builder'`, vista previa en vivo en `template_form.html`). La carga de archivo quedó como opción avanzada plegable.
  - **Módulo de Cotizaciones y Catálogo con Códigos (`JDC-COM-COT-001`):** `/documentos/cotizaciones` (`quotations_list.html`) + `/documentos/cotizacion` (`quotation_form.html`). Incluye tablas `quotation_catalog_items` (precargado con 8 ítems `MANT-01`..`ASEO-01`, creación múltiple con código o autogeneración `SRV-XX`/`INS-XX` + integración automática de `materials`), `quotations` y `quotation_items`. Soporta búsqueda, estados (`Borrador`, `Enviada`, `Aprobada`, `Rechazada`, `Vencida`), edición, duplicación en 1 clic, descuento por línea o global, desglose separado `IVA 5%` / `IVA 19%` o `AIU`, total en letras (`SON: ... PESOS M/CTE`), guardado opcional de cliente/ítem desde el formulario y **conversión en 1 clic de cotización aprobada en Proyecto + Contrato + documento PDF en expediente**.
- `app/admin.py` — usuarios/roles, matriz de permisos, matriz de funciones, auditoría inmutable (con `actor_name` y `actor_username` en `metadata_json`) y consola de **configuración** **API e integraciones** (`/admin/integraciones`, solo `admin`/`gerencia`: SMTP, Twilio SMS, secreto HMAC, prueba en vivo SMTP, webhooks y diagnóstico GET; los envíos operativos se realizan en `/comunicaciones`).
- `app/api.py` — lookups internos, KPIs PDF/CSV y **API REST v1** (`/api/v1/*`) reutilizando autenticación, matriz de roles y alcance operativo del ERP: consultas (`employees`, `projects`, `crews`, `attendance`, `novelties`, `quotations`), mensajería exclusiva de **Correo (SMTP) y SMS (Twilio)** tanto individual (`POST /api/v1/messages/send`) como masiva a colaboradores (`POST /api/v1/messages/broadcast`: `all_active`, `project`, `crew`, `selected`, personalización `{nombre}`/`{colaborador}`, normalización de celulares colombianos `+57`, credenciales desde env y soporte `dry_run`) e integraciones externas (`webhooks`, receptor firmado HMAC-SHA256 `webhooks/inbound`, `accounting/entries`, `payroll/periods`, `reports/summary`). Tablas aditivas: `api_webhooks` y `api_outbound_messages`.

## 4. Verificación rápida
```powershell
$py = ".\.venv\Scripts\python.exe"
& $py -m compileall -q app
& $py -m unittest discover -s tests -q
& $py test_core.py
```
Última auditoría completa de cierre y endurecimiento de seguridad: `compileall` OK, `61/61` plantillas Jinja2 OK, `62/62` tests + `6/6` core OK, `FLASK_DEBUG=0`, `SECRET_KEY` criptográfica de 64 caracteres en `.env`, proxy confiable restringido a loopback (`TRUSTED_PROXY_IPS`), revocación inmediata de sesión al cambiar/restablecer clave (`pwd_fp`), control de rol y alcance por proyecto/cuadrilla en descarga y carga de documentos de proyecto (`_check_project_scope_access` con auditoría de rechazos), descargas inline con lista blanca estricta de MIME, protección universal contra *CSV Formula Injection* (`csv_safe` / `csv_safe_row` en asistencia, KPIs, contabilidad, RRHH, SST y recursos), API REST v1 + consola de configuración cifrada (`/admin/integraciones`) + módulo operativo de Comunicaciones (`/comunicaciones`) + carga masiva de correos y celulares (`/rrhh/empleados/contactos`) y `docker-compose.yml` endurecido (`POSTGRES_PASSWORD` obligatorio sin valor por defecto, PostgreSQL aislado en red interna y `erp` publicado solo en `127.0.0.1:5000`).

## 5. Estado actual / pendientes solo para salida a la nube
1. En producción con HTTPS, cambiar `SESSION_COOKIE_SECURE=0` → `1` en `.env`.
2. Para activar el lector de facturas IA en contabilidad: instalar `google-genai` en `.venv` (`requirements.txt` ya lo incluye) y definir `GEMINI_API_KEY` en `.env`.
3. Programar backup diario automático (`pg_dump`) de PostgreSQL 16 hacia Cloudflare R2 o Google Drive.
4. Dominio y despliegue (escenario recomendado en hoja de costos: Hetzner CX23, TRM `$3.500 COP/USD`).
5. Presentaciones ejecutivas disponibles: `presentacion_raiz_erp.html` (local) y Google Slides (`1WutiFjs_h7UsIUtyHb0qfdj6I3-7Y51lSQywyfYu17k`).

## 6. Convención de trabajo entre agentes
- Al iniciar una tarea, ejecuta `git status` y lee las secciones relevantes de este archivo.
- Al terminar un bloque de cambios, actualiza la sección 3 o 5 si cambió la arquitectura o un pendiente, y haz commit claro en español.

## 7. Protocolo de comunicación entre Antigravity y Codex
Todo agente (Antigravity o Codex) que intervenga en este repositorio **debe** cumplir estrictamente estos tres pasos:

1. **Antes de editar cualquier archivo:** leer `HANDOFF.md`, ejecutar `git status` y ejecutar `git log -1` para confirmar la rama activa, el último commit y el estado dejado por el agente anterior.
2. **Archivos prohibidos / protegidos:** no modificar ni versionar `.env`, `instance/` ni `__pycache__/`.
3. **Al terminar cada tarea:** ejecutar los tests del proyecto (ver sección 4), actualizar `HANDOFF.md` con todos sus campos fijos y hacer commit en la rama actual.
