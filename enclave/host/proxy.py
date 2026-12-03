#!/usr/bin/env python3
"""Proxy HTTP ↔ vsock de la instancia padre (fuera del enclave).

Corre en Amazon Linux 2023 aarch64 con el Python del sistema (3.9+), solo
biblioteca estándar. No descifra nada: el backend le manda ítems cifrados para
el enclave y recibe respuestas cifradas para el navegador.

    GET  /health               → {"ready": bool, "enclave": "running|absent", "pcr0": "…"|null}
    GET  /attestation?nonce=…  → respuesta del enclave tal cual ({"ok","document"})
    POST /process              → cuerpo reenviado al enclave tal cual; respuesta tal cual

Autoapagado: si pasan IDLE_MINUTES (15) sin /process ni /attestation y el
sistema lleva más de 10 minutos encendido, `systemctl poweroff` (la instancia
queda detenida: InstanceInitiatedShutdownBehavior=stop). /health no cuenta como
actividad, para que el sondeo del backend no la mantenga encendida.

Variables: HOST_BIND (0.0.0.0), HOST_PORT (8443), IDLE_MINUTES (15; 0 = nunca),
ENCLAVE_PORT (5005), NITRO_CLI (/usr/bin/nitro-cli), PCRS_FILE
(/opt/sima/pcrs.json), ENCLAVE_TCP (host:puerto; solo pruebas, en vez de vsock).
"""

from __future__ import annotations

import json
import logging
import os
import socket
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("sima.enclave-host")

MB = 1024 * 1024
MAX_CUERPO = int(os.environ.get("HOST_MAX_CUERPO_MB", "96")) * MB
PUERTO_ENCLAVE = int(os.environ.get("ENCLAVE_PORT", "5005"))
NITRO_CLI = os.environ.get("NITRO_CLI", "/usr/bin/nitro-cli")
PCRS_FILE = os.environ.get("PCRS_FILE", "/opt/sima/pcrs.json")
ARRANQUE_MINIMO_S = 10 * 60
# Un lote grande (cientos de PDF) puede tardar varios minutos en el enclave.
TIMEOUT_PROCESO_S = float(os.environ.get("HOST_TIMEOUT_PROCESO_S", "1800"))


# --------------------------------------------------------------------------- #
# Enclave: dónde está y cómo hablarle
# --------------------------------------------------------------------------- #

def describir_enclave():
    """(cid, pcr0) del enclave en ejecución según nitro-cli, o None si no hay."""
    try:
        r = subprocess.run([NITRO_CLI, "describe-enclaves"], capture_output=True, timeout=15, check=False)
        lista = json.loads(r.stdout.decode("utf-8") or "[]")
    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
        log.warning("describe-enclaves falló: %s", e.__class__.__name__)
        return None
    for e in lista if isinstance(lista, list) else []:
        if str(e.get("State", "")).upper() == "RUNNING" and e.get("EnclaveCID") is not None:
            pcr0 = (e.get("Measurements") or {}).get("PCR0") or pcr0_publicado()
            return int(e["EnclaveCID"]), pcr0
    return None


def pcr0_publicado():
    try:
        with open(PCRS_FILE, encoding="utf-8") as f:
            return json.load(f).get("PCR0")
    except (OSError, ValueError):
        return None


def destino():
    """Dirección para conectarse al enclave: ("vsock", cid) o ("tcp", host, puerto)."""
    tcp = os.environ.get("ENCLAVE_TCP")
    if tcp:
        host, _, puerto = tcp.rpartition(":")
        return ("tcp", host or "127.0.0.1", int(puerto)), pcr0_publicado()
    info = describir_enclave()
    if info is None:
        return None, None
    cid, pcr0 = info
    return ("vsock", cid), pcr0


class SinEnclave(Exception):
    pass


def hablar(direccion, cuerpo: bytes, timeout: float) -> bytes:
    """Una petición enmarcada (4 bytes BE + JSON) y su respuesta, tal cual."""
    if direccion is None:
        raise SinEnclave()
    if direccion[0] == "vsock":
        s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        objetivo = (direccion[1], PUERTO_ENCLAVE)
    else:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        objetivo = (direccion[1], direccion[2])
    with s:
        s.settimeout(timeout)
        s.connect(objetivo)
        s.sendall(struct.pack(">I", len(cuerpo)) + cuerpo)
        (largo,) = struct.unpack(">I", _leer(s, 4))
        if largo == 0 or largo > MAX_CUERPO * 2:
            raise ConnectionError("respuesta fuera de rango")
        return _leer(s, largo)


def _leer(s: socket.socket, n: int) -> bytes:
    partes, faltan = [], n
    while faltan:
        trozo = s.recv(min(faltan, MB))
        if not trozo:
            raise ConnectionError("el enclave cerró la conexión")
        partes.append(trozo)
        faltan -= len(trozo)
    return b"".join(partes)


# --------------------------------------------------------------------------- #
# Inactividad
# --------------------------------------------------------------------------- #

class Inactividad:
    def __init__(self, minutos: float, apagar=None, uptime=None) -> None:
        self.minutos = minutos
        self.ultima = time.monotonic()
        self.en_curso = 0
        self.apagando = False
        self._candado = threading.Lock()
        self._apagar = apagar or (lambda: subprocess.run(["systemctl", "poweroff"], check=False))
        self._uptime = uptime or _uptime_sistema

    def empieza(self) -> None:
        with self._candado:
            self.en_curso += 1
            self.ultima = time.monotonic()

    def termina(self) -> None:
        with self._candado:
            self.en_curso -= 1
            self.ultima = time.monotonic()

    def revisar(self, ahora=None) -> bool:
        """True si corresponde apagar (y lo hace, una sola vez)."""
        if self.minutos <= 0 or self.apagando:
            return False
        ahora = time.monotonic() if ahora is None else ahora
        with self._candado:
            inactivo = self.en_curso == 0 and ahora - self.ultima >= self.minutos * 60
        if inactivo and self._uptime() > ARRANQUE_MINIMO_S:
            self.apagando = True
            log.warning("Sin actividad en %s min: apagando la instancia", self.minutos)
            self._apagar()
            return True
        return False

    def vigilar(self, cada: float = 30.0) -> None:
        def bucle():
            while not self.apagando:
                time.sleep(cada)
                self.revisar()
        threading.Thread(target=bucle, name="inactividad", daemon=True).start()


def _uptime_sistema() -> float:
    try:
        with open("/proc/uptime", encoding="ascii") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return time.monotonic()


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

def crear_servidor(bind: str, puerto: int, inactividad: Inactividad) -> ThreadingHTTPServer:
    class Manejador(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "sima-enclave-host/1"

        def log_message(self, formato, *args):  # sin query strings ni cuerpos
            log.info("%s %s → %s", self.command, urlparse(self.path).path, args[1] if len(args) > 1 else "")

        def _json(self, estado: int, cuerpo) -> None:
            datos = cuerpo if isinstance(cuerpo, bytes) else json.dumps(cuerpo).encode("utf-8")
            self.send_response(estado)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(datos)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(datos)

        def _reenviar(self, cuerpo: bytes, timeout: float) -> None:
            inactividad.empieza()
            try:
                direccion, _ = destino()
                respuesta = hablar(direccion, cuerpo, timeout)
            except SinEnclave:
                self._json(503, {"ok": False, "error": "enclave_ausente"})
                return
            except (OSError, ConnectionError, struct.error) as e:
                log.error("vsock: %s", e.__class__.__name__)
                self._json(502, {"ok": False, "error": "enclave_no_responde"})
                return
            finally:
                inactividad.termina()
            self._json(200, respuesta)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/health":
                direccion, pcr0 = destino()
                listo = False
                if direccion is not None:
                    try:
                        r = json.loads(hablar(direccion, b'{"op":"health"}', 10).decode("utf-8"))
                        listo = bool(r.get("ok") and r.get("ready"))
                    except (OSError, ConnectionError, ValueError, struct.error, AttributeError):
                        listo = False
                self._json(200, {
                    "ready": listo,
                    "enclave": "running" if direccion is not None else "absent",
                    "pcr0": pcr0,
                })
            elif url.path == "/attestation":
                nonce = parse_qs(url.query).get("nonce", [""])[0]
                peticion = {"op": "attestation"}
                if nonce:
                    peticion["nonce"] = nonce
                self._reenviar(json.dumps(peticion).encode("utf-8"), 30)
            else:
                self._json(404, {"ok": False, "error": "no_encontrado"})

        def do_POST(self):
            if urlparse(self.path).path != "/process":
                self._json(404, {"ok": False, "error": "no_encontrado"})
                return
            try:
                largo = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                largo = -1
            if largo <= 0:
                self._json(411, {"ok": False, "error": "falta_content_length"})
                return
            if largo > MAX_CUERPO:
                self.close_connection = True
                self._json(413, {"ok": False, "error": "demasiado_grande"})
                return
            cuerpo = _con_op_process(self.rfile.read(largo))
            if cuerpo is None:
                self._json(400, {"ok": False, "error": "op_invalida"})
                return
            self._reenviar(cuerpo, TIMEOUT_PROCESO_S)

    servidor = ThreadingHTTPServer((bind, puerto), Manejador)
    servidor.daemon_threads = True
    return servidor


def _con_op_process(cuerpo: bytes):
    """El cuerpo va tal cual. Si el backend no puso `"op"`, se agrega
    `"op":"process"`; si puso otra op, None (400: /process solo procesa).
    Los valores del cuerpo son base64url, así que `"op"` solo puede ser la llave
    de nivel superior."""
    if b'"op"' in cuerpo[:4096]:
        try:
            op = json.loads(cuerpo.decode("utf-8")).get("op")
        except (ValueError, AttributeError):
            return cuerpo  # el enclave responde el error de formato
        return cuerpo if op == "process" else None
    recortado = cuerpo.lstrip()
    if recortado.startswith(b"{"):
        resto = recortado[1:].lstrip()
        return b'{"op":"process"' + (b"" if resto.startswith(b"}") else b",") + resto
    return cuerpo


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    inactividad = Inactividad(float(os.environ.get("IDLE_MINUTES", "15")))
    servidor = crear_servidor(os.environ.get("HOST_BIND", "0.0.0.0"), int(os.environ.get("HOST_PORT", "8443")),
                              inactividad)
    inactividad.vigilar()
    log.info("Proxy del enclave en %s:%s (autoapagado: %s min)", *servidor.server_address, inactividad.minutos)
    servidor.serve_forever()


if __name__ == "__main__":
    main()
