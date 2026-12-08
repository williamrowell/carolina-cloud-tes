# Prepares a VM. Runs as root over SSH and can safely run again if the connection drops.
# The server sets FUNNEL_URL, FUNNEL_SHA256_AMD64 and FUNNEL_SHA256_ARM64.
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
command -v curl >/dev/null || missing="$missing curl ca-certificates"
command -v python3 >/dev/null || missing="$missing python3"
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

if [ ! -x "$home/funnel" ]; then
  case "$(uname -m)" in
    x86_64) arch=amd64 sum=$FUNNEL_SHA256_AMD64 ;;
    aarch64) arch=arm64 sum=$FUNNEL_SHA256_ARM64 ;;
    *) echo "unsupported CPU: $(uname -m)" >&2; exit 1 ;;
  esac
  curl -fsSL --retry 5 --retry-all-errors -o "$home/funnel.tgz" "${FUNNEL_URL//ARCH/$arch}"
  echo "$sum  $home/funnel.tgz" | sha256sum -c - >&2
  mkdir -p "$home/unpack"
  tar -xzf "$home/funnel.tgz" -C "$home/unpack" funnel
  chmod 700 "$home/unpack/funnel"
  mv "$home/unpack/funnel" "$home/funnel"
  rm "$home/funnel.tgz"
fi
