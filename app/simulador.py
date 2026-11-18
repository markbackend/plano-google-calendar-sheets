"""Simulador local de Google (tokens, Calendar y Sheets) para la demo y las pruebas.

Se usa como transporte de httpx (`httpx.MockTransport(simulador.manejar)`), así el código real
hace las mismas peticiones a las mismas URLs de Google, pero nada sale a internet.

Imita lo necesario para este plano:
- /token: canje de JWT de cuenta de servicio (verifica la firma RS256), código OAuth y refresh_token.
- Calendar: eventos (crear, leer, PATCH, borrar), syncToken incremental, 410 cuando el token
  vence, paginado, freeBusy y canales watch/stop.
- Sheets: pestañas (addSheet), leer/escribir/append/clear de rangos A1 y values:batchUpdate.

No es un clon completo de Google: ante la duda, la documentación oficial manda.
"""
from __future__ import annotations

import copy
import json
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from .google.auth import GRANT_JWT, leer_jwt, verificar_jwt
from .google.errores import ErrorAutenticacion
from .tiempo import a_datetime, iso_utc


class _Error(Exception):
    def __init__(self, estado: int, mensaje: str, razon: str = ""):
        self.estado, self.mensaje, self.razon = estado, mensaje, razon


def _respuesta_error(estado: int, mensaje: str, razon: str = "") -> httpx.Response:
    cuerpo = {"error": {"code": estado, "message": mensaje, "errors": [{"reason": razon or "error", "message": mensaje}]}}
    return httpx.Response(estado, json=cuerpo)


_CELDA = re.compile(r"^([A-Za-z]*)(\d*)$")


def _col_a_numero(letras: str) -> int:
    n = 0
    for ch in letras.upper():
        n = n * 26 + (ord(ch) - 64)
    return n


def parsear_rango(rango: str) -> tuple[str, int, int, float, float]:
    """'Hoja'!A1:C5 -> (hoja, fila1, col1, fila2, col2). Índices desde 1; inf = sin límite."""
    if "!" in rango:
        hoja, celdas = rango.rsplit("!", 1)
    else:
        hoja, celdas = rango, ""
    if hoja.startswith("'") and hoja.endswith("'"):
        hoja = hoja[1:-1].replace("''", "'")
    if not celdas:
        return hoja, 1, 1, float("inf"), float("inf")
    partes = celdas.split(":")
    m1 = _CELDA.match(partes[0])
    m2 = _CELDA.match(partes[1]) if len(partes) > 1 else m1
    if not m1 or not m2:
        raise _Error(400, f"Unable to parse range: {rango}", "badRequest")
    c1 = _col_a_numero(m1.group(1)) if m1.group(1) else 1
    f1 = int(m1.group(2)) if m1.group(2) else 1
    if len(partes) == 1:  # una sola celda: el rango "crece" para escribir
        return hoja, f1, c1, float("inf"), float("inf")
    c2 = _col_a_numero(m2.group(1)) if m2.group(1) else float("inf")
    f2 = int(m2.group(2)) if m2.group(2) else float("inf")
    return hoja, f1, c1, f2, c2


def _texto(valor: Any) -> str:
    if valor is None:
        return ""
    if isinstance(valor, bool):
        return "TRUE" if valor else "FALSE"
    if isinstance(valor, float) and valor.is_integer():
        return str(int(valor))
    return str(valor)


class SimuladorGoogle:
    def __init__(
        self,
        reloj: Callable[[], datetime] | None = None,
        crear_planillas: bool = True,
        ruta_estado: str | Path | None = None,
    ):
        self._lock = threading.RLock()
        # Si se indica un archivo, el "Google simulado" se guarda ahí y sobrevive entre corridas (demo por CLI).
        self.ruta_estado = Path(ruta_estado) if ruta_estado else None
        self.reloj = reloj or (lambda: datetime.now(timezone.utc))
        self.crear_planillas = crear_planillas
        self.calendarios: dict[str, dict[str, dict]] = {}
        self.seq = 0
        self.epoca_sync = 0
        self._ultima_marca: datetime | None = None
        self.claves_publicas: dict[str, Any] = {}
        self.tokens_validos: set[str] = set()
        self.codigos_oauth: set[str] = set()
        self.refresh_tokens: set[str] = set()
        self.planillas: dict[str, dict[str, list[list[str]]]] = {}
        self.canales: dict[str, dict] = {}
        self.fallas: list[dict] = []
        self.peticiones: list[str] = []  # "METODO /ruta" de cada petición, para las pruebas
        self._cargar()

    # ============================================================ persistencia

    def _cargar(self) -> None:
        if not self.ruta_estado or not self.ruta_estado.is_file():
            return
        try:
            datos = json.loads(self.ruta_estado.read_text(encoding="utf-8"))
        except ValueError:
            return  # archivo roto: se arranca de cero
        self.calendarios = datos.get("calendarios", {})
        self.planillas = datos.get("planillas", {})
        self.canales = datos.get("canales", {})
        self.seq = datos.get("seq", 0)
        self.epoca_sync = datos.get("epoca_sync", 0)
        if datos.get("ultima_marca"):
            self._ultima_marca = a_datetime(datos["ultima_marca"], "UTC")

    def guardar(self) -> None:
        if not self.ruta_estado:
            return
        with self._lock:
            datos = {
                "calendarios": self.calendarios,
                "planillas": self.planillas,
                "canales": self.canales,
                "seq": self.seq,
                "epoca_sync": self.epoca_sync,
                "ultima_marca": iso_utc(self._ultima_marca) if self._ultima_marca else None,
            }
            self.ruta_estado.parent.mkdir(parents=True, exist_ok=True)
            temporal = self.ruta_estado.with_suffix(".tmp")
            temporal.write_text(json.dumps(datos, ensure_ascii=False), encoding="utf-8")
            temporal.replace(self.ruta_estado)

    # ============================================================== utilidades

    def _marca(self) -> str:
        """Marca `updated` siempre creciente (como mínimo +1 ms respecto de la anterior)."""
        ahora = self.reloj()
        if self._ultima_marca and ahora <= self._ultima_marca:
            ahora = self._ultima_marca + timedelta(milliseconds=1)
        self._ultima_marca = ahora
        return iso_utc(ahora)

    def cuenta_servicio_demo(self, email: str = "demo@plano-demo.iam.gserviceaccount.com") -> dict:
        """Genera una clave RSA nueva y devuelve un JSON de cuenta de servicio falso que el simulador acepta."""
        clave = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = clave.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
        self.registrar_clave_publica(email, clave.public_key())
        return {
            "type": "service_account",
            "project_id": "plano-demo",
            "private_key_id": uuid.uuid4().hex,
            "private_key": pem,
            "client_email": email,
            "token_uri": "https://oauth2.googleapis.com/token",
        }

    def registrar_clave_publica(self, email: str, clave_publica) -> None:
        self.claves_publicas[email] = clave_publica

    def emitir_codigo_oauth(self) -> str:
        codigo = "codigo-" + uuid.uuid4().hex[:12]
        self.codigos_oauth.add(codigo)
        return codigo

    def expirar_tokens(self) -> None:
        """Simula que todos los access_token vencieron (la próxima petición recibe 401)."""
        self.tokens_validos.clear()

    def invalidar_sync_tokens(self) -> None:
        """Simula que Google invalidó los syncToken: la próxima petición incremental recibe 410.

        Los tokens llevan una "época" (st-<época>-<seq>); al invalidar se cambia de época y los
        tokens viejos dejan de servir. Los que se emitan después (sincronización completa) sí sirven.
        """
        with self._lock:
            self.epoca_sync += 1
            self.guardar()

    def programar_falla(self, estado: int, metodo: str | None = None, contiene: str = "", veces: int = 1, razon: str = "") -> None:
        """La(s) próxima(s) petición(es) que coincidan reciben `estado` (para probar reintentos)."""
        self.fallas.append({"estado": estado, "metodo": metodo, "contiene": contiene, "veces": veces, "razon": razon})

    # ============================================================ despacho HTTP

    def manejar(self, request: httpx.Request) -> httpx.Response:
        respuesta = self._manejar(request)
        if request.method != "GET" and respuesta.is_success:
            self.guardar()
        return respuesta

    def _manejar(self, request: httpx.Request) -> httpx.Response:
        ruta_cruda = request.url.raw_path.decode("ascii").split("?", 1)[0]
        ruta = unquote(ruta_cruda)
        self.peticiones.append(f"{request.method} {ruta}")
        with self._lock:
            for falla in self.fallas:
                if falla["veces"] > 0 and (falla["metodo"] in (None, request.method)) and falla["contiene"] in ruta:
                    falla["veces"] -= 1
                    return _respuesta_error(falla["estado"], "Falla simulada", falla["razon"] or "backendError")
            try:
                if ruta == "/token":
                    return self._token(request)
                if not self._autorizado(request):
                    return _respuesta_error(401, "Request had invalid authentication credentials.", "authError")
                if ruta.startswith("/calendar/v3/"):
                    return self._calendar(request, ruta[len("/calendar/v3/"):])
                if ruta.startswith("/v4/spreadsheets/"):
                    return self._sheets(request, ruta_cruda[len("/v4/spreadsheets/"):])
                return _respuesta_error(404, f"Ruta no simulada: {ruta}", "notFound")
            except _Error as e:
                return _respuesta_error(e.estado, e.mensaje, e.razon)

    def _autorizado(self, request: httpx.Request) -> bool:
        cabecera = request.headers.get("Authorization", "")
        return cabecera.startswith("Bearer ") and cabecera[7:] in self.tokens_validos

    def _emitir_token(self, con_refresh: bool = False) -> httpx.Response:
        token = "sim-" + uuid.uuid4().hex
        self.tokens_validos.add(token)
        cuerpo: dict[str, Any] = {"access_token": token, "expires_in": 3599, "token_type": "Bearer"}
        if con_refresh:
            refresh = "refresh-" + uuid.uuid4().hex
            self.refresh_tokens.add(refresh)
            cuerpo["refresh_token"] = refresh
        return httpx.Response(200, json=cuerpo)

    def _token(self, request: httpx.Request) -> httpx.Response:
        datos = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        tipo = datos.get("grant_type")
        if tipo == GRANT_JWT:
            try:
                _, claims = leer_jwt(datos.get("assertion", ""))
                clave = self.claves_publicas.get(claims.get("iss", ""))
                if clave is None:
                    raise ErrorAutenticacion("cuenta desconocida")
                verificar_jwt(datos["assertion"], clave)
            except (ErrorAutenticacion, KeyError) as e:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": f"Invalid JWT: {e}"})
            if not claims.get("scope") or claims.get("exp", 0) - claims.get("iat", 0) > 3600:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Invalid JWT claims"})
            return self._emitir_token()
        if tipo == "authorization_code":
            if datos.get("code") not in self.codigos_oauth:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Bad Request"})
            self.codigos_oauth.discard(datos["code"])
            return self._emitir_token(con_refresh=True)
        if tipo == "refresh_token":
            if datos.get("refresh_token") not in self.refresh_tokens:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
            return self._emitir_token()
        return httpx.Response(400, json={"error": "unsupported_grant_type", "error_description": str(tipo)})

    # ================================================================= Calendar

    def _cal(self, cal_id: str) -> dict[str, dict]:
        return self.calendarios.setdefault(cal_id, {})

    @staticmethod
    def _publico(ev: dict) -> dict:
        return {k: copy.deepcopy(v) for k, v in ev.items() if not k.startswith("_")}

    def _tocar(self, ev: dict) -> None:
        self.seq += 1
        ev["_seq"] = self.seq
        ev["updated"] = self._marca()
        ev["etag"] = f'"{self.seq}"'
        ev["sequence"] = ev.get("sequence", -1) + 1

    def _calendar(self, request: httpx.Request, ruta: str) -> httpx.Response:
        partes = ruta.split("/")
        metodo = request.method
        cuerpo = json.loads(request.content) if request.content else {}
        if partes == ["freeBusy"] and metodo == "POST":
            return httpx.Response(200, json=self._free_busy(cuerpo))
        if partes == ["channels", "stop"] and metodo == "POST":
            if self.canales.pop(cuerpo.get("id", ""), None) is None:
                raise _Error(404, "Channel not found", "notFound")
            return httpx.Response(204)
        if len(partes) >= 3 and partes[0] == "calendars" and partes[2] == "events":
            cal_id = partes[1]
            if len(partes) == 3:
                if metodo == "GET":
                    return httpx.Response(200, json=self._listar(cal_id, dict(request.url.params)))
                if metodo == "POST":
                    return httpx.Response(200, json=self.crear_evento_externo(cal_id, cuerpo))
            if len(partes) == 4 and partes[3] == "watch" and metodo == "POST":
                return httpx.Response(200, json=self._watch(cal_id, cuerpo))
            if len(partes) == 4:
                ev_id = partes[3]
                if metodo == "GET":
                    return httpx.Response(200, json=self._publico(self._evento(cal_id, ev_id)))
                if metodo in ("PATCH", "PUT"):
                    return httpx.Response(200, json=self.editar_evento_externo(cal_id, ev_id, cuerpo))
                if metodo == "DELETE":
                    self.borrar_evento_externo(cal_id, ev_id)
                    return httpx.Response(204)
        raise _Error(404, f"Ruta de Calendar no simulada: {metodo} {ruta}", "notFound")

    def _evento(self, cal_id: str, ev_id: str) -> dict:
        ev = self._cal(cal_id).get(ev_id)
        if ev is None:
            raise _Error(404, "Not Found", "notFound")
        return ev

    # Estas tres funciones también sirven para simular cambios hechos "a mano" en Google Calendar.

    def crear_evento_externo(self, cal_id: str, cuerpo: dict) -> dict:
        with self._lock:
            if not (cuerpo.get("start") and cuerpo.get("end")):
                raise _Error(400, "Missing end time.", "required")
            ev_id = cuerpo.get("id") or uuid.uuid4().hex
            if ev_id in self._cal(cal_id):
                raise _Error(409, "The requested identifier already exists.", "duplicate")
            ev = {
                "kind": "calendar#event",
                "id": ev_id,
                "status": "confirmed",
                "htmlLink": f"https://calendar.google.com/calendar/event?eid={ev_id}",
                "created": self._marca(),
                "iCalUID": f"{ev_id}@google.com",
                **copy.deepcopy({k: v for k, v in cuerpo.items() if k != "id"}),
            }
            self._tocar(ev)
            self._cal(cal_id)[ev_id] = ev
            self.guardar()
            return self._publico(ev)

    def editar_evento_externo(self, cal_id: str, ev_id: str, cambios: dict) -> dict:
        with self._lock:
            ev = self._evento(cal_id, ev_id)
            for clave, valor in cambios.items():
                if clave in ("id", "updated", "created", "etag"):
                    continue
                ev[clave] = copy.deepcopy(valor)
            self._tocar(ev)
            self.guardar()
            return self._publico(ev)

    def borrar_evento_externo(self, cal_id: str, ev_id: str) -> None:
        with self._lock:
            ev = self._evento(cal_id, ev_id)
            if ev["status"] == "cancelled":
                raise _Error(410, "Resource has been deleted", "deleted")
            ev["status"] = "cancelled"
            self._tocar(ev)
            self.guardar()

    def _listar(self, cal_id: str, params: dict[str, str]) -> dict:
        eventos = sorted(self._cal(cal_id).values(), key=lambda e: e["_seq"])
        sync = params.get("syncToken")
        if sync:
            for prohibido in ("timeMin", "timeMax", "updatedMin", "q", "orderBy", "iCalUID"):
                if prohibido in params:
                    raise _Error(400, f"{prohibido} no se puede usar con syncToken", "invalidParameter")
            try:
                epoca_txt, seq_txt = sync.removeprefix("st-").split("-")
                epoca, desde = int(epoca_txt), int(seq_txt)
            except ValueError:
                epoca, desde = -1, -1
            if epoca != self.epoca_sync:
                raise _Error(410, "Sync token is no longer valid, a full sync is required.", "fullSyncRequired")
            candidatos = [e for e in eventos if e["_seq"] > desde]
        else:
            mostrar_borrados = params.get("showDeleted") == "true"
            candidatos = [e for e in eventos if mostrar_borrados or e["status"] != "cancelled"]
        maximo = int(params.get("maxResults", 250))
        inicio = int(params.get("pageToken", 0))
        pagina = candidatos[inicio:inicio + maximo]
        items = []
        for e in pagina:
            if e["status"] == "cancelled":  # los borrados vienen casi vacíos
                items.append({"kind": "calendar#event", "id": e["id"], "status": "cancelled", "updated": e["updated"]})
            else:
                items.append(self._publico(e))
        respuesta: dict[str, Any] = {"kind": "calendar#events", "items": items}
        if inicio + maximo < len(candidatos):
            respuesta["nextPageToken"] = str(inicio + maximo)
        else:
            respuesta["nextSyncToken"] = f"st-{self.epoca_sync}-{self.seq}"
        return respuesta

    def _free_busy(self, cuerpo: dict) -> dict:
        desde = a_datetime(cuerpo["timeMin"], "UTC")
        hasta = a_datetime(cuerpo["timeMax"], "UTC")
        calendarios = {}
        for item in cuerpo.get("items", []):
            ocupados = []
            for ev in self._cal(item["id"]).values():
                if ev["status"] == "cancelled" or ev.get("transparency") == "transparent":
                    continue
                ini = a_datetime(ev["start"].get("dateTime") or ev["start"]["date"], ev["start"].get("timeZone", "UTC"))
                fin = a_datetime(ev["end"].get("dateTime") or ev["end"]["date"], ev["end"].get("timeZone", "UTC"))
                if ini < hasta and fin > desde:
                    ocupados.append([max(ini, desde), min(fin, hasta)])
            ocupados.sort()
            unidos: list[list[datetime]] = []
            for a, b in ocupados:
                if unidos and a <= unidos[-1][1]:
                    unidos[-1][1] = max(unidos[-1][1], b)
                else:
                    unidos.append([a, b])
            calendarios[item["id"]] = {"busy": [{"start": iso_utc(a), "end": iso_utc(b)} for a, b in unidos]}
        return {"kind": "calendar#freeBusy", "timeMin": cuerpo["timeMin"], "timeMax": cuerpo["timeMax"], "calendars": calendarios}

    def _watch(self, cal_id: str, cuerpo: dict) -> dict:
        if cuerpo.get("type") != "web_hook" or not str(cuerpo.get("address", "")).startswith("https://"):
            raise _Error(400, "WebHook callback must be HTTPS", "push.webhookUrlNotHttps")
        ttl = int((cuerpo.get("params") or {}).get("ttl", 604800))
        vence = self.reloj() + timedelta(seconds=ttl)
        canal = {
            "kind": "api#channel",
            "id": cuerpo["id"],
            "resourceId": "res-" + uuid.uuid4().hex[:16],
            "resourceUri": f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events",
            "token": cuerpo.get("token", ""),
            "expiration": str(int(vence.timestamp() * 1000)),
        }
        self.canales[canal["id"]] = canal
        return canal

    # =================================================================== Sheets

    def _planilla(self, sid: str) -> dict[str, list[list[str]]]:
        if sid not in self.planillas:
            if not self.crear_planillas:
                raise _Error(404, "Requested entity was not found.", "notFound")
            self.planillas[sid] = {"Hoja 1": []}
        return self.planillas[sid]

    def _grilla(self, sid: str, hoja: str) -> list[list[str]]:
        planilla = self._planilla(sid)
        if hoja not in planilla:
            raise _Error(400, f"Unable to parse range: {hoja}", "badRequest")
        return planilla[hoja]

    def valores(self, sid: str, hoja: str) -> list[list[str]]:
        """Contenido actual de una pestaña (para la demo y las pruebas)."""
        return copy.deepcopy(self._grilla(sid, hoja))

    def _sheets(self, request: httpx.Request, resto_crudo: str) -> httpx.Response:
        metodo = request.method
        cuerpo = json.loads(request.content) if request.content else {}
        params = dict(request.url.params)
        partes = resto_crudo.split("/")
        primero = unquote(partes[0])
        if len(partes) == 1:
            if primero.endswith(":batchUpdate") and metodo == "POST":
                return httpx.Response(200, json=self._batch_update(primero[: -len(":batchUpdate")], cuerpo))
            if metodo == "GET":
                planilla = self._planilla(primero)
                hojas = [{"properties": {"sheetId": i, "title": t, "index": i}} for i, t in enumerate(planilla)]
                return httpx.Response(200, json={"spreadsheetId": primero, "sheets": hojas})
        if len(partes) == 2 and unquote(partes[1]) == "values:batchUpdate" and metodo == "POST":
            total = 0
            for dato in cuerpo.get("data", []):
                total += self._escribir(primero, dato["range"], dato.get("values", []))["updatedCells"]
            return httpx.Response(200, json={"spreadsheetId": primero, "totalUpdatedCells": total})
        if len(partes) == 3 and partes[1] == "values":
            # La acción va después de un ":" sin codificar; el rango viene codificado (%3A).
            rango_cod, _, accion = partes[2].partition(":")
            rango = unquote(rango_cod)
            if accion == "append" and metodo == "POST":
                return httpx.Response(200, json=self._append(primero, rango, cuerpo.get("values", [])))
            if accion == "clear" and metodo == "POST":
                return httpx.Response(200, json=self._limpiar(primero, rango))
            if not accion and metodo == "GET":
                return httpx.Response(200, json=self._leer(primero, rango))
            if not accion and metodo == "PUT":
                if "valueInputOption" not in params:
                    raise _Error(400, "'valueInputOption' is required but not specified", "badRequest")
                return httpx.Response(200, json=self._escribir(primero, rango, cuerpo.get("values", [])))
        raise _Error(404, f"Ruta de Sheets no simulada: {metodo} {unquote(resto_crudo)}", "notFound")

    def _batch_update(self, sid: str, cuerpo: dict) -> dict:
        planilla = self._planilla(sid)
        respuestas = []
        for pedido in cuerpo.get("requests", []):
            if "addSheet" in pedido:
                titulo = pedido["addSheet"]["properties"]["title"]
                if titulo in planilla:
                    raise _Error(400, f'Invalid requests[0].addSheet: A sheet with the name "{titulo}" already exists.', "badRequest")
                planilla[titulo] = []
                respuestas.append({"addSheet": {"properties": {"sheetId": len(planilla) - 1, "title": titulo}}})
            else:
                raise _Error(400, f"Pedido no simulado: {list(pedido)}", "badRequest")
        return {"spreadsheetId": sid, "replies": respuestas}

    def _leer(self, sid: str, rango: str) -> dict:
        hoja, f1, c1, f2, c2 = parsear_rango(rango)
        grilla = self._grilla(sid, hoja)
        filas = []
        for i in range(f1 - 1, min(len(grilla), f2 if f2 != float("inf") else len(grilla))):
            fila = grilla[i][c1 - 1: (int(c2) if c2 != float("inf") else None)]
            while fila and fila[-1] == "":
                fila = fila[:-1]
            filas.append(fila)
        while filas and not filas[-1]:
            filas.pop()
        respuesta: dict[str, Any] = {"range": rango, "majorDimension": "ROWS"}
        if filas:
            respuesta["values"] = filas
        return respuesta

    def _escribir(self, sid: str, rango: str, valores: list[list[Any]]) -> dict:
        hoja, f1, c1, _, _ = parsear_rango(rango)
        grilla = self._grilla(sid, hoja)
        for i, fila in enumerate(valores):
            n = f1 - 1 + i
            while len(grilla) <= n:
                grilla.append([])
            for j, valor in enumerate(fila):
                col = c1 - 1 + j
                while len(grilla[n]) <= col:
                    grilla[n].append("")
                grilla[n][col] = _texto(valor)
        celdas = sum(len(f) for f in valores)
        return {"spreadsheetId": sid, "updatedRange": rango, "updatedRows": len(valores), "updatedCells": celdas}

    def _append(self, sid: str, rango: str, valores: list[list[Any]]) -> dict:
        hoja, _, c1, _, _ = parsear_rango(rango)
        grilla = self._grilla(sid, hoja)
        ultima = max((i + 1 for i, f in enumerate(grilla) if any(c != "" for c in f)), default=0)
        destino = f"'{hoja}'!A{ultima + 1}"
        actualizacion = self._escribir(sid, destino, valores)
        return {"spreadsheetId": sid, "tableRange": f"'{hoja}'!A1", "updates": actualizacion}

    def _limpiar(self, sid: str, rango: str) -> dict:
        hoja, f1, c1, f2, c2 = parsear_rango(rango)
        grilla = self._grilla(sid, hoja)
        for i, fila in enumerate(grilla):
            if f1 - 1 <= i < f2:
                for j in range(len(fila)):
                    if c1 - 1 <= j < c2:
                        fila[j] = ""
        return {"spreadsheetId": sid, "clearedRange": rango}
