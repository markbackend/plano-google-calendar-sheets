"""Arma todas las piezas (base, autenticación, clientes de Google, sincronizador) según la configuración."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

import httpx

from .config import Config
from .db import Repositorio
from .google.auth import CuentaServicio, OAuthUsuario
from .google.calendar import CalendarAPI
from .google.cliente import ClienteGoogle
from .google.sheets import SheetsAPI
from .simulador import SimuladorGoogle
from .sync import GestorCanales, Sincronizador
from .tiempo import ahora_utc

log = logging.getLogger("servicios")


@dataclass
class Servicios:
    config: Config
    repo: Repositorio
    http: httpx.Client
    auth: CuentaServicio | OAuthUsuario
    calendar: CalendarAPI
    sheets: SheetsAPI
    sincronizador: Sincronizador
    canales: GestorCanales
    simulador: SimuladorGoogle | None = None

    @property
    def oauth(self) -> OAuthUsuario | None:
        return self.auth if isinstance(self.auth, OAuthUsuario) else None

    def cerrar(self) -> None:
        self.http.close()


def crear_servicios(
    config: Config,
    transporte: httpx.BaseTransport | None = None,
    simulador: SimuladorGoogle | None = None,
    espera: Callable[[float], None] = time.sleep,
    reloj: Callable[[], datetime] = ahora_utc,
) -> Servicios:
    """Crea los servicios. En modo demo todo el tráfico va al simulador local (nada sale a internet).

    `reloj` es la hora de las modificaciones locales (las pruebas pasan uno falso).
    """
    repo = Repositorio(config.db_ruta, zona=config.zona_horaria, reloj=reloj)
    info_demo = None
    if config.demo:
        simulador = simulador or SimuladorGoogle(ruta_estado=config.simulador_ruta or None)
        transporte = transporte or httpx.MockTransport(simulador.manejar)
        if config.modo_auth != "oauth":
            info_demo = simulador.cuenta_servicio_demo()
        log.warning("MODO DEMO: se usa el simulador local de Google, no se conecta a cuentas reales")
    else:
        faltan = config.problemas()
        if faltan:
            log.warning("Configuración incompleta: %s", "; ".join(faltan))

    http = httpx.Client(transport=transporte, timeout=config.timeout_segundos)

    if config.modo_auth == "oauth":
        auth: CuentaServicio | OAuthUsuario = OAuthUsuario(
            config.oauth_client_id or ("demo-client" if config.demo else ""),
            config.oauth_client_secret or ("demo-secret" if config.demo else ""),
            config.oauth_redirect_uri,
            config.scopes,
            http,
            almacen=repo,
            token_url=config.token_url,
            auth_url=config.auth_url,
        )
    elif info_demo is not None:
        auth = CuentaServicio(info_demo, config.scopes, http, token_url=config.token_url)
    else:
        auth = CuentaServicio.desde_archivo(
            config.credenciales_json, scopes=config.scopes, http=http,
            token_url=config.token_url, sujeto=config.impersonar,
        )

    cliente = ClienteGoogle(http, auth, reintentos=config.reintentos, espera=espera)
    calendar = CalendarAPI(cliente, config.calendar_base_url)
    sheets = SheetsAPI(cliente, config.sheets_base_url)
    sincronizador = Sincronizador(repo, calendar, config.calendar_id, config.zona_horaria)
    canales = GestorCanales(
        repo, calendar, config.calendar_id, config.webhook_url, config.webhook_token, config.canal_ttl_segundos
    )
    return Servicios(config, repo, http, auth, calendar, sheets, sincronizador, canales, simulador)
