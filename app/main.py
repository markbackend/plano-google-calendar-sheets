"""API REST (FastAPI): turnos, Google Calendar, Google Sheets, sincronización, OAuth y webhook push.

Arrancar:  .venv/Scripts/python.exe -m uvicorn app.main:app --port 8000
Documentación interactiva: http://127.0.0.1:8000/docs
"""
from __future__ import annotations

import logging
import secrets
from datetime import date, datetime, time, timedelta
from typing import Any

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import __version__
from .config import Config, configurar_logs
from .db import TurnoNoEncontrado
from .google.calendar import calcular_libres
from .google.errores import ErrorAutenticacion, ErrorGoogle
from .google.sheets import rango_a1
from .reportes import exportar_reporte_semanal, volcar_turnos
from .servicios import Servicios, crear_servicios
from .tiempo import a_datetime

log = logging.getLogger("api")


# ------------------------------------------------------------------ modelos


class TurnoNuevo(BaseModel):
    cliente: str = Field(min_length=1, examples=["Ana Pérez"])
    servicio: str = Field("", examples=["Consulta"])
    email: str = ""
    telefono: str = ""
    inicio: datetime = Field(examples=["2026-11-20T10:00:00-03:00"])
    fin: datetime = Field(examples=["2026-11-20T10:30:00-03:00"])
    notas: str = ""
    verificar_disponibilidad: bool | None = Field(None, description="Por defecto usa VERIFICAR_DISPONIBILIDAD")


class TurnoCambios(BaseModel):
    cliente: str | None = Field(None, min_length=1)
    servicio: str | None = None
    email: str | None = None
    telefono: str | None = None
    inicio: datetime | None = None
    fin: datetime | None = None
    notas: str | None = None


class HojaNueva(BaseModel):
    titulo: str = Field(min_length=1)
    encabezados: list[str] = []


class FilasNuevas(BaseModel):
    hoja: str = Field(min_length=1)
    filas: list[list[Any]] | None = Field(None, description="Filas como listas de valores")
    registros: list[dict[str, Any]] | None = Field(None, description="O filas como objetos (usa los encabezados)")


class UpsertPorClave(BaseModel):
    hoja: str = Field(min_length=1)
    columna_clave: str = Field(min_length=1, examples=["id"])
    registros: list[dict[str, Any]] = Field(min_length=1)


class PedidoReporte(BaseModel):
    fecha: date | None = Field(None, description="Cualquier día de la semana a exportar (por defecto, hoy)")
    hoja: str | None = None


# ---------------------------------------------------------------------- app


def crear_app(config: Config | None = None, servicios: Servicios | None = None) -> FastAPI:
    config = config or (servicios.config if servicios else Config.desde_entorno())
    configurar_logs(config.log_nivel)
    s = servicios or crear_servicios(config)
    zona = config.zona_horaria

    app = FastAPI(
        title="Plano Google Calendar + Sheets",
        version=__version__,
        description="Turnos propios sincronizados con Google Calendar y exportados a Google Sheets.",
    )
    app.state.servicios = s
    estados_oauth: set[str] = set()

    def requiere_api_key(x_api_key: str | None = Header(None)) -> None:
        if config.api_key and not (x_api_key and secrets.compare_digest(x_api_key, config.api_key)):
            raise HTTPException(401, "Falta o es incorrecta la cabecera X-API-Key")

    protegido = [Depends(requiere_api_key)]

    # ---------------------------------------------------------- errores

    @app.exception_handler(ErrorGoogle)
    def _error_google(_: Request, e: ErrorGoogle):
        return JSONResponse(status_code=502, content={"detail": f"Error de Google: {e.mensaje}", "estado_google": e.estado, "razon": e.razon})

    @app.exception_handler(ErrorAutenticacion)
    def _error_auth(_: Request, e: ErrorAutenticacion):
        return JSONResponse(status_code=503, content={"detail": f"Sin acceso a Google: {e}"})

    @app.exception_handler(TurnoNoEncontrado)
    def _no_encontrado(_: Request, e: TurnoNoEncontrado):
        return JSONResponse(status_code=404, content={"detail": str(e)})

    @app.exception_handler(ValueError)
    def _valor(_: Request, e: ValueError):
        return JSONResponse(status_code=400, content={"detail": str(e)})

    # ---------------------------------------------------------- general

    @app.get("/salud", tags=["general"])
    def salud():
        return {
            "ok": True,
            "version": __version__,
            "demo": config.demo,
            "modo_auth": config.modo_auth,
            "calendar_id": config.calendar_id,
            "configuracion_pendiente": config.problemas(),
        }

    # --------------------------------------------------------------- OAuth

    @app.get("/oauth/iniciar", tags=["oauth"])
    def oauth_iniciar():
        if not s.oauth:
            raise HTTPException(400, "GOOGLE_MODO_AUTH no es 'oauth'")
        estado = secrets.token_urlsafe(16)
        estados_oauth.add(estado)
        if s.simulador is not None:
            # En la demo no hay pantalla de Google: se va a un consentimiento simulado.
            return RedirectResponse(f"/simulador/oauth/consentimiento?state={estado}")
        return RedirectResponse(s.oauth.url_consentimiento(estado))

    @app.get("/oauth/callback", tags=["oauth"])
    def oauth_callback(code: str | None = None, state: str | None = None, error: str | None = None):
        if not s.oauth:
            raise HTTPException(400, "GOOGLE_MODO_AUTH no es 'oauth'")
        if error:
            raise HTTPException(400, f"Google devolvió error: {error}")
        if not code or not state or state not in estados_oauth:
            raise HTTPException(400, "Falta el código o el parámetro state no es válido")
        estados_oauth.discard(state)
        tokens = s.oauth.canjear_codigo(code)
        return {"ok": True, "mensaje": "Cuenta de Google autorizada", "tiene_refresh_token": bool(tokens.get("refresh_token"))}

    # -------------------------------------------------------------- turnos

    def _despues_de_cambio(turno: dict) -> dict:
        """Sube el cambio a Google al instante (si está activado) y actualiza la planilla espejo."""
        resultado = {"turno": turno, "sincronizado": False, "en_planilla": False}
        if config.sync_inmediato:
            try:
                s.sincronizador.subir_turno(turno["id"])
                resultado["sincronizado"] = True
            except (ErrorGoogle, ErrorAutenticacion) as e:
                log.warning("No se pudo subir el turno %s ahora, queda pendiente: %s", turno["id"], e)
        turno = s.repo.obtener_turno(turno["id"])
        resultado["turno"] = turno
        if config.sheets_espejo_turnos and config.spreadsheet_id:
            try:
                volcar_turnos(s.sheets, config.spreadsheet_id, config.hoja_turnos, [turno])
                resultado["en_planilla"] = True
            except (ErrorGoogle, ErrorAutenticacion) as e:
                log.warning("No se pudo actualizar la planilla con el turno %s: %s", turno["id"], e)
        return resultado

    def _verificar_horario(inicio: datetime, fin: datetime, excluir_id: str | None = None) -> None:
        if fin <= inicio:
            raise HTTPException(422, "La hora de fin tiene que ser posterior a la de inicio")
        if s.repo.solapados(inicio, fin, excluir_id):
            raise HTTPException(409, "Ya hay un turno en ese horario")
        ocupados = s.calendar.free_busy(inicio, fin, [config.calendar_id], zona).get(config.calendar_id, [])
        if excluir_id:
            propio = s.repo.obtener_turno(excluir_id)
            ocupados = [
                o for o in ocupados
                if not (o[0] >= a_datetime(propio["inicio"], zona) and o[1] <= a_datetime(propio["fin"], zona))
            ]
        if ocupados:
            raise HTTPException(409, "El horario está ocupado en Google Calendar")

    @app.get("/turnos", tags=["turnos"], dependencies=protegido)
    def listar_turnos(desde: datetime | None = None, hasta: datetime | None = None, estado: str | None = None):
        return s.repo.listar_turnos(
            a_datetime(desde, zona) if desde else None, a_datetime(hasta, zona) if hasta else None, estado
        )

    @app.post("/turnos", status_code=201, tags=["turnos"], dependencies=protegido)
    def crear_turno(datos: TurnoNuevo):
        inicio, fin = a_datetime(datos.inicio, zona), a_datetime(datos.fin, zona)
        verificar = config.verificar_disponibilidad if datos.verificar_disponibilidad is None else datos.verificar_disponibilidad
        if fin <= inicio:
            raise HTTPException(422, "La hora de fin tiene que ser posterior a la de inicio")
        if verificar:
            _verificar_horario(inicio, fin)
        turno = s.repo.crear_turno(datos.model_dump(exclude={"verificar_disponibilidad"}) | {"inicio": inicio, "fin": fin})
        log.info("Turno creado: %s (%s)", turno["id"], turno["cliente"])
        return _despues_de_cambio(turno)

    @app.get("/turnos/{turno_id}", tags=["turnos"], dependencies=protegido)
    def ver_turno(turno_id: str):
        return s.repo.obtener_turno(turno_id)

    @app.patch("/turnos/{turno_id}", tags=["turnos"], dependencies=protegido)
    def editar_turno(turno_id: str, cambios: TurnoCambios):
        actual = s.repo.obtener_turno(turno_id)
        if actual["estado"] == "cancelado":
            raise HTTPException(409, "El turno está cancelado")
        datos = cambios.model_dump(exclude_none=True)
        if not datos:
            raise HTTPException(422, "No hay cambios")
        if "inicio" in datos or "fin" in datos:
            inicio = a_datetime(datos.get("inicio") or actual["inicio"], zona)
            fin = a_datetime(datos.get("fin") or actual["fin"], zona)
            if config.verificar_disponibilidad:
                _verificar_horario(inicio, fin, excluir_id=turno_id)
            elif fin <= inicio:
                raise HTTPException(422, "La hora de fin tiene que ser posterior a la de inicio")
        turno = s.repo.actualizar_turno(turno_id, datos)
        return _despues_de_cambio(turno)

    @app.delete("/turnos/{turno_id}", tags=["turnos"], dependencies=protegido)
    def cancelar_turno(turno_id: str):
        actual = s.repo.obtener_turno(turno_id)
        if actual["estado"] == "cancelado":
            return {"turno": actual, "sincronizado": True, "en_planilla": False}
        turno = s.repo.actualizar_turno(turno_id, {"estado": "cancelado"})
        log.info("Turno cancelado: %s", turno_id)
        return _despues_de_cambio(turno)

    # ------------------------------------------------------------ calendar

    @app.get("/calendar/libres", tags=["calendar"], dependencies=protegido)
    def horarios_libres(
        desde: datetime,
        hasta: datetime,
        duracion_min: int = Query(30, ge=5, le=24 * 60),
        jornada_inicio: time = time(9, 0),
        jornada_fin: time = time(18, 0),
        dias: str = Query("0,1,2,3,4", description="Días hábiles: 0=lunes ... 6=domingo"),
    ):
        d, h = a_datetime(desde, zona), a_datetime(hasta, zona)
        if h <= d or h - d > timedelta(days=62):
            raise HTTPException(422, "El rango tiene que ser válido y de 62 días como máximo")
        ocupados = s.calendar.free_busy(d, h, [config.calendar_id], zona).get(config.calendar_id, [])
        libres = calcular_libres(
            ocupados, d, h, timedelta(minutes=duracion_min), (jornada_inicio, jornada_fin),
            {int(x) for x in dias.split(",") if x.strip()},
        )
        return {
            "ocupados": [{"inicio": a.isoformat(), "fin": b.isoformat()} for a, b in ocupados],
            "libres": [{"inicio": a.isoformat(), "fin": b.isoformat()} for a, b in libres],
        }

    @app.post("/sincronizar", tags=["calendar"], dependencies=protegido)
    def sincronizar(sheets: bool = False):
        resultado = s.sincronizador.sincronizar().como_dict()
        if sheets and config.spreadsheet_id:
            resultado["planilla"] = volcar_turnos(s.sheets, config.spreadsheet_id, config.hoja_turnos, s.repo.listar_turnos())
        return resultado

    @app.post("/calendar/canales", tags=["calendar"], dependencies=protegido)
    def crear_canal():
        return s.canales.crear()

    @app.post("/calendar/canales/renovar", tags=["calendar"], dependencies=protegido)
    def renovar_canales(margen_horas: int | None = None):
        return {"renovados": s.canales.renovar(margen_horas if margen_horas is not None else config.canal_margen_horas)}

    @app.post("/webhooks/calendar", tags=["calendar"])
    def aviso_calendar(
        tareas: BackgroundTasks,
        x_goog_channel_id: str | None = Header(None),
        x_goog_channel_token: str | None = Header(None),
        x_goog_resource_state: str | None = Header(None),
    ):
        """Google llama acá cuando cambia el calendario. Se valida el token y se sincroniza en segundo plano."""
        if not s.canales.validar_aviso(x_goog_channel_id, x_goog_channel_token):
            log.warning("Aviso push rechazado (canal %s)", x_goog_channel_id)
            raise HTTPException(403, "Canal o token inválido")
        if x_goog_resource_state == "sync":  # primer aviso al crear el canal: no hay cambios
            return {"ok": True, "accion": "ninguna"}

        def _sincronizar():
            try:
                s.sincronizador.sincronizar()
            except Exception:
                log.exception("Falló la sincronización disparada por el aviso push")

        tareas.add_task(_sincronizar)
        return {"ok": True, "accion": "sincronizar"}

    # -------------------------------------------------------------- sheets

    def _planilla() -> str:
        if not config.spreadsheet_id:
            raise HTTPException(400, "Falta SHEETS_SPREADSHEET_ID")
        return config.spreadsheet_id

    @app.post("/sheets/hojas", tags=["sheets"], dependencies=protegido)
    def asegurar_hoja(datos: HojaNueva):
        return s.sheets.asegurar_hoja(_planilla(), datos.titulo, datos.encabezados or None)

    @app.get("/sheets/rango", tags=["sheets"], dependencies=protegido)
    def leer_rango(hoja: str, desde: str | None = None, hasta: str | None = None, como_objetos: bool = False):
        if como_objetos:
            return {"registros": s.sheets.leer_como_dicts(_planilla(), hoja)}
        return {"valores": s.sheets.leer_rango(_planilla(), rango_a1(hoja, desde, hasta))}

    @app.post("/sheets/filas", tags=["sheets"], dependencies=protegido)
    def agregar_filas(datos: FilasNuevas):
        planilla = _planilla()
        if datos.registros:
            encabezados = list(dict.fromkeys(k for r in datos.registros for k in r))
            s.sheets.asegurar_hoja(planilla, datos.hoja, encabezados)
            actuales = s.sheets.leer_rango(planilla, rango_a1(datos.hoja, "1", "1"))
            columnas = actuales[0] if actuales else encabezados
            filas = [[r.get(c, "") for c in columnas] for r in datos.registros]
        elif datos.filas:
            s.sheets.asegurar_hoja(planilla, datos.hoja)
            filas = datos.filas
        else:
            raise HTTPException(422, "Mandá 'filas' o 'registros'")
        return s.sheets.agregar_filas(planilla, datos.hoja, filas)

    @app.put("/sheets/filas/por-clave", tags=["sheets"], dependencies=protegido)
    def upsert(datos: UpsertPorClave):
        return s.sheets.upsert_por_clave(_planilla(), datos.hoja, datos.columna_clave, datos.registros)

    @app.post("/sheets/turnos", tags=["sheets"], dependencies=protegido)
    def exportar_turnos():
        return volcar_turnos(s.sheets, _planilla(), config.hoja_turnos, s.repo.listar_turnos())

    @app.post("/sheets/reporte-semanal", tags=["sheets"], dependencies=protegido)
    def reporte_semanal(pedido: PedidoReporte | None = None):
        pedido = pedido or PedidoReporte()
        return exportar_reporte_semanal(
            s.sheets, _planilla(), pedido.hoja or config.hoja_reporte, s.repo.listar_turnos(),
            pedido.fecha or date.today(), zona,
        )

    # ----------------------------------------------- simulador (solo demo)

    if s.simulador is not None:
        from .simulador import _Error as ErrorSimulado

        sim = s.simulador

        @app.exception_handler(ErrorSimulado)
        def _error_simulado(_: Request, e: ErrorSimulado):
            return JSONResponse(status_code=e.estado, content={"detail": e.mensaje, "razon": e.razon})

        @app.get("/simulador/eventos", tags=["simulador"])
        def sim_eventos():
            """Lo que hay 'en Google Calendar' (simulado)."""
            return [sim._publico(e) for e in sim._cal(config.calendar_id).values()]

        @app.post("/simulador/eventos", tags=["simulador"])
        def sim_crear(evento: dict):
            """Simula que alguien crea un evento a mano en Google Calendar."""
            return sim.crear_evento_externo(config.calendar_id, evento)

        @app.patch("/simulador/eventos/{evento_id}", tags=["simulador"])
        def sim_editar(evento_id: str, cambios: dict):
            return sim.editar_evento_externo(config.calendar_id, evento_id, cambios)

        @app.delete("/simulador/eventos/{evento_id}", tags=["simulador"])
        def sim_borrar(evento_id: str):
            sim.borrar_evento_externo(config.calendar_id, evento_id)
            return {"ok": True}

        @app.post("/simulador/invalidar-sync-token", tags=["simulador"])
        def sim_410():
            """La próxima sincronización recibe 410 y hace sincronización completa."""
            sim.invalidar_sync_tokens()
            return {"ok": True}

        @app.get("/simulador/planilla/{hoja}", tags=["simulador"])
        def sim_planilla(hoja: str):
            return {"valores": sim.valores(config.spreadsheet_id, hoja)}

        @app.get("/simulador/oauth/consentimiento", tags=["simulador"])
        def sim_consentimiento(state: str):
            """Simula que el usuario tocó "Permitir" en la pantalla de Google: vuelve al callback con un code."""
            return RedirectResponse(f"/oauth/callback?code={sim.emitir_codigo_oauth()}&state={state}")

    return app


_app: FastAPI | None = None


def __getattr__(nombre: str):
    """`uvicorn app.main:app` pide el atributo `app`: se crea recién ahí, con la configuración del entorno.

    Así importar este módulo (por ejemplo en las pruebas) no abre la base ni crea clientes.
    """
    global _app
    if nombre == "app":
        if _app is None:
            _app = crear_app()
        return _app
    raise AttributeError(nombre)
