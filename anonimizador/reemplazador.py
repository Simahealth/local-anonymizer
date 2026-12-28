import re
from dataclasses import dataclass

from spacy.lang.es.stop_words import STOP_WORDS

from .detector import ETIQUETAS_PII

# Prefijos de documento que deben eliminarse junto con el número.
_PREFIJOS_DOCUMENTO = (
    r"(?:CC\.?|C\.C\.?|T\.I\.?|TI\.?|[Cc][eé]dula|[Dd]ocumento\s+de\s+[Ii]dentidad)"
    r"\s*:?\s*"
)

# Prioridad al fusionar tramos solapados (o el mismo valor en dos categorías): las
# más específicas (por patrón) ganan sobre las amplias de NER.
_ORDEN_REEMPLAZO = [
    "emails",
    "documentos",
    "telefonos",
    "seguros",
    "numeros_registro",
    "fechas_nacimiento",
    "fechas",
    "edades",
    "nombres",
    "direcciones",
    "ubicaciones",
]

# Palabras de un nombre que no identifican a nadie solas: no se propagan.
_NO_PROPAGAR = {"dr", "dra", "doctor", "doctora", "sr", "sra"} | STOP_WORDS


def _patron_literal(valor: str) -> str:
    """Patrón de `valor` como palabra completa: no reemplaza dentro de otra
    palabra ("Cali" no toca "Calidad"; el número "21" no toca "2021")."""
    patron = re.escape(valor)
    if re.match(r"\w", valor):
        patron = r"(?<!\w)" + patron
    if re.search(r"\w$", valor):
        patron += r"(?!\w)"
    return patron


_PALABRA = re.compile(r"\w+")


def _clave(palabra: str) -> str:
    """Llave de índice: dos palabras que `re.IGNORECASE` considera iguales dan
    la misma llave (puede juntar de más; cada candidato se verifica después)."""
    return palabra.replace("İ", "i").replace("ı", "i").casefold()


def _indexar(texto: str, claves: set[str]) -> dict[str, list[int]]:
    """Posiciones donde empieza cada palabra del texto cuya llave está en `claves`."""
    indice: dict[str, list[int]] = {c: [] for c in claves}
    vistas: dict[str, list[int] | bool] = {}
    for m in _PALABRA.finditer(texto):
        palabra = m.group()
        posiciones = vistas.get(palabra)
        if posiciones is None:
            posiciones = vistas[palabra] = indice.get(_clave(palabra), False)
        if posiciones is not False:
            posiciones.append(m.start())
    return indice


def _coincidencias(patron: re.Pattern, texto: str, posiciones: list[int]):
    """Lo mismo que `patron.finditer(texto)` probando solo en `posiciones`."""
    fin = 0
    for i in posiciones:
        if i >= fin and (m := patron.match(texto, i)):
            fin = m.end()
            yield m


@dataclass(frozen=True, order=True)
class Tramo:
    """Fragmento [inicio, fin) del texto original que se oculta con la etiqueta
    de `categoria`. Los offsets son índices de str de Python (code points)."""

    inicio: int
    fin: int
    categoria: str


def aplicar(texto: str, tramos: list[Tramo]) -> str:
    """Texto anonimizado: cada tramo (ordenados, sin solaparse) → su etiqueta."""
    partes, cursor = [], 0
    for t in sorted(tramos):
        partes += [texto[cursor:t.inicio], ETIQUETAS_PII[t.categoria]]
        cursor = t.fin
    return "".join(partes) + texto[cursor:]


class Reemplazador:
    """
    Calcula qué tramos del texto se ocultan y con qué etiqueta.

    Trabaja por posiciones, no por sustitución secuencial: primero se ubican
    TODAS las apariciones de todos los valores (palabra completa, sin distinguir
    mayúsculas) y los tramos que se solapan se fusionan en uno solo, que
    lleva la etiqueta de la categoría más específica. Reemplazar valor por valor
    rompía los solapes parciales: si spaCy marcaba "Cundinamarca\nDirección: Cra
    45C N" y se reemplazaba primero, la dirección "Cra 45C N° 20-98" ya no
    existía entera en el texto y "° 20-98" quedaba a la vista.

    Además, cada palabra de un nombre de 2+ palabras se oculta también donde
    aparezca sola con mayúscula inicial ("…la paciente Gómez refiere…"): si el
    detector vio el nombre completo una vez, esas palabras ya son PII confirmada.

    El resultado son `Tramo`s sobre el texto ORIGINAL: el visor de revisión los
    muestra, el usuario los corrige y `aplicar` produce el texto anonimizado.
    """

    def reemplazar(self, texto: str, pii: dict[str, set[str]]) -> str:
        """Retorna el texto con todos los valores de PII sustituidos por etiquetas."""
        return aplicar(texto, self.calcular_tramos(texto, pii))

    def calcular_tramos(self, texto: str, pii: dict[str, set[str]]) -> list[Tramo]:
        prioridad = {cat: i for i, cat in enumerate(_ORDEN_REEMPLAZO)}
        crudos = self._apariciones(texto, pii) + self._propagacion(texto, pii.get("nombres", set()))
        crudos.sort(key=lambda t: (t.inicio, -t.fin))

        fusionados: list[Tramo] = []
        for t in crudos:
            previo = fusionados[-1] if fusionados else None
            if previo and t.inicio < previo.fin:
                # Solape: une los dos tramos; gana la categoría más específica.
                categoria = min(previo.categoria, t.categoria, key=lambda c: prioridad.get(c, 99))
                fusionados[-1] = Tramo(previo.inicio, max(previo.fin, t.fin), categoria)
            elif (
                previo and previo.categoria == t.categoria == "nombres"
                and re.fullmatch(r"[ \t]+", texto[previo.fin:t.inicio])
            ):
                # "Juan" + " " + "Pérez" detectados por separado → un solo [NOMBRE].
                fusionados[-1] = Tramo(previo.inicio, t.fin, "nombres")
            else:
                fusionados.append(t)
        return fusionados

    def _apariciones(self, texto: str, pii: dict[str, set[str]]) -> list[Tramo]:
        """Cada aparición de cada valor detectado.

        Recorrer el texto entero una vez por valor crece con valores × tamaño
        (minutos en historias de miles de páginas). Un valor que empieza por
        letra o número solo puede aparecer donde empieza esa misma palabra, así
        que basta probarlo en esas posiciones."""
        buscados = []
        for categoria, valores in pii.items():
            for valor in valores:
                if not valor.strip():
                    continue
                if re.fullmatch(r"\d{1,3}", valor.strip()):
                    # Un número corto suelto ("3", "15") aparece por todo el texto
                    # (dosis, días, signos): reemplazarlo en todas partes destruye
                    # el documento. Los reconocedores deben dar contexto ("3 anos").
                    continue
                primera = _PALABRA.match(valor)
                # U+0345 es la única marca que sin distinguir mayúsculas equivale a
                # una letra: ahí el índice de palabras no sirve.
                usa_indice = primera and "\u0345" not in valor and "\u0345" not in texto
                buscados.append((categoria, valor, _clave(primera.group()) if usa_indice else None))

        indice = _indexar(texto, {clave for _, _, clave in buscados if clave})
        tramos = []
        for categoria, valor, clave in buscados:
            patron = re.compile(_patron_literal(valor), re.IGNORECASE)
            encontrados = patron.finditer(texto) if clave is None else _coincidencias(patron, texto, indice[clave])
            tramos += [Tramo(m.start(), m.end(), categoria) for m in encontrados]
            if categoria == "documentos":
                # Con su prefijo: "CC: 12345678" → "[DOCUMENTO]", no "CC: [DOCUMENTO]".
                prefijado = _PREFIJOS_DOCUMENTO + re.escape(valor)
                tramos += [Tramo(m.start(), m.end(), categoria)
                           for m in re.finditer(prefijado, texto, flags=re.IGNORECASE)]
        return tramos

    def _propagacion(self, texto: str, nombres: set[str]) -> list[Tramo]:
        palabras = {
            p
            for nombre in nombres if len(nombre.split()) >= 2
            for p in re.findall(r"[^\W\d_]{3,}", nombre)
            if p.lower() not in _NO_PROPAGAR
        }
        indice = _indexar(texto, {_clave(p) for p in palabras})
        tramos = []
        for palabra in palabras:
            # Solo con inicial mayúscula: "Blanco" (apellido) sí, "tejido blanco" no
            # (el lookahead va fuera del `(?i:…)` para que sí distinga mayúsculas).
            patron = re.compile(r"(?<!\w)(?=[A-ZÁÉÍÓÚÜÑ])(?i:" + re.escape(palabra) + r")(?!\w)")
            posiciones = indice[_clave(palabra)]
            tramos += [Tramo(m.start(), m.end(), "nombres") for m in _coincidencias(patron, texto, posiciones)]
        return tramos
