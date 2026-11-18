"""Autenticación: JWT RS256 de cuenta de servicio (clave generada en la prueba) y OAuth de usuario."""
from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.google.auth import GRANT_JWT, CuentaServicio, OAuthUsuario, firmar_jwt, leer_jwt, verificar_jwt
from app.google.cliente import ClienteGoogle
from app.google.errores import ErrorAutenticacion

TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = ["https://www.googleapis.com/auth/calendar"]


@pytest.fixture(scope="module")
def clave_rsa():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def pem(clave) -> str:
    return clave.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def info_cuenta(clave) -> dict:
    return {"type": "service_account", "client_email": "bot@proyecto.iam.gserviceaccount.com",
            "private_key": pem(clave), "private_key_id": "kid-123", "token_uri": TOKEN_URL}


class RelojFalso:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class ServidorTokens:
    """Transporte falso del endpoint de tokens: verifica la firma con la clave pública y cuenta pedidos."""

    def __init__(self, clave_publica):
        self.clave_publica = clave_publica
        self.pedidos: list[dict] = []
        self.ultimo_claims: dict | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == TOKEN_URL
        datos = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.pedidos.append(datos)
        assert datos["grant_type"] == GRANT_JWT
        self.ultimo_claims = verificar_jwt(datos["assertion"], self.clave_publica)
        return httpx.Response(200, json={"access_token": f"tok-{len(self.pedidos)}", "expires_in": 3600})


# ----------------------------------------------------------------------- JWT


def test_firmar_y_verificar_jwt_rs256(clave_rsa):
    token = firmar_jwt({"iss": "a@b", "n": 1}, pem(clave_rsa), kid="k1")
    cabecera, claims = leer_jwt(token)
    assert cabecera == {"alg": "RS256", "typ": "JWT", "kid": "k1"}
    assert claims == {"iss": "a@b", "n": 1}
    assert verificar_jwt(token, clave_rsa.public_key()) == claims


def test_jwt_con_otra_clave_no_verifica(clave_rsa):
    otra = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = firmar_jwt({"iss": "a@b"}, pem(otra))
    with pytest.raises(ErrorAutenticacion, match="Firma"):
        verificar_jwt(token, clave_rsa.public_key())


def test_jwt_alterado_no_verifica(clave_rsa):
    token = firmar_jwt({"iss": "a@b", "admin": False}, pem(clave_rsa))
    cab, _, firma = token.split(".")
    from app.google.auth import b64url
    alterado = f"{cab}.{b64url(json.dumps({'iss': 'a@b', 'admin': True}).encode())}.{firma}"
    with pytest.raises(ErrorAutenticacion):
        verificar_jwt(alterado, clave_rsa.public_key())


def test_clave_privada_invalida():
    with pytest.raises(ErrorAutenticacion, match="clave privada"):
        firmar_jwt({"a": 1}, "-----BEGIN PRIVATE KEY-----\nbasura\n-----END PRIVATE KEY-----\n")


# --------------------------------------------------------- cuenta de servicio


def test_cuenta_servicio_pide_token_con_claims_correctos(clave_rsa):
    servidor = ServidorTokens(clave_rsa.public_key())
    reloj = RelojFalso()
    with httpx.Client(transport=httpx.MockTransport(servidor)) as http:
        cuenta = CuentaServicio(info_cuenta(clave_rsa), SCOPES, http, sujeto="dueno@empresa.com", reloj=reloj)
        assert cuenta.token() == "tok-1"
    claims = servidor.ultimo_claims
    assert claims["iss"] == "bot@proyecto.iam.gserviceaccount.com"
    assert claims["scope"] == SCOPES[0]
    assert claims["aud"] == TOKEN_URL
    assert claims["sub"] == "dueno@empresa.com"
    assert claims["exp"] - claims["iat"] == 3600
    assert claims["iat"] == int(reloj.t)


def test_token_en_cache_hasta_que_vence(clave_rsa):
    servidor = ServidorTokens(clave_rsa.public_key())
    reloj = RelojFalso()
    with httpx.Client(transport=httpx.MockTransport(servidor)) as http:
        cuenta = CuentaServicio(info_cuenta(clave_rsa), SCOPES, http, reloj=reloj)
        assert cuenta.token() == "tok-1"
        reloj.t += 3000  # todavía faltan más de 60 s para que venza
        assert cuenta.token() == "tok-1"
        reloj.t += 560  # quedan 40 s: se renueva antes de vencer
        assert cuenta.token() == "tok-2"
        assert len(servidor.pedidos) == 2
        cuenta.invalidar()
        assert cuenta.token() == "tok-3"


def test_cuenta_servicio_rechazada_da_error_claro(clave_rsa):
    def rechazar(_):
        return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Invalid JWT Signature."})

    with httpx.Client(transport=httpx.MockTransport(rechazar)) as http:
        cuenta = CuentaServicio(info_cuenta(clave_rsa), SCOPES, http)
        with pytest.raises(ErrorAutenticacion, match="Invalid JWT Signature"):
            cuenta.token()


def test_cuenta_servicio_desde_archivo(tmp_path, clave_rsa):
    with httpx.Client() as http:
        with pytest.raises(ErrorAutenticacion, match="No existe"):
            CuentaServicio.desde_archivo(tmp_path / "no.json", scopes=SCOPES, http=http)
        roto = tmp_path / "roto.json"
        roto.write_text("{no es json", encoding="utf-8")
        with pytest.raises(ErrorAutenticacion, match="JSON"):
            CuentaServicio.desde_archivo(roto, scopes=SCOPES, http=http)
        usuario = tmp_path / "usuario.json"
        usuario.write_text(json.dumps({"type": "authorized_user"}), encoding="utf-8")
        with pytest.raises(ErrorAutenticacion, match="cuenta de servicio"):
            CuentaServicio.desde_archivo(usuario, scopes=SCOPES, http=http)
        bueno = tmp_path / "bueno.json"
        bueno.write_text(json.dumps(info_cuenta(clave_rsa)), encoding="utf-8")
        assert CuentaServicio.desde_archivo(bueno, scopes=SCOPES, http=http).email.startswith("bot@")


def test_cliente_renueva_token_ante_401(clave_rsa):
    """Si Google responde 401 (token revocado), se pide un token nuevo y se reintenta una vez."""
    servidor = ServidorTokens(clave_rsa.public_key())
    vistos = []

    def transporte(request: httpx.Request):
        if request.url.path == "/token":
            return servidor(request)
        vistos.append(request.headers["Authorization"])
        if request.headers["Authorization"] == "Bearer tok-1":
            return httpx.Response(401, json={"error": {"code": 401, "message": "Invalid Credentials"}})
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(transporte)) as http:
        cuenta = CuentaServicio(info_cuenta(clave_rsa), SCOPES, http)
        cliente = ClienteGoogle(http, cuenta, espera=lambda _: None)
        assert cliente.pedir("GET", "https://www.googleapis.com/calendar/v3/x") == {"ok": True}
    assert vistos == ["Bearer tok-1", "Bearer tok-2"]


# ------------------------------------------------------------- OAuth usuario


class AlmacenMemoria:
    def __init__(self, datos=None):
        self.datos = datos

    def cargar_tokens(self):
        return dict(self.datos) if self.datos else None

    def guardar_tokens(self, datos):
        self.datos = dict(datos)


def servidor_oauth(pedidos: list):
    def manejar(request: httpx.Request):
        datos = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        pedidos.append(datos)
        assert datos["client_id"] == "cid" and datos["client_secret"] == "secreto"
        if datos["grant_type"] == "authorization_code":
            if datos["code"] != "codigo-bueno":
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Bad Request"})
            return httpx.Response(200, json={"access_token": "acc-1", "refresh_token": "ref-1", "expires_in": 3600})
        if datos["grant_type"] == "refresh_token":
            if datos["refresh_token"] != "ref-1":
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
            return httpx.Response(200, json={"access_token": f"acc-{len(pedidos)}", "expires_in": 3600})
        return httpx.Response(400, json={"error": "unsupported_grant_type"})
    return manejar


def crear_oauth(pedidos, almacen, reloj):
    http = httpx.Client(transport=httpx.MockTransport(servidor_oauth(pedidos)))
    return OAuthUsuario("cid", "secreto", "http://127.0.0.1:8000/oauth/callback", SCOPES, http, almacen, reloj=reloj)


def test_url_de_consentimiento():
    oauth = crear_oauth([], AlmacenMemoria(), RelojFalso())
    url = urlparse(oauth.url_consentimiento("estado-xyz"))
    params = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert url.netloc == "accounts.google.com"
    assert params["client_id"] == "cid"
    assert params["response_type"] == "code"
    assert params["access_type"] == "offline"
    assert params["prompt"] == "consent"
    assert params["state"] == "estado-xyz"
    assert params["scope"] == SCOPES[0]
    assert params["redirect_uri"] == "http://127.0.0.1:8000/oauth/callback"


def test_canje_de_codigo_y_renovacion_con_refresh_token():
    pedidos, almacen, reloj = [], AlmacenMemoria(), RelojFalso()
    oauth = crear_oauth(pedidos, almacen, reloj)
    with pytest.raises(ErrorAutenticacion, match="autorizó"):
        oauth.token()
    tokens = oauth.canjear_codigo("codigo-bueno")
    assert tokens["refresh_token"] == "ref-1"
    assert pedidos[0]["redirect_uri"] == "http://127.0.0.1:8000/oauth/callback"
    assert oauth.token() == "acc-1"  # en caché
    reloj.t += 3600  # venció
    assert oauth.token() == "acc-2"
    assert pedidos[-1]["grant_type"] == "refresh_token"
    # Google no devolvió refresh_token al renovar: se conserva el anterior.
    assert almacen.datos["refresh_token"] == "ref-1"


def test_codigo_invalido_y_refresh_revocado():
    pedidos, reloj = [], RelojFalso()
    oauth = crear_oauth(pedidos, AlmacenMemoria(), reloj)
    with pytest.raises(ErrorAutenticacion, match="código de autorización"):
        oauth.canjear_codigo("codigo-malo")
    revocado = crear_oauth(pedidos, AlmacenMemoria({"access_token": "x", "refresh_token": "ref-viejo", "vence": 0}), reloj)
    with pytest.raises(ErrorAutenticacion, match="revoked"):
        revocado.token()
    sin_refresh = crear_oauth(pedidos, AlmacenMemoria({"access_token": "x", "vence": 0}), reloj)
    with pytest.raises(ErrorAutenticacion, match="refresh_token"):
        sin_refresh.token()


def test_oauth_sin_client_id():
    with pytest.raises(ErrorAutenticacion):
        OAuthUsuario("", "", "http://x", SCOPES, httpx.Client(), AlmacenMemoria())


def test_tokens_oauth_se_guardan_en_sqlite(servicios):
    """El repositorio cumple el protocolo AlmacenTokens."""
    servicios.repo.guardar_tokens({"access_token": "a", "refresh_token": "r", "vence": 1})
    assert servicios.repo.cargar_tokens() == {"access_token": "a", "refresh_token": "r", "vence": 1}
