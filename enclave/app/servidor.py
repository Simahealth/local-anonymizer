"""Servidor del enclave: AF_VSOCK puerto 5005, una petición por conexión.

    {"op":"health"}                         → {"ok":true,"ready":bool,"engine":"…"}
    {"op":"attestation","nonce":"<b64url>"} → {"ok":true,"document":"<b64url COSE_Sign1>"}
    {"op":"process","sessionId","ephPub","items":[{itemId,iv,ct}]}
                                            → {"ok":true,"items":[{itemId,iv,ct}]}

Errores de la petición completa: {"ok":false,"error":"<código>"}. Errores de un
ítem van DENTRO de su respuesta cifrada ({ok:false,error}), para que solo el
navegador los vea.

Registro: solo conteos, tiempos y clases de error. Nunca texto, nombres de
archivo, identificadores de ítem ni mensajes de excepción (podrían contener
datos del documento).
"""

from __future__ import annotations

import argparse
import json
import logging
import multiprocessing
import os
import signal
import socket
import threading
import time
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from importlib import metadata

from . import marco, procesar
from .canal import ErrorCanal, LlaveEnclave, b64url, de_b64url
from .nsm import NSM, ErrorNSM, NSMFalso

log = logging.getLogger("sima.enclave")

PUERTO_VSOCK = 5005
VERSION_SERVIDOR = "sima-enclave/1"
MAX_ITEMS = int(os.environ.get("ENCLAVE_MAX_ITEMS", "1000"))
MAX_CONEXIONES = int(os.environ.get("ENCLAVE_MAX_CONEXIONES", "8"))


def version_motor() -> str:
    """Versión del motor sin importar spaCy (el proceso principal no lo carga)."""
    partes = [VERSION_SERVIDOR]
    for paquete in ("presidio-analyzer", "spacy", "es-core-news-md"):
        try:
            partes.append(f"{paquete}/{metadata.version(paquete)}")
        except metadata.PackageNotFoundError:
            partes.append(f"{paquete}/?")
    return " ".join(partes)


class Motor:
    """Reparte `preparar`/`anonimizar` entre procesos trabajadores (paralelismo
    acotado: tantos como vCPU del enclave). Con `trabajadores=0` todo corre en
    este proceso (pruebas locales o si no se pueden crear procesos)."""

    def __init__(self, trabajadores: int) -> None:
        self.trabajadores = trabajadores
        self.listo = threading.Event()
        self._pool: ProcessPoolExecutor | None = None
        self._candado = threading.Lock()
        if trabajadores <= 0:
            self.listo.set()

    def iniciar(self) -> None:
        if self.trabajadores <= 0:
            return
        threading.Thread(target=self._calentar, name="calentar", daemon=True).start()

    def _nuevo_pool(self) -> ProcessPoolExecutor:
        # spawn: cada trabajador arranca limpio (sin heredar la llave del enclave
        # ni hilos del proceso principal) y carga su propio modelo.
        return ProcessPoolExecutor(self.trabajadores, mp_context=multiprocessing.get_context("spawn"))

    def _pool_actual(self) -> ProcessPoolExecutor | None:
        with self._candado:
            if self._pool is None and self.trabajadores > 0:
                try:
                    self._pool = self._nuevo_pool()
                except OSError as e:
                    log.warning("Sin procesos trabajadores (%s): todo en el proceso principal", e.__class__.__name__)
                    self.trabajadores = 0
            return self._pool

    def _calentar(self) -> None:
        inicio = time.monotonic()
        try:
            pool = self._pool_actual()
            if pool is not None:
                for f in [pool.submit(procesar.calentar) for _ in range(self.trabajadores)]:
                    f.result()
            else:
                procesar.calentar()
            log.info("Motor listo en %.1fs (%d trabajadores)", time.monotonic() - inicio, self.trabajadores)
        except Exception as e:  # noqa: BLE001
            log.error("Fallo al calentar el motor: %s", e.__class__.__name__)
            self._reiniciar_pool()
        finally:
            self.listo.set()

    def _reiniciar_pool(self, solo_si_roto: bool = False) -> None:
        with self._candado:
            if solo_si_roto and not getattr(self._pool, "_broken", False):
                return  # otro hilo ya lo reemplazó
            viejo, self._pool = self._pool, None
        if viejo is not None:
            viejo.shutdown(wait=False, cancel_futures=True)

    def cerrar(self) -> None:
        with self._candado:
            pool, self._pool = self._pool, None
        if pool is not None:
            for proceso in list((getattr(pool, "_processes", None) or {}).values()):
                proceso.terminate()
            pool.shutdown(wait=False, cancel_futures=True)

    def enviar(self, funcion, *args) -> Future:
        pool = self._pool_actual()
        if pool is None:
            futuro: Future = Future()
            try:
                futuro.set_result(funcion(*args))
            except BaseException as e:  # noqa: BLE001
                futuro.set_exception(e)
            return futuro
        try:
            return pool.submit(funcion, *args)
        except BrokenProcessPool:
            # Un trabajador murió (p. ej. sin memoria): pool nuevo y reintento.
            self._reiniciar_pool(solo_si_roto=True)
            return self._pool_actual().submit(funcion, *args)

    def resultado(self, futuro: Future):
        try:
            return futuro.result()
        except BrokenProcessPool:
            self._reiniciar_pool(solo_si_roto=True)
            raise


class Enclave:
    def __init__(self, nsm, motor: Motor) -> None:
        self.llave = LlaveEnclave()
        self.nsm = nsm
        self.motor = motor
        self.engine = version_motor()

    # ------------------------------------------------------------------ #

    def atender(self, peticion: dict) -> dict:
        op = peticion.get("op")
        if op == "health":
            return {"ok": True, "ready": self.motor.listo.is_set(), "engine": self.engine}
        if op == "attestation":
            return self.atestacion(peticion.get("nonce"))
        if op == "process":
            return self.procesar(peticion)
        return {"ok": False, "error": "op_desconocida"}

    def atestacion(self, nonce_b64) -> dict:
        try:
            nonce = de_b64url(nonce_b64) if nonce_b64 else None
            documento = self.nsm.documento(self.llave.spki, nonce)
        except ErrorCanal:
            return {"ok": False, "error": "nonce_invalido"}
        except ErrorNSM as e:
            log.error("Atestación fallida: %s", e.__class__.__name__)
            return {"ok": False, "error": "nsm"}
        return {"ok": True, "document": b64url(documento)}

    def procesar(self, peticion: dict) -> dict:
        inicio = time.monotonic()
        session_id, eph, items = peticion.get("sessionId"), peticion.get("ephPub"), peticion.get("items")
        if not isinstance(session_id, str) or not session_id or len(session_id) > 256:
            return {"ok": False, "error": "sessionId_invalido"}
        if not isinstance(items, list) or not items or len(items) > MAX_ITEMS:
            return {"ok": False, "error": "items_invalidos"}
        if not all(isinstance(i, dict) and isinstance(i.get("itemId"), str) and i["itemId"] for i in items):
            return {"ok": False, "error": "items_invalidos"}
        try:
            sesion = self.llave.llave_sesion(eph, session_id)
        except ErrorCanal:
            return {"ok": False, "error": "ephPub_invalida"}

        # 1) Descifrar y preparar (PDF → texto, CSV → filas/grupos), en paralelo.
        estados: list[dict] = []
        for item in items:
            estado = {"itemId": item["itemId"], "error": None, "futuro": None, "historias": []}
            try:
                plano = json.loads(sesion.descifrar(item["itemId"], item.get("iv"), item.get("ct")))
                if not isinstance(plano, dict) or plano.get("itemId") != item["itemId"]:
                    raise ErrorCanal("itemId no coincide")
                estado["futuro"] = self.motor.enviar(procesar.preparar, plano)
            except (ErrorCanal, ValueError, TypeError):
                estado["error"] = "descifrado"
            estados.append(estado)
        for estado in estados:
            if estado["futuro"] is not None:
                estado["historias"], estado["error"] = self._esperar(estado["futuro"])

        # 2) Anonimizar cada historia, en paralelo entre todos los ítems.
        for estado in estados:
            for h in estado["historias"]:
                h["futuro"] = self.motor.enviar(procesar.anonimizar, h.pop("text"))
        respuestas, conteo_errores, total_historias = [], {}, 0
        for estado in estados:
            historias = []
            for h in estado["historias"]:
                resultado, error = self._esperar(h.pop("futuro"))
                if error:
                    estado["error"] = estado["error"] or error
                    continue
                h["anonymizedText"], h["entities"] = resultado
                historias.append(h)
            if estado["error"]:
                historias = []
                conteo_errores[estado["error"]] = conteo_errores.get(estado["error"], 0) + 1
            total_historias += len(historias)
            plano = {"itemId": estado["itemId"], "ok": not estado["error"], "histories": historias}
            if estado["error"]:
                plano["error"] = estado["error"]
            respuestas.append(sesion.cifrar(
                estado["itemId"], json.dumps(plano, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ))
        log.info(
            "process: %d ítems, %d historias, errores=%s, %.1fs",
            len(items), total_historias, conteo_errores or "{}", time.monotonic() - inicio,
        )
        return {"ok": True, "items": respuestas}

    def _esperar(self, futuro: Future):
        try:
            return self.motor.resultado(futuro), None
        except procesar.ErrorItem as e:
            return [], e.codigo
        except Exception as e:  # noqa: BLE001 -- un ítem raro no tumba el lote
            log.error("Error inesperado en un ítem: %s", e.__class__.__name__)
            return [], "interno"


# --------------------------------------------------------------------------- #
# Red
# --------------------------------------------------------------------------- #

def _conexion(enclave: Enclave, conexion: socket.socket, cupo: threading.Semaphore) -> None:
    try:
        conexion.settimeout(120)
        try:
            peticion = marco.leer(conexion)
        except (marco.ErrorMarco, OSError) as e:
            log.warning("Petición ilegible: %s", e.__class__.__name__)
            try:
                marco.escribir(conexion, {"ok": False, "error": "marco_invalido"})
            except OSError:
                pass
            return
        conexion.settimeout(None)  # un lote grande puede tardar minutos
        try:
            respuesta = enclave.atender(peticion)
        except Exception as e:  # noqa: BLE001
            log.error("Error inesperado: %s", e.__class__.__name__)
            respuesta = {"ok": False, "error": "interno"}
        conexion.settimeout(120)
        marco.escribir(conexion, respuesta)
    except OSError as e:
        log.warning("Conexión cortada: %s", e.__class__.__name__)
    finally:
        conexion.close()
        cupo.release()


def escuchar(enclave: Enclave, servidor: socket.socket) -> None:
    cupo = threading.Semaphore(MAX_CONEXIONES)
    while True:
        try:
            conexion, _ = servidor.accept()
        except OSError as e:
            if servidor.fileno() == -1:
                return  # socket cerrado: fin
            log.warning("accept falló: %s", e.__class__.__name__)
            continue
        cupo.acquire()
        threading.Thread(target=_conexion, args=(enclave, conexion, cupo), daemon=True).start()


def socket_vsock(puerto: int) -> socket.socket:
    s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    s.bind((socket.VMADDR_CID_ANY, puerto))
    s.listen(16)
    return s


def socket_tcp(direccion: str) -> socket.socket:
    host, _, puerto = direccion.rpartition(":")
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host or "127.0.0.1", int(puerto)))
    s.listen(16)
    return s


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Servidor del enclave SimaHealth (vsock)")
    p.add_argument("--vsock-port", type=int, default=PUERTO_VSOCK)
    p.add_argument("--tcp", help="Escuchar en TCP host:puerto en vez de vsock (solo pruebas locales)")
    p.add_argument("--fake-nsm", action="store_true",
                   help="Documento de atestación FALSO, sin firma (solo pruebas locales)")
    p.add_argument("--workers", type=int,
                   default=int(os.environ.get("ENCLAVE_TRABAJADORES", str(min(2, os.cpu_count() or 1)))))
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    nsm = NSMFalso() if args.fake_nsm else NSM()
    if args.fake_nsm:
        log.warning("MODO --fake-nsm: la atestación NO es real; no usar con datos reales")
    motor = Motor(args.workers)
    enclave = Enclave(nsm, motor)
    servidor = socket_tcp(args.tcp) if args.tcp else socket_vsock(args.vsock_port)
    log.info("Escuchando en %s (%s)", args.tcp or f"vsock:{args.vsock_port}", enclave.engine)
    motor.iniciar()

    def terminar(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, terminar)
    try:
        escuchar(enclave, servidor)
    finally:
        motor.cerrar()
        nsm.cerrar()
