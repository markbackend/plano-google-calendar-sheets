"""Configuración del plano, leída de variables de entorno (y de un archivo .env si existe).

Nunca se ponen claves en el código: todo sale del entorno. Ver `.env.example`.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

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
                faltan.append("GOOGLE_CREDENCIALES_JSON (ruta al JSON de la cuenta de servicio)")
            elif not Path(self.credenciales_json).is_file():
                faltan.append(f"No existe el archivo {self.credenciales_json}")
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
