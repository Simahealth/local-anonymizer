"""Enclave (enclave/app) y proxy de la instancia padre (enclave/host), en local:
sin vsock ni NSM (TCP + --fake-nsm). Todos los datos son inventados.

El «navegador» de referencia usa `cryptography` con las mismas primitivas que
WebCrypto: ECDH P-256 → HKDF-SHA256(salt = sessionId, info = "sima-intake-v1")
→ AES-256-GCM (IV 12, AAD = itemId), todo en base64url sin relleno.
"""

import base64
import importlib.util
import io
import json
import os
import socket
import struct
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from enclave.app import marco, procesar
from enclave.app.nsm import MODULO_FALSO, NSMFalso
from enclave.app.servidor import Enclave, Motor, escuchar, socket_tcp

RAIZ = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------- #
# Navegador de referencia
# --------------------------------------------------------------------------- #

def b64u(d: bytes) -> str:
    return base64.urlsafe_b64encode(d).rstrip(b"=").decode()


def de_b64u(t: str) -> bytes:
    return base64.urlsafe_b64decode(t + "=" * (-len(t) % 4))


class Navegador:
    def __init__(self, spki_enclave: bytes, session_id: str = "ses-0001"):
        self.session_id = session_id
        eph = ec.generate_private_key(ec.SECP256R1())
        self.eph_pub = b64u(eph.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))
        enclave_pub = serialization.load_der_public_key(spki_enclave)
        compartido = eph.exchange(ec.ECDH(), enclave_pub)
        llave = HKDF(hashes.SHA256(), 32, session_id.encode(), b"sima-intake-v1").derive(compartido)
        self.aes = AESGCM(llave)

    def sellar(self, item: dict) -> dict:
        iv = os.urandom(12)
        ct = self.aes.encrypt(iv, json.dumps(item).encode(), item["itemId"].encode())
        return {"itemId": item["itemId"], "iv": b64u(iv), "ct": b64u(ct)}

    def abrir(self, respuesta: dict) -> dict:
        assert len(de_b64u(respuesta["iv"])) == 12
        plano = self.aes.decrypt(de_b64u(respuesta["iv"]), de_b64u(respuesta["ct"]), respuesta["itemId"].encode())
        return json.loads(plano)

    def peticion(self, items: list[dict]) -> dict:
        return {"op": "process", "sessionId": self.session_id, "ephPub": self.eph_pub,
                "items": [self.sellar(i) for i in items]}


def restaurar_js(anonimizado: str, entidades: list[dict]) -> str:
    """Lo que hará el navegador: offsets UTF-16, de atrás hacia adelante."""
    u = anonimizado.encode("utf-16-le")
    for e in sorted(entidades, key=lambda e: e["start"], reverse=True):
        assert u[2 * e["start"]:2 * e["end"]].decode("utf-16-le") == e["placeholder"]
        u = u[:2 * e["start"]] + e["original"].encode("utf-16-le") + u[2 * e["end"]:]
    return u.decode("utf-16-le")


# --------------------------------------------------------------------------- #
# Datos sintéticos
# --------------------------------------------------------------------------- #

def pdf(paginas: list[list[str]]) -> bytes:
    salida = io.BytesIO()
    c = canvas.Canvas(salida, pagesize=letter)
    for lineas in paginas:
        y = 720
        for linea in lineas:
            c.drawString(60, y, linea)
            y -= 18
        c.showPage()
    c.save()
    return salida.getvalue()


PDF_HC = pdf([
    ["HISTORIA CLINICA", "Paciente: Mariana Quintero Salcedo", "Cedula: CC 1023456789",
     "Telefono: 3105557788", "Correo: mariana.quintero@ejemplo.com"],
    ["Evolucion: la paciente Quintero refiere mejoria.", "Plan: control en 30 dias."],
])
PDF_VACIO = pdf([[]])

CSV_HC = (
    "documento;paciente;fecha;nota;diagnostico\n"
    "1023456789;Mariana Quintero Salcedo;2024-01-10;La paciente Mariana Quintero refiere dolor. Tel 3105557788;Hipofosfatasia\n"
    "1023456789;Mariana Quintero Salcedo;2024-02-11;Control: Quintero mejora;Hipofosfatasia\n"
    "79888777;Jorge Iván Peña;2024-03-01;Paciente Jorge Iván Peña con fiebre;Dengue\n"
).encode("utf-8")


def item_pdf(item_id: str, datos: bytes = PDF_HC, nombre: str = "hc-001.pdf") -> dict:
    return {"itemId": item_id, "name": nombre, "kind": "pdf", "data_b64": base64.b64encode(datos).decode()}


def item_csv(item_id: str, config: dict) -> dict:
    return {"itemId": item_id, "name": "base.csv", "kind": "csv",
            "data_b64": base64.b64encode(CSV_HC).decode(), "csv": config}


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #

@pytest.fixture(scope="module")
def enclave(anonimizador):
    procesar.usar_motor(anonimizador)
    return Enclave(NSMFalso(), Motor(0))


@pytest.fixture(scope="module")
def servidor_tcp(enclave):
    s = socket_tcp("127.0.0.1:0")
    threading.Thread(target=escuchar, args=(enclave, s), daemon=True).start()
    yield s.getsockname()
    s.close()


def enviar(direccion, mensaje: dict) -> dict:
    with socket.create_connection(direccion, timeout=60) as c:
        marco.escribir(c, mensaje)
        return marco.leer(c)


# --------------------------------------------------------------------------- #
# Criptografía
# --------------------------------------------------------------------------- #

def test_canal_ida_y_vuelta(enclave):
    nav = Navegador(enclave.llave.spki, "sesión-ñ-1")  # salt UTF-8 con no-ASCII
    sellado = nav.sellar({"itemId": "it-1", "x": "hola"})
    sesion = enclave.llave.llave_sesion(nav.eph_pub, "sesión-ñ-1")
    assert json.loads(sesion.descifrar("it-1", sellado["iv"], sellado["ct"])) == {"itemId": "it-1", "x": "hola"}
    respuesta = sesion.cifrar("it-1", b'{"itemId":"it-1","ok":true}')
    assert nav.abrir(respuesta) == {"itemId": "it-1", "ok": True}
    # Otro itemId como AAD, otra sesión u otro IV: no descifra.
    from enclave.app.canal import ErrorCanal
    with pytest.raises(ErrorCanal):
        sesion.descifrar("it-2", sellado["iv"], sellado["ct"])
    with pytest.raises(ErrorCanal):
        enclave.llave.llave_sesion(nav.eph_pub, "otra").descifrar("it-1", sellado["iv"], sellado["ct"])
    with pytest.raises(ErrorCanal):
        sesion.descifrar("it-1", b64u(b"\0" * 12), sellado["ct"])


def test_llave_spki_p256(enclave):
    pub = serialization.load_der_public_key(enclave.llave.spki)
    assert isinstance(pub.curve, ec.SECP256R1)


def test_eph_pub_invalida(enclave):
    r = enclave.atender({"op": "process", "sessionId": "s", "ephPub": b64u(b"basura"),
                         "items": [{"itemId": "a", "iv": "", "ct": ""}]})
    assert r == {"ok": False, "error": "ephPub_invalida"}
    otra_curva = ec.generate_private_key(ec.SECP384R1()).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    r = enclave.atender({"op": "process", "sessionId": "s", "ephPub": b64u(otra_curva),
                         "items": [{"itemId": "a", "iv": "", "ct": ""}]})
    assert r["error"] == "ephPub_invalida"
    assert enclave.atender({"op": "process", "sessionId": "", "ephPub": "x", "items": []})["ok"] is False


# --------------------------------------------------------------------------- #
# Procesamiento con el motor
# --------------------------------------------------------------------------- #

def test_pdf_anonimizado_y_restaurable(enclave, anonimizador):
    nav = Navegador(enclave.llave.spki)
    r = enclave.atender(nav.peticion([item_pdf("pdf-1")]))
    assert r["ok"] is True and [i["itemId"] for i in r["items"]] == ["pdf-1"]
    plano = nav.abrir(r["items"][0])
    assert plano["ok"] is True and plano["itemId"] == "pdf-1" and "error" not in plano
    [h] = plano["histories"]
    assert h["localId"] == "1" and h["originalName"] == "hc-001.pdf" and "rowKey" not in h
    anon = h["anonymizedText"]
    for dato in ("Mariana", "Quintero", "1023456789", "3105557788", "mariana.quintero"):
        assert dato not in anon
    assert "[NOMBRE]" in anon and "[DOCUMENTO]" in anon
    tipos = {e["type"] for e in h["entities"]}
    assert {"nombres", "documentos", "telefonos"} <= tipos
    # Restaurar con las entidades da EXACTAMENTE el texto que extrae el motor.
    texto = procesar.preparar(item_pdf("x"))[0]["text"]
    assert restaurar_js(anon, h["entities"]) == texto
    # El mismo resultado que el motor de escritorio sobre el mismo texto.
    assert anon == anonimizador.anonimizar_texto(texto)[0]


def test_csv_agrupado_por_paciente(enclave):
    nav = Navegador(enclave.llave.spki)
    config = {"idColumns": ["documento"], "textColumns": ["paciente", "fecha", "nota", "diagnostico"],
              "groupBy": "documento"}
    plano = nav.abrir(enclave.atender(nav.peticion([item_csv("csv-1", config)]))["items"][0])
    assert plano["ok"] is True
    h1, h2 = plano["histories"]
    assert (h1["localId"], h2["localId"]) == ("1", "2")
    assert h1["rowKey"] == "1023456789" and h2["rowKey"] == "79888777"
    # La columna id no entra al texto; los encabezados sí; las filas del grupo se concatenan.
    assert "documento:" not in h1["anonymizedText"] and "1023456789" not in h1["anonymizedText"]
    assert h1["anonymizedText"].count("nota:") == 2 and "diagnostico: " in h1["anonymizedText"]
    for h in (h1, h2):
        for dato in ("Mariana", "Quintero", "3105557788", "Jorge", "Peña"):
            assert dato not in h["anonymizedText"]
        original = restaurar_js(h["anonymizedText"], h["entities"])
        assert original.startswith("paciente: ")
    assert "Mariana Quintero Salcedo" in restaurar_js(h1["anonymizedText"], h1["entities"])
    assert "Tel 3105557788" in restaurar_js(h1["anonymizedText"], h1["entities"])


def test_csv_una_historia_por_fila_y_sin_columnas_de_texto(enclave):
    nav = Navegador(enclave.llave.spki)
    plano = nav.abrir(enclave.atender(nav.peticion([
        item_csv("csv-2", {"idColumns": ["documento", "paciente"], "textColumns": []}),
    ]))["items"][0])
    assert plano["ok"] is True and len(plano["histories"]) == 3
    h = plano["histories"][0]
    assert h["rowKey"] == "1023456789 | Mariana Quintero Salcedo"
    assert h["originalName"] == "base.csv · fila 2"
    assert "paciente:" not in h["anonymizedText"] and "nota:" in h["anonymizedText"]


def test_errores_por_item_no_tumban_el_lote(enclave):
    nav = Navegador(enclave.llave.spki)
    peticion = nav.peticion([
        item_pdf("vacio", PDF_VACIO),
        item_pdf("no-pdf", b"hola, no soy un pdf"),
        item_csv("col", {"idColumns": ["no_existe"], "textColumns": ["nota"]}),
        item_pdf("bueno"),
        {"itemId": "tipo", "name": "x.docx", "kind": "docx", "data_b64": "AAAA"},
    ])
    peticion["items"].append({"itemId": "manipulado", **{k: v for k, v in peticion["items"][3].items() if k != "itemId"}})
    r = enclave.atender(peticion)
    assert [i["itemId"] for i in r["items"]] == ["vacio", "no-pdf", "col", "bueno", "tipo", "manipulado"]
    planos = {i["itemId"]: nav.abrir(i) for i in r["items"]}
    assert planos["vacio"] == {"itemId": "vacio", "ok": False, "error": "sin_texto", "histories": []}
    assert planos["no-pdf"]["error"] == "pdf_invalido"
    assert planos["col"]["error"] == "columna_desconocida"
    assert planos["tipo"]["error"] == "tipo_no_soportado"
    assert planos["manipulado"]["error"] == "descifrado"  # AAD = itemId: no se puede mover un ítem
    assert planos["bueno"]["ok"] is True and len(planos["bueno"]["histories"]) == 1


def test_entidades_con_offsets_utf16():
    """Un emoji antes de los datos: offsets en unidades UTF-16 (JavaScript)."""
    texto = "Nota 😀 del 12/03/2024: paciente Mariana Quintero Salcedo, CC 1023456789 🩺 control."
    anon, entidades = procesar.anonimizar(texto)
    assert entidades and all(anon.encode("utf-16-le")[2 * e["start"]:2 * e["end"]].decode("utf-16-le")
                             == e["placeholder"] for e in entidades)
    assert restaurar_js(anon, entidades) == texto
    assert procesar.restaurar(anon, entidades) == texto


# --------------------------------------------------------------------------- #
# Protocolo vsock (sobre TCP) y atestación falsa
# --------------------------------------------------------------------------- #

def _cbor(datos: bytes, i: int = 0):
    """Decodificador CBOR mínimo para el documento de prueba."""
    b = datos[i]
    mayor, info = b >> 5, b & 31
    i += 1
    if mayor == 7:
        return {20: False, 21: True, 22: None}[info], i
    if info < 24:
        n = info
    else:
        tam = {24: 1, 25: 2, 26: 4, 27: 8}[info]
        n = int.from_bytes(datos[i:i + tam], "big")
        i += tam
    if mayor == 0:
        return n, i
    if mayor == 1:
        return -1 - n, i
    if mayor in (2, 3):
        v = datos[i:i + n]
        return (v if mayor == 2 else v.decode()), i + n
    if mayor == 4:
        lista = []
        for _ in range(n):
            v, i = _cbor(datos, i)
            lista.append(v)
        return lista, i
    if mayor == 5:
        mapa = {}
        for _ in range(n):
            k, i = _cbor(datos, i)
            mapa[k], i = _cbor(datos, i)
        return mapa, i
    raise ValueError(mayor)


def test_marco_health_y_atestacion_falsa(servidor_tcp, enclave):
    r = enviar(servidor_tcp, {"op": "health"})
    assert r["ok"] is True and r["ready"] is True and r["engine"].startswith("sima-enclave/1")

    nonce = os.urandom(32)
    r = enviar(servidor_tcp, {"op": "attestation", "nonce": b64u(nonce)})
    assert r["ok"] is True
    cose, _ = _cbor(de_b64u(r["document"]))
    assert len(cose) == 4
    protegido, _ = _cbor(cose[0])
    assert protegido == {1: -35}
    carga, _ = _cbor(cose[2])
    assert carga["module_id"] == MODULO_FALSO
    assert carga["public_key"] == enclave.llave.spki
    assert carga["nonce"] == nonce
    assert carga["pcrs"][0] == bytes(48)

    assert enviar(servidor_tcp, {"op": "nada"}) == {"ok": False, "error": "op_desconocida"}


def test_marco_process_y_marcos_invalidos(servidor_tcp, enclave):
    nav = Navegador(enclave.llave.spki)
    r = enviar(servidor_tcp, nav.peticion([item_pdf("pdf-1")]))
    assert nav.abrir(r["items"][0])["ok"] is True

    # Largo 0, JSON roto y conexión cortada: respuesta de error, el servidor sigue vivo.
    with socket.create_connection(servidor_tcp, timeout=10) as c:
        c.sendall(struct.pack(">I", 0))
        assert marco.leer(c) == {"ok": False, "error": "marco_invalido"}
    with socket.create_connection(servidor_tcp, timeout=10) as c:
        marco.escribir_crudo(c, b"{no json")
        assert marco.leer(c)["error"] == "marco_invalido"
    with socket.create_connection(servidor_tcp, timeout=10) as c:
        c.sendall(struct.pack(">I", 100) + b"{")
    assert enviar(servidor_tcp, {"op": "health"})["ok"] is True


# --------------------------------------------------------------------------- #
# Proxy de la instancia padre
# --------------------------------------------------------------------------- #

def _proxy():
    spec = importlib.util.spec_from_file_location("sima_proxy", RAIZ / "enclave" / "host" / "proxy.py")
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


@pytest.fixture
def proxy(servidor_tcp, monkeypatch, tmp_path):
    modulo = _proxy()
    pcrs = tmp_path / "pcrs.json"
    pcrs.write_text(json.dumps({"PCR0": "ab" * 48}))
    monkeypatch.setattr(modulo, "PCRS_FILE", str(pcrs))
    monkeypatch.setenv("ENCLAVE_TCP", f"{servidor_tcp[0]}:{servidor_tcp[1]}")
    apagados = []
    inactividad = modulo.Inactividad(15, apagar=lambda: apagados.append(1), uptime=lambda: 3600)
    http = modulo.crear_servidor("127.0.0.1", 0, inactividad)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    yield modulo, f"http://127.0.0.1:{http.server_address[1]}", inactividad
    http.shutdown()


def _http(url: str, cuerpo: bytes | None = None):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=cuerpo), timeout=60) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_proxy_health_atestacion_y_process(proxy, enclave):
    _, base, inactividad = proxy
    antes = inactividad.ultima
    estado, cuerpo = _http(base + "/health")
    assert estado == 200 and json.loads(cuerpo) == {"ready": True, "enclave": "running", "pcr0": "ab" * 48}
    assert inactividad.ultima == antes  # /health no cuenta como actividad

    estado, cuerpo = _http(base + "/attestation?nonce=" + b64u(b"n0nce"))
    assert estado == 200 and json.loads(cuerpo)["ok"] is True
    assert inactividad.ultima > antes

    nav = Navegador(enclave.llave.spki)
    peticion = nav.peticion([item_pdf("pdf-1")])
    # Tal como lo manda el backend: con o sin "op".
    for cuerpo_http in (peticion, {k: v for k, v in peticion.items() if k != "op"}):
        estado, cuerpo = _http(base + "/process", json.dumps(cuerpo_http).encode())
        assert estado == 200
        assert nav.abrir(json.loads(cuerpo)["items"][0])["ok"] is True

    estado, _ = _http(base + "/process", json.dumps({"op": "attestation"}).encode())
    assert estado == 400
    assert _http(base + "/otra")[0] == 404


def test_proxy_sin_enclave(proxy, monkeypatch):
    modulo, base, _ = proxy
    monkeypatch.delenv("ENCLAVE_TCP")
    monkeypatch.setattr(modulo, "NITRO_CLI", "/no/existe/nitro-cli")
    estado, cuerpo = _http(base + "/health")
    assert json.loads(cuerpo) == {"ready": False, "enclave": "absent", "pcr0": None}
    estado, cuerpo = _http(base + "/process", b'{"sessionId":"s"}')
    assert estado == 503 and json.loads(cuerpo)["error"] == "enclave_ausente"


def test_proxy_describe_enclaves(monkeypatch, tmp_path):
    modulo = _proxy()
    falso = tmp_path / "nitro-cli"
    falso.write_text("#!/bin/sh\ncat <<'EOF'\n" + json.dumps([{
        "EnclaveName": "sima-enclave", "EnclaveCID": 16, "State": "RUNNING",
        "Measurements": {"HashAlgorithm": "Sha384 { ... }", "PCR0": "cd" * 48},
    }]) + "\nEOF\n")
    falso.chmod(0o755)
    monkeypatch.setattr(modulo, "NITRO_CLI", str(falso))
    assert modulo.describir_enclave() == (16, "cd" * 48)


def test_proxy_op_process():
    modulo = _proxy()
    assert json.loads(modulo._con_op_process(b' {"sessionId":"s","items":[]}')) == \
        {"op": "process", "sessionId": "s", "items": []}
    assert modulo._con_op_process(b'{"op":"process","x":1}') == b'{"op":"process","x":1}'
    assert modulo._con_op_process(b'{"op":"health"}') is None
    assert json.loads(modulo._con_op_process(b"{}")) == {"op": "process"}


def test_autoapagado_por_inactividad():
    modulo = _proxy()
    apagados, uptime = [], [120.0]
    i = modulo.Inactividad(15, apagar=lambda: apagados.append(1), uptime=lambda: uptime[0])
    t0 = i.ultima
    assert not i.revisar(t0 + 14 * 60)
    assert not i.revisar(t0 + 16 * 60) and not apagados  # sistema con menos de 10 min encendido
    uptime[0] = 3600
    i.empieza()  # una petición larga en curso no se interrumpe
    assert not i.revisar(i.ultima + 60 * 60)
    i.termina()
    assert not i.revisar(i.ultima + 5 * 60)
    assert i.revisar(i.ultima + 15 * 60) and apagados == [1]
    assert not i.revisar(i.ultima + 30 * 60) and apagados == [1]  # una sola vez
    assert not modulo.Inactividad(0, apagar=lambda: apagados.append(2), uptime=lambda: 1e9).revisar(1e12)


# --------------------------------------------------------------------------- #
# Paralelismo real (procesos trabajadores, como en el enclave)
# --------------------------------------------------------------------------- #

def test_motor_con_procesos_trabajadores():
    motor = Motor(1)
    motor.iniciar()
    assert motor.listo.wait(180)
    enclave = Enclave(NSMFalso(), motor)
    nav = Navegador(enclave.llave.spki)
    r = enclave.atender(nav.peticion([item_pdf("a"), item_pdf("b", PDF_VACIO)]))
    a, b = (nav.abrir(i) for i in r["items"])
    assert a["ok"] is True and "Mariana" not in a["histories"][0]["anonymizedText"]
    assert b["error"] == "sin_texto"
    motor.cerrar()


def test_sin_red(monkeypatch):
    """El enclave no tiene red: el motor (incluido tldextract para correos) no la usa."""
    def bloqueado(*_a, **_k):
        raise AssertionError("intento de conexión de red")

    monkeypatch.setattr(socket.socket, "connect", bloqueado)
    monkeypatch.setattr(socket, "getaddrinfo", bloqueado)
    anon, entidades = procesar.anonimizar("Contacto: juana.perez@ejemplo.com.co, tel 3105557788.")
    assert "juana.perez" not in anon and any(e["type"] == "emails" for e in entidades)
