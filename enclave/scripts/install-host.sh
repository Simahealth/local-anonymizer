#!/usr/bin/env bash
# Prepara una instancia padre NUEVA (Amazon Linux 2023 aarch64, p. ej. c6g.xlarge,
# lanzada con EnclaveOptions.Enabled=true). Ejecutar como root desde una copia
# del repositorio:
#
#   sudo enclave/scripts/install-host.sh
#   sudo enclave/scripts/build-eif.sh --restart
#
# Instala nitro-cli, docker y el asignador de recursos del enclave; copia el
# proxy (solo biblioteca estándar de Python 3) y las unidades de systemd.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
USUARIO="${SUDO_USER:-ec2-user}"

if [[ $EUID -ne 0 ]]; then echo "Ejecutar con sudo." >&2; exit 1; fi

echo "==> paquetes"
dnf install -y aws-nitro-enclaves-cli aws-nitro-enclaves-cli-devel docker git python3

echo "==> grupos (ne, docker) para $USUARIO"
usermod -aG ne,docker "$USUARIO" || true

echo "==> asignador: 2 vCPU, 5632 MiB"
install -D -m 644 "$REPO/enclave/host/allocator.yaml" /etc/nitro_enclaves/allocator.yaml
systemctl enable --now nitro-enclaves-allocator.service
systemctl enable --now docker.service

echo "==> proxy y unidades"
install -d -m 755 /opt/sima /opt/sima/host
install -m 755 "$REPO/enclave/host/proxy.py" /opt/sima/host/proxy.py
install -m 644 "$REPO/enclave/host/systemd/sima-enclave.service" /etc/systemd/system/sima-enclave.service
install -m 644 "$REPO/enclave/host/systemd/sima-enclave-host.service" /etc/systemd/system/sima-enclave-host.service
systemctl daemon-reload
systemctl enable sima-enclave.service sima-enclave-host.service
systemctl restart sima-enclave-host.service

if [[ -f /opt/sima/enclave.eif ]]; then
  systemctl restart sima-enclave.service
  echo "Listo: enclave y proxy en marcha."
else
  echo "Listo. Falta el EIF: sudo $REPO/enclave/scripts/build-eif.sh --restart"
fi
echo "Recuerda: el security group solo debe permitir :8443 desde el backend de dev."
