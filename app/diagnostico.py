"""Traduce los errores de la primera conexión con Google a "qué hacer" concreto.

Lo usa `python -m app.cli verificar`. Cada arreglo dice el paso exacto en Google Cloud Console, en el
calendario compartido o en el .env. Los errores imitados salen de la documentación oficial:
- Calendar: developers.google.com/workspace/calendar/api/guides/errors (401 authError, 403 *RateLimit*,
  404 notFound, 410 fullSyncRequired).
- Sheets: errores con "status" (NOT_FOUND, PERMISSION_DENIED) en vez de "errors[].reason".
- API sin habilitar: 403 "... API has not been used in project N before or it is disabled" con
  reason accessNotConfigured (Calendar) o SERVICE_DISABLED (Sheets).
- Tokens: invalid_grant, invalid_client, unauthorized_client (developers.google.com/identity/protocols/oauth2).
"""
from __future__ import annotations

import re

from .config import Config
from .google.errores import ErrorGoogle

CONSOLA = "console.cloud.google.com"


def _api_deshabilitada(e: ErrorGoogle) -> bool:
    texto = f"{e.mensaje} {e.razon}"
    return ("has not been used" in texto or "is disabled" in texto or "accessNotConfigured" in texto
            or "SERVICE_DISABLED" in texto)


def _proyecto(e: ErrorGoogle) -> str:
    m = re.search(r"project (\d+)", e.mensaje)
    return f" (proyecto {m.group(1)})" if m else ""


def arreglo_token(mensaje: str, config: Config, email: str = "") -> str:
    """Qué hacer cuando Google no da un token."""
    if config.modo_auth == "oauth":
        if "Todavía no se autorizó" in mensaje or "No hay refresh_token" in mensaje:
            return ("Arreglo: con el servidor andando, el dueño de la cuenta entra a /oauth/iniciar y autoriza "
                    "(una sola vez).")
        if "invalid_client" in mensaje:
            return ("Arreglo: GOOGLE_OAUTH_CLIENT_ID y GOOGLE_OAUTH_CLIENT_SECRET no coinciden. Copialos de nuevo "
                    f"de {CONSOLA} > APIs y servicios > Credenciales > ID de cliente de OAuth (tipo Aplicación web).")
        if "invalid_grant" in mensaje:
            return ("Arreglo: el permiso venció o fue revocado. Si la pantalla de consentimiento está en modo "
                    "Prueba, el refresh_token dura 7 días: publicala (APIs y servicios > Pantalla de consentimiento "
                    "de OAuth > Publicar app) y que el dueño autorice de nuevo en /oauth/iniciar.")
        return "Arreglo: que el dueño autorice de nuevo en /oauth/iniciar y revisá GOOGLE_OAUTH_* en el .env."
    # cuenta de servicio
    if "No existe el archivo" in mensaje:
        return ("Arreglo: descargá la clave en " + CONSOLA + " > IAM y administración > Cuentas de servicio > "
                "(la cuenta) > Claves > Agregar clave > Crear clave nueva > JSON, guardala fuera del repo y poné "
                "su ruta en GOOGLE_CREDENCIALES_JSON.")
    if "no es de una cuenta de servicio" in mensaje:
        return ("Arreglo: ese JSON es de un cliente OAuth, no de una cuenta de servicio. Bajá el de "
                "IAM y administración > Cuentas de servicio > Claves, o poné GOOGLE_MODO_AUTH=oauth.")
    if "no es un JSON válido" in mensaje or "clave privada" in mensaje:
        return ("Arreglo: el archivo está roto o editado. Descargá una clave nueva (Cuentas de servicio > Claves > "
                "Agregar clave > JSON) sin abrirla ni copiarla a mano.")
    if "unauthorized_client" in mensaje:
        return ("Arreglo: GOOGLE_IMPERSONAR necesita delegación de todo el dominio. En admin.google.com > Seguridad "
                "> Acceso y control de datos > Controles de API > Delegación de todo el dominio, agregá el ID de "
                f"cliente de la cuenta de servicio con los permisos: {','.join(config.scopes)}. Si el cliente no "
                "tiene Google Workspace, dejá GOOGLE_IMPERSONAR= vacío.")
    if "invalid_grant" in mensaje and ("iat" in mensaje or "exp" in mensaje or "short-lived" in mensaje):
        return ("Arreglo: la hora del servidor está corrida. Sincronizá el reloj (Windows: Configuración > Hora > "
                "Sincronizar ahora; Linux: timedatectl set-ntp true) y probá de nuevo.")
    if "invalid_grant" in mensaje or "invalid_client" in mensaje:
        return ("Arreglo: la clave de la cuenta de servicio fue borrada o desactivada. Creá una nueva en "
                "Cuentas de servicio > (la cuenta) > Claves > Agregar clave > JSON y actualizá "
                "GOOGLE_CREDENCIALES_JSON.")
    return "Arreglo: revisá GOOGLE_CREDENCIALES_JSON y que la cuenta de servicio siga existiendo en " + CONSOLA + "."


def arreglo_calendar(e: ErrorGoogle, config: Config, email: str = "") -> str:
    quien = email or "el email de la cuenta de servicio (client_email del JSON)"
    if _api_deshabilitada(e):
        return (f"Arreglo: habilitá la API en {CONSOLA} > APIs y servicios > Biblioteca > Google Calendar API > "
                f"Habilitar{_proyecto(e)}. Esperá 2-5 minutos y corré verificar de nuevo.")
    if e.estado == 404:
        if config.modo_auth == "cuenta_servicio":
            return (f"Arreglo: el calendario {config.calendar_id} no existe o no está compartido con {quien}. "
                    "En Google Calendar > Configuración del calendario > Compartir con determinadas personas > "
                    f"Agregar {quien} con permiso 'Hacer cambios en eventos'. Y revisá que CALENDAR_ID sea el de "
                    "Integrar el calendario > ID del calendario.")
        return (f"Arreglo: la cuenta que autorizó no ve el calendario {config.calendar_id}. Poné CALENDAR_ID=primary "
                "o el ID de Integrar el calendario > ID del calendario.")
    if e.estado == 403 and e.razon in ("rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"):
        return "Arreglo: se pasó el límite de pedidos de Google. Esperá unos minutos y corré verificar de nuevo."
    if e.estado in (401, 403):
        return (f"Arreglo: {quien} no tiene permiso de escritura. En Google Calendar > Configuración del calendario "
                f"> Compartir con determinadas personas, cambiá el permiso de {quien} a 'Hacer cambios en eventos'. "
                "Si el scope no alcanza, dejá GOOGLE_SCOPES con https://www.googleapis.com/auth/calendar.")
    return f"Arreglo: Google respondió {e.estado}; revisá CALENDAR_ID y probá de nuevo en unos minutos."


def arreglo_sheets(e: ErrorGoogle, config: Config, email: str = "") -> str:
    quien = email or "el email de la cuenta de servicio (client_email del JSON)"
    if _api_deshabilitada(e):
        return (f"Arreglo: habilitá la API en {CONSOLA} > APIs y servicios > Biblioteca > Google Sheets API > "
                f"Habilitar{_proyecto(e)}. Esperá 2-5 minutos y corré verificar de nuevo.")
    if e.estado == 404 or e.razon == "NOT_FOUND":
        return ("Arreglo: la planilla no existe. SHEETS_SPREADSHEET_ID=<lo que está entre /d/ y /edit en la URL de "
                f"la planilla> (hoy dice {config.spreadsheet_id}).")
    if e.estado in (401, 403):
        if config.modo_auth == "cuenta_servicio":
            return (f"Arreglo: compartí la planilla con {quien} como Editor (botón Compartir de la planilla, "
                    "desmarcar 'Notificar').")
        return "Arreglo: la cuenta que autorizó no puede editar la planilla; pedile al dueño que la comparta como Editor."
    if e.estado == 400:
        return ("Arreglo: SHEETS_SPREADSHEET_ID no es válido. Poné SHEETS_SPREADSHEET_ID=<lo que está entre /d/ y "
                "/edit en la URL de la planilla>.")
    return f"Arreglo: Google respondió {e.estado}; probá de nuevo en unos minutos."
