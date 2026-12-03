# Enclave de carga segura (AWS Nitro Enclaves)

El mismo motor de anonimización de la app de escritorio (`anonimizador/`,
importado sin cambios) corriendo dentro de un **AWS Nitro Enclave**, para la
«Carga segura de historias clínicas» de SimaHealth: el hospital sube PDF y CSV
desde su navegador, se anonimizan dentro del enclave y SimaHealth nunca ve los
originales.

## Qué corre dónde

| Dónde | Qué | Ve datos en claro |
|---|---|---|
| Navegador del hospital | Verifica la atestación, cifra cada archivo para el enclave, revisa el resultado, cifra la tabla de reidentificación con la llave del hospital | Sí (es del hospital) |
| Backend SimaHealth | Transporta ítems cifrados al proxy y respuestas cifradas al navegador; enciende la instancia padre | **No** |
| Instancia padre (EC2 c6g.xlarge, AL2023 arm64) — `enclave/host/` | Proxy HTTP :8443 ↔ vsock, `nitro-cli`, autoapagado | **No** |
| Nitro Enclave (2 vCPU, 5 GB, sin red ni disco) — `enclave/app/` | Descifra, anonimiza, cifra la respuesta | Sí, solo en su memoria |

El enclave no tiene red, ni disco, ni consola (no se lanza en modo depuración):
su única salida es el socket vsock 5005 hacia la instancia padre. No guarda
nada: cada petición se procesa en memoria y se descarta.

## Modelo de confianza

1. Al arrancar, el enclave genera un par **ECDH P-256** que nunca sale de su memoria.
2. El navegador pide `/attestation?nonce=<aleatorio>`. El documento (COSE_Sign1
   firmado por el Nitro Secure Module, cadena hasta la raíz de AWS Nitro)
   contiene: los **PCR** de la imagen, la llave pública del enclave
   (`public_key`, SPKI DER) y el `nonce`.
3. El navegador verifica firma, cadena, frescura (nonce) y que **PCR0** sea el
   publicado por SimaHealth. Solo entonces usa `public_key`.
4. Por sesión: par efímero P-256 en el navegador →
   `key = HKDF-SHA256(ECDH, salt = UTF-8(sessionId), info = "sima-intake-v1", 32 bytes)`.
   Cada ítem va en AES-256-GCM (IV 12 bytes, AAD = UTF-8(itemId)); la respuesta,
   con la misma llave e IV nuevo. Base64url sin relleno en todo el cable.

Así, ni el backend ni la instancia padre pueden leer los archivos: solo
reenvían bytes cifrados para una llave que vive en un enclave cuyo código
(PCR0) es público y reproducible a partir de este repositorio. Un cambio de una
sola línea en `anonimizador/` o `enclave/app/` cambia PCR0, y el navegador
dejaría de confiar hasta que se publique el nuevo valor.

Lo que el navegador debe confiar: AWS (el hipervisor Nitro y su raíz de
certificados) y que PCR0 corresponde al código revisado de este repositorio.

## Protocolo vsock (puerto 5005)

Cada conexión: una petición y una respuesta, cada una como 4 bytes big-endian
con el largo + JSON UTF-8.

| Petición | Respuesta |
|---|---|
| `{"op":"health"}` | `{"ok":true,"ready":bool,"engine":"sima-enclave/1 presidio-analyzer/… spacy/… es-core-news-md/…"}` |
| `{"op":"attestation","nonce":"<b64url>"}` | `{"ok":true,"document":"<b64url COSE_Sign1>"}` |
| `{"op":"process","sessionId","ephPub","items":[{itemId,iv,ct}]}` | `{"ok":true,"items":[{itemId,iv,ct}]}` |

Error de la petición completa: `{"ok":false,"error":"<código>"}` (`ephPub_invalida`,
`sessionId_invalido`, `items_invalidos`, `nonce_invalido`, `nsm`,
`op_desconocida`, `marco_invalido`, `interno`).

Ítem descifrado: `{itemId, name, kind: "pdf"|"csv", data_b64, csv?: {idColumns[], textColumns[], groupBy?}}`
(`data_b64`: base64 estándar o base64url).

Respuesta descifrada por ítem:
`{itemId, ok, error?, histories: [{localId, originalName, rowKey?, anonymizedText, entities: [{start, end, type, original, placeholder}]}]}`

- **PDF** → una historia, con el texto que extrae el motor (páginas separadas por `\f`).
- **CSV** (separador `,` `;` tab o `|` detectado; UTF-8 o Windows-1252) → una
  historia por fila o por valor de `groupBy` (string o lista de columnas). Las
  columnas `idColumns` no entran al texto: van en `rowKey` (valores unidos con
  `" | "`; si un grupo tiene varios, separados por `" / "`). El texto son las
  líneas `encabezado: valor` de `textColumns` (si viene vacío, todas las que no
  son id), con una línea en blanco entre filas del mismo grupo. Las columnas se
  buscan por nombre exacto y luego sin distinguir mayúsculas.
- **Entidades**: `start`/`end` son offsets en `anonymizedText` en **unidades
  UTF-16** (las de `String.slice` en JavaScript); `type` es la categoría del
  motor (`nombres`, `documentos`, `telefonos`, `emails`, `fechas`, …) y
  `placeholder` la etiqueta (`[NOMBRE]`, …). Reemplazar cada `[start,end)` por
  `original`, de atrás hacia adelante, devuelve exactamente el texto original.
- **Errores por ítem** (dentro de la respuesta cifrada): `sin_texto` (PDF sin
  texto seleccionable o CSV sin filas con texto), `pdf_invalido`,
  `pdf_protegido`, `descifrado` (incluye un ítem cuyo `itemId` no coincide con
  su AAD), `columna_desconocida`, `csv_config_invalida`, `csv_invalido`,
  `tipo_no_soportado`, `sin_datos`, `datos_invalidos`, `demasiado_grande`, `interno`.
- El enclave no asigna códigos HC (los pone el backend al guardar).

Paralelismo: un proceso trabajador por vCPU (2), cada uno con su modelo; el
trabajo se reparte por historia (un CSV de miles de filas usa los dos núcleos).
Registro: solo conteos, tiempos y clases de error; nunca texto, nombres ni ids.

## Instancia padre (`enclave/host/`)

`proxy.py` (Python 3 del sistema, sin dependencias) escucha en `0.0.0.0:8443`:

- `GET /health` → `{"ready": bool, "enclave": "running|absent", "pcr0": "…"}`
  (`nitro-cli describe-enclaves` + `health` del enclave; PCR0 de
  describe-enclaves o de `/opt/sima/pcrs.json`).
- `GET /attestation?nonce=…` y `POST /process` → reenviados por vsock al CID
  que da `describe-enclaves`, puerto 5005; la respuesta vuelve tal cual. A
  `/process` se le agrega `"op":"process"` si el cuerpo no lo trae.
  503 si no hay enclave, 502 si no responde.
- **Autoapagado**: si pasan `IDLE_MINUTES` (15) sin `/process` ni `/attestation`
  (y la instancia lleva más de 10 minutos encendida), `systemctl poweroff`. Una
  petición en curso nunca se interrumpe. `/health` no cuenta como actividad.
  La instancia debe tener `InstanceInitiatedShutdownBehavior=stop` (el
  valor por defecto) para que el backend la vuelva a encender con `StartInstances`.

Unidades: `sima-enclave.service` (`nitro-cli run-enclave --eif-path
/opt/sima/enclave.eif --cpu-count 2 --memory 5120 --enclave-cid 16`, sin
`--debug-mode`) y `sima-enclave-host.service` (el proxy). El asignador
(`/etc/nitro_enclaves/allocator.yaml`) reserva 2 vCPU y 5632 MiB.

El puerto 8443 es HTTP sin autenticación propia: el security group solo debe
admitirlo desde el backend de dev. Aun así, nada de lo que pasa por él es legible.

## Construir y desplegar

En una instancia nueva (AL2023 aarch64, `EnclaveOptions.Enabled=true`):

```bash
sudo dnf install -y git
git clone https://github.com/Simahealth/local-anonymizer.git && cd local-anonymizer
git checkout <commit revisado>
sudo enclave/scripts/install-host.sh        # nitro-cli, docker, asignador, proxy, unidades
sudo enclave/scripts/build-eif.sh --restart # docker build + nitro-cli build-enclave + PCRs + reinicio
curl -s localhost:8443/health
```

`build-eif.sh` imprime `PCR0/1/2` y los guarda en `/opt/sima/pcrs.json` junto
con el commit. Para actualizar: `git pull` (o `git checkout <commit>`) y
`sudo enclave/scripts/build-eif.sh --restart`; después, publicar el nuevo PCR0
en la configuración del backend.

## Cómo se verifica PCR0

PCR0 es el SHA-384 de la imagen del enclave (EIF). Cualquiera puede
recalcularlo: con el mismo commit, en una máquina arm64 con `nitro-cli`,
`enclave/scripts/build-eif.sh` debe dar el mismo PCR0 que publica SimaHealth y
que firma el NSM en cada documento de atestación.

Para que la construcción sea reproducible:

- imágenes base fijadas por digest (`python:3.12-slim-bookworm`, `rust:1.92-slim-bookworm`);
- `libnsm.so` desde un commit fijo de `aws-nitro-enclaves-nsm-api` (v0.5.2,
  tarball verificado por SHA-256) con `enclave/nsm/Cargo.lock` y `--locked`;
- dependencias de Python con hashes (`enclave/requirements.lock`, aarch64),
  solo ruedas binarias, sin `.pyc`;
- fechas de todos los archivos normalizadas antes de copiarlos a la imagen final.

Si al recalcular PCR0 no coincide, compara `docker image inspect` (capas) de
ambas construcciones. Regenerar `requirements.lock` (ver `requirements.in`) o
`Cargo.lock` cambia PCR0.

## Pruebas locales (macOS/Linux, sin vsock ni NSM)

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt pytest cryptography
.venv/bin/python -m pytest -q tests/test_enclave.py
# Servidor local con atestación FALSA (module_id "FAKE-NSM-NO-ES-UN-ENCLAVE", sin firma):
.venv/bin/python -m enclave.app --tcp 127.0.0.1:5005 --fake-nsm
# Proxy apuntando a ese servidor:
ENCLAVE_TCP=127.0.0.1:5005 IDLE_MINUTES=0 HOST_PORT=8443 python3 enclave/host/proxy.py
```

Las pruebas incluyen un «navegador» de referencia en Python (`cryptography`)
con las mismas primitivas que WebCrypto, para comprobar que el canal es
compatible con el contrato.
