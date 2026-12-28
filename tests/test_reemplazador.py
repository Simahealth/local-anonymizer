import random
import re
import sys

from anonimizador.lote import Anonimizador
from anonimizador.paralelo import DetectorParalelo
from anonimizador.reemplazador import (
    _PREFIJOS_DOCUMENTO,
    Reemplazador,
    Tramo,
    _clave,
    _patron_literal,
)

r = Reemplazador()


def vacio(**cats):
    base = {c: set() for c in (
        "nombres", "documentos", "telefonos", "fechas_nacimiento", "direcciones", "emails",
        "fechas", "edades", "ubicaciones", "seguros", "numeros_registro")}
    base.update({k: set(v) for k, v in cats.items()})
    return base


def test_no_reemplaza_dentro_de_otra_palabra():
    texto = "Reside en Cali. Calidad de vida buena."
    assert r.reemplazar(texto, vacio(ubicaciones={"Cali"})) == "Reside en [UBICACION]. Calidad de vida buena."


def test_numero_no_se_reemplaza_dentro_de_otro():
    assert r.reemplazar("Edad 21 años, año 2021", vacio(edades={"21 años"})) == "Edad [EDAD], año 2021"


def test_numero_corto_suelto_no_se_propaga():
    # Un "3" solo no se busca en todo el texto: destruiría dosis y días.
    texto = "3 ml cada 3 horas"
    assert r.reemplazar(texto, vacio(edades={"3"})) == texto


def test_ignora_mayusculas():
    texto = "Vive en Bogotá. Remitido a BOGOTÁ."
    assert r.reemplazar(texto, vacio(ubicaciones={"Bogotá"})) == "Vive en [UBICACION]. Remitido a [UBICACION]."


def test_solape_parcial_entre_categorias_no_deja_restos():
    # spaCy marcó un tramo que corta la dirección a la mitad.
    texto = "Procedencia: Cundinamarca\nDirección: Cra 45C N° 20-98 piso 4, barrio"
    pii = vacio(
        ubicaciones={"Cundinamarca\nDirección: Cra 45C N"},
        direcciones={"Cra 45C N° 20-98 piso 4"},
    )
    salida = r.reemplazar(texto, pii)
    assert "20-98" not in salida and "piso 4" not in salida


def test_valor_largo_no_queda_partido_por_uno_corto():
    texto = "Atendido por DR OSCAR CORTÉS JURADO hoy."
    pii = vacio(nombres={"OSCAR CORTÉS"}, ubicaciones={"DR OSCAR CORTÉS JURADO"})
    assert "JURADO" not in r.reemplazar(texto, pii)


def test_documento_con_prefijo():
    assert r.reemplazar("CC: 1067618172 vigente", vacio(documentos={"1067618172"})) == "[DOCUMENTO] vigente"


def test_propaga_apellidos_con_mayuscula_inicial():
    texto = "Paciente: Laura Gómez Ríos. Control: la paciente Gómez mejora. Intestino grueso normal."
    salida = r.reemplazar(texto, vacio(nombres={"Laura Gómez Ríos", "Ana Grueso"}))
    assert "Gómez" not in salida
    assert "Intestino grueso" in salida  # minúscula: palabra común, no se toca


def test_colapsa_etiquetas_contiguas():
    assert r.reemplazar("Dr Juan Pérez", vacio(nombres={"Juan", "Pérez"})) == "Dr [NOMBRE]"


def _referencia(texto, pii):
    """La búsqueda directa (un recorrido del texto por valor), como oráculo."""
    tramos = []
    for categoria, valores in pii.items():
        for valor in valores:
            if not valor.strip() or re.fullmatch(r"\d{1,3}", valor.strip()):
                continue
            patrones = [_patron_literal(valor)]
            if categoria == "documentos":
                patrones.append(_PREFIJOS_DOCUMENTO + re.escape(valor))
            for patron in patrones:
                tramos += [Tramo(m.start(), m.end(), categoria)
                           for m in re.finditer(patron, texto, flags=re.IGNORECASE)]
    return sorted(tramos)


def test_busqueda_indexada_igual_a_la_directa():
    piezas = ["Ana", "ANA", "ana", "Anabel", "Pérez", "PÉREZ", "de", "la", "Cra", "45C", "N°", "20-98", "(Cali)",
              "Cali", "CC:", "12345678", "a.b@x.co", "İris", "iris", "IRIS", "ſol", "Sol", "Μµ", "3", "21", "_x",
              "Ana-Ana", "-", ".", ",", "°", "\n", "\f", " ", " ", " "]
    azar = random.Random(7)
    for _ in range(400):
        texto = "".join(azar.choice(piezas) + azar.choice(["", " ", " ", "\n"]) for _ in range(60))
        pii = vacio()
        for categoria in ("nombres", "documentos", "direcciones"):
            for _ in range(6):
                i = azar.randrange(len(texto))
                pii[categoria].add(texto[i:i + azar.randrange(1, 14)])
        assert sorted(r._apariciones(texto, pii)) == _referencia(texto, pii), (texto, pii)


def test_llave_cubre_las_equivalencias_sin_distinguir_mayusculas():
    from re._casefix import _EXTRA_CASES

    for n in range(sys.maxunicode + 1):
        c = chr(n)
        otros = {c.lower(), c.upper(), *(chr(x) for x in _EXTRA_CASES.get(ord(c.lower()[0]), ()))}
        for d in otros - {c}:
            if len(d) == 1 and c != "\u0345" != d and re.fullmatch(re.escape(c), d, re.IGNORECASE):
                assert _clave(c) == _clave(d), (hex(n), hex(ord(d)))


def test_deteccion_en_paralelo_da_lo_mismo():
    anonimizador = Anonimizador()
    texto = "".join(f"Paciente: Laura Gómez Ríos, CC 1067618{i:03d}, reside en Cali.\n" for i in range(120))
    paralelo = DetectorParalelo(2)
    try:
        assert anonimizador.detectar_tramos(texto, 500, paralelo) == anonimizador.detectar_tramos(texto, 500)
    finally:
        paralelo.cerrar()
