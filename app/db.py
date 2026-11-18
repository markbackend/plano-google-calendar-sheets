"""Base local SQLite: turnos, estado de sincronización, canales push y tokens OAuth."""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from .tiempo import a_datetime, ahora_utc, iso_utc

ESQUEMA = """
CREATE TABLE IF NOT EXISTS turnos (
    id TEXT PRIMARY KEY,
    cliente TEXT NOT NULL,
    email TEXT NOT NULL DEFAULT '',
    telefono TEXT NOT NULL DEFAULT '',
    servicio TEXT NOT NULL DEFAULT '',
    inicio TEXT NOT NULL,
    fin TEXT NOT NULL,
    inicio_utc TEXT NOT NULL,
    fin_utc TEXT NOT NULL,
    notas TEXT NOT NULL DEFAULT '',
    estado TEXT NOT NULL DEFAULT 'confirmado',      -- confirmado | cancelado
    origen TEXT NOT NULL DEFAULT 'local',           -- local | google
    google_event_id TEXT UNIQUE,
    google_actualizado TEXT,                        -- último "updated" de Google que conocemos
    actualizado TEXT NOT NULL,                      -- última modificación (UTC)
    pendiente_subir INTEGER NOT NULL DEFAULT 1,     -- 1 = hay cambios locales para mandar a Google
    creado TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turnos_inicio ON turnos(inicio_utc);
CREATE INDEX IF NOT EXISTS idx_turnos_pendientes ON turnos(pendiente_subir);
CREATE TABLE IF NOT EXISTS sync_estado (clave TEXT PRIMARY KEY, valor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS canales (
    id TEXT PRIMARY KEY,
    resource_id TEXT NOT NULL,
    calendar_id TEXT NOT NULL,
    token TEXT NOT NULL,
    expiracion TEXT NOT NULL,
    activo INTEGER NOT NULL DEFAULT 1,
    creado TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    datos TEXT NOT NULL,
    actualizado TEXT NOT NULL
);
"""

CAMPOS_TURNO = (
    "cliente", "email", "telefono", "servicio", "inicio", "fin", "notas", "estado", "origen",
    "google_event_id", "google_actualizado", "actualizado", "pendiente_subir",
)


class TurnoNoEncontrado(LookupError):
    pass


class Repositorio:
    def __init__(self, ruta: str | Path, zona: str = "UTC", reloj: Callable[[], datetime] = ahora_utc):
        self.ruta = Path(ruta)
        self.ruta.parent.mkdir(parents=True, exist_ok=True)
        self.zona = zona
        self.reloj = reloj
        with self._conectar() as c:
            c.executescript(ESQUEMA)

    @contextmanager
    def _conectar(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.ruta, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def ahora(self) -> str:
        return iso_utc(self.reloj())

    # -------------------------------------------------------------------- turnos

    def _normalizar_horario(self, campos: dict[str, Any]) -> None:
        for clave in ("inicio", "fin"):
            if clave in campos and campos[clave] is not None:
                dt = a_datetime(campos[clave], self.zona)
                campos[clave] = dt.isoformat()
                campos[f"{clave}_utc"] = iso_utc(dt)

    def crear_turno(self, datos: dict[str, Any], *, origen: str = "local", pendiente: bool = True) -> dict:
        campos = {k: v for k, v in datos.items() if k in CAMPOS_TURNO and v is not None}
        self._normalizar_horario(campos)
        ahora = self.ahora()
        campos.setdefault("actualizado", ahora)
        campos.update(id=uuid.uuid4().hex, origen=origen, pendiente_subir=1 if pendiente else 0, creado=ahora)
        columnas = ", ".join(campos)
        marcas = ", ".join("?" for _ in campos)
        with self._conectar() as c:
            c.execute(f"INSERT INTO turnos ({columnas}) VALUES ({marcas})", list(campos.values()))
        return self.obtener_turno(campos["id"])

    def obtener_turno(self, turno_id: str) -> dict:
        with self._conectar() as c:
            fila = c.execute("SELECT * FROM turnos WHERE id = ?", (turno_id,)).fetchone()
        if not fila:
            raise TurnoNoEncontrado(f"No existe el turno {turno_id}")
        return dict(fila)

    def buscar_turno(self, turno_id: str) -> dict | None:
        try:
            return self.obtener_turno(turno_id)
        except TurnoNoEncontrado:
            return None

    def buscar_por_evento(self, evento_id: str) -> dict | None:
        with self._conectar() as c:
            fila = c.execute("SELECT * FROM turnos WHERE google_event_id = ?", (evento_id,)).fetchone()
        return dict(fila) if fila else None

    def listar_turnos(
        self, desde: datetime | None = None, hasta: datetime | None = None, estado: str | None = None
    ) -> list[dict]:
        sql, args = "SELECT * FROM turnos WHERE 1=1", []
        if desde:
            sql += " AND fin_utc > ?"
            args.append(iso_utc(desde))
        if hasta:
            sql += " AND inicio_utc < ?"
            args.append(iso_utc(hasta))
        if estado:
            sql += " AND estado = ?"
            args.append(estado)
        with self._conectar() as c:
            return [dict(f) for f in c.execute(sql + " ORDER BY inicio_utc", args)]

    def solapados(self, inicio: datetime, fin: datetime, excluir_id: str | None = None) -> list[dict]:
        """Turnos confirmados locales que se pisan con el intervalo."""
        return [
            t for t in self.listar_turnos(inicio, fin, "confirmado") if t["id"] != excluir_id
        ]

    def actualizar_turno(self, turno_id: str, cambios: dict[str, Any], *, cambio_local: bool = True) -> dict:
        """Actualiza campos. Si es un cambio local, se marca para subir a Google con la hora actual."""
        campos = {k: v for k, v in cambios.items() if k in CAMPOS_TURNO}
        self._normalizar_horario(campos)
        if cambio_local:
            campos["actualizado"] = self.ahora()
            campos["pendiente_subir"] = 1
        if not campos:
            return self.obtener_turno(turno_id)
        asignaciones = ", ".join(f"{k} = ?" for k in campos)
        with self._conectar() as c:
            cur = c.execute(f"UPDATE turnos SET {asignaciones} WHERE id = ?", [*campos.values(), turno_id])
            if cur.rowcount == 0:
                raise TurnoNoEncontrado(f"No existe el turno {turno_id}")
        return self.obtener_turno(turno_id)

    def marcar_subido(self, turno_id: str, actualizado_subido: str, **campos_google: Any) -> dict:
        """Guarda lo que devolvió Google y baja la marca de pendiente.

        Solo baja la marca si el turno no cambió mientras se subía (si cambió, se vuelve a subir).
        """
        campos = {k: v for k, v in campos_google.items() if k in ("google_event_id", "google_actualizado")}
        with self._conectar() as c:
            if campos:
                asignaciones = ", ".join(f"{k} = ?" for k in campos)
                c.execute(f"UPDATE turnos SET {asignaciones} WHERE id = ?", [*campos.values(), turno_id])
            c.execute(
                "UPDATE turnos SET pendiente_subir = 0 WHERE id = ? AND actualizado = ?",
                (turno_id, actualizado_subido),
            )
        return self.obtener_turno(turno_id)

    def pendientes(self) -> list[dict]:
        with self._conectar() as c:
            return [dict(f) for f in c.execute("SELECT * FROM turnos WHERE pendiente_subir = 1 ORDER BY actualizado")]

    # --------------------------------------------------------- estado de sync

    def obtener_estado(self, clave: str) -> str | None:
        with self._conectar() as c:
            fila = c.execute("SELECT valor FROM sync_estado WHERE clave = ?", (clave,)).fetchone()
        return fila["valor"] if fila else None

    def guardar_estado(self, clave: str, valor: str | None) -> None:
        with self._conectar() as c:
            if valor is None:
                c.execute("DELETE FROM sync_estado WHERE clave = ?", (clave,))
            else:
                c.execute(
                    "INSERT INTO sync_estado (clave, valor) VALUES (?, ?) "
                    "ON CONFLICT(clave) DO UPDATE SET valor = excluded.valor",
                    (clave, valor),
                )

    # ------------------------------------------------------------------ canales

    def guardar_canal(self, canal: dict) -> None:
        with self._conectar() as c:
            c.execute(
                "INSERT INTO canales (id, resource_id, calendar_id, token, expiracion, activo, creado) "
                "VALUES (?, ?, ?, ?, ?, 1, ?)",
                (canal["id"], canal["resource_id"], canal["calendar_id"], canal["token"], canal["expiracion"], self.ahora()),
            )

    def obtener_canal(self, canal_id: str) -> dict | None:
        with self._conectar() as c:
            fila = c.execute("SELECT * FROM canales WHERE id = ?", (canal_id,)).fetchone()
        return dict(fila) if fila else None

    def canales_activos(self) -> list[dict]:
        with self._conectar() as c:
            return [dict(f) for f in c.execute("SELECT * FROM canales WHERE activo = 1 ORDER BY expiracion")]

    def desactivar_canal(self, canal_id: str) -> None:
        with self._conectar() as c:
            c.execute("UPDATE canales SET activo = 0 WHERE id = ?", (canal_id,))

    # ------------------------------------------------- tokens OAuth (AlmacenTokens)

    def cargar_tokens(self) -> dict | None:
        with self._conectar() as c:
            fila = c.execute("SELECT datos FROM oauth_tokens WHERE id = 1").fetchone()
        return json.loads(fila["datos"]) if fila else None

    def guardar_tokens(self, datos: dict) -> None:
        with self._conectar() as c:
            c.execute(
                "INSERT INTO oauth_tokens (id, datos, actualizado) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET datos = excluded.datos, actualizado = excluded.actualizado",
                (json.dumps(datos), self.ahora()),
            )
