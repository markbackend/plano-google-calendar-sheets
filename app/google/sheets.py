"""Cliente de Google Sheets API v4 (pestañas, leer/escribir/agregar filas y actualizar por clave)."""
from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

from .cliente import ClienteGoogle

log = logging.getLogger("google.sheets")


def letra_columna(n: int) -> str:
    """1 -> A, 26 -> Z, 27 -> AA."""
    if n < 1:
        raise ValueError("Las columnas empiezan en 1")
    letras = ""
    while n:
        n, resto = divmod(n - 1, 26)
        letras = chr(65 + resto) + letras
    return letras


def rango_a1(hoja: str, desde: str | None = None, hasta: str | None = None) -> str:
    """Arma un rango A1 con el nombre de la hoja entre comillas: 'Mi hoja'!A1:C9."""
    nombre = "'" + hoja.replace("'", "''") + "'"
    if not desde:
        return nombre
    return f"{nombre}!{desde}" + (f":{hasta}" if hasta else "")


def a_celda(valor: Any) -> Any:
    """Convierte valores de Python a algo que Sheets acepte (None -> "")."""
    if valor is None:
        return ""
    if isinstance(valor, (int, float, bool, str)):
        return valor
    return str(valor)


class SheetsAPI:
    def __init__(self, cliente: ClienteGoogle, base_url: str = "https://sheets.googleapis.com/v4"):
        self.cliente = cliente
        self.base_url = base_url.rstrip("/")

    def _url_planilla(self, planilla: str, sufijo: str = "") -> str:
        return f"{self.base_url}/spreadsheets/{quote(planilla, safe='')}{sufijo}"

    def _url_valores(self, planilla: str, rango: str, accion: str = "") -> str:
        return self._url_planilla(planilla, f"/values/{quote(rango, safe='')}{accion}")

    # ------------------------------------------------------------------ pestañas

    def hojas(self, planilla: str) -> list[str]:
        datos = self.cliente.pedir(
            "GET", self._url_planilla(planilla), params={"fields": "sheets.properties(sheetId,title)"}
        )
        return [h["properties"]["title"] for h in datos.get("sheets", [])]

    def crear_hoja(self, planilla: str, titulo: str) -> dict:
        cuerpo = {"requests": [{"addSheet": {"properties": {"title": titulo}}}]}
        datos = self.cliente.pedir("POST", self._url_planilla(planilla, ":batchUpdate"), json=cuerpo)
        log.info("Pestaña creada: %s", titulo)
        return datos

    def asegurar_hoja(self, planilla: str, titulo: str, encabezados: list[str] | None = None) -> dict:
        """Crea la pestaña si no existe y escribe los encabezados si la fila 1 está vacía."""
        creada = False
        if titulo not in self.hojas(planilla):
            self.crear_hoja(planilla, titulo)
            creada = True
        encabezados_escritos = False
        if encabezados:
            fila1 = self.leer_rango(planilla, rango_a1(titulo, "1", "1"))
            if not fila1 or not any(fila1[0]):
                self.escribir_rango(planilla, rango_a1(titulo, "A1"), [encabezados])
                encabezados_escritos = True
        return {"hoja": titulo, "creada": creada, "encabezados_escritos": encabezados_escritos}

    # ------------------------------------------------------------------- valores

    def leer_rango(self, planilla: str, rango: str) -> list[list[Any]]:
        datos = self.cliente.pedir("GET", self._url_valores(planilla, rango))
        return datos.get("values", [])  # Google omite "values" si el rango está vacío

    def escribir_rango(self, planilla: str, rango: str, filas: list[list[Any]], entrada: str = "USER_ENTERED") -> dict:
        cuerpo = {"majorDimension": "ROWS", "values": [[a_celda(v) for v in f] for f in filas]}
        return self.cliente.pedir(
            "PUT", self._url_valores(planilla, rango), params={"valueInputOption": entrada}, json=cuerpo
        )

    def agregar_filas(self, planilla: str, hoja: str, filas: list[list[Any]], entrada: str = "USER_ENTERED") -> dict:
        """Agrega filas al final de la tabla de la pestaña (append)."""
        cuerpo = {"majorDimension": "ROWS", "values": [[a_celda(v) for v in f] for f in filas]}
        datos = self.cliente.pedir(
            "POST",
            self._url_valores(planilla, rango_a1(hoja, "A1"), ":append"),
            params={"valueInputOption": entrada, "insertDataOption": "INSERT_ROWS"},
            json=cuerpo,
        )
        log.info("%s fila(s) agregadas a %s", len(filas), hoja)
        return datos.get("updates", datos)

    def limpiar_rango(self, planilla: str, rango: str) -> dict:
        return self.cliente.pedir("POST", self._url_valores(planilla, rango, ":clear"), json={})

    def escribir_lote(self, planilla: str, datos: list[tuple[str, list[list[Any]]]], entrada: str = "USER_ENTERED") -> dict:
        cuerpo = {
            "valueInputOption": entrada,
            "data": [{"range": r, "majorDimension": "ROWS", "values": [[a_celda(v) for v in f] for f in filas]} for r, filas in datos],
        }
        return self.cliente.pedir("POST", self._url_planilla(planilla, "/values:batchUpdate"), json=cuerpo)

    def leer_como_dicts(self, planilla: str, hoja: str) -> list[dict[str, Any]]:
        """Lee la pestaña usando la fila 1 como encabezados."""
        filas = self.leer_rango(planilla, rango_a1(hoja))
        if not filas:
            return []
        encabezados = filas[0]
        return [
            {enc: (fila[i] if i < len(fila) else "") for i, enc in enumerate(encabezados)}
            for fila in filas[1:]
            if any(fila)
        ]

    def upsert_por_clave(
        self,
        planilla: str,
        hoja: str,
        columna_clave: str,
        registros: list[dict[str, Any]],
        encabezados: list[str] | None = None,
        entrada: str = "USER_ENTERED",
    ) -> dict:
        """Actualiza la fila cuyo valor en `columna_clave` coincide; si no existe, la agrega.

        Lee la hoja una sola vez y escribe todo en dos pedidos (batchUpdate + append).
        Si los registros traen columnas nuevas, se agregan al encabezado.
        Las claves se comparan como texto (Sheets devuelve valores formateados).
        """
        if not registros:
            return {"actualizadas": 0, "agregadas": 0}
        # Si la clave se repite en la entrada, gana el último.
        por_clave: dict[str, dict] = {}
        for reg in registros:
            if reg.get(columna_clave) in (None, ""):
                raise ValueError(f"Un registro no tiene valor en la columna clave {columna_clave!r}")
            por_clave[str(reg[columna_clave])] = reg

        encabezados_base = encabezados or list(registros[0].keys())
        self.asegurar_hoja(planilla, hoja, encabezados_base)
        filas = self.leer_rango(planilla, rango_a1(hoja))
        encab = list(filas[0]) if filas else list(encabezados_base)
        if columna_clave not in encab:
            raise ValueError(f"La hoja {hoja!r} no tiene la columna {columna_clave!r}")

        nuevas_columnas = [c for reg in por_clave.values() for c in reg if c not in encab]
        for c in dict.fromkeys(nuevas_columnas):
            encab.append(c)
        lote: list[tuple[str, list[list[Any]]]] = []
        if nuevas_columnas:
            lote.append((rango_a1(hoja, "A1"), [encab]))

        ci = encab.index(columna_clave)
        ubicacion = {str(f[ci]): n for n, f in enumerate(filas[1:], start=2) if len(f) > ci and f[ci] != ""}
        ultima = letra_columna(len(encab))
        nuevas: list[list[Any]] = []
        for clave, reg in por_clave.items():
            if clave in ubicacion:
                n = ubicacion[clave]
                fila = list(filas[n - 1]) + [""] * (len(encab) - len(filas[n - 1]))
                for col, valor in reg.items():
                    fila[encab.index(col)] = a_celda(valor)
                lote.append((rango_a1(hoja, f"A{n}", f"{ultima}{n}"), [fila]))
            else:
                nuevas.append([a_celda(reg.get(col, "")) for col in encab])

        if lote:
            self.escribir_lote(planilla, lote, entrada)
        if nuevas:
            self.agregar_filas(planilla, hoja, nuevas, entrada)
        actualizadas = len(lote) - (1 if nuevas_columnas else 0)
        log.info("Upsert en %s: %s actualizadas, %s agregadas", hoja, actualizadas, len(nuevas))
        return {"actualizadas": actualizadas, "agregadas": len(nuevas)}
