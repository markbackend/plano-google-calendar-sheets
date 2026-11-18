"""Endpoints REST, webhook push, OAuth en modo demo, CLI y persistencia del simulador."""
from __future__ import annotations

import json

import pytest

from app import cli
from app.config import Config
from app.servicios import crear_servicios
from app.simulador import SimuladorGoogle

T = "2026-11-23T{}:00-03:00"


def crear(api, cliente="Ana", desde="10:00", hasta="10:30", **extra):
    return api.post("/turnos", json={"cliente": cliente, "servicio": "Consulta", "inicio": T.format(desde),
                                     "fin": T.format(hasta), **extra})


def test_salud(cliente_api):
    r = cliente_api.get("/salud").json()
    assert r["ok"] and r["demo"] and r["configuracion_pendiente"] == []


def test_crud_de_turnos_sincroniza_y_espeja_en_sheets(cliente_api, sim):
    r = crear(cliente_api)
    assert r.status_code == 201
    datos = r.json()
    assert datos["sincronizado"] and datos["en_planilla"]
    turno = datos["turno"]
    ev_id = turno["google_event_id"]
    assert sim._cal("primary")[ev_id]["summary"] == "Consulta - Ana"
    assert sim.valores("planilla-prueba", "Turnos")[1][0] == turno["id"]

    r = cliente_api.patch(f"/turnos/{turno['id']}", json={"inicio": T.format("11:00"), "fin": T.format("11:30")})
    assert r.status_code == 200
    assert sim._cal("primary")[ev_id]["start"]["dateTime"] == "2026-11-23T11:00:00-03:00"

    assert cliente_api.get(f"/turnos/{turno['id']}").json()["inicio"] == "2026-11-23T11:00:00-03:00"
    assert len(cliente_api.get("/turnos", params={"estado": "confirmado"}).json()) == 1

    r = cliente_api.delete(f"/turnos/{turno['id']}")
    assert r.json()["turno"]["estado"] == "cancelado"
    assert sim._cal("primary")[ev_id]["status"] == "cancelled"
    assert cliente_api.patch(f"/turnos/{turno['id']}", json={"notas": "x"}).status_code == 409
    assert cliente_api.get("/turnos/no-existe").status_code == 404


def test_validaciones_de_turnos(cliente_api, sim):
    assert crear(cliente_api, desde="10:00", hasta="09:00").status_code == 422
    assert cliente_api.post("/turnos", json={"cliente": ""}).status_code == 422
    assert crear(cliente_api).status_code == 201
    r = crear(cliente_api, "Bruno", "10:15", "10:45")
    assert r.status_code == 409 and "turno" in r.json()["detail"]
    # Ocupado solo en Google (evento cargado a mano): también 409 gracias a freeBusy.
    sim.crear_evento_externo("primary", {"summary": "Reunión", "start": {"dateTime": T.format("15:00")},
                                         "end": {"dateTime": T.format("16:00")}})
    r = crear(cliente_api, "Carla", "15:30", "16:30")
    assert r.status_code == 409 and "Google" in r.json()["detail"]
    assert crear(cliente_api, "Carla", "15:30", "16:30", verificar_disponibilidad=False).status_code == 201


def test_mover_turno_dentro_de_su_propio_horario_no_choca_consigo_mismo(cliente_api):
    t = crear(cliente_api, desde="10:00", hasta="11:00").json()["turno"]
    r = cliente_api.patch(f"/turnos/{t['id']}", json={"fin": T.format("10:30")})
    assert r.status_code == 200 and r.json()["turno"]["fin"].startswith("2026-11-23T10:30")


def test_si_google_falla_el_turno_se_guarda_igual_y_queda_pendiente(cliente_api, sim):
    sim.programar_falla(500, metodo="POST", contiene="/events", veces=10)
    r = crear(cliente_api, verificar_disponibilidad=False)
    assert r.status_code == 201
    assert r.json()["sincronizado"] is False and r.json()["turno"]["pendiente_subir"] == 1
    sim.fallas.clear()
    assert cliente_api.post("/sincronizar").json()["subidos_creados"] == 1


def test_horarios_libres(cliente_api):
    crear(cliente_api, desde="10:00", hasta="11:00")
    r = cliente_api.get("/calendar/libres", params={
        "desde": T.format("00:00"), "hasta": T.format("23:00"), "duracion_min": 60,
        "jornada_inicio": "09:00", "jornada_fin": "13:00"})
    assert r.status_code == 200
    assert [x["inicio"][11:16] for x in r.json()["libres"]] == ["09:00", "11:00", "12:00"]
    assert r.json()["ocupados"] == [{"inicio": "2026-11-23T10:00:00-03:00", "fin": "2026-11-23T11:00:00-03:00"}]
    r = cliente_api.get("/calendar/libres", params={"desde": T.format("10:00"), "hasta": T.format("09:00")})
    assert r.status_code == 422


def test_sincronizar_con_sheets(cliente_api, sim):
    sim.crear_evento_externo("primary", {"summary": "Corte - Diego", "start": {"dateTime": T.format("12:00")},
                                         "end": {"dateTime": T.format("12:30")}})
    r = cliente_api.post("/sincronizar", params={"sheets": True}).json()
    assert r["bajados_nuevos"] == 1 and r["planilla"]["agregadas"] == 1
    assert sim.valores("planilla-prueba", "Turnos")[1][1] == "Diego"


def test_endpoints_de_sheets(cliente_api, sim):
    assert cliente_api.post("/sheets/hojas", json={"titulo": "Pedidos", "encabezados": ["pedido", "total"]}).json()["creada"]
    r = cliente_api.post("/sheets/filas", json={"hoja": "Pedidos", "registros": [{"total": 5, "pedido": "A-1"}]})
    assert r.status_code == 200
    cliente_api.post("/sheets/filas", json={"hoja": "Pedidos", "filas": [["A-2", 7]]})
    assert cliente_api.post("/sheets/filas", json={"hoja": "Pedidos"}).status_code == 422
    r = cliente_api.put("/sheets/filas/por-clave", json={"hoja": "Pedidos", "columna_clave": "pedido",
                                                        "registros": [{"pedido": "A-1", "total": 9}]})
    assert r.json() == {"actualizadas": 1, "agregadas": 0}
    assert cliente_api.get("/sheets/rango", params={"hoja": "Pedidos"}).json()["valores"] == [
        ["pedido", "total"], ["A-1", "9"], ["A-2", "7"]]
    assert cliente_api.get("/sheets/rango", params={"hoja": "Pedidos", "desde": "A2", "hasta": "A3"}).json()["valores"] == [["A-1"], ["A-2"]]
    assert cliente_api.get("/sheets/rango", params={"hoja": "Pedidos", "como_objetos": True}).json()["registros"][1] == {"pedido": "A-2", "total": "7"}
    r = cliente_api.put("/sheets/filas/por-clave", json={"hoja": "Pedidos", "columna_clave": "pedido", "registros": [{"x": 1}]})
    assert r.status_code == 400


def test_reporte_semanal_y_exportar_turnos(cliente_api, sim):
    crear(cliente_api)
    r = cliente_api.post("/sheets/reporte-semanal", json={"fecha": "2026-11-25", "hoja": "Semana"}).json()
    assert r == {"hoja": "Semana", "semana": "2026-11-23", "confirmados": 1, "cancelados": 0, "horas_reservadas": 0.5}
    assert cliente_api.post("/sheets/turnos").json()["hoja"] == "Turnos"


def test_error_de_google_se_devuelve_como_502(cliente_api, sim):
    sim.programar_falla(403, contiene="/values", razon="forbidden")
    r = cliente_api.get("/sheets/rango", params={"hoja": "Turnos"})
    assert r.status_code == 502 and r.json()["estado_google"] == 403 and r.json()["razon"] == "forbidden"


def test_api_key(config, servicios):
    import warnings

    warnings.filterwarnings("ignore", category=DeprecationWarning)
    from fastapi.testclient import TestClient

    from app.main import crear_app

    config.api_key = "clave-de-prueba"
    api = TestClient(crear_app(config, servicios))
    assert api.get("/turnos").status_code == 401
    assert api.get("/turnos", headers={"X-API-Key": "otra"}).status_code == 401
    assert api.get("/turnos", headers={"X-API-Key": "clave-de-prueba"}).status_code == 200
    assert api.get("/salud").status_code == 200  # salud queda abierta


def test_webhook_push(cliente_api, servicios, sim):
    servicios.canales.webhook_url = "https://mi.app/webhooks/calendar"
    servicios.canales.webhook_token = "secreto"
    canal = cliente_api.post("/calendar/canales").json()
    cab = {"X-Goog-Channel-ID": canal["id"], "X-Goog-Channel-Token": "secreto"}
    assert cliente_api.post("/webhooks/calendar", headers=cab | {"X-Goog-Resource-State": "sync"}).json()["accion"] == "ninguna"
    assert cliente_api.post("/webhooks/calendar", headers=cab | {"X-Goog-Channel-Token": "malo"}).status_code == 403

    sim.crear_evento_externo("primary", {"summary": "Diego", "start": {"dateTime": T.format("12:00")},
                                         "end": {"dateTime": T.format("12:30")}})
    r = cliente_api.post("/webhooks/calendar", headers=cab | {"X-Goog-Resource-State": "exists"})
    assert r.json()["accion"] == "sincronizar"
    # La tarea en segundo plano ya corrió al terminar la respuesta (TestClient la espera).
    assert [t["cliente"] for t in cliente_api.get("/turnos").json()] == ["Diego"]
    assert cliente_api.post("/calendar/canales/renovar", params={"margen_horas": 24 * 30}).json()["renovados"]


def test_simulador_por_api(cliente_api):
    ev = cliente_api.post("/simulador/eventos", json={"summary": "X", "start": {"dateTime": T.format("09:00")},
                                                     "end": {"dateTime": T.format("10:00")}}).json()
    assert cliente_api.patch(f"/simulador/eventos/{ev['id']}", json={"summary": "Y"}).json()["summary"] == "Y"
    assert [e["summary"] for e in cliente_api.get("/simulador/eventos").json()] == ["Y"]
    assert cliente_api.delete(f"/simulador/eventos/{ev['id']}").json() == {"ok": True}
    assert cliente_api.delete("/simulador/eventos/no-existe").status_code == 404
    assert cliente_api.post("/simulador/eventos", json={"summary": "sin horario"}).status_code == 400
    assert cliente_api.post("/simulador/invalidar-sync-token").json() == {"ok": True}
    assert cliente_api.post("/sincronizar").json()["sincronizacion_completa"]


def test_oauth_de_punta_a_punta_en_demo(tmp_path, reloj):
    import warnings

    warnings.filterwarnings("ignore", category=DeprecationWarning)
    from fastapi.testclient import TestClient

    from app.main import crear_app

    config = Config(demo=True, modo_auth="oauth", db_ruta=str(tmp_path / "o.db"), spreadsheet_id="p", log_nivel="WARNING")
    sim = SimuladorGoogle(reloj=reloj)
    s = crear_servicios(config, simulador=sim, espera=lambda _: None, reloj=reloj)
    api = TestClient(crear_app(config, s))
    # Sin autorizar todavía: 503 con mensaje claro.
    r = api.get("/sheets/rango", params={"hoja": "Hoja 1"})
    assert r.status_code == 503 and "/oauth/iniciar" in r.json()["detail"]
    # Iniciar -> consentimiento simulado -> callback (TestClient sigue las redirecciones).
    r = api.get("/oauth/iniciar")
    assert r.status_code == 200 and r.json()["tiene_refresh_token"]
    assert s.repo.cargar_tokens()["refresh_token"].startswith("refresh-")
    # Ahora funciona; y si el token vence en Google, se renueva con el refresh_token.
    assert api.get("/sheets/rango", params={"hoja": "Hoja 1"}).status_code == 200
    sim.expirar_tokens()
    assert api.get("/sheets/rango", params={"hoja": "Hoja 1"}).status_code == 200
    assert api.get("/oauth/callback", params={"code": "x", "state": "inventado"}).status_code == 400
    assert api.get("/oauth/callback", params={"error": "access_denied"}).status_code == 400
    s.cerrar()


def test_oauth_no_disponible_en_modo_cuenta_de_servicio(cliente_api):
    assert cliente_api.get("/oauth/iniciar", follow_redirects=False).status_code == 400


def test_url_real_de_consentimiento_fuera_de_demo(tmp_path, monkeypatch):
    """Fuera del modo demo, /oauth/iniciar redirige a accounts.google.com (no se sigue la redirección)."""
    import warnings

    warnings.filterwarnings("ignore", category=DeprecationWarning)
    from fastapi.testclient import TestClient

    from app.main import crear_app

    config = Config(demo=False, modo_auth="oauth", oauth_client_id="cid.apps.googleusercontent.com",
                    oauth_client_secret="s", db_ruta=str(tmp_path / "r.db"), log_nivel="WARNING")
    s = crear_servicios(config, transporte=__import__("httpx").MockTransport(lambda r: pytest.fail("no debe salir a la red")))
    api = TestClient(crear_app(config, s))
    r = api.get("/oauth/iniciar", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"].startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert "access_type=offline" in r.headers["location"]
    assert api.get("/salud").json()["configuracion_pendiente"] == ["SHEETS_SPREADSHEET_ID (si vas a usar Sheets)"]
    s.cerrar()


# ------------------------------------------------------------------------ CLI


def test_cli_sincronizar_y_reportes(servicios, sim, capsys):
    servicios.repo.crear_turno({"cliente": "Ana", "inicio": "2026-11-23T10:00", "fin": "2026-11-23T10:30"})
    assert cli.main(["sincronizar", "--sheets"], servicios=servicios) == 0
    salida = json.loads(capsys.readouterr().out)
    assert salida["subidos_creados"] == 1 and salida["planilla"]["agregadas"] == 1
    assert cli.main(["reporte-semanal", "--fecha", "2026-11-23"], servicios=servicios) == 0
    assert json.loads(capsys.readouterr().out)["confirmados"] == 1
    assert cli.main(["exportar-turnos"], servicios=servicios) == 0
    capsys.readouterr()
    assert cli.main(["verificar"], servicios=servicios) == 0
    assert json.loads(capsys.readouterr().out)["calendar"] == "ok"
    assert cli.main(["renovar-canales"], servicios=servicios) == 0


def test_cli_devuelve_1_si_hay_errores(servicios, sim, capsys):
    sim.programar_falla(500, contiene="/events", veces=50)
    assert cli.main(["sincronizar"], servicios=servicios) == 1
    servicios.config.spreadsheet_id = ""
    assert cli.main(["reporte-semanal"], servicios=servicios) == 1
    assert cli.main(["crear-canal"], servicios=servicios) == 1  # falta WEBHOOK_URL https


def test_simulador_persiste_entre_corridas(tmp_path, reloj):
    ruta = tmp_path / "sim.json"
    config = Config(demo=True, db_ruta=str(tmp_path / "p.db"), simulador_ruta=str(ruta), log_nivel="WARNING")
    s = crear_servicios(config, espera=lambda _: None, reloj=reloj)
    s.repo.crear_turno({"cliente": "Ana", "inicio": "2026-11-23T10:00", "fin": "2026-11-23T10:30"})
    s.sincronizador.sincronizar()
    s.cerrar()
    assert ruta.is_file()

    # Segunda corrida: Google simulado "recuerda" el evento y el syncToken sigue sirviendo.
    s2 = crear_servicios(config, espera=lambda _: None, reloj=reloj)
    r = s2.sincronizador.sincronizar()
    assert not r.sincronizacion_completa and r.bajados_cancelados == 0
    assert len(s2.simulador._cal("primary")) == 1
    s2.cerrar()


def test_config_desde_entorno(tmp_path, monkeypatch):
    for clave in ("DEMO", "GOOGLE_MODO_AUTH", "CALENDAR_ID", "GOOGLE_SCOPES", "SHEETS_SPREADSHEET_ID"):
        monkeypatch.delenv(clave, raising=False)
    env = tmp_path / ".env"
    env.write_text("# comentario\nDEMO=false\nGOOGLE_MODO_AUTH=OAuth\nCALENDAR_ID=\"agenda@x.com\"\n"
                   "GOOGLE_SCOPES=a, b\n", encoding="utf-8")
    c = Config.desde_entorno(env)
    assert (c.demo, c.modo_auth, c.calendar_id, c.scopes, c.spreadsheet_id) == (False, "oauth", "agenda@x.com", ["a", "b"], "")
    assert "GOOGLE_OAUTH_CLIENT_ID" in c.problemas()
    c.modo_auth = "cuenta_servicio"
    c.credenciales_json = str(tmp_path / "no.json")
    assert any("No existe" in p for p in c.problemas())
    c.modo_auth = "otra"
    assert any("GOOGLE_MODO_AUTH" in p for p in c.problemas())
