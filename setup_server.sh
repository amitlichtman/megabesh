#!/bin/bash
set -e

# Update system
apt update && apt upgrade -y

# Install Python & pip & git & nginx
apt install -y python3 python3-pip python3-venv git nginx certbot python3-certbot-nginx

# Clone the repo
cd /opt
git clone https://github.com/amitlichtman/megabesh.git
cd megabesh

# Create virtualenv and install deps
python3 -m venv venv
venv/bin/pip install -r requirements.txt

# Create systemd service
cat > /etc/systemd/system/megabesh.service << 'EOF'
[Unit]
Description=Megabesh FastAPI App
After=network.target

[Service]
WorkingDirectory=/opt/megabesh
ExecStart=/opt/megabesh/venv/bin/uvicorn server:app --host 127.0.0.1 --port 8083
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

# Enable and start service
systemctl daemon-reload
systemctl enable megabesh
systemctl start megabesh

# Configure nginx
cat > /etc/nginx/sites-available/megabesh << 'EOF'
server {
    listen 80;
    server_name _;

    location / {
        proxy_pass http://127.0.0.1:8083;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
EOF

ln -sf /etc/nginx/sites-available/megabesh /etc/nginx/sites-enabled/megabesh
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl restart nginx

echo ""
echo "============================="
echo "Done! App is running."
echo "============================="
