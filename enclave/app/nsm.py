"""Documento de atestación del Nitro Secure Module (/dev/nsm).

Se usa `libnsm.so` (crate `nsm-lib` de github.com/aws/aws-nitro-enclaves-nsm-api,
compilada como cdylib en el Dockerfile) cargada con ctypes:

    int32_t   nsm_lib_init(void);
    void      nsm_lib_exit(int32_t fd);
    ErrorCode nsm_get_attestation_doc(int32_t fd,
                  const uint8_t *user_data, uint32_t user_data_len,
                  const uint8_t *nonce, uint32_t nonce_len,
                  const uint8_t *pub_key, uint32_t pub_key_len,
                  uint8_t *att_doc, uint32_t *att_doc_len);

El documento es un COSE_Sign1 (CBOR) firmado por el NSM, con la cadena de
certificados hasta la raíz de AWS Nitro, los PCR del EIF y los campos
`public_key` / `nonce` que pasamos.

`NSMFalso` (opción --fake-nsm) es solo para pruebas locales: devuelve un
COSE_Sign1 con la misma forma pero SIN firma válida, con module_id
"FAKE-NSM-NO-ES-UN-ENCLAVE" y PCR en cero; ningún verificador lo acepta.
"""

from __future__ import annotations

import ctypes
import os
import struct
import threading
import time

RUTA_LIBNSM = os.environ.get("SIMA_LIBNSM", "/opt/sima/lib/libnsm.so")
MAX_DOCUMENTO = 16 * 1024  # NSM_MAX_ATTESTATION_DOC_SIZE
MAX_NONCE = 512
MAX_LLAVE = 1024
MODULO_FALSO = "FAKE-NSM-NO-ES-UN-ENCLAVE"


class ErrorNSM(Exception):
    pass


class NSM:
    def __init__(self, ruta: str = RUTA_LIBNSM) -> None:
        self._lib = ctypes.CDLL(ruta)
        self._lib.nsm_lib_init.restype = ctypes.c_int32
        self._lib.nsm_lib_init.argtypes = []
        self._lib.nsm_lib_exit.restype = None
        self._lib.nsm_lib_exit.argtypes = [ctypes.c_int32]
        self._lib.nsm_get_attestation_doc.restype = ctypes.c_int
        self._lib.nsm_get_attestation_doc.argtypes = [
            ctypes.c_int32,
            ctypes.c_char_p, ctypes.c_uint32,
            ctypes.c_char_p, ctypes.c_uint32,
            ctypes.c_char_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint8), ctypes.POINTER(ctypes.c_uint32),
        ]
        self._fd = self._lib.nsm_lib_init()
        if self._fd < 0:
            raise ErrorNSM("nsm_lib_init falló (¿existe /dev/nsm?)")
        self._turno = threading.Lock()

    def documento(self, llave_publica: bytes, nonce: bytes | None) -> bytes:
        _validar(llave_publica, nonce)
        salida = (ctypes.c_uint8 * MAX_DOCUMENTO)()
        largo = ctypes.c_uint32(MAX_DOCUMENTO)
        n = nonce or b""
        with self._turno:
            codigo = self._lib.nsm_get_attestation_doc(
                self._fd,
                None, 0,
                n if n else None, len(n),
                llave_publica, len(llave_publica),
                salida, ctypes.byref(largo),
            )
        if codigo != 0:
            raise ErrorNSM(f"nsm_get_attestation_doc devolvió {codigo}")
        return bytes(salida[: largo.value])

    def cerrar(self) -> None:
        if self._fd >= 0:
            self._lib.nsm_lib_exit(self._fd)
            self._fd = -1


class NSMFalso:
    """Solo pruebas locales: forma de COSE_Sign1, firma vacía, marcado como falso."""

    falso = True

    def documento(self, llave_publica: bytes, nonce: bytes | None) -> bytes:
        _validar(llave_publica, nonce)
        carga = {
            "module_id": MODULO_FALSO,
            "digest": "SHA384",
            "timestamp": int(time.time() * 1000),
            "pcrs": {i: bytes(48) for i in range(5)},
            "certificate": b"",
            "cabundle": [],
            "public_key": llave_publica,
            "user_data": None,
            "nonce": nonce,
        }
        protegido = cbor({1: -35})  # alg: ES384, como el NSM real
        return cbor([protegido, {}, cbor(carga), b"FAKE-NSM-SIN-FIRMA"])

    def cerrar(self) -> None:
        pass


def _validar(llave_publica: bytes, nonce: bytes | None) -> None:
    if not llave_publica or len(llave_publica) > MAX_LLAVE:
        raise ErrorNSM("llave pública fuera de rango")
    if nonce is not None and len(nonce) > MAX_NONCE:
        raise ErrorNSM("nonce demasiado largo")


# --------------------------------------------------------------------------- #
# CBOR mínimo (RFC 8949), solo para el documento falso.
# --------------------------------------------------------------------------- #

def _cabecera(mayor: int, n: int) -> bytes:
    if n < 24:
        return bytes([mayor << 5 | n])
    for adicional, formato in ((24, ">B"), (25, ">H"), (26, ">I"), (27, ">Q")):
        if n < 1 << (8 * struct.calcsize(formato)):
            return bytes([mayor << 5 | adicional]) + struct.pack(formato, n)
    raise ValueError("entero demasiado grande")


def cbor(valor) -> bytes:
    if valor is None:
        return b"\xf6"
    if isinstance(valor, bool):
        return b"\xf5" if valor else b"\xf4"
    if isinstance(valor, int):
        return _cabecera(0, valor) if valor >= 0 else _cabecera(1, -1 - valor)
    if isinstance(valor, bytes):
        return _cabecera(2, len(valor)) + valor
    if isinstance(valor, str):
        datos = valor.encode("utf-8")
        return _cabecera(3, len(datos)) + datos
    if isinstance(valor, (list, tuple)):
        return _cabecera(4, len(valor)) + b"".join(cbor(v) for v in valor)
    if isinstance(valor, dict):
        return _cabecera(5, len(valor)) + b"".join(cbor(k) + cbor(v) for k, v in valor.items())
    raise TypeError(f"tipo no soportado en CBOR: {type(valor).__name__}")
