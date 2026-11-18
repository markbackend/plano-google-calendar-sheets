"""Ayudas para fechas: todo se compara en UTC, con zona horaria explícita."""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo


def zona(nombre: str) -> ZoneInfo:
    return ZoneInfo(nombre)


def a_datetime(valor: str | datetime | date, zona_nombre: str) -> datetime:
    """Convierte ISO 8601 (con o sin zona, o solo fecha) en datetime con zona.

    Si no trae zona se asume `zona_nombre`. Una fecha sola ("2026-11-20") es la medianoche de ese día.
    """
    if isinstance(valor, datetime):
        dt = valor
    elif isinstance(valor, date):
        dt = datetime.combine(valor, time(0, 0))
    else:
        texto = valor.strip()
        if len(texto) == 10:
            dt = datetime.combine(date.fromisoformat(texto), time(0, 0))
        else:
            dt = datetime.fromisoformat(texto.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(zona_nombre))
    return dt


def iso_utc(dt: datetime) -> str:
    """Formato RFC 3339 en UTC con milisegundos, igual al campo `updated` de Google."""
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def ahora_utc() -> datetime:
    return datetime.now(timezone.utc)


def es_mas_nuevo(a: str | None, b: str | None) -> bool:
    """True si la marca `a` es estrictamente posterior a `b` (None cuenta como muy viejo)."""
    if not a:
        return False
    if not b:
        return True
    return a_datetime(a, "UTC") > a_datetime(b, "UTC")
