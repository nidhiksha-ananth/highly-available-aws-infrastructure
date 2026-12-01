#!/bin/bash
# Rendered by Terraform templatefile(). Only the placeholders listed in main.tf may be used.
# Do not write a dollar sign or percent sign followed by an opening brace anywhere else in this file.
set -euxo pipefail
exec > >(tee /var/log/user-data.log) 2>&1

# --- Packages -------------------------------------------------------------
dnf install -y nginx python3 python3-pip
pip3 install --no-cache-dir flask gunicorn pymysql cryptography boto3

# --- Application ----------------------------------------------------------
useradd --system --no-create-home --shell /sbin/nologin app || true
mkdir -p /opt/app

cat > /opt/app/app.py << 'PYEOF'
${app_py}
PYEOF

# Amazon RDS certificate bundle, so the app can verify the database server over TLS.
# If the download fails the app still starts (and /health still passes); /db-check will report the error.
curl -fsSL -o /opt/app/global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem || echo "CA bundle download failed"
chmod 644 /opt/app/global-bundle.pem || true

# Configuration for the app. There is no password here: the app reads it from
# Secrets Manager at runtime using the instance's IAM role.
cat > /etc/app.env << 'ENVEOF'
DB_HOST=${db_host}
DB_PORT=3306
DB_NAME=${db_name}
DB_SECRET_ARN=${db_secret_arn}
DB_CA_BUNDLE=/opt/app/global-bundle.pem
AWS_DEFAULT_REGION=${aws_region}
ENVEOF
chown root:app /etc/app.env
chmod 640 /etc/app.env

cat > /etc/systemd/system/app.service << 'SVCEOF'
[Unit]
Description=Notes API (gunicorn)
After=network.target

[Service]
User=app
EnvironmentFile=/etc/app.env
WorkingDirectory=/opt/app
ExecStart=/usr/bin/python3 -m gunicorn --bind 127.0.0.1:8000 --workers 2 --timeout 15 app:app
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
SVCEOF

# --- Nginx: reverse proxy to the app on port 8000 -------------------------
cat > /etc/nginx/nginx.conf << 'NGEOF'
user nginx;
worker_processes auto;
error_log /var/log/nginx/error.log;
pid /run/nginx.pid;

events {
    worker_connections 1024;
}

http {
    access_log /var/log/nginx/access.log;
    sendfile on;
    keepalive_timeout 65;
    include /etc/nginx/mime.types;
    default_type application/octet-stream;

    server {
        listen 80 default_server;
        server_name _;

        location / {
            proxy_pass http://127.0.0.1:8000;
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_connect_timeout 3s;
            proxy_read_timeout 10s;
        }
    }
}
NGEOF

# --- Start everything -----------------------------------------------------
systemctl daemon-reload
systemctl enable --now app
nginx -t
systemctl enable --now nginx