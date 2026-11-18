"""Tareas por línea de comandos (para el Programador de tareas de Windows o cron).

Ejemplos:
    .venv/Scripts/python.exe -m app.cli sincronizar --sheets
    .venv/Scripts/python.exe -m app.cli renovar-canales
    .venv/Scripts/python.exe -m app.cli reporte-semanal --fecha 2026-11-20
    .venv/Scripts/python.exe -m app.cli verificar

Código de salida: 0 si salió bien, 1 si hubo errores (así el programador de tareas lo marca).
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date

from .config import Config, configurar_logs
from .google.errores import ErrorAutenticacion, ErrorGoogle
from .reportes import exportar_reporte_semanal, volcar_turnos
from .servicios import Servicios, crear_servicios

log = logging.getLogger("cli")


def _imprimir(datos) -> None:
    print(json.dumps(datos, ensure_ascii=False, indent=2, default=str))


def cmd_sincronizar(s: Servicios, args: argparse.Namespace) -> int:
    resultado = s.sincronizador.sincronizar().como_dict()
    if args.sheets:
        if not s.config.spreadsheet_id:
            log.error("Pediste --sheets pero falta SHEETS_SPREADSHEET_ID")
            return 1
        resultado["planilla"] = volcar_turnos(s.sheets, s.config.spreadsheet_id, s.config.hoja_turnos, s.repo.listar_turnos())
    if args.renovar_canales and s.config.webhook_url:
        resultado["canales_renovados"] = s.canales.renovar(s.config.canal_margen_horas)
    _imprimir(resultado)
    return 1 if resultado["errores"] else 0


def cmd_renovar_canales(s: Servicios, args: argparse.Namespace) -> int:
    _imprimir({"renovados": s.canales.renovar(args.margen_horas or s.config.canal_margen_horas)})
    return 0


def cmd_crear_canal(s: Servicios, args: argparse.Namespace) -> int:
    _imprimir(s.canales.crear())
    return 0


def cmd_reporte_semanal(s: Servicios, args: argparse.Namespace) -> int:
    if not s.config.spreadsheet_id:
        log.error("Falta SHEETS_SPREADSHEET_ID")
        return 1
    fecha = date.fromisoformat(args.fecha) if args.fecha else date.today()
    _imprimir(exportar_reporte_semanal(
        s.sheets, s.config.spreadsheet_id, args.hoja or s.config.hoja_reporte,
        s.repo.listar_turnos(), fecha, s.config.zona_horaria,
    ))
    return 0


def cmd_exportar_turnos(s: Servicios, args: argparse.Namespace) -> int:
    if not s.config.spreadsheet_id:
        log.error("Falta SHEETS_SPREADSHEET_ID")
        return 1
    _imprimir(volcar_turnos(s.sheets, s.config.spreadsheet_id, s.config.hoja_turnos, s.repo.listar_turnos()))
    return 0


def cmd_verificar(s: Servicios, args: argparse.Namespace) -> int:
    """Revisa la configuración y prueba pedir un token y leer el calendario y la planilla."""
    salida: dict = {"demo": s.config.demo, "modo_auth": s.config.modo_auth, "faltan": s.config.problemas()}
    try:
        s.auth.token()
        salida["token"] = "ok"
        s.calendar.listar_cambios(s.config.calendar_id, None, max_resultados=1)
        salida["calendar"] = "ok"
        if s.config.spreadsheet_id:
            salida["hojas"] = s.sheets.hojas(s.config.spreadsheet_id)
    except (ErrorAutenticacion, ErrorGoogle) as e:
        salida["error"] = str(e)
    _imprimir(salida)
    return 1 if "error" in salida or salida["faltan"] else 0


def armar_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.cli", description="Tareas del plano Google Calendar + Sheets")
    sub = p.add_subparsers(dest="comando", required=True)

    sp = sub.add_parser("sincronizar", help="Sincronización bidireccional con Google Calendar")
    sp.add_argument("--sheets", action="store_true", help="Además vuelca todos los turnos a la planilla")
    sp.add_argument("--renovar-canales", action="store_true", help="Además renueva los canales push por vencer")
    sp.set_defaults(func=cmd_sincronizar)

    sp = sub.add_parser("renovar-canales", help="Renueva los canales push que vencen pronto")
    sp.add_argument("--margen-horas", type=int, default=None)
    sp.set_defaults(func=cmd_renovar_canales)

    sp = sub.add_parser("crear-canal", help="Crea un canal push (necesita WEBHOOK_URL https)")
    sp.set_defaults(func=cmd_crear_canal)

    sp = sub.add_parser("reporte-semanal", help="Exporta el reporte semanal a una pestaña de Sheets")
    sp.add_argument("--fecha", help="Cualquier día de la semana (AAAA-MM-DD). Por defecto, hoy")
    sp.add_argument("--hoja", help="Nombre de la pestaña (por defecto SHEETS_HOJA_REPORTE)")
    sp.set_defaults(func=cmd_reporte_semanal)

    sp = sub.add_parser("exportar-turnos", help="Vuelca todos los turnos a la pestaña de turnos")
    sp.set_defaults(func=cmd_exportar_turnos)

    sp = sub.add_parser("verificar", help="Revisa la configuración y el acceso a Google")
    sp.set_defaults(func=cmd_verificar)
    return p


def main(argv: list[str] | None = None, servicios: Servicios | None = None) -> int:
    args = armar_parser().parse_args(argv)
    config = servicios.config if servicios else Config.desde_entorno()
    configurar_logs(config.log_nivel)
    s = servicios or crear_servicios(config)
    try:
        return args.func(s, args)
    except (ErrorAutenticacion, ErrorGoogle, ValueError) as e:
        log.error("%s", e)
        return 1
    finally:
        if servicios is None:
            s.cerrar()


if __name__ == "__main__":
    sys.exit(main())
