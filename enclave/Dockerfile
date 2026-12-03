# Imagen del enclave (EIF) — linux/arm64 (Graviton, c6g). Contexto: la raíz del
# repositorio, para copiar el motor (anonimizador/) tal cual.
#
#   enclave/scripts/build-eif.sh        (en la instancia padre: docker build + nitro-cli build-enclave)
#
# Reproducibilidad (PCR0): imágenes base fijadas por digest, libnsm de un commit
# fijo con Cargo.lock versionado, dependencias de Python con hashes
# (requirements.lock), sin .pyc y con las fechas de todos los archivos
# normalizadas antes de copiarlos a la imagen final. Compatible con el
# constructor clásico de Docker (sin BuildKit).

ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ARG RUST_IMAGE=rust:1.92-slim-bookworm@sha256:f1f73538ebe623fd3673a35aff3df358ae1084c64c55646516e5b17b321b6c9b

# --------------------------------------------------------------------------- #
# 1. libnsm.so (crate nsm-lib, cdylib) — acceso a /dev/nsm desde Python (ctypes)
# --------------------------------------------------------------------------- #
FROM ${RUST_IMAGE} AS nsm
# aws-nitro-enclaves-nsm-api v0.5.2
ARG NSM_COMMIT=1993eeb0620d35f5cefc50b17638b432325328f9
ARG NSM_SHA256=f78f9683ce02c857b944c84865ca2808f90f67a52605f120ac234095b1d03c35
ADD https://github.com/aws/aws-nitro-enclaves-nsm-api/archive/${NSM_COMMIT}.tar.gz /tmp/nsm.tar.gz
RUN echo "${NSM_SHA256}  /tmp/nsm.tar.gz" | sha256sum -c - \
 && mkdir /src && tar -xzf /tmp/nsm.tar.gz --strip-components=1 -C /src
COPY enclave/nsm/Cargo.lock /src/Cargo.lock
WORKDIR /src
ENV CARGO_INCREMENTAL=0 \
    RUSTFLAGS="--remap-path-prefix=/src=/nsm --remap-path-prefix=/usr/local/cargo=/cargo"
RUN cargo build --release --locked -p nsm-lib \
 && cp target/release/libnsm.so /libnsm.so

# --------------------------------------------------------------------------- #
# 2. Entorno de Python + motor + servidor, con fechas normalizadas
# --------------------------------------------------------------------------- #
FROM ${PYTHON_IMAGE} AS py
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1
COPY enclave/requirements.lock /tmp/requirements.lock
RUN python -m venv --without-pip /opt/venv \
 && python -m pip --python /opt/venv/bin/python install --no-compile --no-deps \
      --only-binary=:all: --require-hashes -r /tmp/requirements.lock
COPY anonimizador /opt/sima/anonimizador
COPY enclave/__init__.py /opt/sima/enclave/__init__.py
COPY enclave/app /opt/sima/enclave/app
COPY --from=nsm /libnsm.so /opt/sima/lib/libnsm.so
RUN find /opt -name __pycache__ -prune -exec rm -rf {} + \
 && find /opt -name '*.pyc' -delete \
 && find /opt -exec touch -h -d @315532800 {} +

# --------------------------------------------------------------------------- #
# 3. Imagen final (lo que mide PCR0)
# --------------------------------------------------------------------------- #
FROM ${PYTHON_IMAGE}
COPY --from=py /opt /opt
ENV PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin \
    PYTHONPATH=/opt/sima \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    SIMA_LIBNSM=/opt/sima/lib/libnsm.so \
    ENCLAVE_TRABAJADORES=2
WORKDIR /opt/sima
# Sin red dentro del enclave: tldextract usa su lista empaquetada (ver
# anonimizador/__init__.py) y el modelo de spaCy viene instalado.
# Ruta absoluta: el init del enclave no busca en el PATH de la imagen.
CMD ["/opt/venv/bin/python", "-m", "enclave.app", "--vsock-port", "5005"]
