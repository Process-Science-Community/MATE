#!/usr/bin/env bash
#
# Deploy the main branch to the VM, or go back one version. Run it on your laptop, connected
# to the dev VPN (docs/DEPLOY.md, "Updating a running deployment").
#
#   ./scripts/deploy.sh --prepare        # once, for an installation from before 2026-12-27
#   ./scripts/deploy.sh --dry-run        # all checks, and what would happen; changes nothing
#   ./scripts/deploy.sh                  # deploy
#   ./scripts/deploy.sh --rollback       # back to the version before
#     --interrupt-jobs   do not wait for running jobs; they end as failed
#     --restore-dump     with --rollback: put the databases back to where they were before the
#                        deployment. Everything entered since then is lost
#
# It deploys what is on GitHub's main and passed the "CI gate" there; it never pushes. The
# work is done on the VM by scripts/deploy-remote.sh, which this pipes over ssh.
#
# The target is not in this public repo. Put it in scripts/deploy.env (gitignored; copy
# scripts/deploy.env.example). DEPLOY_HOST=local runs it against DEPLOY_DIR on this machine.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
[[ -f "$here/deploy.env" ]] && source "$here/deploy.env"

die() { echo "✗ $*" >&2; exit 1; }

action=deploy interrupt=0 restore_dump=0
while (($#)); do
  case "$1" in
    --prepare) action=prepare ;;
    --dry-run) action=dry-run ;;
    --rollback) action=rollback ;;
    --interrupt-jobs) interrupt=1 ;;
    --restore-dump) restore_dump=1 ;;
    *) sed -n '3,19p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
  esac
  shift
done
if ((restore_dump)) && [[ "$action" != rollback ]]; then die "--restore-dump belongs to --rollback"; fi

[[ -n "${DEPLOY_HOST:-}" ]] || die "DEPLOY_HOST is not set. Copy scripts/deploy.env.example to scripts/deploy.env"
[[ "$DEPLOY_HOST" == local || -n "${DEPLOY_USER:-}" ]] || die "DEPLOY_USER is not set (scripts/deploy.env)"

sha=""
if [[ "$action" != rollback ]]; then
  cd "$here/.."
  branch="$(git rev-parse --abbrev-ref HEAD)"
  [[ "$branch" == main ]] || die "you are on '$branch'. Only main is deployed: merge first, then git switch main && git pull"
  [[ -z "$(git status --porcelain --untracked-files=no)" ]] || die "there are uncommitted changes, which would not be deployed"
  git fetch --quiet origin main
  sha="$(git rev-parse HEAD)"
  [[ "$sha" == "$(git rev-parse origin/main)" ]] || die "your main is not origin/main: git pull (or open a pull request for your commits)"

  command -v gh > /dev/null || die "gh is needed to read the CI result (https://cli.github.com)"
  # The newest run of the required check for exactly this commit.
  gate="$(gh api "repos/{owner}/{repo}/commits/$sha/check-runs?check_name=CI%20gate&filter=latest" \
    --jq '.check_runs | sort_by(.started_at) | last | if . == null then "missing" else (.conclusion // .status) end')" \
    || die "could not read the CI result of $sha"
  [[ "$gate" == success ]] || die "the CI gate of ${sha:0:12} is '$gate', not 'success'"
  echo "✓ main at ${sha:0:12}, CI gate passed"
fi

# The remote shell reads its whole program from stdin: settings, the shared functions, the work.
program() {
  printf 'MATE_DIR=%q ACTION=%q SHA=%q INTERRUPT_JOBS=%q RESTORE_DUMP=%q WAIT_JOBS_SECONDS=%q\n' \
    "${DEPLOY_DIR:-~/mate}" "$action" "$sha" "$interrupt" "$restore_dump" "${DEPLOY_WAIT_JOBS_SECONDS:-600}"
  # shellcheck disable=SC2016  # expanded there, not here
  echo 'case "$MATE_DIR" in "~/"*) MATE_DIR="$HOME/${MATE_DIR#??}" ;; esac'
  cat "$here/lib/ops.sh" "$here/prepare-upgrade.sh" "$here/deploy-remote.sh"
}
if [[ "$DEPLOY_HOST" == local ]]; then
  program | bash -s
else
  program | ssh -p "${DEPLOY_PORT:-22}" "$DEPLOY_USER@$DEPLOY_HOST" bash -s
fi

if [[ "$action" == dry-run || "$action" == prepare ]]; then exit 0; fi
url="${DEPLOY_PUBLIC_URL:-https://mate.uni-muenster.de}/health/ready"
for _ in 1 2 3 4 5 6; do
  if curl -fsS -m 10 -o /dev/null "$url" 2> /dev/null; then echo "✔ $url answers"; exit 0; fi
  sleep "${OPS_POLL_SECONDS:-5}"
done
# After a rollback to a version without a readiness check the older address is the right one.
if curl -fsS -m 10 -o /dev/null "${url%/ready}" 2> /dev/null; then echo "✔ ${url%/ready} answers"; exit 0; fi
die "the platform is ready on the VM, but $url does not answer from here: check the VPN, the proxy and the edge proxy"
