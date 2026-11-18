"""Exportaciones a Google Sheets: espejo de la tabla de turnos y reporte semanal."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from .google.sheets import SheetsAPI, rango_a1
from .tiempo import a_datetime

log = logging.getLogger("reportes")

ENCABEZADOS_TURNOS = [
    "id", "cliente", "email", "telefono", "servicio", "inicio", "fin", "estado", "notas",
    "google_event_id", "actualizado",
]
ENCABEZADOS_REPORTE = ["Fecha", "Día", "Desde", "Hasta", "Cliente", "Servicio", "Estado", "Minutos"]
DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def turno_a_registro(turno: dict) -> dict:
    return {col: turno.get(col) or "" for col in ENCABEZADOS_TURNOS}


def volcar_turnos(sheets: SheetsAPI, planilla: str, hoja: str, turnos: list[dict]) -> dict:
    """Escribe/actualiza los turnos en la pestaña (una fila por turno, clave = id)."""
    resultado = sheets.upsert_por_clave(
        planilla, hoja, "id", [turno_a_registro(t) for t in turnos], encabezados=ENCABEZADOS_TURNOS
    )
    return {"hoja": hoja, **resultado}


def lunes_de(fecha: date) -> date:
    return fecha - timedelta(days=fecha.weekday())


def armar_reporte_semanal(turnos: list[dict], lunes: date, zona: str) -> tuple[list[list], dict]:
    """Arma las filas del reporte de la semana que empieza en `lunes` (sin tocar Google)."""
    inicio_semana = a_datetime(lunes, zona)
    fin_semana = inicio_semana + timedelta(days=7)
    filas: list[list] = []
    confirmados = cancelados = minutos_total = 0
    for t in sorted(turnos, key=lambda t: t["inicio_utc"]):
        ini = a_datetime(t["inicio"], zona).astimezone(inicio_semana.tzinfo)
        fin = a_datetime(t["fin"], zona).astimezone(inicio_semana.tzinfo)
        if not (inicio_semana <= ini < fin_semana):
            continue
        minutos = int((fin - ini).total_seconds() // 60)
        if t["estado"] == "cancelado":
            cancelados += 1
        else:
            confirmados += 1
            minutos_total += minutos
        filas.append([
            ini.strftime("%d/%m/%Y"), DIAS[ini.weekday()], ini.strftime("%H:%M"), fin.strftime("%H:%M"),
            t["cliente"], t["servicio"], t["estado"], minutos,
        ])
    resumen = {
        "semana": lunes.isoformat(),
        "confirmados": confirmados,
        "cancelados": cancelados,
        "horas_reservadas": round(minutos_total / 60, 2),
    }
    hasta = lunes + timedelta(days=6)
    valores = [
        [f"Turnos del {lunes.strftime('%d/%m/%Y')} al {hasta.strftime('%d/%m/%Y')}"],
        [],
        ENCABEZADOS_REPORTE,
        *filas,
        [],
        ["Confirmados", confirmados],
        ["Cancelados", cancelados],
        ["Horas reservadas", resumen["horas_reservadas"]],
    ]
    return valores, resumen


def exportar_reporte_semanal(
    sheets: SheetsAPI, planilla: str, hoja: str, turnos: list[dict], fecha: date | datetime, zona: str
) -> dict:
    """Crea (si hace falta), limpia y reescribe la pestaña del reporte con la semana de `fecha`."""
    if isinstance(fecha, datetime):
        fecha = fecha.date()
    lunes = lunes_de(fecha)
    valores, resumen = armar_reporte_semanal(turnos, lunes, zona)
    sheets.asegurar_hoja(planilla, hoja)
    sheets.limpiar_rango(planilla, rango_a1(hoja))
    sheets.escribir_rango(planilla, rango_a1(hoja, "A1"), valores)
    log.info("Reporte semanal %s exportado a %s", lunes, hoja)
    return {"hoja": hoja, **resumen}
