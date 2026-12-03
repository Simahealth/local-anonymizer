#!/usr/bin/env bash
# Construye el EIF del enclave EN LA INSTANCIA PADRE (AL2023 aarch64) y publica
# sus medidas. Uso, desde una copia del repositorio en la instancia:
#
#   sudo enclave/scripts/build-eif.sh            # construye /opt/sima/enclave.eif + /opt/sima/pcrs.json
#   sudo enclave/scripts/build-eif.sh --restart  # además reinicia el enclave con el EIF nuevo
#
# PCR0 = hash de la imagen del enclave. Es el valor que el navegador exige en
# el documento de atestación (publicado por el backend en /hospital/intake/enclave).
set -euo pipefail

# nitro-cli necesita HOME o NITRO_CLI_ARTIFACTS (por SSM/systemd no hay HOME), y
# linuxkit arma el initramfs en TMPDIR: en disco, no en /tmp (tmpfs en RAM). Con
# el allocator reservando la memoria del enclave, la instancia queda corta: se
# libera durante la construcción y conviene tener swap.
export HOME="${HOME:-/root}"
export NITRO_CLI_ARTIFACTS="${NITRO_CLI_ARTIFACTS:-$HOME/.nitro-artifacts}"
export TMPDIR="${TMPDIR:-/var/tmp/sima-build}"
mkdir -p "$NITRO_CLI_ARTIFACTS" "$TMPDIR"

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SALIDA_DIR="${SALIDA_DIR:-/opt/sima}"
EIF="$SALIDA_DIR/enclave.eif"
PCRS="$SALIDA_DIR/pcrs.json"
COMMIT="$(git -C "$REPO" rev-parse HEAD 2>/dev/null || echo desconocido)"
TAG="sima-enclave:${COMMIT:0:12}"

if [[ "$(uname -m)" != "aarch64" ]]; then
  echo "Este script corre en la instancia padre arm64 (aarch64); aquí es $(uname -m)." >&2
  exit 1
fi
if [[ -n "$(git -C "$REPO" status --porcelain -- anonimizador enclave 2>/dev/null)" ]]; then
  echo "AVISO: hay cambios sin confirmar en anonimizador/ o enclave/: el PCR0 no corresponderá a $COMMIT." >&2
fi

echo "==> docker build ($TAG)"
DOCKER_BUILDKIT=0 docker build --pull=false -f "$REPO/enclave/Dockerfile" -t "$TAG" "$REPO"

echo "==> nitro-cli build-enclave → $EIF"
mkdir -p "$SALIDA_DIR"
SALIDA_JSON="$(mktemp)"
trap 'rm -f "$SALIDA_JSON"' EXIT
nitro-cli build-enclave --docker-uri "$TAG" --output-file "$EIF.nuevo" > "$SALIDA_JSON"
mv -f "$EIF.nuevo" "$EIF"

python3 - "$SALIDA_JSON" "$PCRS" "$COMMIT" "$TAG" <<'PY'
import json, sys, datetime
salida, destino, commit, tag = sys.argv[1:]
m = json.load(open(salida))["Measurements"]
pcrs = {
    "PCR0": m["PCR0"], "PCR1": m["PCR1"], "PCR2": m["PCR2"],
    "HashAlgorithm": m.get("HashAlgorithm"),
    "commit": commit, "image": tag,
    "built_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
}
with open(destino, "w") as f:
    json.dump(pcrs, f, indent=2)
for k in ("PCR0", "PCR1", "PCR2"):
    print(f"{k}={pcrs[k]}")
PY
chmod 644 "$EIF" "$PCRS"
echo "==> medidas guardadas en $PCRS"

if [[ "${1:-}" == "--restart" ]]; then
  echo "==> reiniciando el enclave"
  systemctl restart sima-enclave.service
  systemctl restart sima-enclave-host.service
fi
