set -e
mount -o remount,rw /proc/sys
mount -o remount,rw /sys/fs/cgroup
install -d -m 700 -o ccloud -g ccloud /home/ccloud/.ssh
echo "$PUBLIC_KEY" > /home/ccloud/.ssh/authorized_keys
chown ccloud:ccloud /home/ccloud/.ssh/authorized_keys
if [ -n "$DISK" ]; then
  mkdir -p /var/lib/ccloud-tes
  mount -t tmpfs -o "size=$DISK" tmpfs /var/lib/ccloud-tes
fi
dockerd > /var/log/dockerd.log 2>&1 &
exec /usr/sbin/sshd -D -e -o PasswordAuthentication=no
