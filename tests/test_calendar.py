"""Cliente HTTP (reintentos, errores) y API de Calendar contra transportes falsos y el simulador."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.google.calendar import CalendarAPI, calcular_libres, unir_intervalos
from app.google.cliente import ClienteGoogle
from app.google.errores import ErrorGoogle, SyncTokenVencido

TZ = ZoneInfo("America/Argentina/Buenos_Aires")


class TokenFijo:
    def token(self) -> str:
        return "t"

    def invalidar(self) -> None:
        pass


def cliente_con(respuestas: list, esperas: list | None = None) -> ClienteGoogle:
    """Cliente cuyo transporte devuelve las respuestas en orden (o lanza la excepción)."""
    cola = list(respuestas)

    def manejar(_):
        r = cola.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    esperas = esperas if esperas is not None else []
    return ClienteGoogle(httpx.Client(transport=httpx.MockTransport(manejar)), TokenFijo(), reintentos=3,
                         espera=esperas.append)


def error(estado, razon="backendError"):
    return httpx.Response(estado, json={"error": {"code": estado, "message": "falla", "errors": [{"reason": razon}]}})


# -------------------------------------------------------------- cliente base


def test_reintenta_errores_temporales_con_espera_exponencial():
    esperas = []
    c = cliente_con([error(503), error(429, "rateLimitExceeded"), httpx.Response(200, json={"ok": 1})], esperas)
    assert c.pedir("GET", "https://x/y") == {"ok": 1}
    assert esperas == [0.5, 1.0]


def test_reintenta_403_de_cuota_pero_no_otros_403():
    c = cliente_con([error(403, "userRateLimitExceeded"), httpx.Response(200, json={})])
    assert c.pedir("GET", "https://x/y") == {}
    c = cliente_con([error(403, "forbidden")])
    with pytest.raises(ErrorGoogle) as e:
        c.pedir("GET", "https://x/y")
    assert e.value.estado == 403 and e.value.razon == "forbidden"


def test_se_rinde_despues_de_los_reintentos():
    esperas = []
    c = cliente_con([error(500)] * 4, esperas)
    with pytest.raises(ErrorGoogle) as e:
        c.pedir("GET", "https://x/y")
    assert e.value.estado == 500 and len(esperas) == 3


def test_error_de_red_se_reintenta_y_luego_falla():
    c = cliente_con([httpx.ConnectError("sin red")] * 4)
    with pytest.raises(ErrorGoogle, match="Error de red"):
        c.pedir("GET", "https://x/y")
    c = cliente_con([httpx.ConnectError("sin red"), httpx.Response(204)])
    assert c.pedir("DELETE", "https://x/y") == {}


def test_400_no_se_reintenta():
    c = cliente_con([error(400, "invalid")])
    with pytest.raises(ErrorGoogle):
        c.pedir("POST", "https://x/y", json={})


# ------------------------------------------------------------------ Calendar


def evento(inicio: datetime, minutos: int = 30, titulo="Consulta - Ana") -> dict:
    return {"summary": titulo, "start": {"dateTime": inicio.isoformat()},
            "end": {"dateTime": (inicio + timedelta(minutes=minutos)).isoformat()}}


def test_crud_de_eventos(servicios):
    cal = servicios.calendar
    ev = cal.crear_evento("primary", evento(datetime(2026, 11, 23, 10, tzinfo=TZ)))
    assert ev["id"] and ev["updated"] and ev["status"] == "confirmed"
    cambiado = cal.actualizar_evento("primary", ev["id"], {"description": "nota"})
    assert cambiado["description"] == "nota" and cambiado["summary"] == "Consulta - Ana"
    assert cambiado["updated"] > ev["updated"]
    assert cal.obtener_evento("primary", ev["id"])["description"] == "nota"
    assert cal.cancelar_evento("primary", ev["id"]) is True
    assert cal.cancelar_evento("primary", ev["id"]) is False  # ya borrado: no falla
    with pytest.raises(ErrorGoogle) as e:
        cal.actualizar_evento("primary", "no-existe", {})
    assert e.value.estado == 404


def test_listar_cambios_incremental_paginado_y_410(servicios, sim):
    cal = servicios.calendar
    for i in range(5):
        cal.crear_evento("primary", evento(datetime(2026, 11, 23, 9 + i, tzinfo=TZ)))
    eventos, token = cal.listar_cambios("primary", max_resultados=2)  # 3 páginas
    assert len(eventos) == 5 and token
    assert sum("events" in p and p.startswith("GET") for p in sim.peticiones) == 3

    vacio, token2 = cal.listar_cambios("primary", token)
    assert vacio == [] and token2

    cal.cancelar_evento("primary", eventos[0]["id"])
    cal.actualizar_evento("primary", eventos[1]["id"], {"summary": "Otro"})
    cambios, token3 = cal.listar_cambios("primary", token2)
    assert {(c["id"], c["status"]) for c in cambios} == {(eventos[0]["id"], "cancelled"), (eventos[1]["id"], "confirmed")}

    sim.invalidar_sync_tokens()
    with pytest.raises(SyncTokenVencido):
        cal.listar_cambios("primary", token3)
    completos, _ = cal.listar_cambios("primary", None)
    assert len(completos) == 4  # la completa no trae los borrados


def test_free_busy_une_bloques_y_respeta_transparentes(servicios, sim):
    cal = servicios.calendar
    base = datetime(2026, 11, 23, 0, tzinfo=TZ)
    cal.crear_evento("primary", evento(base.replace(hour=10), 60))
    cal.crear_evento("primary", evento(base.replace(hour=10, minute=30), 60))  # se pisa con el anterior
    cal.crear_evento("primary", evento(base.replace(hour=15), 30) | {"transparency": "transparent"})
    ocupados = cal.free_busy(base, base + timedelta(days=1), ["primary"], "America/Argentina/Buenos_Aires")
    assert ocupados["primary"] == [(base.replace(hour=10), base.replace(hour=11, minute=30))]
    assert ocupados["primary"][0][0].utcoffset() == timedelta(hours=-3)  # en la zona pedida, no en UTC


def test_free_busy_con_error_de_calendario():
    c = cliente_con([httpx.Response(200, json={"calendars": {"otro@x": {"errors": [{"reason": "notFound"}]}}})])
    with pytest.raises(ErrorGoogle) as e:
        CalendarAPI(c).free_busy(datetime(2026, 1, 1, tzinfo=TZ), datetime(2026, 1, 2, tzinfo=TZ), ["otro@x"])
    assert e.value.estado == 404


def test_url_codifica_el_id_del_calendario():
    vistas = []

    def manejar(request):
        vistas.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"id": "e1"})

    c = ClienteGoogle(httpx.Client(transport=httpx.MockTransport(manejar)), TokenFijo())
    CalendarAPI(c).crear_evento("abc123@group.calendar.google.com", {})
    assert vistas == ["/calendar/v3/calendars/abc123%40group.calendar.google.com/events"]


def test_calcular_libres():
    lunes = datetime(2026, 11, 23, 0, tzinfo=TZ)
    ocupados = [(lunes.replace(hour=10), lunes.replace(hour=11, minute=15))]
    libres = calcular_libres(ocupados, lunes, lunes + timedelta(days=1), timedelta(minutes=60),
                             jornada=(time(9), time(14)))
    assert [(a.hour, a.minute) for a, _ in libres] == [(9, 0), (12, 0), (13, 0)]


def test_calcular_libres_saltea_fin_de_semana_y_respeta_desde():
    sabado = datetime(2026, 11, 28, 0, tzinfo=TZ)
    libres = calcular_libres([], sabado, sabado + timedelta(days=3), timedelta(hours=4))
    assert {a.weekday() for a, _ in libres} == {0}  # solo el lunes
    lunes_1030 = datetime(2026, 11, 23, 10, 30, tzinfo=TZ)
    libres = calcular_libres([], lunes_1030, lunes_1030.replace(hour=13, minute=0), timedelta(minutes=30))
    assert [a.strftime("%H:%M") for a, _ in libres] == ["10:30", "11:00", "11:30", "12:00", "12:30"]
    with pytest.raises(ValueError):
        calcular_libres([], lunes_1030, lunes_1030, timedelta(0))


def test_unir_intervalos():
    t = lambda h: datetime(2026, 1, 1, h, tzinfo=TZ)  # noqa: E731
    assert unir_intervalos([(t(12), t(13)), (t(9), t(10)), (t(10), t(11))]) == [(t(9), t(11)), (t(12), t(13))]


def test_crear_y_frenar_canal(servicios, sim):
    cal = servicios.calendar
    with pytest.raises(ErrorGoogle):
        cal.crear_canal("primary", "c1", "http://inseguro", "tok", 3600)
    canal = cal.crear_canal("primary", "c1", "https://mi.dominio/webhooks/calendar", "tok", 3600)
    assert canal["id"] == "c1" and canal["resourceId"] and int(canal["expiration"]) > 0
    cal.detener_canal("c1", canal["resourceId"])
    assert "c1" not in sim.canales
