"""Primera vez con el cliente: validación del .env al cargar y `python -m app.cli verificar` contra errores
reales de Google (imitados con httpx.MockTransport, con el formato de la documentación oficial)."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app import cli
from app.config import VARIABLES, Config, ErrorConfig
from app.servicios import crear_servicios

RAIZ = Path(__file__).resolve().parent.parent
EMAIL = "robot@kinesio-123.iam.gserviceaccount.com"
CAL = "c_4f8e2a1b9d@group.calendar.google.com"
PLANILLA = "1Qm7ZkR2pLx9TfV3nB8yHc4WdJ6sAe0GuK5iMoNbXrYt"


# ------------------------------------------------------------------ validación al cargar


@pytest.fixture
def entorno_limpio(monkeypatch, tmp_path):
    """Borra del entorno las variables del plano (otras pruebas las dejan puestas) y devuelve un escritor de .env."""
    claves = set(VARIABLES)
    for linea in (RAIZ / ".env.example").read_text(encoding="utf-8").splitlines():
        if "=" in linea and not linea.lstrip().startswith("#"):
            claves.add(linea.split("=", 1)[0].strip())
    for clave in claves:
        monkeypatch.delenv(clave, raising=False)

    def escribir(texto: str) -> Path:
        ruta = tmp_path / ".env"
        ruta.write_text(texto, encoding="utf-8")
        return ruta

    return escribir


def error_de(ruta: Path) -> str:
    with pytest.raises(ErrorConfig) as e:
        Config.desde_entorno(ruta)
    return str(e.value)


def test_env_example_del_plano_carga_sin_errores(entorno_limpio):
    # Lo que se adapte para el cliente en .env.example tiene que seguir cargando.
    c = Config.desde_entorno(RAIZ / ".env.example")
    assert c.zona_horaria and "/" not in c.spreadsheet_id


@pytest.mark.parametrize("valor,arreglo", [
    ("UTC-3", "ZONA_HORARIA=America/Argentina/Buenos_Aires"),
    ("GMT-3", "ZONA_HORARIA=America/Argentina/Buenos_Aires"),
    ("-03:00", "ZONA_HORARIA=America/Argentina/Buenos_Aires"),
    ("Argentina", "ZONA_HORARIA=America/Argentina/Buenos_Aires"),
    ("hora de Mendoza", "ZONA_HORARIA=America/Argentina/Mendoza"),
    ("UTC-5", "ZONA_HORARIA=America/Bogota"),
])
def test_zona_invalida_dice_el_valor_exacto(entorno_limpio, valor, arreglo):
    msg = error_de(entorno_limpio(f"ZONA_HORARIA={valor}\n"))
    assert f"Arreglo: poné {arreglo}" in msg


def test_zona_valida_carga(entorno_limpio):
    assert Config.desde_entorno(entorno_limpio("ZONA_HORARIA=America/Argentina/Mendoza\n")).zona_horaria == \
        "America/Argentina/Mendoza"


def test_url_entera_de_la_planilla_dice_el_id(entorno_limpio):
    msg = error_de(entorno_limpio(
        f"SHEETS_SPREADSHEET_ID=https://docs.google.com/spreadsheets/d/{PLANILLA}/edit?gid=0#gid=0\n"))
    assert f"Arreglo: poné SHEETS_SPREADSHEET_ID={PLANILLA}" in msg


def test_url_del_calendario_dice_el_id(entorno_limpio):
    url = "https://calendar.google.com/calendar/embed?src=c_4f8e2a1b9d%40group.calendar.google.com&ctz=America%2FArgentina%2FBuenos_Aires"
    msg = error_de(entorno_limpio(f"CALENDAR_ID={url}\n"))
    assert f"Arreglo: poné CALENDAR_ID={CAL}" in msg


@pytest.mark.parametrize("linea,arreglo", [
    ("CANAL_TTL_SEGUNDOS=7 días", "CANAL_TTL_SEGUNDOS=604800"),
    ("HTTP_TIMEOUT_SEGUNDOS=20s", "HTTP_TIMEOUT_SEGUNDOS=20"),
    ("VERIFICAR_DISPONIBILIDAD=nunca", "VERIFICAR_DISPONIBILIDAD=false"),
    ("GOOGLE_MODO_AUTH=service_account", "GOOGLE_MODO_AUTH=cuenta_servicio"),
    ("WEBHOOK_URL=http://mi-dominio.com/webhooks/calendar", "WEBHOOK_URL= vacío"),
])
def test_otros_formatos_dicen_el_arreglo(entorno_limpio, linea, arreglo):
    assert arreglo in error_de(entorno_limpio(linea + "\n"))


def test_junta_todos_los_errores_en_un_mensaje(entorno_limpio):
    msg = error_de(entorno_limpio("ZONA_HORARIA=UTC-3\nCANAL_TTL_SEGUNDOS=7 días\n"))
    assert "2 error(es)" in msg and msg.count("Arreglo:") == 2


def test_primary_con_cuenta_de_servicio_avisa(tmp_path):
    c = Config(demo=False, modo_auth="cuenta_servicio", credenciales_json=str(tmp_path / "x.json"),
               calendar_id="primary", spreadsheet_id=PLANILLA)
    assert any("calendario propio del robot" in p and "Arreglo: CALENDAR_ID=" in p for p in c.problemas())
    c.calendar_id = CAL
    assert not any("robot" in p for p in c.problemas())
    c.calendar_id, c.impersonar = "primary", "duenio@empresa.com"  # con delegación, primary es el del usuario
    assert not any("robot" in p for p in c.problemas())


def test_cli_con_env_roto_no_explota(entorno_limpio, monkeypatch, capsys):
    monkeypatch.setenv("ZONA_HORARIA", "UTC-3")
    assert cli.main(["verificar"]) == 1
    assert "Arreglo: poné ZONA_HORARIA=America/Argentina/Buenos_Aires" in capsys.readouterr().err


# --------------------------------------------------------------- verificar (primera conexión)


@pytest.fixture(scope="module")
def json_cuenta(tmp_path_factory) -> Path:
    clave = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = clave.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode()
    ruta = tmp_path_factory.mktemp("secretos") / "cuenta.json"
    ruta.write_text(json.dumps({"type": "service_account", "client_email": EMAIL, "private_key": pem,
                                "private_key_id": "k1", "token_uri": "https://oauth2.googleapis.com/token"}),
                    encoding="utf-8")
    return ruta


def err_calendar(codigo: int, razon: str, mensaje: str) -> httpx.Response:
    """Formato de error de Calendar v3 (developers.google.com/workspace/calendar/api/guides/errors)."""
    return httpx.Response(codigo, json={"error": {"code": codigo, "message": mensaje, "errors": [
        {"domain": "global", "reason": razon, "message": mensaje}]}})


def err_sheets(codigo: int, estado: str, mensaje: str) -> httpx.Response:
    """Formato de error de Sheets v4 (google.rpc.Status: sin errors[], con status)."""
    return httpx.Response(codigo, json={"error": {"code": codigo, "message": mensaje, "status": estado}})


OK_TOKEN = httpx.Response(200, json={"access_token": "ya29.prueba", "expires_in": 3599, "token_type": "Bearer"})
OK_CAL = httpx.Response(200, json={"kind": "calendar#events", "items": [], "nextSyncToken": "s1"})
OK_SHEETS = httpx.Response(200, json={"sheets": [{"properties": {"sheetId": 0, "title": "Agenda"}}]})


def correr_verificar(tmp_path, json_cuenta, capsys, token=OK_TOKEN, cal=OK_CAL, sheets=OK_SHEETS, **cfg):
    def manejar(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com":
            return token
        if req.url.host == "sheets.googleapis.com":
            return sheets
        return cal

    datos = dict(demo=False, modo_auth="cuenta_servicio", credenciales_json=str(json_cuenta), calendar_id=CAL,
                 spreadsheet_id=PLANILLA, hoja_turnos="Agenda", hoja_reporte="Resumen semanal",
                 db_ruta=str(tmp_path / "v.db"), log_nivel="WARNING", reintentos=0)
    datos.update(cfg)
    s = crear_servicios(Config(**datos), transporte=httpx.MockTransport(manejar), espera=lambda _: None)
    try:
        codigo = cli.main(["verificar"], servicios=s)
    finally:
        s.cerrar()
    salida = capsys.readouterr()
    return codigo, salida.err + salida.out


def test_verificar_todo_bien(tmp_path, json_cuenta, capsys):
    codigo, texto = correr_verificar(tmp_path, json_cuenta, capsys)
    assert codigo == 0
    assert "OK    calendar" in texto and "OK    sheets" in texto
    assert "No existen Resumen semanal: se crean solas" in texto


def test_verificar_calendario_no_compartido(tmp_path, json_cuenta, capsys):
    codigo, texto = correr_verificar(tmp_path, json_cuenta, capsys, cal=err_calendar(404, "notFound", "Not Found"))
    assert codigo == 1
    assert f"Agregar {EMAIL} con permiso 'Hacer cambios en eventos'" in texto


def test_verificar_api_calendar_sin_habilitar(tmp_path, json_cuenta, capsys):
    msg = ("Google Calendar API has not been used in project 123456789 before or it is disabled. Enable it by "
           "visiting https://console.developers.google.com/apis/api/calendar-json.googleapis.com/overview?"
           "project=123456789 then retry.")
    codigo, texto = correr_verificar(tmp_path, json_cuenta, capsys, cal=err_calendar(403, "accessNotConfigured", msg))
    assert codigo == 1
    assert "Biblioteca > Google Calendar API > Habilitar (proyecto 123456789)" in texto


def test_verificar_calendario_solo_lectura(tmp_path, json_cuenta, capsys):
    codigo, texto = correr_verificar(tmp_path, json_cuenta, capsys,
                                     cal=err_calendar(403, "forbidden", "Forbidden"))
    assert codigo == 1 and "cambiá el permiso de " + EMAIL in texto


def test_verificar_planilla_mal_id(tmp_path, json_cuenta, capsys):
    codigo, texto = correr_verificar(tmp_path, json_cuenta, capsys,
                                     sheets=err_sheets(404, "NOT_FOUND", "Requested entity was not found."))
    assert codigo == 1 and "SHEETS_SPREADSHEET_ID=<lo que está entre /d/ y /edit" in texto


def test_verificar_planilla_no_compartida(tmp_path, json_cuenta, capsys):
    codigo, texto = correr_verificar(tmp_path, json_cuenta, capsys,
                                     sheets=err_sheets(403, "PERMISSION_DENIED", "The caller does not have permission"))
    assert codigo == 1 and f"compartí la planilla con {EMAIL} como Editor" in texto


def test_verificar_api_sheets_sin_habilitar(tmp_path, json_cuenta, capsys):
    msg = ("Google Sheets API has not been used in project 42 before or it is disabled. Enable it by visiting "
           "https://console.developers.google.com/apis/api/sheets.googleapis.com/overview?project=42 then retry.")
    codigo, texto = correr_verificar(tmp_path, json_cuenta, capsys, sheets=err_sheets(403, "PERMISSION_DENIED", msg))
    assert codigo == 1 and "Google Sheets API > Habilitar (proyecto 42)" in texto


@pytest.mark.parametrize("descripcion,arreglo", [
    ("Invalid JWT Signature.", "Agregar clave > JSON"),
    ("Invalid JWT: Token must be a short-lived token (60 minutes) and in a reasonable timeframe. "
     "Check your iat and exp values in the JWT claim.", "la hora del servidor está corrida"),
])
def test_verificar_token_rechazado(tmp_path, json_cuenta, capsys, descripcion, arreglo):
    token = httpx.Response(400, json={"error": "invalid_grant", "error_description": descripcion})
    codigo, texto = correr_verificar(tmp_path, json_cuenta, capsys, token=token)
    assert codigo == 1 and arreglo in texto


def test_verificar_delegacion_no_autorizada(tmp_path, json_cuenta, capsys):
    token = httpx.Response(401, json={"error": "unauthorized_client",
                                      "error_description": "Client is unauthorized to retrieve access tokens using this method, or client not authorized for any of the scopes requested."})
    codigo, texto = correr_verificar(tmp_path, json_cuenta, capsys, token=token, impersonar="duenio@empresa.com")
    assert codigo == 1 and "Delegación de todo el dominio" in texto


def test_verificar_sin_json_de_credenciales(tmp_path, capsys, monkeypatch):
    c = Config(demo=False, credenciales_json=str(tmp_path / "no-existe.json"), calendar_id=CAL,
               db_ruta=str(tmp_path / "v.db"), log_nivel="WARNING")
    monkeypatch.setattr(Config, "desde_entorno", classmethod(lambda cls, *a, **k: c))
    assert cli.main(["verificar"]) == 1
    assert "Cuentas de servicio > (la cuenta) > Claves > Agregar clave" in capsys.readouterr().err
