"""Configuración del plano, leída de variables de entorno (y de un archivo .env si existe).

Nunca se ponen claves en el código: todo sale del entorno. Ver `.env.example`.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SCOPES_POR_DEFECTO = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/spreadsheets",
]


def cargar_env(ruta: str | Path = ".env") -> None:
    """Carga un .env simple (CLAVE=valor). No pisa variables que ya estén definidas."""
    ruta = Path(ruta)
    if not ruta.is_file():
        return
    for linea in ruta.read_text(encoding="utf-8").splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, valor = linea.split("=", 1)
        valor = valor.strip().strip('"').strip("'")
        os.environ.setdefault(clave.strip(), valor)


class ErrorConfig(ValueError):
    """La configuración tiene valores con formato inválido. El mensaje trae un renglón por error con su arreglo."""

    def __init__(self, errores: list[str], archivo: str = ".env"):
        self.errores = errores
        super().__init__(f"La configuración ({archivo}) tiene {len(errores)} error(es):\n"
                         + "\n".join("  - " + e for e in errores))


VERDADEROS = ("1", "true", "si", "sí", "yes", "on")
FALSOS = ("0", "false", "no", "off")

# Zona IANA sugerida para cada desfase (lo que suele escribir un cliente: "UTC-3", "GMT-5", "-03:00").
ZONA_POR_DESFASE = {
    -3: "America/Argentina/Buenos_Aires",
    -4: "America/Caracas",
    -5: "America/Bogota",
    -6: "America/Mexico_City",
    0: "UTC",
    1: "Europe/Madrid",
}
ZONA_POR_PALABRA = {
    "argentina": "America/Argentina/Buenos_Aires", "buenos aires": "America/Argentina/Buenos_Aires",
    "mendoza": "America/Argentina/Mendoza", "cordoba": "America/Argentina/Cordoba",
    "uruguay": "America/Montevideo", "montevideo": "America/Montevideo", "chile": "America/Santiago",
    "santiago": "America/Santiago", "mexico": "America/Mexico_City", "colombia": "America/Bogota",
    "bogota": "America/Bogota", "peru": "America/Lima", "lima": "America/Lima", "españa": "Europe/Madrid",
    "espana": "Europe/Madrid", "madrid": "Europe/Madrid", "paraguay": "America/Asuncion",
    "bolivia": "America/La_Paz", "venezuela": "America/Caracas", "ecuador": "America/Guayaquil",
}


def sugerir_zona(valor: str) -> str:
    """Zona IANA que seguramente quiso poner el cliente (por defecto, la de Argentina)."""
    bajo = valor.strip().lower()
    for palabra, zona in ZONA_POR_PALABRA.items():
        if palabra in bajo:
            return zona
    m = re.search(r"([+-])\s*(\d{1,2})", bajo)
    if m:
        horas = int(m.group(2)) * (-1 if m.group(1) == "-" else 1)
        return ZONA_POR_DESFASE.get(horas, "America/Argentina/Buenos_Aires")
    return "America/Argentina/Buenos_Aires"


def id_de_planilla(valor: str) -> str | None:
    """Saca el ID de una URL de Google Sheets (lo que está entre /d/ y la barra siguiente)."""
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", valor)
    return m.group(1) if m else None


def id_de_calendario(valor: str) -> str | None:
    """Saca el ID de una URL de Google Calendar (las de "Integrar el calendario" traen ?src=ID)."""
    consulta = parse_qs(urlparse(valor).query)
    for clave in ("src", "cid"):
        if consulta.get(clave):
            return unquote(consulta[clave][0])
    return None


def validar_formato(v: dict[str, str]) -> list[str]:
    """Revisa el formato de cada variable leída del .env. Cada error dice el valor exacto a poner.

    `v` son las variables tal como vienen del entorno (solo las que están definidas).
    """
    errores: list[str] = []

    zona = (v.get("ZONA_HORARIA") or "").strip()
    if zona:
        try:
            ZoneInfo(zona)
            valida = "/" in zona or zona == "UTC"
        except (ZoneInfoNotFoundError, ValueError):
            valida = False
        if not valida:
            errores.append(
                f"ZONA_HORARIA={zona} no es una zona horaria válida (va el nombre de la zona, no el desfase). "
                f"Arreglo: poné ZONA_HORARIA={sugerir_zona(zona)}")

    modo = (v.get("GOOGLE_MODO_AUTH") or "").strip().lower()
    if modo and modo not in ("cuenta_servicio", "oauth"):
        errores.append(f"GOOGLE_MODO_AUTH={v['GOOGLE_MODO_AUTH']} no existe. "
                       "Arreglo: poné GOOGLE_MODO_AUTH=cuenta_servicio (robot del servidor) o GOOGLE_MODO_AUTH=oauth")

    planilla = (v.get("SHEETS_SPREADSHEET_ID") or "").strip()
    if planilla and not re.fullmatch(r"[A-Za-z0-9_-]+", planilla):
        sacado = id_de_planilla(planilla)
        if sacado:
            errores.append(f"SHEETS_SPREADSHEET_ID tiene la URL entera de la planilla y va solo el ID. "
                           f"Arreglo: poné SHEETS_SPREADSHEET_ID={sacado}")
        else:
            errores.append(f"SHEETS_SPREADSHEET_ID={planilla} no parece un ID de planilla (solo letras, números, - y _). "
                           "Arreglo: SHEETS_SPREADSHEET_ID=<lo que está entre /d/ y /edit en la URL de la planilla>")

    calendario = (v.get("CALENDAR_ID") or "").strip()
    if "CALENDAR_ID" in v and not calendario:
        errores.append("CALENDAR_ID está vacío. Arreglo: poné CALENDAR_ID=<ID del calendario compartido, "
                       "algo@group.calendar.google.com> (o CALENDAR_ID=primary si se autoriza con OAuth)")
    elif "/" in calendario or " " in calendario:
        sacado = id_de_calendario(calendario)
        if sacado:
            errores.append(f"CALENDAR_ID tiene una URL y va solo el ID del calendario. Arreglo: poné CALENDAR_ID={sacado}")
        else:
            errores.append(f"CALENDAR_ID={calendario} no es un ID de calendario. Arreglo: CALENDAR_ID=<el ID de "
                           "Configuración del calendario > Integrar el calendario > ID del calendario>")

    for clave in ("DEMO", "VERIFICAR_DISPONIBILIDAD", "SYNC_INMEDIATO", "SHEETS_ESPEJO_TURNOS"):
        valor = (v.get(clave) or "").strip().lower()
        if valor and valor not in VERDADEROS + FALSOS:
            errores.append(f"{clave}={v[clave]} tiene que ser true o false. Arreglo: poné {clave}=true o {clave}=false")

    for clave, defecto, tipo in (("CANAL_TTL_SEGUNDOS", "604800", int), ("CANAL_MARGEN_HORAS", "24", int),
                                 ("HTTP_REINTENTOS", "3", int), ("HTTP_TIMEOUT_SEGUNDOS", "20", float)):
        valor = (v.get(clave) or "").strip()
        if not valor:
            continue
        try:
            tipo(valor)
        except ValueError:
            errores.append(f"{clave}={valor} tiene que ser un número sin unidades. Arreglo: poné {clave}={defecto}")

    webhook = (v.get("WEBHOOK_URL") or "").strip()
    if webhook and not webhook.startswith("https://"):
        errores.append(f"WEBHOOK_URL={webhook}: Google solo avisa a direcciones https públicas. "
                       "Arreglo: dejá WEBHOOK_URL= vacío (sin push) o poné WEBHOOK_URL=https://<dominio>/webhooks/calendar")
    return errores


VARIABLES = ("DEMO", "GOOGLE_MODO_AUTH", "ZONA_HORARIA", "SHEETS_SPREADSHEET_ID", "CALENDAR_ID",
             "VERIFICAR_DISPONIBILIDAD", "SYNC_INMEDIATO", "SHEETS_ESPEJO_TURNOS", "CANAL_TTL_SEGUNDOS",
             "CANAL_MARGEN_HORAS", "HTTP_REINTENTOS", "HTTP_TIMEOUT_SEGUNDOS", "WEBHOOK_URL")


def _bool(valor: str | None, defecto: bool) -> bool:
    if valor is None or valor.strip() == "":
        return defecto
    return valor.strip().lower() in ("1", "true", "si", "sí", "yes", "on")


def _lista(valor: str | None, defecto: list[str]) -> list[str]:
    if not valor:
        return list(defecto)
    return [p.strip() for p in valor.replace(",", " ").split() if p.strip()]


@dataclass
class Config:
    # Modo demo: usa el simulador local de Google (sin internet ni cuentas).
    demo: bool = True
    # "cuenta_servicio" (JSON de cuenta de servicio) u "oauth" (usuario autoriza con su cuenta).
    modo_auth: str = "cuenta_servicio"
    credenciales_json: str = ""
    impersonar: str = ""  # solo Google Workspace con delegación de dominio
    oauth_client_id: str = ""
    oauth_client_secret: str = ""
    oauth_redirect_uri: str = "http://127.0.0.1:8000/oauth/callback"
    scopes: list[str] = field(default_factory=lambda: list(SCOPES_POR_DEFECTO))

    calendar_id: str = "primary"
    zona_horaria: str = "America/Argentina/Buenos_Aires"
    spreadsheet_id: str = ""
    hoja_turnos: str = "Turnos"
    hoja_reporte: str = "Reporte semanal"

    db_ruta: str = "datos/plano.db"
    # Solo modo demo: archivo donde el Google simulado guarda su estado ("" = solo en memoria).
    simulador_ruta: str = ""
    api_key: str = ""

    webhook_url: str = ""
    webhook_token: str = ""
    canal_ttl_segundos: int = 7 * 24 * 3600
    canal_margen_horas: int = 24

    sync_inmediato: bool = True
    verificar_disponibilidad: bool = True
    sheets_espejo_turnos: bool = True

    calendar_base_url: str = "https://www.googleapis.com/calendar/v3"
    sheets_base_url: str = "https://sheets.googleapis.com/v4"
    token_url: str = "https://oauth2.googleapis.com/token"
    auth_url: str = "https://accounts.google.com/o/oauth2/v2/auth"
    timeout_segundos: float = 20.0
    reintentos: int = 3

    log_nivel: str = "INFO"

    @classmethod
    def desde_entorno(cls, archivo_env: str | Path | None = ".env") -> "Config":
        if archivo_env:
            cargar_env(archivo_env)
        e = os.environ.get
        errores = validar_formato({k: os.environ[k] for k in VARIABLES if k in os.environ})
        if errores:
            raise ErrorConfig(errores, str(archivo_env or "entorno"))
        demo = _bool(e("DEMO"), True)
        return cls(
            demo=demo,
            modo_auth=(e("GOOGLE_MODO_AUTH") or "cuenta_servicio").strip().lower(),
            credenciales_json=e("GOOGLE_CREDENCIALES_JSON", ""),
            impersonar=e("GOOGLE_IMPERSONAR", ""),
            oauth_client_id=e("GOOGLE_OAUTH_CLIENT_ID", ""),
            oauth_client_secret=e("GOOGLE_OAUTH_CLIENT_SECRET", ""),
            oauth_redirect_uri=e("GOOGLE_OAUTH_REDIRECT_URI", cls.oauth_redirect_uri),
            scopes=_lista(e("GOOGLE_SCOPES"), SCOPES_POR_DEFECTO),
            calendar_id=e("CALENDAR_ID", "primary"),
            zona_horaria=e("ZONA_HORARIA", cls.zona_horaria),
            spreadsheet_id=e("SHEETS_SPREADSHEET_ID", "planilla-demo" if demo else ""),
            hoja_turnos=e("SHEETS_HOJA_TURNOS", "Turnos"),
            hoja_reporte=e("SHEETS_HOJA_REPORTE", "Reporte semanal"),
            db_ruta=e("DB_RUTA", "datos/plano.db"),
            simulador_ruta=e("SIMULADOR_RUTA", "datos/simulador.json"),
            api_key=e("API_KEY", ""),
            webhook_url=e("WEBHOOK_URL", ""),
            webhook_token=e("WEBHOOK_TOKEN", ""),
            canal_ttl_segundos=int(e("CANAL_TTL_SEGUNDOS", str(7 * 24 * 3600))),
            canal_margen_horas=int(e("CANAL_MARGEN_HORAS", "24")),
            sync_inmediato=_bool(e("SYNC_INMEDIATO"), True),
            verificar_disponibilidad=_bool(e("VERIFICAR_DISPONIBILIDAD"), True),
            sheets_espejo_turnos=_bool(e("SHEETS_ESPEJO_TURNOS"), True),
            timeout_segundos=float(e("HTTP_TIMEOUT_SEGUNDOS", "20")),
            reintentos=int(e("HTTP_REINTENTOS", "3")),
            log_nivel=e("LOG_NIVEL", "INFO"),
        )

    def problemas(self) -> list[str]:
        """Devuelve la lista de cosas que faltan para usar Google de verdad (vacía si está todo)."""
        if self.demo:
            return []
        faltan: list[str] = []
        if self.modo_auth == "cuenta_servicio":
            if not self.credenciales_json:
                faltan.append("GOOGLE_CREDENCIALES_JSON (ruta al JSON de la cuenta de servicio). Arreglo: "
                              "GOOGLE_CREDENCIALES_JSON=<ruta al JSON descargado en Cuentas de servicio > Claves>")
            elif not Path(self.credenciales_json).is_file():
                faltan.append(f"No existe el archivo {self.credenciales_json}. Arreglo: copiá ahí el JSON de la "
                              "cuenta de servicio o corregí la ruta en GOOGLE_CREDENCIALES_JSON")
            if self.calendar_id.strip().lower() == "primary" and not self.impersonar:
                faltan.append("CALENDAR_ID=primary con cuenta de servicio es el calendario propio del robot, no el "
                              "del cliente. Arreglo: CALENDAR_ID=<ID del calendario compartido con la cuenta de "
                              "servicio, algo@group.calendar.google.com o el Gmail del dueño>")
        elif self.modo_auth == "oauth":
            if not self.oauth_client_id:
                faltan.append("GOOGLE_OAUTH_CLIENT_ID")
            if not self.oauth_client_secret:
                faltan.append("GOOGLE_OAUTH_CLIENT_SECRET")
        else:
            faltan.append("GOOGLE_MODO_AUTH debe ser 'cuenta_servicio' u 'oauth'")
        if not self.spreadsheet_id:
            faltan.append("SHEETS_SPREADSHEET_ID (si vas a usar Sheets)")
        return faltan


def configurar_logs(nivel: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, nivel.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    # httpx loguea cada petición en INFO con la URL completa; lo bajamos a WARNING.
    logging.getLogger("httpx").setLevel(logging.WARNING)
