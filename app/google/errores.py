"""Errores propios de la integración con Google."""
from __future__ import annotations


class ErrorAutenticacion(Exception):
    """No se pudo obtener un token válido (credenciales mal, consentimiento revocado, etc.)."""


class ErrorGoogle(Exception):
    """Google respondió con un error (o no respondió)."""

    def __init__(self, estado: int, mensaje: str, razon: str = ""):
        self.estado = estado
        self.mensaje = mensaje
        self.razon = razon
        detalle = f" ({razon})" if razon else ""
        super().__init__(f"Google respondió {estado}: {mensaje}{detalle}")


class SyncTokenVencido(ErrorGoogle):
    """Calendar devolvió 410: el syncToken ya no sirve y hay que hacer sincronización completa."""
