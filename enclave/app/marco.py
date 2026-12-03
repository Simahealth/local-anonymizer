"""Enmarcado del protocolo vsock: 4 bytes big-endian con el largo + JSON UTF-8.

Una petición y una respuesta por conexión.
"""

from __future__ import annotations

import json
import os
import socket
import struct

MB = 1024 * 1024
# Un /process trae los ítems cifrados en base64: el tope cubre lotes grandes
# sin dejar que un largo arbitrario agote la memoria del enclave.
MAX_MENSAJE = int(os.environ.get("ENCLAVE_MAX_MENSAJE_MB", "96")) * MB


class ErrorMarco(Exception):
    """Conexión cortada, largo fuera de rango o JSON inválido."""


def _leer_exacto(conexion: socket.socket, n: int) -> bytes:
    partes, faltan = [], n
    while faltan:
        trozo = conexion.recv(min(faltan, 1 * MB))
        if not trozo:
            raise ErrorMarco("conexión cerrada a mitad del mensaje")
        partes.append(trozo)
        faltan -= len(trozo)
    return b"".join(partes)


def leer_crudo(conexion: socket.socket, maximo: int = MAX_MENSAJE) -> bytes:
    (largo,) = struct.unpack(">I", _leer_exacto(conexion, 4))
    if largo == 0 or largo > maximo:
        raise ErrorMarco("largo de mensaje fuera de rango")
    return _leer_exacto(conexion, largo)


def leer(conexion: socket.socket, maximo: int = MAX_MENSAJE) -> dict:
    crudo = leer_crudo(conexion, maximo)
    try:
        mensaje = json.loads(crudo.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ErrorMarco("JSON inválido") from e
    if not isinstance(mensaje, dict):
        raise ErrorMarco("se esperaba un objeto JSON")
    return mensaje


def escribir_crudo(conexion: socket.socket, datos: bytes) -> None:
    conexion.sendall(struct.pack(">I", len(datos)) + datos)


def escribir(conexion: socket.socket, mensaje: dict) -> None:
    escribir_crudo(conexion, json.dumps(mensaje, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
