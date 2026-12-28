"""Detección de PII en varios procesos.

La detección (spaCy) es lo que más tarda y cada fragmento se analiza por
separado, así que se reparten entre procesos. Cada proceso carga su propio
modelo (~0,5 GB). Los reemplazos se siguen calculando en el proceso principal,
sobre el texto completo.
"""

import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

from .detector import DetectorPII

# Un proceso se renueva tras estos fragmentos: el vocabulario de spaCy solo crece.
FRAGMENTOS_POR_PROCESO = 1000

_detector: DetectorPII | None = None


def _iniciar() -> None:
    global _detector
    _detector = DetectorPII()


def _detectar(fragmento: str) -> dict[str, set[str]]:
    return _detector.detectar(fragmento)


class DetectorParalelo:
    """Se usa como `mapear` de `Anonimizador.detectar_tramos`."""

    def __init__(self, procesos: int):
        self.procesos = procesos
        self._pool = self._crear()

    def _crear(self) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(
            self.procesos,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_iniciar,
            max_tasks_per_child=FRAGMENTOS_POR_PROCESO,
        )

    def __call__(self, fragmentos: list[str]) -> list[dict[str, set[str]]]:
        try:
            return list(self._pool.map(_detectar, fragmentos))
        except BrokenProcessPool:
            # Un proceso murió (p. ej. sin memoria): la siguiente petición usa otros.
            self._pool = self._crear()
            raise

    def cerrar(self) -> None:
        self._pool.shutdown(cancel_futures=True)
