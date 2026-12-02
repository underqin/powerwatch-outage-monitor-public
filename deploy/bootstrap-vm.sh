#!/bin/bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y docker.io nginx python3 python3-venv curl ca-certificates
systemctl enable --now docker
install -d -m 0755 /opt/powerwatch/source /var/www/acme
install -d -o 10001 -g 10001 -m 0700 /opt/powerwatch/data
install -d -m 0700 /opt/powerwatch/backups
rm -f /etc/nginx/sites-enabled/default
cat >/etc/nginx/sites-available/powerwatch <<'NGINX'
server {
    listen 80 default_server;
    server_name _;
    access_log off;
    location /.well-known/acme-challenge/ { root /var/www/acme; }
    location / { return 404; }
}
NGINX
ln -sfn /etc/nginx/sites-available/powerwatch /etc/nginx/sites-enabled/powerwatch
nginx -t
systemctl enable --now nginx
systemctl reload nginx
python3 -m venv /opt/certbot
/opt/certbot/bin/pip install 'certbot>=5.4,<6'
touch /opt/powerwatch/bootstrap-complete
