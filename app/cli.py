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

from .config import Config, ErrorConfig, configurar_logs
from .diagnostico import arreglo_calendar, arreglo_sheets, arreglo_token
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
    """Primera conexión real: pide un token, lee el calendario y la planilla (solo lectura).

    Cada error viene con "Arreglo:" = el paso exacto a hacer (Google Cloud Console, calendario compartido o .env).
    """
    c = s.config
    email = getattr(s.auth, "email", "")
    salida: dict = {"demo": c.demo, "modo_auth": c.modo_auth, "faltan": c.problemas(), "pasos": []}
    if email:
        salida["cuenta_servicio"] = email

    def paso(nombre: str, ok: bool, detalle: str) -> None:
        salida["pasos"].append({"paso": nombre, "ok": ok, "detalle": detalle})

    try:
        s.auth.token()
        salida["token"] = "ok"
        paso("token", True, "Google dio un token")
    except ErrorAutenticacion as e:
        salida["error"] = str(e)
        paso("token", False, f"{e} {arreglo_token(str(e), c, email)}")
    if "error" not in salida:
        try:
            s.calendar.listar_cambios(c.calendar_id, None, max_resultados=1)
            salida["calendar"] = "ok"
            paso("calendar", True, f"Se leyó el calendario {c.calendar_id}")
        except ErrorGoogle as e:
            salida["error"] = str(e)
            paso("calendar", False, f"{e} {arreglo_calendar(e, c, email)}")
        if c.spreadsheet_id:
            try:
                hojas = s.sheets.hojas(c.spreadsheet_id)
                salida["hojas"] = hojas
                faltan_hojas = [h for h in (c.hoja_turnos, c.hoja_reporte) if h not in hojas]
                detalle = f"Pestañas: {', '.join(hojas)}"
                if faltan_hojas:
                    detalle += (f". No existen {', '.join(faltan_hojas)}: se crean solas la primera vez "
                                "(si ya existen con otro nombre, corregí SHEETS_HOJA_TURNOS / SHEETS_HOJA_REPORTE)")
                paso("sheets", True, detalle)
            except ErrorGoogle as e:
                salida.setdefault("error", str(e))
                paso("sheets", False, f"{e} {arreglo_sheets(e, c, email)}")
    for p in salida["pasos"]:
        print(("OK    " if p["ok"] else "FALLA ") + p["paso"] + ": " + p["detalle"], file=sys.stderr)
    for f in salida["faltan"]:
        print("FALTA " + f, file=sys.stderr)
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
    try:
        config = servicios.config if servicios else Config.desde_entorno()
    except ErrorConfig as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    configurar_logs(config.log_nivel)
    try:
        s = servicios or crear_servicios(config)
    except ErrorAutenticacion as e:
        print(f"ERROR: {e}\n{arreglo_token(str(e), config)}", file=sys.stderr)
        return 1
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
