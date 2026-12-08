# Stands in for a Carolina Cloud VM: SSH as ccloud with passwordless sudo, plus Docker.
FROM docker.io/library/ubuntu:24.04
RUN apt-get update \
  && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates curl docker.io iptables openssh-server python3 sudo \
  && rm -rf /var/lib/apt/lists/* \
  && useradd -m -s /bin/bash ccloud \
  && echo 'ccloud ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/ccloud \
  && mkdir -p /run/sshd
COPY boot.sh /boot.sh
CMD ["bash", "/boot.sh"]
