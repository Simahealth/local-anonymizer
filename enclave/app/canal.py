"""Canal cifrado navegador ↔ enclave (ver «Criptografía» en el plan).

* El enclave genera al arrancar un par ECDH P-256 que nunca sale de su memoria;
  la pública (SPKI DER) va dentro del documento de atestación.
* Por sesión, el navegador genera un par efímero P-256 y deriva
  ``key = HKDF-SHA256(ECDH(eph, enclave), salt = UTF-8(sessionId),
  info = "sima-intake-v1", 32 bytes)``.
* Cada ítem va en AES-256-GCM (IV de 12 bytes, etiqueta incluida al final de
  ``ct``, AAD = UTF-8(itemId)). Las respuestas usan la misma llave con un IV nuevo.
* En el cable todo va en base64url sin relleno.

Es exactamente lo que hace WebCrypto: ``deriveBits({name: "ECDH"}, 256)`` da la
coordenada x del secreto compartido, igual que ``exchange(ECDH())``.
"""

from __future__ import annotations

import base64
import os

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

INFO_SESION = b"sima-intake-v1"
LARGO_IV = 12


class ErrorCanal(Exception):
    """Entrada criptográfica inválida (llave, base64, IV o etiqueta GCM)."""


def b64url(datos: bytes) -> str:
    return base64.urlsafe_b64encode(datos).rstrip(b"=").decode("ascii")


def de_b64url(texto: str) -> bytes:
    if not isinstance(texto, str):
        raise ErrorCanal("base64url: se esperaba texto")
    try:
        return base64.urlsafe_b64decode(texto + "=" * (-len(texto) % 4))
    except (ValueError, TypeError) as e:
        raise ErrorCanal("base64url inválido") from e


class LlaveEnclave:
    """Par P-256 del enclave, generado una vez por proceso."""

    def __init__(self) -> None:
        self._privada = ec.generate_private_key(ec.SECP256R1())
        self.spki = self._privada.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )

    def llave_sesion(self, eph_pub_b64: str, session_id: str) -> LlaveSesion:
        try:
            eph = serialization.load_der_public_key(de_b64url(eph_pub_b64))
        except ErrorCanal:
            raise
        except Exception as e:  # noqa: BLE001 -- cualquier DER inválido es el mismo error
            raise ErrorCanal("ephPub no es una llave SPKI válida") from e
        if not isinstance(eph, ec.EllipticCurvePublicKey) or not isinstance(eph.curve, ec.SECP256R1):
            raise ErrorCanal("ephPub debe ser P-256")
        compartido = self._privada.exchange(ec.ECDH(), eph)
        return LlaveSesion(derivar_llave(compartido, session_id))


def derivar_llave(compartido: bytes, session_id: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=session_id.encode("utf-8"), info=INFO_SESION
    ).derive(compartido)


class LlaveSesion:
    def __init__(self, llave: bytes) -> None:
        self._aes = AESGCM(llave)

    def descifrar(self, item_id: str, iv_b64: str, ct_b64: str) -> bytes:
        iv = de_b64url(iv_b64)
        if len(iv) != LARGO_IV:
            raise ErrorCanal("IV de largo inválido")
        try:
            return self._aes.decrypt(iv, de_b64url(ct_b64), item_id.encode("utf-8"))
        except Exception as e:  # noqa: BLE001 -- InvalidTag u otro: no se pudo descifrar
            raise ErrorCanal("no se pudo descifrar") from e

    def cifrar(self, item_id: str, texto_plano: bytes) -> dict:
        iv = os.urandom(LARGO_IV)
        ct = self._aes.encrypt(iv, texto_plano, item_id.encode("utf-8"))
        return {"itemId": item_id, "iv": b64url(iv), "ct": b64url(ct)}
