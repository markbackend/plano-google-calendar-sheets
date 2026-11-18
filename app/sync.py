"""Sincronización bidireccional e incremental entre la tabla local de turnos y Google Calendar.

Cómo funciona (en este orden, siempre):

1. BAJAR: se piden a Google los cambios desde el último syncToken. Si no hay token (primera vez)
   o Google responde 410 (token vencido), se hace una sincronización completa.
2. SUBIR: se mandan a Google los turnos locales marcados como pendientes.
3. Se guarda el nuevo syncToken.

Regla de conflictos (documentada en el README): si un turno cambió en los dos lados desde la
última sincronización, GANA EL CAMBIO MÁS NUEVO comparando la hora de la última modificación
local (`actualizado`) con el campo `updated` del evento de Google. En empate gana Google.

Sin bucles de eco:
- Lo que viene de Google se guarda con `pendiente_subir = 0`, así nunca se vuelve a mandar.
- Al subir un cambio guardamos el `updated` que devuelve Google. Cuando ese mismo evento vuelve
  en la próxima bajada con el mismo `updated`, se reconoce como eco propio y se ignora.
"""
from __future__ import annotations

import hmac
import logging
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Callable

from .db import Repositorio
from .google.calendar import CalendarAPI
from .google.errores import ErrorGoogle, SyncTokenVencido
from .tiempo import es_mas_nuevo, iso_utc

log = logging.getLogger("sync")


# --------------------------------------------------------------- mapeo de datos


def turno_a_evento(turno: dict, zona: str) -> dict:
    """Turno local -> cuerpo de evento de Google Calendar."""
    titulo = f"{turno['servicio']} - {turno['cliente']}" if turno.get("servicio") else turno["cliente"]
    return {
        "summary": titulo,
        "description": turno.get("notas") or "",
        "start": {"dateTime": turno["inicio"], "timeZone": zona},
        "end": {"dateTime": turno["fin"], "timeZone": zona},
        "status": "confirmed",
        # Propiedades privadas: solo las ve esta app. Sirven para reencontrar el turno.
        "extendedProperties": {
            "private": {
                "turno_id": turno["id"],
                "email": turno.get("email") or "",
                "telefono": turno.get("telefono") or "",
            }
        },
    }


def evento_a_campos(evento: dict) -> dict:
    """Evento de Google -> campos del turno local. El título manda: "Servicio - Cliente" o solo "Cliente"."""
    privado = (evento.get("extendedProperties") or {}).get("private") or {}
    titulo = (evento.get("summary") or "(sin título)").strip()
    if " - " in titulo:
        servicio, cliente = titulo.split(" - ", 1)
    else:
        servicio, cliente = "", titulo
    inicio = evento.get("start") or {}
    fin = evento.get("end") or {}
    return {
        "cliente": cliente.strip(),
        "servicio": servicio.strip(),
        "email": privado.get("email", ""),
        "telefono": privado.get("telefono", ""),
        "notas": evento.get("description") or "",
        "inicio": inicio.get("dateTime") or inicio.get("date"),
        "fin": fin.get("dateTime") or fin.get("date"),
        "estado": "cancelado" if evento.get("status") == "cancelled" else "confirmado",
    }


# ----------------------------------------------------------------- resultado


@dataclass
class ResultadoSync:
    sincronizacion_completa: bool = False
    bajados_nuevos: int = 0
    bajados_actualizados: int = 0
    bajados_cancelados: int = 0
    ecos_ignorados: int = 0
    conflictos_gana_local: int = 0
    conflictos_gana_google: int = 0
    subidos_creados: int = 0
    subidos_actualizados: int = 0
    subidos_cancelados: int = 0
    errores: list[str] = field(default_factory=list)

    def como_dict(self) -> dict:
        return asdict(self)


# ------------------------------------------------------------- sincronizador


class Sincronizador:
    def __init__(self, repo: Repositorio, calendar: CalendarAPI, calendar_id: str, zona: str):
        self.repo = repo
        self.calendar = calendar
        self.calendar_id = calendar_id
        self.zona = zona
        self._lock = threading.Lock()

    @property
    def clave_token(self) -> str:
        return f"sync_token:{self.calendar_id}"

    def sincronizar(self) -> ResultadoSync:
        """Una pasada completa: bajar cambios de Google y subir los locales."""
        with self._lock:
            res = ResultadoSync()
            self._bajar(res)
            self._subir_pendientes(res)
            log.info("Sincronización terminada: %s", res.como_dict())
            return res

    # ------------------------------------------------------------------ bajar

    def _bajar(self, res: ResultadoSync) -> None:
        token = self.repo.obtener_estado(self.clave_token)
        try:
            eventos, nuevo_token = self.calendar.listar_cambios(self.calendar_id, token)
            res.sincronizacion_completa = token is None
        except SyncTokenVencido:
            log.warning("Google respondió 410: el syncToken venció, se hace sincronización completa")
            self.repo.guardar_estado(self.clave_token, None)
            eventos, nuevo_token = self.calendar.listar_cambios(self.calendar_id, None)
            res.sincronizacion_completa = True

        for evento in eventos:
            try:
                self._aplicar_evento(evento, res)
            except Exception as e:  # un evento raro no frena al resto
                log.exception("No se pudo aplicar el evento %s", evento.get("id"))
                res.errores.append(f"evento {evento.get('id')}: {e}")
        if res.sincronizacion_completa:
            self._reconciliar_desaparecidos({e["id"] for e in eventos if e.get("status") != "cancelled"}, res)
        if nuevo_token:
            self.repo.guardar_estado(self.clave_token, nuevo_token)

    def _reconciliar_desaparecidos(self, vivos: set[str], res: ResultadoSync) -> None:
        """En una sincronización completa Google no manda los eventos borrados.

        Si un turno confirmado apunta a un evento que ya no está y no tiene cambios locales
        pendientes, se borró en Google mientras no mirábamos: se cancela acá también.
        Si tiene cambios locales pendientes, se deja: la subida recrea el evento (gana local).
        """
        for turno in self.repo.listar_turnos(estado="confirmado"):
            ev_id = turno["google_event_id"]
            if not ev_id or ev_id in vivos or turno["pendiente_subir"]:
                continue
            ahora = self.repo.ahora()
            self.repo.actualizar_turno(
                turno["id"],
                {"estado": "cancelado", "google_actualizado": ahora, "actualizado": ahora, "pendiente_subir": 0},
                cambio_local=False,
            )
            log.info("Turno %s cancelado: su evento %s ya no existe en Google", turno["id"], ev_id)
            res.bajados_cancelados += 1

    def _buscar_turno(self, evento: dict) -> dict | None:
        turno = self.repo.buscar_por_evento(evento["id"])
        if turno:
            return turno
        privado = (evento.get("extendedProperties") or {}).get("private") or {}
        if privado.get("turno_id"):
            turno = self.repo.buscar_turno(privado["turno_id"])
            if turno and turno.get("google_event_id") not in (None, evento["id"]):
                return None  # el turno ya apunta a otro evento: no mezclar
            return turno
        return None

    def _aplicar_evento(self, evento: dict, res: ResultadoSync) -> None:
        turno = self._buscar_turno(evento)
        # Si Google no manda "updated" (pasa con algunos borrados), se toma ahora: gana Google.
        actualizado_google = evento.get("updated") or self.repo.ahora()

        if evento.get("status") == "cancelled":
            if not turno or turno["estado"] == "cancelado":
                res.ecos_ignorados += 1 if turno else 0
                return
            if turno["pendiente_subir"] and es_mas_nuevo(turno["actualizado"], actualizado_google):
                # Se borró en Google pero acá se editó después: gana local y se vuelve a crear el evento.
                log.info("Conflicto turno %s: borrado en Google, editado después localmente -> se recrea", turno["id"])
                self.repo.actualizar_turno(
                    turno["id"], {"google_event_id": None, "google_actualizado": None}, cambio_local=False
                )
                res.conflictos_gana_local += 1
                return
            if turno["pendiente_subir"]:
                res.conflictos_gana_google += 1
            self.repo.actualizar_turno(
                turno["id"],
                {"estado": "cancelado", "google_actualizado": actualizado_google,
                 "actualizado": actualizado_google, "pendiente_subir": 0},
                cambio_local=False,
            )
            log.info("Turno %s cancelado desde Google", turno["id"])
            res.bajados_cancelados += 1
            return

        campos = evento_a_campos(evento)
        if turno is None:
            nuevo = self.repo.crear_turno(
                {**campos, "google_event_id": evento["id"], "google_actualizado": actualizado_google,
                 "actualizado": actualizado_google},
                origen="google",
                pendiente=False,
            )
            log.info("Turno nuevo desde Google: %s (evento %s)", nuevo["id"], evento["id"])
            res.bajados_nuevos += 1
            return

        if turno["google_actualizado"] and not es_mas_nuevo(actualizado_google, turno["google_actualizado"]):
            res.ecos_ignorados += 1  # es nuestro propio cambio (o uno viejo) que vuelve
            return

        if turno["pendiente_subir"]:
            if es_mas_nuevo(turno["actualizado"], actualizado_google):
                log.info("Conflicto turno %s: el cambio local es más nuevo, gana local", turno["id"])
                res.conflictos_gana_local += 1
                return  # se sube en la fase de subida y pisa a Google
            log.info("Conflicto turno %s: el cambio de Google es más nuevo, gana Google", turno["id"])
            res.conflictos_gana_google += 1

        self.repo.actualizar_turno(
            turno["id"],
            {**campos, "google_event_id": evento["id"], "google_actualizado": actualizado_google,
             "actualizado": actualizado_google, "pendiente_subir": 0},
            cambio_local=False,
        )
        res.bajados_actualizados += 1

    # ------------------------------------------------------------------ subir

    def _subir_pendientes(self, res: ResultadoSync) -> None:
        for turno in self.repo.pendientes():
            try:
                self._subir(turno, res)
            except ErrorGoogle as e:
                log.error("No se pudo subir el turno %s: %s (queda pendiente)", turno["id"], e)
                res.errores.append(f"turno {turno['id']}: {e}")

    def subir_turno(self, turno_id: str) -> ResultadoSync:
        """Sube un turno puntual (lo usan los endpoints para que el cambio se vea al instante)."""
        with self._lock:
            res = ResultadoSync()
            turno = self.repo.obtener_turno(turno_id)
            if turno["pendiente_subir"]:
                self._subir(turno, res)
            return res

    def _subir(self, turno: dict, res: ResultadoSync) -> None:
        evento_id = turno["google_event_id"]
        if turno["estado"] == "cancelado":
            if evento_id:
                self.calendar.cancelar_evento(self.calendar_id, evento_id)
                res.subidos_cancelados += 1
            self.repo.marcar_subido(turno["id"], turno["actualizado"])
            return

        cuerpo = turno_a_evento(turno, self.zona)
        if evento_id:
            try:
                evento = self.calendar.actualizar_evento(self.calendar_id, evento_id, cuerpo)
                res.subidos_actualizados += 1
            except ErrorGoogle as e:
                if e.estado not in (404, 410):
                    raise
                log.warning("El evento %s ya no existe en Google: se crea de nuevo", evento_id)
                evento = self.calendar.crear_evento(self.calendar_id, cuerpo)
                res.subidos_creados += 1
        else:
            evento = self.calendar.crear_evento(self.calendar_id, cuerpo)
            res.subidos_creados += 1
        self.repo.marcar_subido(
            turno["id"], turno["actualizado"], google_event_id=evento["id"], google_actualizado=evento.get("updated")
        )


# ------------------------------------------------------- canales push (watch)


class GestorCanales:
    """Crea, valida y renueva canales de notificaciones push de Calendar.

    Google avisa por POST a WEBHOOK_URL cuando cambia algo; el aviso no trae el cambio,
    solo dispara una sincronización. Los canales vencen (TTL), así que hay que renovarlos antes.
    """

    def __init__(
        self,
        repo: Repositorio,
        calendar: CalendarAPI,
        calendar_id: str,
        webhook_url: str,
        webhook_token: str,
        ttl_segundos: int,
        reloj: Callable[[], float] = time.time,
    ):
        self.repo = repo
        self.calendar = calendar
        self.calendar_id = calendar_id
        self.webhook_url = webhook_url
        self.webhook_token = webhook_token
        self.ttl_segundos = ttl_segundos
        self.reloj = reloj

    def crear(self) -> dict:
        if not self.webhook_url.startswith("https://"):
            raise ValueError("WEBHOOK_URL tiene que ser una URL https pública (Google no avisa a http ni a localhost)")
        if not self.webhook_token:
            raise ValueError("Falta WEBHOOK_TOKEN (texto secreto para validar los avisos)")
        canal_id = uuid.uuid4().hex
        resp = self.calendar.crear_canal(self.calendar_id, canal_id, self.webhook_url, self.webhook_token, self.ttl_segundos)
        expiracion = datetime.fromtimestamp(int(resp["expiration"]) / 1000, tz=timezone.utc)
        canal = {
            "id": canal_id,
            "resource_id": resp["resourceId"],
            "calendar_id": self.calendar_id,
            "token": self.webhook_token,
            "expiracion": iso_utc(expiracion),
        }
        self.repo.guardar_canal(canal)
        log.info("Canal push creado: %s (vence %s)", canal_id, canal["expiracion"])
        return canal

    def renovar(self, margen_horas: int) -> list[dict]:
        """Crea un canal nuevo por cada canal activo que vence dentro de `margen_horas`, y frena el viejo."""
        limite = datetime.fromtimestamp(self.reloj() + margen_horas * 3600, tz=timezone.utc)
        renovados = []
        for canal in self.repo.canales_activos():
            if not es_mas_nuevo(iso_utc(limite), canal["expiracion"]):
                continue
            nuevo = self.crear()
            try:
                self.calendar.detener_canal(canal["id"], canal["resource_id"])
            except ErrorGoogle as e:
                log.warning("No se pudo frenar el canal viejo %s: %s", canal["id"], e)
            self.repo.desactivar_canal(canal["id"])
            renovados.append({"anterior": canal["id"], "nuevo": nuevo["id"], "vence": nuevo["expiracion"]})
            log.info("Canal %s renovado por %s", canal["id"], nuevo["id"])
        return renovados

    def validar_aviso(self, canal_id: str | None, token: str | None) -> bool:
        if not canal_id:
            return False
        canal = self.repo.obtener_canal(canal_id)
        if not canal or not canal["activo"]:
            return False
        return hmac.compare_digest(canal["token"], token or "")
