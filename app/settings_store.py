"""Almacén centralizado de configuración de integraciones (BD con respaldo en variables de entorno).

Permite configurar SMTP, Twilio SMS y secreto HMAC de webhooks directamente desde
el módulo administrativo `/admin/integraciones` sin editar ni exponer `.env`, cifrando
las credenciales sensibles en reposo con una llave derivada de `SECRET_KEY`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets

from flask import current_app

from .db import execute, fetch_all, fetch_one

SECRET_SETTING_KEYS = {
    "SMTP_PASSWORD",
    "TWILIO_AUTH_TOKEN",
    "ERP_WEBHOOK_SECRET",
}

ALLOWED_SETTING_KEYS = {
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USE_TLS",
    "SMTP_USER",
    "SMTP_PASSWORD",
    "SMTP_FROM",
    "SMTP_REPLY_TO",
    "TWILIO_ACCOUNT_SID",
    "TWILIO_AUTH_TOKEN",
    "TWILIO_FROM_SMS",
    "DEFAULT_SMS_COUNTRY_CODE",
    "ERP_WEBHOOK_SECRET",
}

_ENC_PREFIX = "enc:v1:"


def _derive_keys() -> tuple[bytes, bytes]:
    raw_secret = (current_app.config.get("SECRET_KEY") or "raiz-fallback-key").encode("utf-8")
    enc_key = hashlib.sha256(b"raiz-settings-enc|" + raw_secret).digest()
    mac_key = hashlib.sha256(b"raiz-settings-mac|" + raw_secret).digest()
    return enc_key, mac_key


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def _encrypt_value(plaintext: str) -> str:
    if not plaintext:
        return ""
    enc_key, mac_key = _derive_keys()
    raw = plaintext.encode("utf-8")
    nonce = secrets.token_bytes(16)
    stream = _keystream(enc_key, nonce, len(raw))
    cipher = bytes(a ^ b for a, b in zip(raw, stream))
    tag = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()[:16]
    token = base64.urlsafe_b64encode(nonce + tag + cipher).decode("ascii")
    return _ENC_PREFIX + token


def _decrypt_value(stored: str) -> str:
    if not stored:
        return ""
    if not stored.startswith(_ENC_PREFIX):
        return stored
    enc_key, mac_key = _derive_keys()
    try:
        blob = base64.urlsafe_b64decode(stored[len(_ENC_PREFIX):].encode("ascii"))
        if len(blob) < 32:
            return ""
        nonce, tag, cipher = blob[:16], blob[16:32], blob[32:]
        expected = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(tag, expected):
            return ""
        stream = _keystream(enc_key, nonce, len(cipher))
        return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")
    except Exception:
        return ""


def get_setting(key: str, default: str = "") -> str:
    """Obtiene un parámetro desde `system_settings` y, si no existe o está vacío, cae a `app.config` / `os.getenv`."""
    try:
        row = fetch_one("SELECT setting_value, is_secret FROM system_settings WHERE setting_key = %s", (key,))
    except Exception:
        row = None
    if row is not None and row["setting_value"] is not None:
        val = _decrypt_value(row["setting_value"]) if row["is_secret"] else str(row["setting_value"])
        if val != "":
            return val
    cfg_val = current_app.config.get(key)
    if cfg_val not in (None, ""):
        return str(cfg_val)
    env_val = os.getenv(key)
    if env_val not in (None, ""):
        return str(env_val)
    return default


def get_all_public_settings() -> dict:
    """Devuelve valores no secretos y banderas `has_<secret>` (nunca expone secretos)."""
    try:
        rows = {r["setting_key"]: r for r in fetch_all("SELECT setting_key, setting_value, is_secret FROM system_settings")}
    except Exception:
        rows = {}
    out = {}
    for key in ALLOWED_SETTING_KEYS:
        val = get_setting(key, "")
        if key in SECRET_SETTING_KEYS:
            out[key] = ""
            out[f"has_{key.lower()}"] = bool(val.strip())
            out[f"source_{key.lower()}"] = "db" if (key in rows and rows[key]["setting_value"]) else ("env" if val.strip() else "none")
        else:
            out[key] = val
    if not out.get("SMTP_PORT"):
        out["SMTP_PORT"] = "587"
    if out.get("SMTP_USE_TLS") == "":
        out["SMTP_USE_TLS"] = "1"
    if not out.get("DEFAULT_SMS_COUNTRY_CODE"):
        out["DEFAULT_SMS_COUNTRY_CODE"] = "+57"
    return out


def save_settings(updates: dict[str, str], user_id: int | None = None) -> list[str]:
    """Guarda parámetros permitidos; los secretos vacíos conservan el valor actual salvo `clear_<key>`."""
    changed = []
    for key, raw_val in updates.items():
        if key not in ALLOWED_SETTING_KEYS:
            continue
        val = "" if raw_val is None else str(raw_val).strip()
        is_secret = 1 if key in SECRET_SETTING_KEYS else 0
        if is_secret and val == "":
            # No sobrescribir secreto existente cuando el campo password se deja en blanco en la UI
            continue
        stored_val = _encrypt_value(val) if (is_secret and val) else val
        execute(
            """
            INSERT INTO system_settings (setting_key, setting_value, is_secret, updated_by, updated_at)
            VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP)
            ON CONFLICT (setting_key) DO UPDATE SET
                setting_value = EXCLUDED.setting_value,
                is_secret = EXCLUDED.is_secret,
                updated_by = EXCLUDED.updated_by,
                updated_at = CURRENT_TIMESTAMP
            """,
            (key, stored_val, is_secret, user_id),
        )
        changed.append(key)
    return changed


def clear_setting(key: str):
    if key in ALLOWED_SETTING_KEYS:
        execute("DELETE FROM system_settings WHERE setting_key = %s", (key,))


def get_smtp_config() -> dict | None:
    host = get_setting("SMTP_HOST", "").strip()
    if not host:
        return None
    try:
        port = int(get_setting("SMTP_PORT", "587").strip() or "587")
    except ValueError:
        port = 587
    user = get_setting("SMTP_USER", "").strip()
    password = get_setting("SMTP_PASSWORD", "")
    sender = get_setting("SMTP_FROM", user or "no-reply@jardinesdelacosta.local").strip()
    reply_to = get_setting("SMTP_REPLY_TO", "").strip()
    use_tls = get_setting("SMTP_USE_TLS", "1").strip() != "0"
    return {
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "sender": sender,
        "reply_to": reply_to,
        "use_tls": use_tls,
    }


def get_twilio_config() -> dict | None:
    sid = get_setting("TWILIO_ACCOUNT_SID", "").strip()
    token = get_setting("TWILIO_AUTH_TOKEN", "").strip()
    from_num = get_setting("TWILIO_FROM_SMS", "").strip()
    if not sid or not token or not from_num:
        return None
    return {
        "sid": sid,
        "token": token,
        "from_num": from_num,
        "country_code": get_setting("DEFAULT_SMS_COUNTRY_CODE", "+57").strip() or "+57",
    }


def get_webhook_secret() -> str:
    return get_setting("ERP_WEBHOOK_SECRET", "").strip()
