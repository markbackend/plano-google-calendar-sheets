"""Demo guiada en 1 minuto, sin cuentas ni claves ni internet.

    .venv/Scripts/python.exe demo.py

Levanta la API con el simulador local de Google (Calendar + Sheets) y recorre el flujo completo:
turnos -> Google Calendar, cambios hechos "a mano" en Google -> turnos, conflicto, 410, freeBusy,
planilla espejo y reporte semanal. Usa una base temporal: no toca datos/.
"""
from __future__ import annotations

import json
import logging
import sys
import tempfile
import time
import warnings
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

warnings.filterwarnings("ignore", message=".*starlette.testclient.*")  # aviso de Starlette sobre su TestClient
sys.stdout.reconfigure(line_buffering=True)  # que los logs y los print salgan en orden
from fastapi.testclient import TestClient  # noqa: E402

from app.config import Config
from app.main import crear_app

ZONA = "America/Argentina/Buenos_Aires"


def titulo(texto: str) -> None:
    print(f"\n=== {texto} ===")


def mostrar(datos) -> None:
    print(json.dumps(datos, ensure_ascii=False, indent=2, default=str))


def proximo_lunes() -> date:
    hoy = date.today()
    return hoy + timedelta(days=7 - hoy.weekday())


def main() -> None:
    carpeta = Path(tempfile.mkdtemp(prefix="plano-demo-"))
    config = Config(demo=True, db_ruta=str(carpeta / "demo.db"), spreadsheet_id="planilla-demo",
                    zona_horaria=ZONA, log_nivel="WARNING")
    app = crear_app(config)
    logging.getLogger().setLevel(logging.WARNING)
    sim = app.state.servicios.simulador
    api = TestClient(app)

    lunes = proximo_lunes()
    tz = ZoneInfo(ZONA)

    def hora(dia: int, h: int, m: int = 0) -> str:
        """Fecha y hora ISO del día `dia` (0 = lunes próximo) en la zona del negocio."""
        d = lunes + timedelta(days=dia)
        return datetime(d.year, d.month, d.day, h, m, tzinfo=tz).isoformat()

    titulo("1. Salud (modo demo, nada sale a internet)")
    mostrar(api.get("/salud").json())

    titulo("2. Se crean dos turnos en el sistema propio -> se suben solos a Google Calendar")
    t1 = api.post("/turnos", json={"cliente": "Ana Pérez", "servicio": "Consulta", "email": "ana@ejemplo.com",
                                   "inicio": hora(0, 10), "fin": hora(0, 10, 30)}).json()
    t2 = api.post("/turnos", json={"cliente": "Bruno Díaz", "servicio": "Control",
                                   "inicio": hora(1, 15), "fin": hora(1, 16)}).json()
    print(f"Turno Ana -> evento {t1['turno']['google_event_id']} (sincronizado={t1['sincronizado']}, en planilla={t1['en_planilla']})")
    print(f"Turno Bruno -> evento {t2['turno']['google_event_id']}")

    titulo("3. Se intenta reservar un horario ocupado -> 409")
    r = api.post("/turnos", json={"cliente": "Carla", "inicio": hora(0, 10, 15), "fin": hora(0, 10, 45)})
    print(r.status_code, r.json()["detail"])

    titulo("4. Horarios libres del lunes (freeBusy + jornada 9 a 13, turnos de 1 hora)")
    libres = api.get("/calendar/libres", params={"desde": hora(0, 0), "hasta": hora(0, 23, 59), "duracion_min": 60,
                                                "jornada_inicio": "09:00", "jornada_fin": "13:00"}).json()
    print("Ocupados:", [o["inicio"][11:16] + "-" + o["fin"][11:16] for o in libres["ocupados"]])
    print("Libres:  ", [l["inicio"][11:16] + "-" + l["fin"][11:16] for l in libres["libres"]])

    titulo("5. Primera sincronización (completa) y segunda (incremental): sin ecos")
    mostrar({k: v for k, v in api.post("/sincronizar").json().items() if v})
    mostrar({k: v for k, v in api.post("/sincronizar").json().items() if v} or "sin cambios")

    titulo("6. Alguien toca Google Calendar a mano: crea un evento, mueve el de Bruno y borra el de Ana")
    sim.crear_evento_externo(config.calendar_id, {"summary": "Masajes - Diego Ruiz",
                                                  "start": {"dateTime": hora(2, 11)}, "end": {"dateTime": hora(2, 12)}})
    sim.editar_evento_externo(config.calendar_id, t2["turno"]["google_event_id"],
                              {"start": {"dateTime": hora(1, 17)}, "end": {"dateTime": hora(1, 18)}})
    sim.borrar_evento_externo(config.calendar_id, t1["turno"]["google_event_id"])
    mostrar({k: v for k, v in api.post("/sincronizar").json().items() if v})
    for t in api.get("/turnos").json():
        print(f"  {t['cliente']:<12} {t['inicio'][:16]}  {t['estado']:<11} origen={t['origen']}")

    titulo("7. Conflicto: se edita el turno de Bruno en los dos lados; gana el cambio más nuevo")
    sim.editar_evento_externo(config.calendar_id, t2["turno"]["google_event_id"], {"description": "cambio en Google"})
    time.sleep(0.05)  # el cambio local tiene que ser claramente posterior
    api.app.state.servicios.config.sync_inmediato = False  # para que el cambio local quede pendiente
    api.patch(f"/turnos/{t2['turno']['id']}", json={"notas": "cambio local (más nuevo)"})
    mostrar({k: v for k, v in api.post("/sincronizar").json().items() if v})
    ev = sim._cal(config.calendar_id)[t2["turno"]["google_event_id"]]
    print("Descripción en Google ahora:", ev["description"])
    api.app.state.servicios.config.sync_inmediato = True

    titulo("8. Google invalida el syncToken (410) -> sincronización completa automática")
    sim.invalidar_sync_tokens()
    mostrar({k: v for k, v in api.post("/sincronizar").json().items() if v})

    titulo("9. Planilla espejo de turnos (Sheets, actualizada por id)")
    api.post("/sheets/turnos")
    for fila in sim.valores("planilla-demo", "Turnos"):
        print("  ", fila[:2] + fila[5:8])

    titulo("10. Reporte semanal exportado a la pestaña 'Reporte semanal'")
    mostrar(api.post("/sheets/reporte-semanal", json={"fecha": lunes.isoformat()}).json())
    for fila in sim.valores("planilla-demo", "Reporte semanal"):
        print("  ", fila)

    titulo("11. Sheets genérico: guardar pedidos y actualizar uno por clave")
    api.post("/sheets/filas", json={"hoja": "Pedidos", "registros": [
        {"pedido": "A-1", "cliente": "Ana", "total": 1500}, {"pedido": "A-2", "cliente": "Bruno", "total": 800}]})
    api.put("/sheets/filas/por-clave", json={"hoja": "Pedidos", "columna_clave": "pedido",
                                             "registros": [{"pedido": "A-2", "estado": "pagado"}]})
    for fila in api.get("/sheets/rango", params={"hoja": "Pedidos"}).json()["valores"]:
        print("  ", fila)

    print(f"\nListo. Peticiones hechas al Google simulado: {len(sim.peticiones)}. Base temporal: {carpeta}")
    print("Para probar la API a mano: .venv/Scripts/python.exe -m uvicorn app.main:app  y abrir http://127.0.0.1:8000/docs")


if __name__ == "__main__":
    main()
