"""Cliente de Google Calendar API v3 (eventos, cambios incrementales, freeBusy y canales push)."""
from __future__ import annotations

import logging
from datetime import datetime, time, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from ..tiempo import a_datetime, iso_utc
from .cliente import ClienteGoogle
from .errores import ErrorGoogle, SyncTokenVencido

log = logging.getLogger("google.calendar")


class CalendarAPI:
    def __init__(self, cliente: ClienteGoogle, base_url: str = "https://www.googleapis.com/calendar/v3"):
        self.cliente = cliente
        self.base_url = base_url.rstrip("/")

    def _url(self, *partes: str) -> str:
        return self.base_url + "/" + "/".join(quote(p, safe="") for p in partes)

    # ------------------------------------------------------------------ eventos

    def crear_evento(self, calendario: str, evento: dict) -> dict:
        ev = self.cliente.pedir("POST", self._url("calendars", calendario, "events"), json=evento)
        log.info("Evento creado en Google: %s", ev.get("id"))
        return ev

    def obtener_evento(self, calendario: str, evento_id: str) -> dict:
        return self.cliente.pedir("GET", self._url("calendars", calendario, "events", evento_id))

    def actualizar_evento(self, calendario: str, evento_id: str, cambios: dict) -> dict:
        """PATCH: solo cambia los campos enviados."""
        ev = self.cliente.pedir("PATCH", self._url("calendars", calendario, "events", evento_id), json=cambios)
        log.info("Evento actualizado en Google: %s", evento_id)
        return ev

    def cancelar_evento(self, calendario: str, evento_id: str) -> bool:
        """Borra (cancela) el evento. Devuelve False si ya no existía (404/410), sin fallar."""
        try:
            self.cliente.pedir("DELETE", self._url("calendars", calendario, "events", evento_id))
        except ErrorGoogle as e:
            if e.estado in (404, 410):
                log.info("El evento %s ya estaba borrado en Google", evento_id)
                return False
            raise
        log.info("Evento cancelado en Google: %s", evento_id)
        return True

    def listar_cambios(
        self, calendario: str, sync_token: str | None = None, max_resultados: int = 250
    ) -> tuple[list[dict], str | None]:
        """Lista eventos. Sin `sync_token` es una sincronización completa; con token, solo los cambios.

        Recorre todas las páginas y devuelve (eventos, nextSyncToken).
        Si Google responde 410 lanza SyncTokenVencido (hay que repetir sin token).
        En modo incremental los eventos borrados llegan con status="cancelled".
        """
        eventos: list[dict] = []
        pagina: str | None = None
        while True:
            params: dict[str, Any] = {"maxResults": max_resultados}
            if sync_token:
                params["syncToken"] = sync_token
            if pagina:
                params["pageToken"] = pagina
            try:
                datos = self.cliente.pedir("GET", self._url("calendars", calendario, "events"), params=params)
            except ErrorGoogle as e:
                if e.estado == 410:
                    raise SyncTokenVencido(410, e.mensaje, e.razon) from e
                raise
            eventos.extend(datos.get("items", []))
            pagina = datos.get("nextPageToken")
            if not pagina:
                return eventos, datos.get("nextSyncToken")

    # ----------------------------------------------------------------- freeBusy

    def free_busy(
        self, desde: datetime, hasta: datetime, calendarios: list[str], zona: str = "UTC"
    ) -> dict[str, list[tuple[datetime, datetime]]]:
        """Devuelve los intervalos ocupados de cada calendario entre `desde` y `hasta`."""
        cuerpo = {
            "timeMin": iso_utc(desde),
            "timeMax": iso_utc(hasta),
            "timeZone": zona,
            "items": [{"id": c} for c in calendarios],
        }
        datos = self.cliente.pedir("POST", self._url("freeBusy"), json=cuerpo)
        resultado: dict[str, list[tuple[datetime, datetime]]] = {}
        for cal_id, info in (datos.get("calendars") or {}).items():
            if info.get("errors"):
                razon = info["errors"][0].get("reason", "")
                raise ErrorGoogle(404 if razon == "notFound" else 400, f"freeBusy falló para {cal_id}", razon)
            # Google puede devolver los bloques en UTC ("Z"): se pasan a la zona pedida para mostrarlos.
            tz = ZoneInfo(zona)
            resultado[cal_id] = [
                (a_datetime(b["start"], zona).astimezone(tz), a_datetime(b["end"], zona).astimezone(tz))
                for b in info.get("busy", [])
            ]
        return resultado

    # ----------------------------------------------------------- canales (push)

    def crear_canal(self, calendario: str, canal_id: str, direccion: str, token: str, ttl_segundos: int) -> dict:
        """Pide a Google que avise por POST a `direccion` (https pública) cuando cambien los eventos."""
        cuerpo = {
            "id": canal_id,
            "type": "web_hook",
            "address": direccion,
            "token": token,
            "params": {"ttl": str(ttl_segundos)},
        }
        return self.cliente.pedir("POST", self._url("calendars", calendario, "events", "watch"), json=cuerpo)

    def detener_canal(self, canal_id: str, resource_id: str) -> None:
        self.cliente.pedir("POST", self._url("channels", "stop"), json={"id": canal_id, "resourceId": resource_id})


# ---------------------------------------------------------------- horarios libres


def unir_intervalos(intervalos: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    unidos: list[list[datetime]] = []
    for ini, fin in sorted(intervalos):
        if unidos and ini <= unidos[-1][1]:
            unidos[-1][1] = max(unidos[-1][1], fin)
        else:
            unidos.append([ini, fin])
    return [(a, b) for a, b in unidos]


def calcular_libres(
    ocupados: list[tuple[datetime, datetime]],
    desde: datetime,
    hasta: datetime,
    duracion: timedelta,
    jornada: tuple[time, time] = (time(9, 0), time(18, 0)),
    dias_habiles: set[int] | None = None,
    paso: timedelta | None = None,
) -> list[tuple[datetime, datetime]]:
    """Turnos libres de `duracion` dentro de la jornada laboral, salteando lo ocupado.

    `dias_habiles` usa 0=lunes ... 6=domingo (por defecto lunes a viernes). `paso` es cada cuánto
    puede empezar un turno (por defecto, la misma duración). Se trabaja en la zona horaria de `desde`.
    """
    if duracion <= timedelta(0):
        raise ValueError("La duración tiene que ser mayor a cero")
    dias_habiles = {0, 1, 2, 3, 4} if dias_habiles is None else dias_habiles
    paso = paso or duracion
    tz = desde.tzinfo
    ocupados = unir_intervalos(ocupados)
    libres: list[tuple[datetime, datetime]] = []
    dia = desde.date()
    while dia <= hasta.astimezone(tz).date():
        if dia.weekday() in dias_habiles:
            inicio_j = max(datetime.combine(dia, jornada[0], tz), desde)
            fin_j = min(datetime.combine(dia, jornada[1], tz), hasta)
            t = datetime.combine(dia, jornada[0], tz)
            while t < inicio_j:  # alinear al paso desde el inicio de la jornada
                t += paso
            while t + duracion <= fin_j:
                choque = next((o for o in ocupados if o[0] < t + duracion and o[1] > t), None)
                if choque is None:
                    libres.append((t, t + duracion))
                    t += paso
                else:
                    # saltar al final del bloque ocupado, alineado al paso
                    while t < choque[1]:
                        t += paso
        dia += timedelta(days=1)
    return libres
