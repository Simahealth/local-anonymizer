"""Ítems ya descifrados → historias anonimizadas, con el motor de siempre.

Usa el MISMO anonimizador que la app de escritorio y que servicio/
(`anonimizador.lote.Anonimizador`: extracción de PDF, detección por fragmentos
y reemplazo por tramos); aquí no hay reglas propias de detección.

Dos fases, para repartir el trabajo entre procesos a nivel de historia (un
CSV de miles de filas no queda en un solo núcleo):

1. `preparar(item)`: PDF → su texto (una historia); CSV → una historia por
   fila o por grupo. Errores esperados → código corto (`sin_texto`, …).
2. `anonimizar(texto)`: tramos del motor → texto anonimizado + entidades.

Las entidades permiten al navegador restaurar el original: `start`/`end` son
offsets en el TEXTO ANONIMIZADO, en unidades UTF-16 (las de `String.slice` en
JavaScript, como en servicio/ y el visor de escritorio), y reemplazar cada
`[start, end)` por `original`, de atrás hacia adelante, devuelve exactamente
el texto de entrada.

Este módulo corre en los procesos trabajadores; importa el motor (spaCy) de
forma perezosa para que el proceso principal no lo cargue.
"""

from __future__ import annotations

import base64
import binascii
import csv
import io
import os
import tempfile
from pathlib import Path

# Mismos límites por documento que servicio/ (variables de entorno iguales).
MB = 1024 * 1024
MAX_BYTES_ITEM = int(os.environ.get("ANONIMIZADOR_MAX_MB", "30")) * MB
MAX_PAGINAS = int(os.environ.get("ANONIMIZADOR_MAX_PAGINAS", "300"))
MAX_CARACTERES = int(os.environ.get("ANONIMIZADOR_MAX_CARACTERES", "400000"))
MAX_FILAS_CSV = int(os.environ.get("ENCLAVE_MAX_FILAS_CSV", "200000"))
TAMANO_FRAGMENTO = int(os.environ.get("ANONIMIZADOR_FRAGMENTO", "20000"))
RECARGAR_CADA = int(os.environ.get("ANONIMIZADOR_RECARGAR_CADA", "300"))
SEPARADOR_CLAVE = " | "


class ErrorItem(Exception):
    """Error esperado de un ítem; `codigo` es lo único que sale (y se registra)."""

    def __init__(self, codigo: str) -> None:
        super().__init__(codigo)
        self.codigo = codigo


# --------------------------------------------------------------------------- #
# Motor: uno por proceso
# --------------------------------------------------------------------------- #

_motor = None
_usos = 0


def motor():
    """El Anonimizador de este proceso (se carga una vez: ~0,5 GB, unos segundos)."""
    global _motor
    if _motor is None:
        import anonimizador  # noqa: F401 -- fija tldextract sin red antes que nada
        from anonimizador.lote import Anonimizador

        _motor = Anonimizador()
    return _motor


def usar_motor(anonimizador) -> None:
    """Inyecta un motor ya cargado (pruebas, o modo sin procesos trabajadores)."""
    global _motor
    _motor = anonimizador


def calentar() -> bool:
    """Carga el modelo y hace una detección corta (para que el primer lote no espere)."""
    motor().detectar_tramos("Paciente de prueba, control en 30 días.", TAMANO_FRAGMENTO)
    return True


# --------------------------------------------------------------------------- #
# Fase 1: preparar
# --------------------------------------------------------------------------- #

def preparar(item: dict) -> list[dict]:
    """Historias (sin anonimizar) de un ítem: [{localId, originalName, rowKey?, text}]."""
    nombre = item.get("name")
    if not isinstance(nombre, str):
        nombre = ""
    datos = _datos(item.get("data_b64"))
    tipo = item.get("kind")
    if tipo == "pdf":
        return [{"localId": "1", "originalName": nombre, "text": _texto_pdf(datos)}]
    if tipo == "csv":
        return _historias_csv(nombre, datos, item.get("csv"))
    raise ErrorItem("tipo_no_soportado")


def _datos(data_b64) -> bytes:
    if not isinstance(data_b64, str) or not data_b64:
        raise ErrorItem("sin_datos")
    if len(data_b64) > MAX_BYTES_ITEM * 4 // 3 + 4:
        raise ErrorItem("demasiado_grande")
    try:
        # Acepta base64 estándar o base64url, con o sin relleno.
        limpio = data_b64.strip().replace("-", "+").replace("_", "/")
        datos = base64.b64decode(limpio + "=" * (-len(limpio) % 4), validate=True)
    except (binascii.Error, ValueError):
        raise ErrorItem("datos_invalidos") from None
    if not datos:
        raise ErrorItem("sin_datos")
    return datos


def _texto_pdf(datos: bytes) -> str:
    from anonimizador.extractor import SALTO_PAGINA, PDFProtegido
    from anonimizador.lote import ErrorDocumento

    if not datos.lstrip()[:5] == b"%PDF-":
        raise ErrorItem("pdf_invalido")
    # El extractor del motor trabaja con rutas: temporal en la memoria del
    # enclave (no hay disco), borrado al salir del bloque.
    with tempfile.TemporaryDirectory(prefix="item-") as tmp:
        ruta = Path(tmp) / "entrada.pdf"
        ruta.write_bytes(datos)
        try:
            texto = motor().extraer(ruta)
        except ErrorDocumento as e:
            if isinstance(e.__cause__, PDFProtegido):
                raise ErrorItem("pdf_protegido") from None
            if e.__cause__ is not None:
                raise ErrorItem("pdf_invalido") from None
            raise ErrorItem("sin_texto") from None
    if texto.count(SALTO_PAGINA) + 1 > MAX_PAGINAS or len(texto) > MAX_CARACTERES:
        raise ErrorItem("demasiado_grande")
    return texto


def _decodificar_csv(datos: bytes) -> str:
    for codificacion in ("utf-8-sig", "cp1252"):
        try:
            return datos.decode(codificacion)
        except UnicodeDecodeError:
            continue
    return datos.decode("latin-1")


def _lista_columnas(valor) -> list[str]:
    if valor is None:
        return []
    if isinstance(valor, str):
        return [valor]
    if isinstance(valor, list) and all(isinstance(v, str) for v in valor):
        return valor
    raise ErrorItem("csv_config_invalida")


def _historias_csv(nombre: str, datos: bytes, config) -> list[dict]:
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ErrorItem("csv_config_invalida")
    texto = _decodificar_csv(datos)
    try:
        dialecto = csv.Sniffer().sniff(texto[:64 * 1024], delimiters=",;\t|")
    except csv.Error:
        dialecto = csv.excel
    try:
        filas = list(csv.reader(io.StringIO(texto, newline=""), dialecto))
    except csv.Error:
        raise ErrorItem("csv_invalido") from None
    filas = [f for f in filas if any(c.strip() for c in f)]
    if not filas:
        raise ErrorItem("sin_texto")
    encabezado = [c.strip() for c in filas[0]]
    filas = filas[1:]
    if len(filas) > MAX_FILAS_CSV:
        raise ErrorItem("demasiado_grande")

    def indice(columna: str) -> int:
        if columna in encabezado:
            return encabezado.index(columna)
        clave = columna.strip().casefold()
        for i, c in enumerate(encabezado):
            if c.casefold() == clave:
                return i
        raise ErrorItem("columna_desconocida")

    ids = [indice(c) for c in _lista_columnas(config.get("idColumns"))]
    agrupar = [indice(c) for c in _lista_columnas(config.get("groupBy"))]
    textos = [indice(c) for c in _lista_columnas(config.get("textColumns"))]
    if not textos:
        # Sin columnas de texto elegidas: todas menos las de identificación.
        textos = [i for i in range(len(encabezado)) if i not in ids]
    # Las columnas identificadoras nunca entran al texto.
    textos = [i for i in textos if i not in ids]

    def celda(fila: list[str], i: int) -> str:
        return fila[i].strip() if i < len(fila) else ""

    grupos: dict[tuple, list[int]] = {}
    for n, fila in enumerate(filas):
        clave = tuple(celda(fila, i) for i in agrupar) if agrupar else (n,)
        grupos.setdefault(clave, []).append(n)

    historias = []
    for clave, numeros in grupos.items():
        bloques = []
        for n in numeros:
            lineas = [f"{encabezado[i]}: {celda(filas[n], i)}" for i in textos if celda(filas[n], i)]
            if lineas:
                bloques.append("\n".join(lineas))
        if not bloques:
            continue
        texto_historia = "\n\n".join(bloques)
        if len(texto_historia) > MAX_CARACTERES:
            raise ErrorItem("demasiado_grande")
        historia = {
            "localId": str(len(historias) + 1),
            "originalName": (
                f"{nombre} · {SEPARADOR_CLAVE.join(clave)}" if agrupar
                else f"{nombre} · fila {numeros[0] + 2}"  # +1 encabezado, +1 base 1
            ),
            "text": texto_historia,
        }
        if ids:
            # Valores distintos de las columnas id en el grupo, en orden de aparición.
            valores: list[str] = []
            for n in numeros:
                v = SEPARADOR_CLAVE.join(celda(filas[n], i) for i in ids)
                if v.strip(" |") and v not in valores:
                    valores.append(v)
            historia["rowKey"] = " / ".join(valores)
        historias.append(historia)
    if not historias:
        raise ErrorItem("sin_texto")
    return historias


# --------------------------------------------------------------------------- #
# Fase 2: anonimizar
# --------------------------------------------------------------------------- #

def anonimizar(texto: str) -> tuple[str, list[dict]]:
    """(texto anonimizado, entidades) con los tramos del motor."""
    global _usos
    from anonimizador.detector import ETIQUETAS_PII
    from anonimizador.reemplazador import aplicar

    m = motor()
    _usos += 1
    if _usos % RECARGAR_CADA == 0:
        m.recargar()  # libera el vocabulario que spaCy acumula (ver memoria.py)
    tramos = m.detectar_tramos(texto, TAMANO_FRAGMENTO)

    partes: list[str] = []
    entidades: list[dict] = []
    cursor = pos = 0  # cursor: code points en el original; pos: UTF-16 en la salida
    for t in sorted(tramos):
        previo = texto[cursor:t.inicio]
        etiqueta = ETIQUETAS_PII[t.categoria]
        partes += [previo, etiqueta]
        pos += _largo_utf16(previo)
        entidades.append({
            "start": pos,
            "end": pos + len(etiqueta),
            "type": t.categoria,
            "original": texto[t.inicio:t.fin],
            "placeholder": etiqueta,
        })
        pos += len(etiqueta)
        cursor = t.fin
    partes.append(texto[cursor:])
    anonimizado = "".join(partes)
    assert anonimizado == aplicar(texto, tramos)
    return anonimizado, entidades


def _largo_utf16(texto: str) -> int:
    return len(texto) + sum(1 for c in texto if ord(c) > 0xFFFF)


def restaurar(anonimizado: str, entidades: list[dict]) -> str:
    """Referencia (Python) de lo que hace el navegador; offsets UTF-16."""
    unidades = anonimizado.encode("utf-16-le")
    for e in sorted(entidades, key=lambda e: e["start"], reverse=True):
        unidades = unidades[: 2 * e["start"]] + e["original"].encode("utf-16-le") + unidades[2 * e["end"]:]
    return unidades.decode("utf-16-le")
