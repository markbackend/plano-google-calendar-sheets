"""Autenticación con Google de dos formas.

1. Cuenta de servicio: se firma un JWT con RS256 usando la clave privada del JSON y se canjea
   en el endpoint de tokens por un access_token (dura ~1 hora). Se guarda en caché hasta que venza.
2. OAuth de usuario: se arma la URL de consentimiento, Google vuelve con un `code`, se canjea por
   access_token + refresh_token y después se renueva solo con el refresh_token.
"""
from __future__ import annotations

import base64
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import urlencode

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from .cliente import extraer_error
from .errores import ErrorAutenticacion

log = logging.getLogger("google.auth")

TOKEN_URL_GOOGLE = "https://oauth2.googleapis.com/token"
AUTH_URL_GOOGLE = "https://accounts.google.com/o/oauth2/v2/auth"
GRANT_JWT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
MARGEN_VENCIMIENTO = 60  # segundos: se renueva un minuto antes de que venza


# --------------------------------------------------------------------------- JWT


def b64url(datos: bytes) -> str:
    return base64.urlsafe_b64encode(datos).rstrip(b"=").decode("ascii")


def b64url_decodificar(texto: str) -> bytes:
    return base64.urlsafe_b64decode(texto + "=" * (-len(texto) % 4))


def _json_compacto(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def firmar_jwt(claims: dict[str, Any], clave_privada_pem: str, kid: str | None = None) -> str:
    """Arma y firma un JWT RS256 (header.payload.firma en base64url)."""
    cabecera: dict[str, Any] = {"alg": "RS256", "typ": "JWT"}
    if kid:
        cabecera["kid"] = kid
    entrada = f"{b64url(_json_compacto(cabecera))}.{b64url(_json_compacto(claims))}"
    try:
        clave = serialization.load_pem_private_key(clave_privada_pem.encode("utf-8"), password=None)
    except (ValueError, TypeError) as e:
        raise ErrorAutenticacion(f"La clave privada de la cuenta de servicio no es válida: {e}") from e
    firma = clave.sign(entrada.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return f"{entrada}.{b64url(firma)}"


def leer_jwt(token: str) -> tuple[dict, dict]:
    """Decodifica (sin verificar) la cabecera y los claims de un JWT."""
    try:
        cab, carga, _ = token.split(".")
        return json.loads(b64url_decodificar(cab)), json.loads(b64url_decodificar(carga))
    except ValueError as e:
        raise ErrorAutenticacion(f"JWT mal formado: {e}") from e


def verificar_jwt(token: str, clave_publica) -> dict:
    """Verifica la firma RS256 con la clave pública y devuelve los claims. Lo usan el simulador y las pruebas."""
    cabecera, claims = leer_jwt(token)
    if cabecera.get("alg") != "RS256":
        raise ErrorAutenticacion("El JWT no usa RS256")
    entrada, _, firma = token.rpartition(".")
    try:
        clave_publica.verify(b64url_decodificar(firma), entrada.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as e:
        raise ErrorAutenticacion("Firma del JWT inválida") from e
    return claims


def _error_token(resp: httpx.Response, accion: str) -> ErrorAutenticacion:
    mensaje, razon = extraer_error(resp)
    return ErrorAutenticacion(f"Google rechazó {accion} ({resp.status_code} {razon}): {mensaje}")


# --------------------------------------------------------------- Cuenta de servicio


class CuentaServicio:
    """Token OAuth a partir del JSON de una cuenta de servicio (sin intervención del usuario)."""

    def __init__(
        self,
        info: dict[str, Any],
        scopes: list[str],
        http: httpx.Client,
        token_url: str | None = None,
        sujeto: str = "",
        reloj: Callable[[], float] = time.time,
    ):
        faltan = [k for k in ("client_email", "private_key") if not info.get(k)]
        if faltan:
            raise ErrorAutenticacion(f"Al JSON de la cuenta de servicio le falta: {', '.join(faltan)}")
        self.email = info["client_email"]
        self._clave = info["private_key"]
        self._kid = info.get("private_key_id")
        self.token_url = token_url or info.get("token_uri") or TOKEN_URL_GOOGLE
        self.scopes = scopes
        self.sujeto = sujeto  # usuario a impersonar (delegación de dominio en Workspace)
        self.http = http
        self.reloj = reloj
        self._token: str | None = None
        self._vence = 0.0
        self._lock = threading.Lock()

    @classmethod
    def desde_archivo(cls, ruta: str | Path, **kwargs) -> "CuentaServicio":
        ruta = Path(ruta)
        if not ruta.is_file():
            raise ErrorAutenticacion(f"No existe el archivo de credenciales {ruta}")
        try:
            info = json.loads(ruta.read_text(encoding="utf-8"))
        except ValueError as e:
            raise ErrorAutenticacion(f"{ruta} no es un JSON válido: {e}") from e
        if info.get("type") != "service_account":
            raise ErrorAutenticacion(
                f"{ruta} no es de una cuenta de servicio (type={info.get('type')!r}). "
                "Para credenciales de usuario usá GOOGLE_MODO_AUTH=oauth."
            )
        return cls(info, **kwargs)

    def construir_jwt(self) -> str:
        ahora = int(self.reloj())
        claims: dict[str, Any] = {
            "iss": self.email,
            "scope": " ".join(self.scopes),
            "aud": self.token_url,
            "iat": ahora,
            "exp": ahora + 3600,  # Google acepta como máximo 1 hora
        }
        if self.sujeto:
            claims["sub"] = self.sujeto
        return firmar_jwt(claims, self._clave, self._kid)

    def token(self) -> str:
        with self._lock:
            if self._token and self.reloj() < self._vence - MARGEN_VENCIMIENTO:
                return self._token
            try:
                resp = self.http.post(self.token_url, data={"grant_type": GRANT_JWT, "assertion": self.construir_jwt()})
            except httpx.TransportError as e:
                raise ErrorAutenticacion(f"No se pudo conectar al servidor de tokens: {e}") from e
            if not resp.is_success:
                raise _error_token(resp, "el JWT de la cuenta de servicio")
            datos = resp.json()
            self._token = datos["access_token"]
            self._vence = self.reloj() + int(datos.get("expires_in", 3600))
            log.info("Token de cuenta de servicio obtenido para %s (vence en %ss)", self.email, datos.get("expires_in"))
            return self._token

    def invalidar(self) -> None:
        with self._lock:
            self._token = None
            self._vence = 0.0


# ------------------------------------------------------------------ OAuth de usuario


class AlmacenTokens(Protocol):
    def cargar_tokens(self) -> dict | None: ...

    def guardar_tokens(self, datos: dict) -> None: ...


class OAuthUsuario:
    """OAuth 2.0 para apps web: el dueño del calendario autoriza una vez y se guarda el refresh_token."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        scopes: list[str],
        http: httpx.Client,
        almacen: AlmacenTokens,
        token_url: str = TOKEN_URL_GOOGLE,
        auth_url: str = AUTH_URL_GOOGLE,
        reloj: Callable[[], float] = time.time,
    ):
        if not client_id or not client_secret:
            raise ErrorAutenticacion("Faltan GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET")
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.scopes = scopes
        self.http = http
        self.almacen = almacen
        self.token_url = token_url
        self.auth_url = auth_url
        self.reloj = reloj
        self._lock = threading.Lock()

    def url_consentimiento(self, estado: str) -> str:
        """URL a la que se manda al usuario para que autorice. `estado` protege contra CSRF."""
        params = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.scopes),
            "access_type": "offline",  # para recibir refresh_token
            "prompt": "consent",  # fuerza a que vuelva a mandar refresh_token
            "include_granted_scopes": "true",
            "state": estado,
        }
        return f"{self.auth_url}?{urlencode(params)}"

    def _pedir_token(self, datos: dict[str, str], accion: str) -> dict:
        try:
            resp = self.http.post(self.token_url, data=datos)
        except httpx.TransportError as e:
            raise ErrorAutenticacion(f"No se pudo conectar al servidor de tokens: {e}") from e
        if not resp.is_success:
            raise _error_token(resp, accion)
        return resp.json()

    def _guardar(self, respuesta: dict, refresh_anterior: str | None = None) -> dict:
        tokens = {
            "access_token": respuesta["access_token"],
            # Al renovar, Google normalmente NO devuelve refresh_token: se conserva el anterior.
            "refresh_token": respuesta.get("refresh_token") or refresh_anterior,
            "vence": self.reloj() + int(respuesta.get("expires_in", 3600)),
            "scope": respuesta.get("scope", " ".join(self.scopes)),
        }
        self.almacen.guardar_tokens(tokens)
        return tokens

    def canjear_codigo(self, codigo: str) -> dict:
        respuesta = self._pedir_token(
            {
                "grant_type": "authorization_code",
                "code": codigo,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "redirect_uri": self.redirect_uri,
            },
            "el código de autorización",
        )
        anterior = (self.almacen.cargar_tokens() or {}).get("refresh_token")
        tokens = self._guardar(respuesta, anterior)
        if not tokens["refresh_token"]:
            log.warning("Google no devolvió refresh_token: revocá el acceso y autorizá de nuevo con prompt=consent")
        log.info("Autorización OAuth guardada")
        return tokens

    def renovar(self) -> dict:
        actuales = self.almacen.cargar_tokens() or {}
        refresh = actuales.get("refresh_token")
        if not refresh:
            raise ErrorAutenticacion("No hay refresh_token guardado: autorizá de nuevo entrando a /oauth/iniciar")
        respuesta = self._pedir_token(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            "el refresh_token (puede estar revocado o vencido; autorizá de nuevo)",
        )
        log.info("Token OAuth renovado con refresh_token")
        return self._guardar(respuesta, refresh)

    def token(self) -> str:
        with self._lock:
            tokens = self.almacen.cargar_tokens()
            if not tokens:
                raise ErrorAutenticacion("Todavía no se autorizó la cuenta de Google: entrá a /oauth/iniciar")
            if tokens.get("access_token") and self.reloj() < float(tokens.get("vence", 0)) - MARGEN_VENCIMIENTO:
                return tokens["access_token"]
            return self.renovar()["access_token"]

    def invalidar(self) -> None:
        with self._lock:
            tokens = self.almacen.cargar_tokens()
            if tokens:
                tokens["vence"] = 0
                self.almacen.guardar_tokens(tokens)
