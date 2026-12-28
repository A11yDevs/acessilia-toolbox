#!/usr/bin/env bash
# ops.sh — Operations for the BHS cycle and the staging server
#
# The staging server runs from a clone of this repository: .env, var/ and
# docker-compose.staging.yml live in the clone, `git pull` (done by `track`)
# updates the scripts, and the containers run the images CI publishes on GHCR.
#
# Usage:
#   BHS (start/finish on a maintainer's machine with push access and an
#   authenticated `gh`; status anywhere, with git, curl and jq):
#     ./scripts/ops.sh bhs start <x.y.z>              cut release/x.y.z from develop
#     ./scripts/ops.sh bhs finish <x.y.z> [--cleanup] open the closing PRs / tag and clean up
#     ./scripts/ops.sh bhs status [<x.y.z>]           CI, image and PRs of the open releases
#
#   Staging server, in the clone:
#     ./scripts/ops.sh track [<branch>]               follow a branch (release/x.y.z or develop);
#                                                     without one, pull the tracked branch
#     ./scripts/ops.sh auto-update setup              start the stack and install the timer
#     ./scripts/ops.sh auto-update status             clone, timer, deployed image and health
#     ./scripts/ops.sh auto-update check              verify timer, recent runs and deployment
#                                                     (exit status 1 on a problem)
#     ./scripts/ops.sh auto-update start              update now (what the timer runs)
#     ./scripts/ops.sh auto-update migrate <old dir>  move an /opt/.../staging install here
#
# First install on the server:
#   git clone https://github.com/A11yDevs/acessilia-toolbox.git && cd acessilia-toolbox
#   cp .env.example .env    # fill in MINIO_ACCESS_KEY, MINIO_SECRET_KEY...
#   ./scripts/ops.sh auto-update setup

set -euo pipefail

REPO="A11yDevs/acessilia-toolbox"
PACKAGE="acessilia-toolbox"
IMAGE="ghcr.io/a11ydevs/acessilia-toolbox"
DEFAULT_BRANCH="develop"
COMPOSE_FILE="docker-compose.staging.yml"
COMPOSE_PROJECT="acessilia-toolbox-staging"
CONTAINER_NAME="acessilia-toolbox-staging"
HEALTH_URL="http://localhost:8002/v1/health"
UNIT="acessilia-toolbox-staging-update"
# Unit installed by the former setup-homologacao.sh, replaced by $UNIT.
LEGACY_UNIT="staging-update"
# Whether migrate keeps the compose project name of the running install. The
# Toolbox must, so compose takes over its named volumes (MinIO data, model
# caches); Acessilia keeps its data in ./var and moves to its own project.
KEEP_PROJECT_NAME=true
LEGACY_DESCRIPTION="Update acessilia-toolbox staging container"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$ROOT/.env"
STATUS_FILE="$ROOT/var/data/staging-status.json"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
# Seconds between timer runs; `check` reports a last check older than three
# intervals as stale.
UPDATE_INTERVAL=300

# Sessions opened with su (not a login) have no XDG_RUNTIME_DIR, so systemctl --user
# cannot find the user's systemd instance, which still runs (linger) under
# /run/user/<uid>.
RUN_USER_DIR="${OPS_RUN_USER_DIR:-/run/user}/$(id -u)"
if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "$RUN_USER_DIR" ]; then
  export XDG_RUNTIME_DIR="$RUN_USER_DIR"
  export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=${XDG_RUNTIME_DIR}/bus}"
fi

cd "$ROOT"

_usage() {
  sed -n '8,24p' "$0" | sed 's/^# \{0,1\}//'
}

_die() {
  echo "[ops] ❌ $*" >&2
  exit 1
}

_info() {
  echo "[ops] $*"
}

_need() {
  local cmd
  for cmd in "$@"; do
    command -v "$cmd" >/dev/null 2>&1 || _die "$cmd not found."
  done
}

_check_version() {
  [[ "${1:-}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || _die "expected a version x.y.z (e.g. 0.2.0), got '${1:-}'."
}

# ──────────────────────────────────────────────
# .env helpers
# ──────────────────────────────────────────────
_env_get() {
  # $1 = key, $2 = file (default: the clone's .env); prints the value of the
  # key's last assignment, unquoted
  local file="${2:-$ENV_FILE}"
  [ -f "$file" ] || return 0
  { grep -E "^$1=" "$file" || true; } | tail -1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//'
}

_env_set() {
  # $1 = key, $2 = value; an empty value removes the key. The file is
  # rewritten in place so its owner and mode are kept.
  local tmp
  tmp="$(mktemp)"
  { grep -vE "^$1=" "$ENV_FILE" || true; } > "$tmp"
  if [ -n "$2" ]; then
    echo "$1=$2" >> "$tmp"
  fi
  cat "$tmp" > "$ENV_FILE"
  rm -f "$tmp"
}

_require_env_file() {
  [ -f "$ENV_FILE" ] || _die "$ENV_FILE not found: create it with 'cp .env.example .env' and fill in the credentials."
}

_tracked_branch() {
  local branch
  branch="$(_env_get TRACK_BRANCH)"
  echo "${branch:-$DEFAULT_BRANCH}"
}

_pr_field() {
  # $1 = head, $2 = base, $3 = jq expression over the most recent PR that is open
  # or merged (as in _pr_state, one closed without a merge does not count)
  gh pr list -R "$REPO" --head "$1" --base "$2" --state all \
    --json number,state,mergeCommit --jq "map(select(.state == \"MERGED\" or .state == \"OPEN\")) | .[0] | $3"
}

_remote_tag_commit() {
  # $1 = tag; the commit it points to on origin (peeled when annotated), empty
  # when there is no such tag. A failed lookup fails instead of reading as "none".
  local refs
  refs="$(git ls-remote origin "refs/tags/$1" "refs/tags/$1^{}")" || return 1
  tail -1 <<< "$refs" | cut -f1
}

_warn_unless_ci_passed() {
  # $1 = commit of develop. Only a warning: the push of the release branch runs CI
  # again, and that is the run that counts for the release.
  local state=""
  if command -v curl >/dev/null 2>&1 && command -v jq >/dev/null 2>&1; then
    state="$(_gh_api "actions/workflows/ci.yml/runs?event=push&head_sha=$1" 2>/dev/null \
      | jq -r '.workflow_runs[0] | if . == null then "not run" else (.conclusion // .status) end')" || state=""
  fi
  case "$state" in
    success) _info "CI passed on develop (${1:0:7})." ;;
    "") _info "⚠️  Could not check the CI of develop (${1:0:7})." ;;
    *) _info "⚠️  The CI of develop (${1:0:7}) has not passed: ${state}." ;;
  esac
}

# ──────────────────────────────────────────────
# bhs start
# ──────────────────────────────────────────────
# Forks release/<version> from origin/develop and commits the version bump on
# it in a temporary worktree, so the current checkout is left untouched. Cut
# the Toolbox before Acessilia: Acessilia's CI checks a release branch against
# the capability contract of the Toolbox release of the same version.
_bhs_start() {
  local version="${1:-}" branch worktree
  _check_version "$version"
  _need git python3
  branch="release/${version}"

  _info "Fetching origin..."
  git fetch origin --quiet

  if git ls-remote --exit-code --heads origin "$branch" >/dev/null; then
    _die "branch ${branch} already exists on origin."
  fi
  if git ls-remote --exit-code --tags origin "v${version}" >/dev/null; then
    _die "tag v${version} already exists: ${version} has been released."
  fi

  _warn_unless_ci_passed "$(git rev-parse origin/develop)"

  worktree="$(mktemp -d "${TMPDIR:-/tmp}/bhs-worktree.XXXXXX")"
  # rm -rf covers a failed `git worktree add`: git does not know the directory
  # then, and `worktree remove` leaves it behind; prune drops the registration.
  # shellcheck disable=SC2064
  trap "git worktree remove --force '$worktree' >/dev/null 2>&1 || true; rm -rf '$worktree'; git worktree prune" EXIT
  git worktree add --quiet --detach "$worktree" origin/develop

  _info "Bumping ${PACKAGE} to ${version}..."
  python3 - "$worktree" "$PACKAGE" "$version" <<'EOF'
import re
import sys
from pathlib import Path

root, package, version = sys.argv[1:]
# Every place that states the package version; the API, MCP and CLI report
# __version__, and docs/openapi.json must match what the API publishes.
edits = [
    (Path(root, "pyproject.toml"), r'(?m)^(version = ")[^"]*(")'),
    (
        Path(root, "uv.lock"),
        rf'(\[\[package\]\]\nname = "{re.escape(package)}"\nversion = ")[^"]*(")',
    ),
    (
        Path(root, "src", package.replace("-", "_"), "__init__.py"),
        r'(?m)^(__version__ = ")[^"]*(")',
    ),
    (Path(root, "docs", "openapi.json"), r'(?s)("info": \{.*?"version": ")[^"]*(")'),
]
for path, pattern in edits:
    text, count = re.subn(pattern, rf"\g<1>{version}\g<2>", path.read_text(), count=1)
    if count != 1:
        sys.exit(f"version of {package} not found in {path.name}")
    path.write_text(text)
EOF

  if ! git -C "$worktree" diff --quiet; then
    git -C "$worktree" commit --quiet -am "chore(release): bump to ${version}"
  fi

  _info "Publishing ${branch} (forked from origin/develop)..."
  git -C "$worktree" push --quiet origin "HEAD:refs/heads/${branch}"

  echo ""
  _info "✅ BHS cycle started: ${branch}"
  echo ""
  echo "Next steps:"
  echo "  1. On the staging server, in the clone: ./scripts/ops.sh track ${branch} (before Acessilia)"
  echo "  2. fix/* PRs that fix bugs found in staging target ${branch}."
  echo "  3. feat/*, refactor/* and other PRs keep targeting develop."
  echo "  4. When the cycle ends: ./scripts/ops.sh bhs finish ${version}"
}

# ──────────────────────────────────────────────
# bhs finish
# ──────────────────────────────────────────────
# The release replaces main: release/x.y.z -> main must be merged with "Create
# a merge commit". Fixes reach develop through chore/sync-release-x.y.z, forked
# from the release, so conflicts are resolved there without bringing develop
# into the release. Running it again carries later fixes over to the sync
# branch. Close the Toolbox before Acessilia: Acessilia's CI on main checks the
# contract published on this repository's main.
_bhs_finish() {
  local version="${1:-}" mode="${2:-open}" branch sync_branch tag merge_sha parents
  _check_version "$version"
  [[ "$mode" =~ ^(open|--cleanup)$ ]] || _die "unknown option '$mode' (expected --cleanup)."
  command -v gh >/dev/null 2>&1 \
    || _die "gh not found: bhs finish runs on a maintainer's machine with an authenticated GitHub CLI."
  _need git
  branch="release/${version}"
  sync_branch="chore/sync-release-${version}"
  tag="v${version}"

  git fetch origin --quiet --prune

  if [ "$mode" = "--cleanup" ]; then
    # A single-branch clone may not have main/develop remote-tracking refs.
    # Recheck the current release head, not only the state of older merged PRs.
    git fetch origin --quiet \
      "refs/heads/main:refs/remotes/origin/main" \
      "refs/heads/develop:refs/remotes/origin/develop" \
      "refs/heads/${branch}:refs/remotes/origin/${branch}"

    _info "Checking the PRs of ${branch}..."
    local main_state develop_state tag_sha answer
    main_state=$(_pr_field "$branch" main '.state // "NONE"')
    develop_state=$(_pr_field "$sync_branch" develop '.state // "NONE"')
    echo "  main:    ${main_state}"
    echo "  develop: ${develop_state}"

    # A release that took no fix has nothing to carry over, so no sync PR exists.
    if [[ ! "$develop_state" =~ ^(MERGED|OPEN)$ ]] && git merge-base --is-ancestor "origin/${branch}" origin/develop; then
      echo "           (no sync PR needed: develop already contains ${branch})"
      develop_state=MERGED
    fi
    if [ "$main_state" != "MERGED" ] || [ "$develop_state" != "MERGED" ]; then
      _die "PR(s) still pending. Wait for approval/merge before cleaning up."
    fi

    merge_sha=$(_pr_field "$branch" main '.mergeCommit.oid')
    git merge-base --is-ancestor "origin/${branch}" origin/develop \
      || _die "develop lacks fixes from ${branch}; run bhs finish ${version} again and merge the updated sync PR."
    git merge-base --is-ancestor "origin/${branch}" origin/main \
      || _die "main lacks fixes from ${branch}; review and merge the updated release PR before cleanup."
    git merge-base --is-ancestor "origin/${branch}" "$merge_sha" \
      || _die "the recorded main merge lacks fixes from ${branch}; do not tag an older release merge."
    git merge-base --is-ancestor "$merge_sha" origin/main \
      || _die "the recorded release merge is not in main; inspect its history before cleanup."
    parents=$(gh api "repos/$REPO/commits/$merge_sha" --jq '.parents | length')
    if [ "$parents" != "2" ]; then
      _die "${branch} reached main without a merge commit (squash/rebase); tag and delete the branch yourself after checking main."
    fi

    tag_sha="$(_remote_tag_commit "$tag")" || _die "could not read the tags of origin; nothing was changed."
    if [ -n "$tag_sha" ] && [ "$tag_sha" != "$merge_sha" ]; then
      _die "tag ${tag} points to ${tag_sha:0:7}, not to the merge of the release into main (${merge_sha:0:7}); nothing was changed. Check who created it before going on."
    fi

    # The staging server cannot be reached from here, and deleting the branch it
    # tracks stops its updates.
    _info "⚠️  Staging must already track ${DEFAULT_BRANCH} (on the server: ./scripts/ops.sh track ${DEFAULT_BRANCH}): ${branch} is about to be deleted."
    if [ -t 0 ]; then
      read -r -p "[ops] Does staging track ${DEFAULT_BRANCH}? [y/N] " answer || answer=""
      [[ "$answer" =~ ^[Yy]$ ]] || _die "nothing was changed."
    fi

    if [ -n "$tag_sha" ]; then
      _info "Tag ${tag} already exists on origin, at the release merge."
    else
      _info "Tagging ${tag} at ${merge_sha:0:7} (merge of the release into main)..."
      # Straight to origin: a local tag left by a failed push would block a rerun.
      git push origin "${merge_sha}:refs/tags/${tag}"
    fi

    _info "✅ Release merged. Deleting ${branch} and ${sync_branch}..."
    git push origin --delete "$branch" || echo "  (remote branch ${branch} already deleted)"
    git push origin --delete "$sync_branch" || echo "  (remote branch ${sync_branch} already deleted)"
    git branch -D "$branch" 2>/dev/null || true

    echo ""
    echo "Production stays pinned: follow docs/production-deployment.md; publishing ${tag} does not promote it."
    return 0
  fi

  if ! git ls-remote --exit-code --heads origin "$branch" >/dev/null; then
    _die "branch ${branch} does not exist on origin."
  fi

  _info "Opening the BHS closing PRs for ${branch}..."

  local main_state create_main_pr=true
  main_state=$(_pr_field "$branch" main '.state // "NONE"')
  if [ "$main_state" = "OPEN" ]; then
    echo "  PR ${branch} -> main already open."
    create_main_pr=false
  elif [ "$main_state" = "MERGED" ]; then
    git fetch origin --quiet "refs/heads/main:refs/remotes/origin/main"
    if git merge-base --is-ancestor "origin/${branch}" origin/main; then
      echo "  main already contains ${branch}; only the sync may need reopening."
      create_main_pr=false
    fi
  fi
  if [ "$create_main_pr" = true ]; then
    gh pr create -R "$REPO" \
      --head "$branch" --base main \
      --title "release: ${version}" \
      --body "Closes the BHS cycle of \`${branch}\`: the release replaces \`main\`.

Merge with **Create a merge commit** (not squash/rebase). After the merge, \`./scripts/ops.sh bhs finish ${version} --cleanup\` creates the \`${tag}\` tag (see CONTRIBUTING.md section 6)."
  fi

  # Nothing to carry over (no fix yet, or all of them already merged): GitHub
  # refuses a PR without commits, and --cleanup does not ask for one.
  git fetch origin --quiet "refs/heads/develop:refs/remotes/origin/develop"
  if git merge-base --is-ancestor "origin/${branch}" origin/develop; then
    echo "  develop already contains ${branch}; no sync PR needed."
    _bhs_finish_next_steps "$version"
    return 0
  fi

  # Moves the sync branch up to the release by fast-forward only: when it
  # already holds conflict resolutions, they are not overwritten.
  if ! git push --quiet origin "refs/remotes/origin/${branch}:refs/heads/${sync_branch}"; then
    echo "  ⚠️  ${sync_branch} diverged from the release (conflicts resolved on it?)."
    echo "     Bring the new fixes with: git checkout ${sync_branch} && git merge origin/${branch}"
  fi

  if [ "$(_pr_field "$sync_branch" develop '.state // "NONE"')" = "OPEN" ]; then
    echo "  PR ${sync_branch} -> develop already open."
  else
    gh pr create -R "$REPO" \
      --head "$sync_branch" --base develop \
      --title "chore(release): carry ${branch} fixes over to develop" \
      --body "Carries the fixes accumulated during the \`${branch}\` BHS over to \`develop\`.

Merge with **Create a merge commit** (not squash/rebase): \`develop\` and \`main\` must share the release commits so future releases retain their common ancestry.

Resolve conflicts on this branch (\`${sync_branch}\`), never on \`${branch}\`: the release goes to \`main\` and must not take in \`develop\`."
  fi

  _bhs_finish_next_steps "$version"
}

_bhs_finish_next_steps() {
  echo ""
  _info "Once the closing PRs are reviewed and merged:"
  echo "  1. On the staging server, in the clone: ./scripts/ops.sh track ${DEFAULT_BRANCH}"
  echo "  2. Here: ./scripts/ops.sh bhs finish $1 --cleanup"
}

# ──────────────────────────────────────────────
# bhs status
# ──────────────────────────────────────────────
_gh_api() {
  # $1 = path under the repository. GitHub's REST API without the GitHub CLI,
  # so bhs status also runs on the staging server. The repositories are
  # public; a token (GITHUB_TOKEN, or GHCR_TOKEN from .env) only raises the
  # rate limit.
  local token auth=()
  token="${GITHUB_TOKEN:-$(_env_get GHCR_TOKEN)}"
  if [ -n "$token" ]; then
    auth=(-H "Authorization: token ${token}")
  fi
  curl -fsS ${auth[@]+"${auth[@]}"} -H "Accept: application/vnd.github+json" \
    "https://api.github.com/repos/${REPO}/$1"
}

_pr_state() {
  # $1 = head branch, $2 = base branch; state of the most recent PR. One closed
  # without a merge closes nothing, and may belong to an earlier branch of the
  # same name, so it does not count.
  _gh_api "pulls?state=all&head=${REPO%%/*}:$1&base=$2" \
    | jq -r 'map(select(.merged_at or .state == "open")) | .[0]
        | if . == null then "NONE" elif .merged_at then "MERGED" else "OPEN" end'
}

_image_state() {
  # $1 = image reference. Only the registry saying so means "not published": a
  # missing login or an outage fails the same command.
  local error
  if error="$(docker manifest inspect "$1" 2>&1 >/dev/null)"; then
    echo "published"
    return 0
  fi
  case "$error" in
    *"no such manifest"* | *"manifest unknown"*) echo "not published yet" ;;
    *) echo "could not be checked (is docker logged in to ghcr.io?)" ;;
  esac
}

_bhs_status() {
  local branches branch sha version
  _need git curl jq
  git fetch origin --quiet --prune

  if [ -n "${1:-}" ]; then
    _check_version "$1"
    branches="release/$1"
  else
    branches=$(git ls-remote --heads origin 'release/*' | sed 's|.*refs/heads/||')
  fi
  if [ -z "$branches" ]; then
    _info "No open release branch."
    return 0
  fi

  for branch in $branches; do
    sha=$(git ls-remote --heads origin "$branch" | cut -f1)
    if [ -z "$sha" ]; then
      echo "## ${branch}: does not exist on origin"
      continue
    fi
    version="${branch#release/}"
    echo "## ${branch} @ ${sha:0:7}"
    echo "  Workflows on this commit:"
    _gh_api "actions/runs?branch=${branch}&head_sha=${sha}" \
      | jq -r '.workflow_runs | if length == 0 then "    (none yet)" else .[] | "    \(.name): \(.status) \(.conclusion // "-")" end'
    if command -v docker >/dev/null 2>&1; then
      echo "  Image: ${IMAGE}:sha-${sha:0:7} $(_image_state "${IMAGE}:sha-${sha:0:7}")"
    fi
    echo "  Open PRs into ${branch}:"
    _gh_api "pulls?state=open&base=${branch}" \
      | jq -r 'if length == 0 then "    (none)" else .[] | "    #\(.number) \(.head.ref): \(.title)" end'
    echo "  Closing PRs: main $(_pr_state "$branch" main), develop $(_pr_state "chore/sync-release-${version}" develop)"
  done
}

# ──────────────────────────────────────────────
# track
# ──────────────────────────────────────────────
# The clone's branch and TRACK_BRANCH must move together: the scripts and the
# compose file come from the clone, the image from TRACK_BRANCH. TRACK_TAG is
# written too, so a plain `docker compose` in the clone uses the same image.
_check_trackable() {
  # $1 = branch; fails unless the clone can switch to it
  local branch="$1"
  if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    _die "the clone has local changes to tracked files; commit, stash or discard them first."
  fi
  git fetch origin --quiet --prune
  git ls-remote --exit-code --heads origin "$branch" >/dev/null \
    || _die "branch ${branch} does not exist on origin."
  # The timer runs scripts/ops.sh from the clone; a branch without it (develop
  # before the release is carried over) would leave the timer broken.
  git cat-file -e "origin/${branch}:scripts/ops.sh" 2>/dev/null \
    || _die "origin/${branch} has no scripts/ops.sh yet (merge the release's sync PR into it first)."
  # A branch deleted and cut again under the same name leaves the old one here:
  # checking it out would leave the clone on it, with the pull refused.
  if git show-ref --verify --quiet "refs/heads/${branch}" \
    && ! git merge-base --is-ancestor "refs/heads/${branch}" "origin/${branch}"; then
    _die "the clone's own ${branch} has commits that origin's does not (an earlier branch of the same name?); nothing was changed. Compare them with 'git log origin/${branch}..${branch} --', put it aside with 'git branch -m ${branch} old-${branch//\//-}' and run again."
  fi
}

_track_checkout() {
  local branch="$1"
  _require_env_file
  _check_trackable "$branch"
  git checkout --quiet "$branch"
  # Not `git pull`: a local branch may have no upstream configured.
  git merge --quiet --ff-only "origin/${branch}"

  if [ "$branch" = "$DEFAULT_BRANCH" ]; then
    _env_set TRACK_BRANCH ""
    _env_set TRACK_TAG ""
  else
    _env_set TRACK_BRANCH "$branch"
    _env_set TRACK_TAG "${branch//\//-}"
  fi
  _info "Clone on ${branch} ($(git rev-parse --short HEAD)); staging tracks ${branch}."
}

_track() {
  # Without a branch, pulls the one already tracked (updates the scripts).
  local branch="${1:-}"
  _require_project
  _track_checkout "${branch:-$(_tracked_branch)}"
  # A new process: the checkout above may have updated this script. It waits for
  # an update that the timer already started, instead of skipping its own.
  UPDATE_LOCK_WAIT="${OPS_LOCK_TIMEOUT:-600}" "$ROOT/scripts/ops.sh" auto-update start
  _wait_until_up
}

_services_up() {
  # Asks of the sidecars what _check_sidecars does, or the wait would end on one
  # that the check right after it reports.
  local sidecars name state health
  curl -fsS --max-time 5 "$HEALTH_URL" >/dev/null 2>&1 || return 1
  sidecars="$(_sidecars)" || return 1
  while IFS='|' read -r name _ state health; do
    [ -n "$name" ] || continue
    [ "$state" = running ] && [ "$health" != starting ] && [ "$health" != unhealthy ] || return 1
  done <<< "$sidecars"
}

# `compose up -d` returns before the services answer; a `check` right after it
# would report them as down.
_wait_until_up() {
  local limit="${OPS_STARTUP_TIMEOUT:-600}" deadline
  [ "$limit" -gt 0 ] || return 0
  deadline=$((SECONDS + limit))
  _info "Waiting for the services to answer (up to ${limit} s)..."
  until _services_up; do
    [ "$SECONDS" -lt "$deadline" ] \
      || _die "the services did not answer within ${limit} s: see ./scripts/ops.sh auto-update check"
    sleep "${OPS_STARTUP_POLL:-5}"
  done
  _info "✅ Services up."
}

# ──────────────────────────────────────────────
# auto-update
# ──────────────────────────────────────────────
_require_project() {
  # Fails unless .env names this clone's compose project and no other
  # project owns the container.
  local project
  _require_env_file
  project="$(_env_get COMPOSE_PROJECT_NAME)"
  [ -n "$project" ] \
    || _die "COMPOSE_PROJECT_NAME is not set in .env: run ./scripts/ops.sh auto-update setup (or migrate <old dir>) first."
  _check_project "$project"
}

_auto_update_start() {
  local head tracked
  _require_project
  head="$(git rev-parse --abbrev-ref HEAD)"
  tracked="$(_tracked_branch)"
  if [ "$head" != "$tracked" ]; then
    _info "⚠️  The clone is on ${head} but staging tracks ${tracked}: run ./scripts/ops.sh track ${tracked}"
  fi
  unset DEPLOY_DIR
  export STAGING_DIR="$ROOT"
  exec "$ROOT/scripts/staging-update.sh"
}

_disable_legacy_unit() {
  local service="$UNIT_DIR/${LEGACY_UNIT}.service"
  [ -f "$service" ] && grep -qx "Description=${LEGACY_DESCRIPTION}" "$service" || return 0
  _info "Disabling the ${LEGACY_UNIT} timer installed by the former setup-homologacao.sh..."
  # Deleting the files of a timer that is still loaded would leave it firing
  # the old install's update.
  systemctl --user disable --now "${LEGACY_UNIT}.timer" \
    || _die "could not disable ${LEGACY_UNIT}.timer; it keeps updating the old install until it is."
  systemctl --user stop "${LEGACY_UNIT}.service" 2>/dev/null || true
  rm -f "$service" "$UNIT_DIR/${LEGACY_UNIT}.timer"
  systemctl --user daemon-reload
}

# The timer runs as this user: it needs the Docker daemon, and linger to keep
# running after logout. Granting either takes root, which this script never
# asks for: run it as root yourself if that is what you want.
_check_host() {
  local user
  user="$(id -un)"
  docker info >/dev/null 2>&1 \
    || _die "${user} cannot reach the Docker daemon (as root: usermod -aG docker ${user}, then log in again)."
  systemctl --user show-environment >/dev/null 2>&1 \
    || _die "cannot reach the systemd user instance of ${user}: log in as ${user} directly (e.g. ssh), or have linger enabled (as root: loginctl enable-linger ${user})."
  if ! loginctl show-user "$user" 2>/dev/null | grep -q 'Linger=yes'; then
    _info "⚠️  Linger is off for ${user}: the timer stops when ${user} logs out (as root: loginctl enable-linger ${user})."
  fi
}

_container_label() {
  # $1 = label; value on the running ${CONTAINER_NAME} container, if any
  docker inspect "$CONTAINER_NAME" --format "{{ index .Config.Labels \"$1\" }}" 2>/dev/null || true
}

# "<name>|<image>|<state>|<health>" of each sidecar container of this install that
# runs an image published by CI. Locally built sidecars are left to whoever set
# their *_IMAGE. Fails when Docker does not answer.
_sidecars() {
  local ids listed
  ids="$(docker ps -a -q --filter "label=com.docker.compose.project=$(_env_get COMPOSE_PROJECT_NAME)" 2>/dev/null)" \
    || return 1
  [ -n "$ids" ] || return 0
  # shellcheck disable=SC2086
  listed="$(docker inspect $ids --format \
    '{{.Name}}|{{.Config.Image}}|{{.State.Status}}|{{with .State.Health}}{{.Status}}{{end}}' 2>/dev/null)" \
    || return 1
  { grep -F "|${IMAGE}-" <<< "$listed" || true; } | sed 's|^/||'
}

# The updater keeps the sidecars on the commit of the Toolbox; one left behind
# or down would otherwise only show up in a job.
_check_sidecars() {
  # $1 = expected image tag
  local sidecars name image state health bad=0 count=0
  if ! sidecars="$(_sidecars)"; then
    _check_problem "Docker did not list the sidecars"
    return 0
  fi
  while IFS='|' read -r name image state health; do
    [ -n "$name" ] || continue
    count=$((count + 1))
    if [ "${image##*:}" != "$1" ]; then
      _check_problem "sidecar ${name} runs ${image}, expected tag $1"
      bad=1
    elif [ "$state" != running ] || [ "$health" = unhealthy ]; then
      _check_problem "sidecar ${name} is ${state}${health:+ (${health})}: docker logs ${name}"
      bad=1
    elif [ "$health" = starting ]; then
      _check_warn "sidecar ${name} is still starting"
      bad=1
    fi
  done <<< "$sidecars"
  if [ "$count" = 0 ]; then
    _check_warn "no sidecar container runs an image published by CI"
  elif [ "$bad" = 0 ]; then
    _check_ok "${count} sidecar(s) on ${1}"
  fi
}

# A container of the same name in another compose project makes every
# `compose up` here fail with a name conflict; say which install owns it.
_check_project() {
  local project="$1" running dir
  running="$(_container_label com.docker.compose.project)"
  [ -z "$running" ] || [ "$running" = "$project" ] && return 0
  dir="$(_container_label com.docker.compose.project.working_dir)"
  _die "${CONTAINER_NAME} belongs to compose project '${running}' (${dir:-unknown dir}), not to '${project}': move that install here with ./scripts/ops.sh auto-update migrate ${dir:-<its dir>}, or set COMPOSE_PROJECT_NAME=${running} in .env if it is this clone's."
}

_auto_update_setup() {
  local tracked
  _need docker jq git curl systemctl
  docker compose version >/dev/null 2>&1 || _die "Docker Compose not found."
  _require_env_file
  _check_host

  # A fixed project name keeps the containers and volumes independent of the
  # clone's directory name.
  local project
  project="$(_env_get COMPOSE_PROJECT_NAME)"
  project="${project:-$COMPOSE_PROJECT}"
  _check_project "$project"
  if [ -z "$(_env_get COMPOSE_PROJECT_NAME)" ]; then
    _env_set COMPOSE_PROJECT_NAME "$project"
  fi
  chmod 600 "$ENV_FILE"

  if ! grep -q 'ghcr.io' ~/.docker/config.json 2>/dev/null; then
    _info "⚠️  Not logged in to ghcr.io; if pulls fail, run:"
    echo "     echo <token> | docker login ghcr.io -u <github-user> --password-stdin"
  fi

  _disable_legacy_unit

  tracked="$(_tracked_branch)"
  _info "Starting the stack (${tracked})..."
  export TRACK_TAG="${tracked//\//-}"
  docker compose -f "$COMPOSE_FILE" pull
  docker compose -f "$COMPOSE_FILE" up -d

  mkdir -p "$UNIT_DIR"
  cat > "$UNIT_DIR/${UNIT}.service" <<SERVICE
[Unit]
Description=Update ${COMPOSE_PROJECT} from GHCR

[Service]
Type=oneshot
ExecStart=${ROOT}/scripts/ops.sh auto-update start
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
SERVICE

  cat > "$UNIT_DIR/${UNIT}.timer" <<TIMER
[Unit]
Description=Check ${COMPOSE_PROJECT} updates every $((UPDATE_INTERVAL / 60)) minutes

[Timer]
OnBootSec=30s
OnUnitActiveSec=${UPDATE_INTERVAL}s

[Install]
WantedBy=timers.target
TIMER

  systemctl --user daemon-reload
  systemctl --user enable --now "${UNIT}.timer"

  echo ""
  _info "✅ Auto-update installed: ${UNIT}.timer checks ${tracked} every 5 minutes."
  echo "  Status: ./scripts/ops.sh auto-update status"
}

CHECK_PROBLEMS=0
CHECK_WARNINGS=0

_check_ok() {
  echo "  ✅ $*"
}

_check_warn() {
  echo "  ⚠️  $*"
  CHECK_WARNINGS=$((CHECK_WARNINGS + 1))
}

_check_problem() {
  echo "  ❌ $*"
  CHECK_PROBLEMS=$((CHECK_PROBLEMS + 1))
}

_unit_property() {
  # $1 = unit, $2 = property
  systemctl --user show "$1" -p "$2" --value 2>/dev/null || true
}

# Pass/fail counterpart of `status`, usable from monitoring: every line is a
# verdict, and the exit status is 1 when anything needs fixing.
_auto_update_check() {
  local user exec_start enabled active result code exited checked age latest running
  local head tracked project image tag behind
  user="$(id -un)"
  tracked="$(_tracked_branch)"

  echo "Timer (${UNIT}.timer):"
  if ! systemctl --user show-environment >/dev/null 2>&1; then
    _check_problem "cannot reach the systemd user instance of ${user} (log in directly, or enable linger)"
  else
    exec_start="$(grep -E '^ExecStart=' "$UNIT_DIR/${UNIT}.service" 2>/dev/null || true)"
    if [ "$exec_start" = "ExecStart=${ROOT}/scripts/ops.sh auto-update start" ]; then
      _check_ok "runs ${ROOT}/scripts/ops.sh"
    elif [ -z "$exec_start" ]; then
      _check_problem "not installed: run ./scripts/ops.sh auto-update setup"
    else
      _check_problem "runs ${exec_start#ExecStart=}, not this clone: run ./scripts/ops.sh auto-update setup"
    fi
    if [ "$(_unit_property "${UNIT}.service" NeedDaemonReload)" = yes ]; then
      _check_warn "unit files changed since systemd loaded them: systemctl --user daemon-reload"
    fi
    enabled="$(systemctl --user is-enabled "${UNIT}.timer" 2>/dev/null || true)"
    active="$(systemctl --user is-active "${UNIT}.timer" 2>/dev/null || true)"
    if [ "$enabled" = enabled ] && [ "$active" = active ]; then
      _check_ok "enabled and active; next run $(_unit_property "${UNIT}.timer" NextElapseUSecRealtime)"
    else
      _check_problem "timer is ${enabled:-unknown}/${active:-unknown}: systemctl --user enable --now ${UNIT}.timer"
    fi
    if [ "$(systemctl --user is-active "${LEGACY_UNIT}.timer" 2>/dev/null || true)" = active ]; then
      _check_problem "the old ${LEGACY_UNIT}.timer is still active and updates another install: systemctl --user disable --now ${LEGACY_UNIT}.timer"
    fi
    if loginctl show-user "$user" 2>/dev/null | grep -q 'Linger=yes'; then
      _check_ok "linger on: the timer keeps running after logout"
    else
      _check_warn "linger off: the timer stops when ${user} logs out (as root: loginctl enable-linger ${user})"
    fi
  fi

  echo ""
  echo "Runs:"
  exited="$(_unit_property "${UNIT}.service" ExecMainExitTimestamp)"
  result="$(_unit_property "${UNIT}.service" Result)"
  code="$(_unit_property "${UNIT}.service" ExecMainStatus)"
  if [ -z "$exited" ]; then
    _check_warn "the update has not run yet"
  elif [ "$result" = success ] && [ "${code:-0}" = 0 ]; then
    _check_ok "last run succeeded (${exited})"
  else
    _check_problem "last run failed at ${exited} (result ${result:-?}, exit ${code:-?}): see journalctl --user -u ${UNIT}.service, or run ./scripts/ops.sh auto-update start"
  fi
  if [ ! -f "$STATUS_FILE" ]; then
    _check_problem "no ${STATUS_FILE#"$ROOT"/} yet: the update never got as far as checking GitHub"
  else
    checked="$(jq -r '.last_check // empty | fromdateiso8601' "$STATUS_FILE" 2>/dev/null || true)"
    if [ -z "$checked" ]; then
      _check_problem "${STATUS_FILE#"$ROOT"/} has no valid last_check"
    else
      age=$(( $(date -u +%s) - checked ))
      if [ "$age" -gt $((UPDATE_INTERVAL * 3)) ]; then
        _check_problem "last check $((age / 60)) min ago, longer than three timer intervals"
      else
        _check_ok "last check $((age / 60)) min ago"
      fi
    fi
    latest="$(jq -r '.latest_sha // empty' "$STATUS_FILE")"
    running="$(jq -r '.running_sha // empty' "$STATUS_FILE")"
    if [ -n "$latest" ] && [ "$latest" = "$running" ]; then
      _check_ok "running the latest commit of ${tracked} (${latest:0:7})"
    elif [ -n "$latest" ]; then
      _check_warn "latest commit ${latest:0:7} of ${tracked} not deployed yet (its image may still be building)"
    else
      _check_warn "the last check could not read the latest commit from GitHub"
    fi
  fi

  echo ""
  echo "Deployment:"
  head="$(git rev-parse --abbrev-ref HEAD)"
  if [ "$head" = "$tracked" ]; then
    _check_ok "clone on ${tracked}, the tracked branch"
  else
    _check_problem "clone on ${head}, but staging tracks ${tracked}: ./scripts/ops.sh track ${tracked}"
  fi
  if git fetch origin --quiet "$head" 2>/dev/null; then
    behind="$(git rev-list --count "HEAD..origin/${head}")"
    if [ "$behind" != 0 ]; then
      _check_warn "clone ${behind} commit(s) behind origin/${head}: ./scripts/ops.sh track"
    fi
  fi
  project="$(_env_get COMPOSE_PROJECT_NAME)"
  if [ -z "$(_container_label com.docker.compose.project)" ]; then
    _check_problem "container ${CONTAINER_NAME} does not exist: ./scripts/ops.sh auto-update setup"
  else
    if [ "$(_container_label com.docker.compose.project)" = "$project" ] && [ -n "$project" ]; then
      _check_ok "container ${CONTAINER_NAME} belongs to compose project '${project}'"
    else
      _check_problem "container ${CONTAINER_NAME} belongs to project '$(_container_label com.docker.compose.project)', .env says '${project}'"
    fi
    if [ "$(docker inspect "$CONTAINER_NAME" --format '{{.State.Running}}' 2>/dev/null || true)" != true ]; then
      _check_problem "container ${CONTAINER_NAME} is not running"
    fi
    tag="${tracked//\//-}"
    image="$(docker inspect "$CONTAINER_NAME" --format '{{.Config.Image}}' 2>/dev/null || true)"
    if [ "$image" = "${IMAGE}:${tag}" ]; then
      _check_ok "image ${image}"
    else
      _check_problem "image ${image:-unknown}, expected ${IMAGE}:${tag}"
    fi
  fi
  _check_sidecars "${tracked//\//-}"
  if curl -fsS --max-time 5 "$HEALTH_URL" >/dev/null 2>&1; then
    _check_ok "health endpoint answers (${HEALTH_URL})"
  else
    _check_problem "health endpoint does not answer (${HEALTH_URL})"
  fi

  echo ""
  if [ "$CHECK_PROBLEMS" -gt 0 ]; then
    _info "❌ ${CHECK_PROBLEMS} problem(s), ${CHECK_WARNINGS} warning(s)."
    return 1
  fi
  _info "✅ Auto-update OK (${CHECK_WARNINGS} warning(s))."
}

_auto_update_status() {
  local head tracked behind
  head="$(git rev-parse --abbrev-ref HEAD)"
  tracked="$(_tracked_branch)"

  echo "Clone:     ${ROOT}"
  echo "Branch:    ${head} @ $(git rev-parse --short HEAD)"
  if git fetch origin --quiet "$head" 2>/dev/null; then
    behind="$(git rev-list --count "HEAD..origin/${head}")"
    if [ "$behind" != "0" ]; then
      echo "           ${behind} commit(s) behind origin/${head}: run ./scripts/ops.sh track ${tracked}"
    fi
  fi
  echo "Tracks:    ${tracked}"
  if [ "$head" != "$tracked" ]; then
    echo "           ⚠️  differs from the clone's branch: run ./scripts/ops.sh track ${tracked}"
  fi

  echo ""
  echo "Timer:     $(systemctl --user is-active "${UNIT}.timer" 2>/dev/null || true)"
  systemctl --user show "${UNIT}.service" -p Result -p ExecMainExitTimestamp 2>/dev/null \
    | sed 's/^/           /' || true

  echo ""
  echo "Last check (${STATUS_FILE#"$ROOT"/}):"
  if [ -f "$STATUS_FILE" ]; then
    jq . "$STATUS_FILE" | sed 's/^/  /'
  else
    echo "  (none yet)"
  fi

  echo ""
  echo "Health (${HEALTH_URL}):"
  curl -fsS --max-time 5 "$HEALTH_URL" 2>/dev/null \
    | jq 'with_entries(select(.key | IN("status", "image_tag", "git_commit", "up_to_date", "update_available")))' 2>/dev/null \
    | sed 's/^/  /' || echo "  (unreachable)"

  echo ""
  echo "Recent runs:"
  journalctl --user -u "${UNIT}.service" -n 10 --no-pager -o cat 2>/dev/null | sed 's/^/  /' || true
}

_warn_shared_project() {
  # $1 = compose project; warns about containers of other stacks in it, which
  # `compose down --remove-orphans` here would delete
  local ours others
  ours="$(docker compose -f "$COMPOSE_FILE" config --services 2>/dev/null || true)"
  others="$(docker ps -a --filter "label=com.docker.compose.project=$1" \
    --format '{{.Names}} {{.Label "com.docker.compose.service"}}' 2>/dev/null \
    | while read -r name service; do
        grep -qx "$service" <<<"$ours" || echo "$name"
      done)"
  [ -n "$others" ] || return 0
  _info "⚠️  Compose project '$1' also holds containers of another stack: $(echo "$others" | tr '\n' ' ')"
  _info "    Move that stack to its own project, and never run --remove-orphans here meanwhile."
}

_unreadable() {
  # $1 = path; prints what under it the current user cannot read
  find "$1" -print 2>/dev/null | while IFS= read -r path; do
    [ -L "$path" ] && continue
    if [ -d "$path" ]; then
      { [ -r "$path" ] && [ -x "$path" ]; } || echo "$path"
    else
      [ -r "$path" ] || echo "$path"
    fi
  done
}

# Moves an install made by the former setup-homologacao.sh (scripts copied to
# /opt/.../scripts, .env and var/ in /opt/.../staging) into this clone.
# Everything is checked before anything changes, so a refusal leaves the old
# install running as it was, and a rerun after a failure resumes it. The old
# directory is never modified.
_auto_update_migrate() {
  local old="${1:-}" project branch unreadable user
  [ -n "$old" ] && [ -d "$old" ] || _die "usage: $0 auto-update migrate <old staging dir>   (e.g. /opt/a9a-toolbox/staging)"
  old="$(cd "$old" && pwd)"
  [ "$old" != "$ROOT" ] || _die "$old is this clone."
  user="$(id -un)"

  [ -f "$old/.env" ] || _die "$old/.env not found."
  unreadable="$(_unreadable "$old/.env"; if [ -d "$old/var" ]; then _unreadable "$old/var"; fi)"
  if [ -n "$unreadable" ]; then
    _die "${user} cannot read these files of the old install (first 10):
$(echo "$unreadable" | head -10)
Give ${user} read access to them (as root) and run again; nothing was changed."
  fi
  if [ -f "$ENV_FILE" ] && ! cmp -s "$old/.env" "$ENV_FILE"; then
    _die "$ENV_FILE already exists and differs from $old/.env; keep the one you want and run again."
  fi
  branch="$(_env_get TRACK_BRANCH "$old/.env")"
  branch="${branch:-$DEFAULT_BRANCH}"
  _check_trackable "$branch"
  _check_host

  if [ ! -f "$ENV_FILE" ]; then
    _info "Copying $old/.env..."
    cp "$old/.env" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
  fi

  project="$(_container_label com.docker.compose.project)"
  if [ -z "$(_env_get COMPOSE_PROJECT_NAME)" ]; then
    if [ "$KEEP_PROJECT_NAME" = true ] && [ -n "$project" ]; then
      # Compose then takes over the running containers and their named
      # volumes instead of creating new, empty ones.
      _info "Keeping the compose project name '${project}'."
      _env_set COMPOSE_PROJECT_NAME "$project"
    else
      _env_set COMPOSE_PROJECT_NAME "$COMPOSE_PROJECT"
    fi
  fi
  _warn_shared_project "$(_env_get COMPOSE_PROJECT_NAME)"

  _disable_legacy_unit

  if [ -d "$old/var" ]; then
    _info "Copying $old/var (the container is stopped meanwhile)..."
    docker stop "$CONTAINER_NAME" >/dev/null 2>&1 || true
    mkdir -p "$ROOT/var"
    cp -a "$old/var/." "$ROOT/var/" \
      || _die "copying $old/var failed (see above). Run again once fixed, or bring the old container back with: docker start ${CONTAINER_NAME}"
  fi

  # The old container belongs to another project once this clone uses its own;
  # compose cannot take it over, so it is replaced (its data is now in ./var).
  if [ -n "$project" ] && [ "$project" != "$(_env_get COMPOSE_PROJECT_NAME)" ]; then
    _info "Replacing ${CONTAINER_NAME} of compose project '${project}'..."
    docker rm -f "$CONTAINER_NAME" >/dev/null
  fi

  _track_checkout "$branch"
  _auto_update_setup

  echo ""
  _info "✅ Migrated from ${old}, which was left untouched. Remove it after checking staging."
}

case "${1:-help}" in
  bhs)
    case "${2:-}" in
      start) _bhs_start "${3:-}" ;;
      finish) _bhs_finish "${3:-}" "${4:-open}" ;;
      status) _bhs_status "${3:-}" ;;
      *) _usage; exit 1 ;;
    esac
    ;;
  track) _track "${2:-}" ;;
  auto-update)
    case "${2:-}" in
      setup) _auto_update_setup ;;
      status) _auto_update_status ;;
      check) _auto_update_check ;;
      start) _auto_update_start ;;
      migrate) _auto_update_migrate "${3:-}" ;;
      *) _usage; exit 1 ;;
    esac
    ;;
  help | -h | --help) _usage ;;
  *) _usage; exit 1 ;;
esac
