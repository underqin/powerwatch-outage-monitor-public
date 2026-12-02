#!/bin/bash
set -euo pipefail
PUBLIC_IP=${1:?Usage: configure-https.sh PUBLIC_IP}
if [[ ! "$PUBLIC_IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    exit 2
fi
/opt/certbot/bin/certbot certonly --non-interactive --agree-tos \
    --register-unsafely-without-email --preferred-profile shortlived \
    --webroot --webroot-path /var/www/acme --ip-address "$PUBLIC_IP" \
    --cert-name powerwatch-ip
test -s /etc/nginx/powerwatch.htpasswd
cat >/etc/nginx/sites-available/powerwatch <<NGINX
map \$http_origin \$powerwatch_origin {
    default \$http_origin;
    "https://$PUBLIC_IP" "http://127.0.0.1:8765";
}
server {
    listen 80 default_server;
    server_name $PUBLIC_IP;
    access_log off;
    location /.well-known/acme-challenge/ { root /var/www/acme; }
    location / { return 308 https://$PUBLIC_IP\$request_uri; }
}
server {
    listen 443 ssl default_server;
    server_name $PUBLIC_IP;
    ssl_certificate /etc/letsencrypt/live/powerwatch-ip/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/powerwatch-ip/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    server_tokens off;
    access_log off;
    client_max_body_size 8k;
    location /v1/ {
        proxy_pass http://127.0.0.1:8766;
        proxy_set_header Host \$host;
        proxy_set_header Authorization \$http_authorization;
        proxy_connect_timeout 5s;
        proxy_read_timeout 30s;
    }
    location / {
        auth_basic "PowerWatch";
        auth_basic_user_file /etc/nginx/powerwatch.htpasswd;
        client_max_body_size 128k;
        proxy_pass http://127.0.0.1:8765;
        proxy_set_header Host 127.0.0.1:8765;
        proxy_set_header Origin \$powerwatch_origin;
        proxy_set_header Authorization "";
        proxy_connect_timeout 5s;
        proxy_read_timeout 60s;
    }
}
NGINX
nginx -t
systemctl reload nginx
install -d -m 0755 /etc/letsencrypt/renewal-hooks/deploy
cat >/etc/letsencrypt/renewal-hooks/deploy/reload-nginx <<'HOOK'
#!/bin/sh
nginx -t && systemctl reload nginx
HOOK
chmod 0755 /etc/letsencrypt/renewal-hooks/deploy/reload-nginx
cat >/etc/systemd/system/powerwatch-cert-renew.service <<'UNIT'
[Unit]
Description=Renew PowerWatch public IP TLS certificate
[Service]
Type=oneshot
ExecStart=/opt/certbot/bin/certbot renew --quiet
UNIT
cat >/etc/systemd/system/powerwatch-cert-renew.timer <<'UNIT'
[Unit]
Description=Check PowerWatch certificate renewal twice daily
[Timer]
OnCalendar=*-*-* 00,12:00:00
RandomizedDelaySec=1800
Persistent=true
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now powerwatch-cert-renew.timer
