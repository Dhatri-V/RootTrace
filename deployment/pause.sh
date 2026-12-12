#!/usr/bin/env bash
# Pause or resume the demo stack without deleting it.
#   deployment/pause.sh          stop the 3 services and the database (load balancer and storage keep running)
#   deployment/pause.sh resume   start the database, then the 3 services
# AWS restarts a stopped RDS database by itself after 7 days; run this again to stop it.
set -euo pipefail

export AWS_PROFILE="${AWS_PROFILE:-cloudrca-login}" AWS_REGION="${AWS_REGION:-ap-southeast-2}"
cluster=cloudrca database=cloudrca-db

scale() {
  aws application-autoscaling register-scalable-target --service-namespace ecs \
    --resource-id "service/$cluster/worker" --scalable-dimension ecs:service:DesiredCount \
    --min-capacity "$1" --max-capacity 3 >/dev/null
  for service in api dashboard worker; do
    aws ecs update-service --cluster "$cluster" --service "$service" --desired-count "$1" --query 'service.serviceName' --output text >/dev/null
  done
}

if [ "${1:-pause}" = "resume" ]; then
  status="$(aws rds describe-db-instances --db-instance-identifier "$database" --query 'DBInstances[0].DBInstanceStatus' --output text)"
  [ "$status" = "stopped" ] && aws rds start-db-instance --db-instance-identifier "$database" >/dev/null
  echo "Waiting for the database (a few minutes)..."
  aws rds wait db-instance-available --db-instance-identifier "$database"
  scale 1
  echo "Services starting; the app is ready in about 2 minutes."
else
  scale 0
  status="$(aws rds describe-db-instances --db-instance-identifier "$database" --query 'DBInstances[0].DBInstanceStatus' --output text)"
  [ "$status" = "available" ] && aws rds stop-db-instance --db-instance-identifier "$database" >/dev/null
  echo "Paused: services at 0, database stopping."
fi
