# Prepares a VM. Runs as root over SSH and can safely run again if the connection drops.
set -euo pipefail
umask 077
home=/var/lib/ccloud-tes
mkdir -p "$home"
exec 9>"$home/setup.lock"
flock 9

if command -v cloud-init >/dev/null; then
  cloud-init status --wait >/dev/null 2>&1 || true
fi

apt_get() {
  DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 -o Acquire::Retries=3 "$@" 9>&-
}
missing=
command -v docker >/dev/null || missing="$missing docker.io"
[ -e /etc/ssl/certs/ca-certificates.crt ] || missing="$missing ca-certificates"
python3 -c 'import boto3' 2>/dev/null || missing="$missing python3-boto3"
if [ -n "$missing" ]; then
  # apt drops privileges and the files it installs must be readable by everyone
  umask 022
  apt_get update -qq >&2
  # $missing is a list of words
  apt_get install -y -qq --no-install-recommends $missing >&2
  umask 077
fi
if ! docker info >/dev/null 2>&1; then
  systemctl start docker >&2 || true
  for _ in $(seq 60); do
    docker info >/dev/null 2>&1 && break
    sleep 1
  done
  docker info >/dev/null
fi
