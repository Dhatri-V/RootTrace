#!/usr/bin/env bash
# The shop on AWS, one command each:
#   ./shop.sh up                 create everything (Terraform shows the plan and asks first)
#   ./shop.sh deploy [commit]    run the latest main, or one commit from it
#   ./shop.sh rollback [commit]  return to the previous working version, only if this commit is running
#   ./shop.sh history            print every change record
#   ./shop.sh watch              start a RootTrace analysis by itself whenever orders fail on AWS
#   ./shop.sh down               delete everything, including saved orders (asks first)
set -euo pipefail
cd "$(dirname "$0")"
region="${AWS_REGION:-ap-southeast-2}"
action="${1:-}"

login() {
  [ -n "${AWS_ACCESS_KEY_ID:-}" ] && return # GitHub Actions already signed in
  local profile="${AWS_PROFILE:-cloudrca-login}" credentials
  if ! credentials="$(aws configure export-credentials --profile "$profile" --format env)"; then
    echo "Sign in first: aws login --profile $profile" >&2
    exit 1
  fi
  eval "$credentials"
  unset AWS_PROFILE
}

send() {
  local instance="${SHOP_INSTANCE_ID:-}" command status
  [ -n "$instance" ] || instance="$(terraform output -raw instance_id)"
  command="$(aws ssm send-command --region "$region" --instance-ids "$instance" --document-name roottrace-shop \
    --parameters "Action=$1,Commit=${2:-main}" --query Command.CommandId --output text)"
  for _ in $(seq 1 120); do
    sleep 3
    status="$(aws ssm get-command-invocation --region "$region" --command-id "$command" --instance-id "$instance" \
      --query Status --output text 2>/dev/null || echo Pending)"
    case "$status" in Pending | InProgress | Delayed) ;; *) break ;; esac
  done
  result() { aws ssm get-command-invocation --region "$region" --command-id "$command" --instance-id "$instance" --query "$1" --output text; }
  result StandardOutputContent
  [ "$status" = Success ] && return
  echo "The server answered: $status" >&2
  result StandardErrorContent >&2
  return 1
}

case "$action" in
  up | down)
    login
    export TF_VAR_region="$region"
    export TF_VAR_allowed_cidr="${ALLOWED_CIDR:-$(curl -fsS https://checkip.amazonaws.com)/32}"
    terraform init -input=false >/dev/null
    if [ "$action" = down ]; then
      terraform destroy
      exit
    fi
    terraform apply
    echo
    echo "Shop:  $(terraform output -raw url)   (ready in about three minutes, only from $TF_VAR_allowed_cidr)"
    echo "Logs:  CloudWatch log group $(terraform output -raw log_group)"
    echo "To let GitHub deploy every push to main, run:"
    for pair in SHOP_DEPLOY_ROLE=deploy_role SHOP_INSTANCE_ID=instance_id SHOP_AWS_REGION=region; do
      echo "  gh variable set ${pair%%=*} --body '$(terraform output -raw "${pair##*=}")'"
    done
    ;;
  watch)
    # Sign-in keys last only minutes, so the CLI fetches new ones itself and then switches to the read-only role.
    folder="$(mktemp -d)"
    trap 'rm -rf "$folder"' EXIT
    cat >"$folder/config" <<CONFIG
[profile shop-login]
credential_process = env -u AWS_CONFIG_FILE -u AWS_PROFILE aws configure export-credentials --profile ${AWS_PROFILE:-cloudrca-login}
[profile shop-read]
role_arn = $(terraform output -raw read_role)
source_profile = shop-login
CONFIG
    env -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY -u AWS_SESSION_TOKEN \
      AWS_CONFIG_FILE="$folder/config" AWS_PROFILE=shop-read "${PYTHON:-python3}" ../scripts/watch_cloudwatch.py \
      --region "$region" --instance-id "$(terraform output -raw instance_id)" --api "${ROOTTRACE_URL:-http://localhost:8000}"
    ;;
  deploy | rollback | history)
    login
    send "$action" "${2:-main}"
    ;;
  *)
    sed -n '2,8p' "$(basename "$0")" >&2
    exit 2
    ;;
esac
