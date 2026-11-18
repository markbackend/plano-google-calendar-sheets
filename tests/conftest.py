"""Fixtures comunes. Nada sale a internet: todo va al simulador o a transportes httpx falsos."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config  # noqa: E402
from app.servicios import crear_servicios  # noqa: E402
from app.simulador import SimuladorGoogle  # noqa: E402

ZONA = "America/Argentina/Buenos_Aires"


@pytest.fixture
def config(tmp_path) -> Config:
    return Config(demo=True, db_ruta=str(tmp_path / "prueba.db"), spreadsheet_id="planilla-prueba",
                  zona_horaria=ZONA, log_nivel="WARNING")


class RelojQueAvanza:
    """Reloj falso compartido por la base local y el simulador: cada lectura avanza 1 segundo.

    Así "qué cambio es más nuevo" depende solo del orden en que pasan las cosas en la prueba.
    """

    def __init__(self):
        self.t = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        self.t += timedelta(seconds=1)
        return self.t


@pytest.fixture
def reloj() -> RelojQueAvanza:
    return RelojQueAvanza()


@pytest.fixture
def sim(reloj) -> SimuladorGoogle:
    return SimuladorGoogle(reloj=reloj)


@pytest.fixture
def servicios(config, sim, reloj):
    s = crear_servicios(config, simulador=sim, espera=lambda _: None, reloj=reloj)
    yield s
    s.cerrar()


@pytest.fixture
def cliente_api(config, servicios):
    import warnings

    warnings.filterwarnings("ignore", category=DeprecationWarning)
    from fastapi.testclient import TestClient

    from app.main import crear_app

    app = crear_app(config, servicios)
    with TestClient(app) as c:
        yield c
