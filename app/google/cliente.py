"""Cliente HTTP base para las APIs de Google: agrega el token, reintenta y traduce errores."""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Protocol

import httpx

from .errores import ErrorGoogle

log = logging.getLogger("google.http")

# Estados que vale la pena reintentar (cuota y errores temporales del lado de Google).
ESTADOS_REINTENTABLES = {429, 500, 502, 503, 504}
RAZONES_CUOTA = {"rateLimitExceeded", "userRateLimitExceeded"}


class ProveedorToken(Protocol):
    def token(self) -> str: ...

    def invalidar(self) -> None: ...


def extraer_error(resp: httpx.Response) -> tuple[str, str]:
    """Saca (mensaje, razón) del formato de error de Google: {"error": {"message", "errors": [{"reason"}]}}."""
    try:
        datos = resp.json()
    except ValueError:
        return (resp.text[:200] or resp.reason_phrase), ""
    error = datos.get("error") if isinstance(datos, dict) else None
    if isinstance(error, dict):
        razon = ""
        errores = error.get("errors") or []
        if errores and isinstance(errores[0], dict):
            razon = errores[0].get("reason", "")
        return error.get("message", resp.reason_phrase), razon or error.get("status", "")
    if isinstance(error, str):  # formato del endpoint de tokens
        return datos.get("error_description", error), error
    return resp.reason_phrase, ""


class ClienteGoogle:
    def __init__(
        self,
        http: httpx.Client,
        auth: ProveedorToken,
        reintentos: int = 3,
        espera: Callable[[float], None] = time.sleep,
        base_espera: float = 0.5,
    ):
        self.http = http
        self.auth = auth
        self.reintentos = reintentos
        self.espera = espera
        self.base_espera = base_espera

    def pedir(
        self,
        metodo: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> dict[str, Any]:
        """Hace la petición y devuelve el JSON (o {} si no hay cuerpo). Lanza ErrorGoogle si falla."""
        intento = 0
        token_renovado = False
        while True:
            cabeceras = {"Authorization": f"Bearer {self.auth.token()}"}
            try:
                resp = self.http.request(metodo, url, params=params, json=json, headers=cabeceras)
            except httpx.TransportError as e:
                if intento < self.reintentos:
                    self._esperar(intento, f"error de red: {e}")
                    intento += 1
                    continue
                raise ErrorGoogle(0, f"Error de red hablando con Google: {e}") from e

            log.debug("%s %s -> %s", metodo, resp.request.url.path, resp.status_code)

            if resp.status_code == 401 and not token_renovado:
                # El token venció o fue revocado: pedimos uno nuevo una sola vez.
                log.info("Google respondió 401; se renueva el token y se reintenta")
                self.auth.invalidar()
                token_renovado = True
                continue

            if resp.is_success:
                if not resp.content:
                    return {}
                return resp.json()

            mensaje, razon = extraer_error(resp)
            reintentable = resp.status_code in ESTADOS_REINTENTABLES or (
                resp.status_code == 403 and razon in RAZONES_CUOTA
            )
            if reintentable and intento < self.reintentos:
                self._esperar(intento, f"{resp.status_code} {mensaje}")
                intento += 1
                continue
            log.warning("%s %s falló: %s %s (%s)", metodo, resp.request.url.path, resp.status_code, mensaje, razon)
            raise ErrorGoogle(resp.status_code, mensaje, razon)

    def _esperar(self, intento: int, motivo: str) -> None:
        segundos = self.base_espera * (2**intento)
        log.warning("Reintento %s en %.1fs por %s", intento + 1, segundos, motivo)
        self.espera(segundos)
