#!/bin/bash
# Runs once, when the server is created. Terraform fills in the values.
set -euo pipefail
dnf install -y -q git python3.12 procps-ng amazon-cloudwatch-agent
useradd --create-home shop
install -d -o shop -g shop /opt/roottrace /opt/shop-python
runuser -u shop -- git clone -q "https://github.com/${repository}.git" /opt/roottrace
runuser -u shop -- python3.12 -m venv /opt/shop-python
echo '${server}' | base64 -d >/usr/local/bin/shop
chmod 755 /usr/local/bin/shop
echo '${agent}' | base64 -d >/opt/aws/amazon-cloudwatch-agent/etc/shop.json
/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -s -c file:/opt/aws/amazon-cloudwatch-agent/etc/shop.json
touch /var/lib/shop-ready
/usr/local/bin/shop deploy main
