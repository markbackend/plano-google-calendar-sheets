"""Sincronización bidireccional: subida, bajada, ecos, conflictos (gana el más nuevo), 410 y canales push."""
from __future__ import annotations

import pytest

from app.sync import GestorCanales, evento_a_campos, turno_a_evento

CAL = "primary"


def nuevo_turno(repo, cliente="Ana", hora=10, **extra):
    return repo.crear_turno({"cliente": cliente, "servicio": "Consulta", "email": "ana@x.com",
                             "inicio": f"2026-11-23T{hora:02d}:00", "fin": f"2026-11-23T{hora:02d}:30", **extra})


def evento_sim(sim, ev_id):
    return sim._cal(CAL)[ev_id]


# ------------------------------------------------------------------- mapeo


def test_mapeo_turno_evento_ida_y_vuelta():
    turno = {"id": "t1", "cliente": "Ana", "servicio": "Consulta", "email": "a@x", "telefono": "11",
             "inicio": "2026-11-23T10:00:00-03:00", "fin": "2026-11-23T10:30:00-03:00", "notas": "n"}
    ev = turno_a_evento(turno, "America/Argentina/Buenos_Aires")
    assert ev["summary"] == "Consulta - Ana"
    assert ev["extendedProperties"]["private"]["turno_id"] == "t1"
    campos = evento_a_campos(ev)
    assert campos["cliente"] == "Ana" and campos["servicio"] == "Consulta"
    assert campos["email"] == "a@x" and campos["inicio"] == turno["inicio"] and campos["estado"] == "confirmado"


def test_evento_de_dia_completo_y_sin_titulo():
    campos = evento_a_campos({"start": {"date": "2026-11-23"}, "end": {"date": "2026-11-24"}})
    assert campos["cliente"] == "(sin título)" and campos["inicio"] == "2026-11-23"


# ------------------------------------------------------------------- subida


def test_turno_local_se_sube_y_no_vuelve_como_eco(servicios, sim):
    repo, sync = servicios.repo, servicios.sincronizador
    t = nuevo_turno(repo)
    r = sync.sincronizar()
    assert r.sincronizacion_completa and r.subidos_creados == 1
    t = repo.obtener_turno(t["id"])
    assert t["google_event_id"] and t["pendiente_subir"] == 0
    ev = evento_sim(sim, t["google_event_id"])
    assert ev["summary"] == "Consulta - Ana" and ev["start"]["dateTime"] == "2026-11-23T10:00:00-03:00"

    r2 = sync.sincronizar()
    assert r2.ecos_ignorados == 1
    assert (r2.subidos_creados, r2.subidos_actualizados, r2.bajados_actualizados) == (0, 0, 0)
    r3 = sync.sincronizar()
    assert r3.como_dict() == type(r3)().como_dict()  # nada de nada: sin bucle de eco


def test_edicion_y_cancelacion_local_se_suben(servicios, sim):
    repo, sync = servicios.repo, servicios.sincronizador
    t = nuevo_turno(repo)
    sync.sincronizar()
    repo.actualizar_turno(t["id"], {"inicio": "2026-11-23T11:00", "fin": "2026-11-23T11:45"})
    assert sync.sincronizar().subidos_actualizados == 1
    ev_id = repo.obtener_turno(t["id"])["google_event_id"]
    assert evento_sim(sim, ev_id)["end"]["dateTime"] == "2026-11-23T11:45:00-03:00"

    repo.actualizar_turno(t["id"], {"estado": "cancelado"})
    r = sync.sincronizar()
    assert r.subidos_cancelados == 1
    assert evento_sim(sim, ev_id)["status"] == "cancelled"
    assert sync.sincronizar().ecos_ignorados == 1  # vuelve el borrado, se ignora


def test_si_el_evento_desaparecio_se_recrea(servicios, sim):
    repo, sync = servicios.repo, servicios.sincronizador
    t = nuevo_turno(repo)
    sync.sincronizar()
    viejo = repo.obtener_turno(t["id"])["google_event_id"]
    del sim._cal(CAL)[viejo]  # se perdió del todo (404)
    repo.actualizar_turno(t["id"], {"notas": "cambio"})
    r = sync.subir_turno(t["id"])
    assert r.subidos_creados == 1
    assert repo.obtener_turno(t["id"])["google_event_id"] != viejo


def test_si_google_falla_el_turno_queda_pendiente(servicios, sim):
    repo, sync = servicios.repo, servicios.sincronizador
    t = nuevo_turno(repo)
    sim.programar_falla(400, metodo="POST", contiene="/events", razon="invalid")
    r = sync.sincronizar()
    assert r.errores and repo.obtener_turno(t["id"])["pendiente_subir"] == 1
    assert sync.sincronizar().subidos_creados == 1  # en la próxima pasada sale


def test_cambio_durante_la_subida_no_se_pierde(servicios):
    """marcar_subido solo baja la marca si `actualizado` no cambió mientras se subía."""
    repo = servicios.repo
    t = nuevo_turno(repo)
    repo.actualizar_turno(t["id"], {"notas": "otro cambio"})
    repo.marcar_subido(t["id"], t["actualizado"], google_event_id="e1")
    assert repo.obtener_turno(t["id"])["pendiente_subir"] == 1


# -------------------------------------------------------------------- bajada


def test_cambios_hechos_en_google_bajan(servicios, sim):
    repo, sync = servicios.repo, servicios.sincronizador
    t = nuevo_turno(repo)
    sync.sincronizar()
    ev_id = repo.obtener_turno(t["id"])["google_event_id"]

    externo = sim.crear_evento_externo(CAL, {"summary": "Masajes - Diego", "start": {"dateTime": "2026-11-24T15:00:00-03:00"},
                                             "end": {"dateTime": "2026-11-24T16:00:00-03:00"}})
    sim.editar_evento_externo(CAL, ev_id, {"summary": "Consulta - Ana María"})
    r = sync.sincronizar()
    assert (r.bajados_nuevos, r.bajados_actualizados, r.subidos_actualizados) == (1, 1, 0)
    assert repo.obtener_turno(t["id"])["cliente"] == "Ana María"
    diego = repo.buscar_por_evento(externo["id"])
    assert diego["origen"] == "google" and diego["servicio"] == "Masajes" and diego["pendiente_subir"] == 0

    sim.borrar_evento_externo(CAL, externo["id"])
    r = sync.sincronizar()
    assert r.bajados_cancelados == 1 and repo.obtener_turno(diego["id"])["estado"] == "cancelado"
    assert r.subidos_cancelados == 0  # no se le devuelve a Google lo que vino de Google


def test_evento_borrado_que_nunca_conocimos_se_ignora(servicios, sim):
    ev = sim.crear_evento_externo(CAL, {"summary": "X", "start": {"dateTime": "2026-11-24T15:00:00Z"},
                                        "end": {"dateTime": "2026-11-24T16:00:00Z"}})
    servicios.sincronizador.sincronizar()
    sim.borrar_evento_externo(CAL, ev["id"])
    otro = sim.crear_evento_externo(CAL, {"summary": "Y", "start": {"dateTime": "2026-11-24T17:00:00Z"},
                                          "end": {"dateTime": "2026-11-24T18:00:00Z"}})
    sim.borrar_evento_externo(CAL, otro["id"])  # creado y borrado entre dos sincronizaciones
    r = servicios.sincronizador.sincronizar()
    assert r.bajados_nuevos == 0 and r.bajados_cancelados == 1 and not r.errores


# ----------------------------------------------------------------- conflictos


def test_conflicto_gana_local_si_es_mas_nuevo(servicios, sim):
    repo, sync = servicios.repo, servicios.sincronizador
    t = nuevo_turno(repo)
    sync.sincronizar()
    ev_id = repo.obtener_turno(t["id"])["google_event_id"]
    sim.editar_evento_externo(CAL, ev_id, {"description": "de Google"})  # primero Google
    repo.actualizar_turno(t["id"], {"notas": "local"})  # después local (más nuevo)
    r = sync.sincronizar()
    assert r.conflictos_gana_local == 1 and r.subidos_actualizados == 1
    assert evento_sim(sim, ev_id)["description"] == "local"
    assert repo.obtener_turno(t["id"])["notas"] == "local"


def test_conflicto_gana_google_si_es_mas_nuevo(servicios, sim):
    repo, sync = servicios.repo, servicios.sincronizador
    t = nuevo_turno(repo)
    sync.sincronizar()
    ev_id = repo.obtener_turno(t["id"])["google_event_id"]
    repo.actualizar_turno(t["id"], {"notas": "local"})  # primero local
    sim.editar_evento_externo(CAL, ev_id, {"description": "de Google"})  # después Google (más nuevo)
    r = sync.sincronizar()
    assert r.conflictos_gana_google == 1 and r.subidos_actualizados == 0
    t = repo.obtener_turno(t["id"])
    assert t["notas"] == "de Google" and t["pendiente_subir"] == 0
    assert evento_sim(sim, ev_id)["description"] == "de Google"


def test_borrado_en_google_vs_edicion_local_mas_nueva_recrea(servicios, sim):
    repo, sync = servicios.repo, servicios.sincronizador
    t = nuevo_turno(repo)
    sync.sincronizar()
    viejo = repo.obtener_turno(t["id"])["google_event_id"]
    sim.borrar_evento_externo(CAL, viejo)
    repo.actualizar_turno(t["id"], {"notas": "lo sigo queriendo"})
    r = sync.sincronizar()
    assert r.conflictos_gana_local == 1 and r.subidos_creados == 1
    t = repo.obtener_turno(t["id"])
    assert t["estado"] == "confirmado" and t["google_event_id"] != viejo


# ----------------------------------------------------------------------- 410


def test_410_hace_sincronizacion_completa_sin_duplicar(servicios, sim):
    repo, sync = servicios.repo, servicios.sincronizador
    nuevo_turno(repo, "Ana", 10)
    nuevo_turno(repo, "Bruno", 11)
    sync.sincronizar()
    sim.invalidar_sync_tokens()
    r = sync.sincronizar()
    assert r.sincronizacion_completa and r.ecos_ignorados == 2
    assert r.bajados_nuevos == 0 and r.bajados_cancelados == 0 and len(repo.listar_turnos()) == 2
    assert not sync.sincronizar().sincronizacion_completa  # el token nuevo sirve


def test_410_detecta_eventos_borrados_mientras_tanto(servicios, sim):
    repo, sync = servicios.repo, servicios.sincronizador
    t = nuevo_turno(repo)
    sync.sincronizar()
    ev_id = repo.obtener_turno(t["id"])["google_event_id"]
    sim.borrar_evento_externo(CAL, ev_id)
    sim.invalidar_sync_tokens()  # el borrado no va a llegar como "cancelled"
    r = sync.sincronizar()
    assert r.sincronizacion_completa and r.bajados_cancelados == 1
    assert repo.obtener_turno(t["id"])["estado"] == "cancelado"


# ------------------------------------------------------------- canales push


def test_canales_crear_validar_y_renovar(servicios, sim):
    reloj = [sim.reloj().timestamp()]  # misma hora que usa el simulador para calcular la expiración
    g = GestorCanales(servicios.repo, servicios.calendar, CAL, "https://mi.app/webhooks/calendar", "secreto",
                      ttl_segundos=3 * 24 * 3600, reloj=lambda: reloj[0])
    canal = g.crear()
    assert g.validar_aviso(canal["id"], "secreto")
    assert not g.validar_aviso(canal["id"], "otro")
    assert not g.validar_aviso("desconocido", "secreto")
    assert not g.validar_aviso(None, None)

    assert g.renovar(margen_horas=24) == []  # vence en 3 días: todavía no
    reloj[0] += 2.5 * 24 * 3600  # faltan 12 horas
    renovados = g.renovar(margen_horas=24)
    assert len(renovados) == 1 and renovados[0]["anterior"] == canal["id"]
    assert not g.validar_aviso(canal["id"], "secreto")  # el viejo quedó inactivo
    assert g.validar_aviso(renovados[0]["nuevo"], "secreto")
    assert canal["id"] not in sim.canales and renovados[0]["nuevo"] in sim.canales


def test_canal_exige_https_y_token(servicios):
    with pytest.raises(ValueError, match="https"):
        GestorCanales(servicios.repo, servicios.calendar, CAL, "http://localhost", "x", 60).crear()
    with pytest.raises(ValueError, match="WEBHOOK_TOKEN"):
        GestorCanales(servicios.repo, servicios.calendar, CAL, "https://a.b", "", 60).crear()
