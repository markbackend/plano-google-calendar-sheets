"""Google Sheets: pestañas, append, lectura, actualización por clave y reporte semanal."""
from __future__ import annotations

from datetime import date

import httpx
import pytest

from app.google.cliente import ClienteGoogle
from app.google.errores import ErrorGoogle
from app.google.sheets import SheetsAPI, letra_columna, rango_a1
from app.reportes import armar_reporte_semanal, exportar_reporte_semanal, volcar_turnos
from app.simulador import parsear_rango

P = "planilla-prueba"


def test_letras_y_rangos():
    assert [letra_columna(n) for n in (1, 26, 27, 52, 703)] == ["A", "Z", "AA", "AZ", "AAA"]
    with pytest.raises(ValueError):
        letra_columna(0)
    assert rango_a1("Turnos") == "'Turnos'"
    assert rango_a1("Hoja de Ana's", "A1", "C3") == "'Hoja de Ana''s'!A1:C3"
    assert parsear_rango("'Hoja de Ana''s'!B2:C") == ("Hoja de Ana's", 2, 2, float("inf"), 3)


def test_crear_hoja_con_encabezados_una_sola_vez(servicios, sim):
    sh = servicios.sheets
    r = sh.asegurar_hoja(P, "Pedidos", ["id", "cliente"])
    assert r == {"hoja": "Pedidos", "creada": True, "encabezados_escritos": True}
    assert sh.asegurar_hoja(P, "Pedidos", ["id", "cliente"]) == {"hoja": "Pedidos", "creada": False, "encabezados_escritos": False}
    assert "Pedidos" in sh.hojas(P)
    assert sim.valores(P, "Pedidos") == [["id", "cliente"]]


def test_append_y_leer(servicios):
    sh = servicios.sheets
    sh.asegurar_hoja(P, "Ventas", ["fecha", "monto"])
    sh.agregar_filas(P, "Ventas", [["2026-11-18", 100], ["2026-11-19", None]])
    sh.agregar_filas(P, "Ventas", [["2026-11-20", 250.0]])
    assert sh.leer_rango(P, rango_a1("Ventas")) == [["fecha", "monto"], ["2026-11-18", "100"], ["2026-11-19"], ["2026-11-20", "250"]]
    assert sh.leer_rango(P, rango_a1("Ventas", "B2", "B3")) == [["100"]]
    assert sh.leer_como_dicts(P, "Ventas")[1] == {"fecha": "2026-11-19", "monto": ""}
    assert sh.leer_rango(P, rango_a1("Ventas", "Z1", "Z9")) == []  # rango vacío: Google omite "values"


def test_upsert_por_clave_actualiza_agrega_y_suma_columnas(servicios, sim):
    sh = servicios.sheets
    r = sh.upsert_por_clave(P, "Pedidos", "pedido", [{"pedido": "A-1", "total": 10}, {"pedido": "A-2", "total": 20}])
    assert r == {"actualizadas": 0, "agregadas": 2}
    r = sh.upsert_por_clave(P, "Pedidos", "pedido", [{"pedido": "A-2", "estado": "pagado"}, {"pedido": "A-3", "total": 5}])
    assert r == {"actualizadas": 1, "agregadas": 1}
    assert sim.valores(P, "Pedidos") == [
        ["pedido", "total", "estado"],
        ["A-1", "10"],
        ["A-2", "20", "pagado"],  # conserva lo que no se mandó
        ["A-3", "5", ""],
    ]
    with pytest.raises(ValueError, match="columna clave"):
        sh.upsert_por_clave(P, "Pedidos", "pedido", [{"total": 1}])
    with pytest.raises(ValueError, match="no tiene la columna"):
        sh.upsert_por_clave(P, "Pedidos", "codigo", [{"codigo": "x"}])
    assert sh.upsert_por_clave(P, "Pedidos", "pedido", []) == {"actualizadas": 0, "agregadas": 0}


def test_upsert_clave_numerica_se_compara_como_texto(servicios):
    sh = servicios.sheets
    sh.upsert_por_clave(P, "Stock", "sku", [{"sku": 101, "cantidad": 3}])
    r = sh.upsert_por_clave(P, "Stock", "sku", [{"sku": 101, "cantidad": 7}])
    assert r == {"actualizadas": 1, "agregadas": 0}
    assert sh.leer_como_dicts(P, "Stock") == [{"sku": "101", "cantidad": "7"}]


def test_errores_de_sheets_se_informan(sim, servicios):
    sim.crear_planillas = False
    with pytest.raises(ErrorGoogle) as e:
        servicios.sheets.hojas("no-existe")
    assert e.value.estado == 404


def test_append_manda_los_parametros_correctos():
    vistos = []

    class TokenFijo:
        def token(self):
            return "t"

        def invalidar(self):
            pass

    def manejar(request: httpx.Request):
        vistos.append(request)
        return httpx.Response(200, json={"updates": {"updatedRows": 1}})

    sh = SheetsAPI(ClienteGoogle(httpx.Client(transport=httpx.MockTransport(manejar)), TokenFijo()))
    assert sh.agregar_filas("ID123", "Mi hoja", [["a"]]) == {"updatedRows": 1}
    req = vistos[0]
    assert req.url.raw_path.decode().startswith("/v4/spreadsheets/ID123/values/%27Mi%20hoja%27%21A1:append")
    assert req.url.params["valueInputOption"] == "USER_ENTERED"
    assert req.url.params["insertDataOption"] == "INSERT_ROWS"


# ---------------------------------------------------------------- reportes


def turnos_de_prueba(repo):
    a = repo.crear_turno({"cliente": "Ana", "servicio": "Consulta", "inicio": "2026-11-23T10:00", "fin": "2026-11-23T10:30"})
    repo.crear_turno({"cliente": "Bruno", "servicio": "Control", "inicio": "2026-11-25T15:00", "fin": "2026-11-25T16:30"})
    c = repo.crear_turno({"cliente": "Carla", "inicio": "2026-11-26T09:00", "fin": "2026-11-26T10:00"})
    repo.crear_turno({"cliente": "Fuera", "inicio": "2026-11-30T09:00", "fin": "2026-11-30T10:00"})  # otra semana
    repo.actualizar_turno(c["id"], {"estado": "cancelado"})
    return a


def test_armar_reporte_semanal(servicios):
    turnos_de_prueba(servicios.repo)
    valores, resumen = armar_reporte_semanal(servicios.repo.listar_turnos(), date(2026, 11, 23), servicios.config.zona_horaria)
    assert resumen == {"semana": "2026-11-23", "confirmados": 2, "cancelados": 1, "horas_reservadas": 2.0}
    assert valores[0] == ["Turnos del 23/11/2026 al 29/11/2026"]
    assert valores[3] == ["23/11/2026", "lunes", "10:00", "10:30", "Ana", "Consulta", "confirmado", 30]
    assert [f[4] for f in valores[3:6]] == ["Ana", "Bruno", "Carla"]


def test_exportar_reporte_reescribe_la_pestana(servicios, sim):
    turnos_de_prueba(servicios.repo)
    zona = servicios.config.zona_horaria
    r = exportar_reporte_semanal(servicios.sheets, P, "Reporte", servicios.repo.listar_turnos(), date(2026, 11, 25), zona)
    assert r["semana"] == "2026-11-23" and r["confirmados"] == 2
    filas = [f for f in sim.valores(P, "Reporte") if any(f)]
    assert filas[0] == ["Turnos del 23/11/2026 al 29/11/2026"]
    assert ["Horas reservadas", "2"] in filas
    assert not any("Fuera" in f for f in filas)

    # La semana siguiente tiene menos filas: lo de la semana anterior tiene que desaparecer.
    exportar_reporte_semanal(servicios.sheets, P, "Reporte", servicios.repo.listar_turnos(), date(2026, 11, 30), zona)
    filas = [f for f in sim.valores(P, "Reporte") if any(f)]
    assert filas[0] == ["Turnos del 30/11/2026 al 06/12/2026"]
    assert not any("Ana" in f for f in filas) and any("Fuera" in f for f in filas)


def test_volcar_turnos_actualiza_por_id(servicios, sim):
    a = turnos_de_prueba(servicios.repo)
    assert volcar_turnos(servicios.sheets, P, "Turnos", servicios.repo.listar_turnos()) == {"hoja": "Turnos", "actualizadas": 0, "agregadas": 4}
    servicios.repo.actualizar_turno(a["id"], {"cliente": "Ana María"})
    r = volcar_turnos(servicios.sheets, P, "Turnos", [servicios.repo.obtener_turno(a["id"])])
    assert r == {"hoja": "Turnos", "actualizadas": 1, "agregadas": 0}
    filas = sim.valores(P, "Turnos")
    assert len(filas) == 5 and filas[0][0] == "id"
    assert [f[1] for f in filas if f[0] == a["id"]] == ["Ana María"]
