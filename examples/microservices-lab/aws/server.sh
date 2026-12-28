#!/bin/bash
# Installed on the server as /usr/local/bin/shop. Usage: shop deploy [main|<commit>] | rollback [<running commit>] | history
set -euo pipefail
repo="${SHOP_REPO:-/opt/roottrace}" python="${SHOP_PYTHON:-/opt/shop-python}/bin/python"
action="$1" commit="${2:-main}"

if [ ! -e "${SHOP_READY:-/var/lib/shop-ready}" ]; then
  echo "The server is still being set up. Try again in two minutes." >&2
  exit 1
fi
as_shop() { runuser -u shop -- "$@"; }
cd "$repo/examples/microservices-lab"

if [ "$action" = deploy ]; then
  as_shop git fetch -q origin main
  [ "$commit" = main ] && commit="$(as_shop git rev-parse origin/main)"
  if ! as_shop git merge-base --is-ancestor "$commit" origin/main; then
    echo "Only commits that are on main can be deployed." >&2
    exit 1
  fi
  # The deploy tool always comes from main, so an old or broken commit cannot bring its own.
  as_shop git checkout -q --detach origin/main
  # shortcut: rollback keeps the newer packages, reinstall there once requirements.txt starts changing
  # The whole pipe runs as shop: a pipe opened by root cannot be reopened through /dev/stdin.
  as_shop bash -o pipefail -c 'git show "$1:./requirements.txt" | "$2" -m pip install -q --disable-pip-version-check -r /dev/stdin' _ "$commit" "$python"
fi

export SHOP_GATEWAY_HOST=0.0.0.0
target=()
[ "$action" = deploy ] && target=("$commit")
[ "$action" = rollback ] && [ "$commit" != main ] && target=("$commit") # refuse if another commit is running
# Its own scope keeps the shop running after this command, or the agent that ran it, ends.
exec systemd-run --scope --quiet --uid=shop --gid=shop "$python" scripts/deploy.py "$action" ${target[@]+"${target[@]}"}
