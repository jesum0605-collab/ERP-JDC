# Publicación del ERP

## Estado actual

El proyecto incluye `Dockerfile`, `docker-compose.yml` y `/healthz` para desplegarlo en un VPS o servicio cloud. El contenedor usa Waitress con múltiples hilos y **PostgreSQL 16** como base de datos principal (`DATABASE_URL`) junto a un volumen persistente para archivos cargados (`/app/instance`).

## Antes de hacerlo público

1. Elegir el proveedor cloud y crear un servidor con disco persistente.
2. Configurar un dominio y HTTPS mediante un proxy como Caddy o Nginx.
3. Crear secretos nuevos para `SECRET_KEY`, `POSTGRES_PASSWORD` y `TELEMETRY_API_KEY`; nunca reutilizar los valores del equipo local.
4. Si vienes de una instalación previa con SQLite (`jardines.db`), migrar los datos a PostgreSQL usando `scripts/migrate_sqlite_to_postgres.py`.
5. Activar copias automáticas con `flask --app run.py backup-db` (genera respaldo con `pg_dump`) y probar restauración.

## Arranque en un servidor con Docker

```bash
cp .env.example .env
# Editar .env con secretos de producción y credenciales de PostgreSQL
docker compose up -d --build
curl http://127.0.0.1:5000/healthz
```

## Migración de datos desde SQLite a PostgreSQL

```bash
python scripts/migrate_sqlite_to_postgres.py --sqlite instance/jardines.db --postgres-url "$DATABASE_URL"
```

## Tiempo real

La API de telemetría ya recibe eventos reales con `X-API-Key`. La siguiente capa para operación cloud es publicar esos eventos mediante un broker/WebSocket compartido; no se habilita con una cola en memoria porque se perderían eventos al reiniciar o al usar más de una instancia.
