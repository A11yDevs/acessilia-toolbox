# Contributing to acessilia-toolbox

Thank you for considering contributing! This document defines the project guidelines based on a **simplified Git Flow**, designed to maintain the agility typical of open source projects.

## Branch model

```
main  ──────────────●──────────────────●──  (versões estáveis)
   \                /  \                /
    develop ─────●─── release/x.y.z ─●──── (integração / BHS)
         \      /  \       |       /
          feat/*──   fix/*─┴──────
```

### Permanent branches

| Branch | Purpose |
|--------|------------|
| `main` | **Production.** Stable, reviewed code. Only merges from `develop` or `hotfix/*`. |
| `develop` | **Integration.** Where features under development converge. Default collaboration branch. |

### Temporary branches

| Prefix | Purpose | Originates from | Merges into |
|---------|------------|----------|------------|
| `feat/*` | New feature | `develop` | `develop` |
| `fix/*` | Bug fix | `develop` | `develop` (or `release/*` during BHS) |
| `docs/*` | Documentation | `develop` | `develop` |
| `refactor/*` | Refactoring | `develop` | `develop` |
| `chore/*` | Maintenance (deps, CI, config) | `develop` | `develop` |
| `release/*` | Release stabilization (BHS cycle) | `develop` | `main` and `develop` |
| `hotfix/*` | Critical production fix | `main` | `main` and `develop` |

> **Important:** Temporary branches must be deleted after merge.

### Roles and permissions

| Role | Who | Permissions |
|-------|------|------------|
| **Maintainers** | [@marceloakira](https://github.com/marceloakira), [@jhonata192](https://github.com/jhonata192) and [@fragaeduardo](https://github.com/fragaeduardo) | Only ones authorized to merge `develop → main` and create releases. |
| **Contributors** | Everyone else | Can open PRs to `develop` and review. |

## Environment setup

```bash
# Clone and install dependencies
git clone git@github.com:A11yDevs/acessilia-toolbox.git
cd acessilia-toolbox

# Virtual environment
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Configure environment variables
cp .env.example .env
# Edit .env with the required credentials. The Toolbox refuses to start
# without TOOLBOX_API_KEY; for a local-only run set TOOLBOX_ALLOW_UNAUTHENTICATED=1

# Run tests to verify everything is ok
pytest tests/unit/ -v
```

## Running locally with Docker

For detailed instructions on running the Toolbox with Docker — both with local build and with pre-published GHCR images — see the dedicated guide:

📄 [`docs/dev-workflow.md`](docs/dev-workflow.md)

## Daily workflow

### 1. Start a task

```bash
# Sync with develop
git checkout develop
git pull

# Create branch for the task
git checkout -b feat/my-feature
```

### 2. Develop

Make atomic commits following the [commit convention](#commit-convention).

```bash
git add .
git commit -m "feat(api): add export endpoint"
```

A change to the REST routes or schemas also changes `docs/openapi.json`, which a
test keeps in step with the application. Regenerate it with
`UPDATE_OPENAPI=1 pytest -k committed_openapi` and commit the result.

Dataset collection schemas are generated from the published object schemas.
After changing those objects or dataset route bindings, regenerate with
`python scripts/export_dataset_schemas.py`, `python scripts/export_contract.py`
and the OpenAPI command above. Commit the generated files together. See
[Dataset REST response contracts](docs/dataset-contracts.md).

The layout result schema embeds the published canonical processing-manifest
schema. After changing that source or the layout wire definitions, run
`python scripts/export_layout_schema.py` and `python scripts/export_contract.py`.
Commit the generated result and verify both scripts with `--check`. See
[Layout-analysis result contract](docs/layout-contract.md).

### 3. Stay synchronized

Always rebase with `develop` to avoid large conflicts:

```bash
git fetch origin
git rebase origin/develop
```

### 4. Submit for review

Before opening a Pull Request, make sure tests are passing:

```bash
pytest tests/ -v
```

The CI pipeline will run tests automatically on GitHub. The PR can only be reviewed if **all tests are green**.

```bash
# Option A — via GitHub (recommended)
git push origin feat/my-feature
# Open a Pull Request from feat/my-feature → develop

# Option B — local merge (for simple changes)
git checkout develop
git merge feat/my-feature
git push origin develop
git branch -d feat/my-feature
```

When opening the PR, fill in the [pull request template](.github/pull_request_template.md), including its conformance checklist. It covers the principles in [docs/constitution.md](docs/constitution.md) and the ecosystem principles and ADRs it links to. `Closes #N` closes the issue only when the PR merges into `main`; for a PR into `develop`, `release/*` or any other non-default target, close the issue by hand after the merge, linking the merged fix and the verification.

### 5. Staging (QA)

After a PR is merged into `develop`, the **CD pipeline** (`.github/workflows/delivery.yml`) automatically builds a Docker image and publishes it to GHCR with the `develop` and `sha-<commit>` tags.

The staging server runs from a clone of this repository and a systemd user timer (`acessilia-toolbox-staging-update.timer`) that checks the tracked branch every 5 minutes and updates the toolbox and its sidecars once their images of a new commit are on GHCR. `scripts/ops.sh` installs and operates it; see [`docs/auto-update.md`](docs/auto-update.md).

- `docker-compose.staging.yml` — defines the containers
- `scripts/ops.sh` — `auto-update setup|status|start|migrate`, `track` and the BHS commands
- `scripts/staging-update.sh` — the update itself, run by `ops.sh auto-update start`

```bash
# Check which image is running (via health API)
curl http://localhost:8002/v1/health | jq .

# Or pull a specific image manually for testing
docker pull ghcr.io/a11ydevs/acessilia-toolbox:sha-abc1234

# Check which tag is running in the container
docker inspect acessilia-toolbox-staging | jq '.[0].Config.Image'
```

### 5.1 Bug Hunting/Squashing (BHS)

Before each release, there is a **Bug Hunting/Squashing (BHS)** cycle: a period where staging tests exactly the release candidate, without mixing features still in development. To do this, we fork an ephemeral `release/x.y.z` branch from `develop`; it becomes the candidate to replace `main`.

The Toolbox and [Acessilia](https://github.com/A11yDevs/acessilia) run BHS together, with the same version. **Cut the Toolbox first**: Acessilia's CI checks a `release/x.y.z` branch against the capability contract of the Toolbox's `release/x.y.z`.

1. **Cut** — at the start of BHS:

   ```bash
   ./scripts/ops.sh bhs start 0.2.0
   ```

   The script forks `release/0.2.0` from `origin/develop`, commits the version bump (`pyproject.toml` and `uv.lock`) on it and pushes it, in a temporary worktree, so your checkout is left untouched. It refuses a version whose branch or `v` tag already exists, and warns when the CI of `develop` has not passed.

2. **During BHS**:
   - PRs `fix/*` (or `hotfix/*`) that fix bugs found in staging go to `release/0.2.0` (instead of `develop`). The `release-scope` CI job rejects PRs from any other branch.
   - PRs `feat/*`, `refactor/*` and the rest keep targeting `develop` — `develop` is never blocked, since the release scope was locked at cut time.
   - The **CI pipeline** (`ci.yml`) runs the same tests for PRs and pushes to `release/**`.
   - The **CD pipelines** (`delivery.yml`, `sidecars.yml`) publish the toolbox and sidecar images of `release/0.2.0` to GHCR with the `release-0.2.0` and `sha-<commit>` tags.

3. **Staging points to the release** — on the staging server, in the clone (before Acessilia's staging):

   ```bash
   ./scripts/ops.sh track release/0.2.0
   ```

   It checks out and pulls `release/0.2.0`, sets `TRACK_BRANCH` (and `TRACK_TAG`) in `.env`, updates and waits until the services answer, so staging runs the `release-0.2.0` images. Run `./scripts/ops.sh bhs status` from your machine to see the release's workflows, image and PRs.

4. **BHS closing** — when the release is stable (close the Toolbox before Acessilia, whose CI on `main` checks the Toolbox's `main` contract):

   ```bash
   ./scripts/ops.sh bhs finish 0.2.0            # opens release/0.2.0 → main and chore/sync-release-0.2.0 → develop
   # review and merge BOTH PRs with "Create a merge commit" (no squash/rebase)
   # on staging, after the sync is merged: ./scripts/ops.sh track develop
   ./scripts/ops.sh bhs finish 0.2.0 --cleanup  # tags v0.2.0 on the merge into main, deletes the branches
   ```

   Fixes reach `develop` through `chore/sync-release-0.2.0`, forked from the release: resolve conflicts with `develop` there, never on `release/0.2.0`, which goes to `main`. Running the script again carries fixes merged afterwards over to the sync branch.

   Both PRs must use **Create a merge commit**, not squash or rebase: `main`
   and `develop` must share the release commits and their ancestry. Merge final
   release fixes before the sync PR, or rerun `bhs finish` and review/merge its
   updated sync PR. Cleanup refuses to tag or delete branches until the current
   release head is contained in `develop`, `main`, and the recorded main merge;
   merely having two previously merged PRs is insufficient. It also refuses a
   `v0.2.0` tag that points anywhere but that merge. A release that took no fix
   has nothing to carry over: `bhs finish` then opens only the PR to `main`.

   Before cleanup, on the staging server, `./scripts/ops.sh track develop` goes
   back to tracking `develop` (only once the sync PR is merged: `track` refuses
   a branch without `scripts/ops.sh`). Production remains pinned; see
   [Production deployment](docs/production-deployment.md).

### 6. Release (`release/*` → `main`)

Only maintainers ([@marceloakira](https://github.com/marceloakira), [@jhonata192](https://github.com/jhonata192) and [@fragaeduardo](https://github.com/fragaeduardo)) can merge a release into `main`.

1. **QA approved the BHS?** → proceed.
2. Run `./scripts/ops.sh bhs finish x.y.z`, which opens the Pull Request from `release/x.y.z` to `main`.
3. Request review from another maintainer.
4. After approval, merge with **"Create a merge commit"**: the release replaces `main`, and squash or rebase would discard its history.
5. The **CD pipeline** on `main` publishes the `main`, `latest` and `sha-<commit>` tags.

The version was already bumped on the release branch when it was cut. To create the **official Release**:

```bash
# 1. Tag the merge into main (also deletes release/x.y.z and its sync branch)
./scripts/ops.sh bhs finish 0.2.0 --cleanup

# 2. The Release workflow (release.yml) builds, publishes v0.2.0 to GHCR
#    and creates the GitHub Release with automatic changelog
```

After the release, merge `main` back to `develop`:

```bash
git checkout develop
git merge main
git push origin develop
```

### 7. Hotfix (critical fix)

Hotfixes follow the same PR flow, not direct push. CI creates the tag and release automatically.

```bash
git checkout main
git checkout -b hotfix/crash-upload
# apply the fix
git commit -m "fix: fix crash when uploading corrupted PDF"
git push origin hotfix/crash-upload
# Open a Pull Request from hotfix/crash-upload → main on GitHub
# After approval and merge, CI creates the main + sha-xxx image

# If critical enough to warrant immediate release:
git tag v0.1.1 && git push origin v0.1.1

# Propagate to develop
git checkout develop
git merge main
git push origin develop
git branch -d hotfix/crash-upload
```

## Commit convention

We use [Conventional Commits](https://www.conventionalcommits.org/):

```
<type>(<optional scope>): <description>

[optional body]
```

### Types

| Type | Usage |
|------|-----|
| `feat` | New feature |
| `fix` | Bug fix |
| `docs` | Documentation |
| `refactor` | Refactoring without behavior change |
| `test` | Tests |
| `chore` | Maintenance (deps, CI, config) |
| `style` | Formatting, lint |
| `perf` | Performance improvement |

### Examples

```
feat(api): add export endpoint
fix(provider): fix timeout on large files (>10MB)
docs(readme): update API usage examples
refactor(core): extract cache logic to separate service
test(contract): add test for Docling provider
chore(deps): update fastapi to 0.115
```

## Versioning

We follow [Semantic Versioning](https://semver.org/):

```
vMAJOR.MINOR.PATCH
```

- **MAJOR**: incompatible API change
- **MINOR**: backward-compatible new feature
- **PATCH**: backward-compatible bug fix

## Team rules

1. **Never commit directly to `main`** — always use branches + PR.
2. **Never commit directly to `develop`** — except merges of temporary branches.
3. **Always rebase** before merging to keep a linear history.
4. **Branches are temporary** — last only as long as needed for the task.
5. **Small, focused PRs** — easier to review and with fewer conflicts.
6. **Atomic commits** — one commit = one complete logical change.
7. **Tests required** — every `feat` or `fix` must include or update tests.
8. **Run `pytest` before push** — ensure nothing is broken.

## Continuous Integration (CI/CD)

The CI/CD pipeline is defined in three workflows:

- **`.github/workflows/ci.yml`** — runs tests (lint, type check, pytest) for every PR targeting `main` or `develop`, and after pushes to those branches.
- **`.github/workflows/delivery.yml`** — after CI passes, builds and publishes the Docker image to GHCR.
- **`.github/workflows/release.yml`** — when a maintainer creates a `v*` tag, builds, publishes and creates a GitHub Release.

| Workflow | Event | Action |
|----------|--------|------|
| **CI** | PR to `main` or `develop` | Tests (lint + type check + pytest) |
| **CI** | Push to `main` or `develop` | Tests (lint + type check + pytest) |
| **Delivery** | Push to `main` | Build, smoke test + push: `main`, `latest`, `sha-xxx` |
| **Delivery** | Push to `develop` | Build, smoke test + push: `develop`, `sha-xxx` |
| **Delivery** | Push to `release/**` | Build, smoke test + push: `release-x.y.z`, `sha-xxx` |
| **Release** | Tag `v*` created on git | Build, smoke test + push: `vX.Y.Z` + GitHub Release |

The following references are published to `ghcr.io/a11ydevs/acessilia-toolbox`:

| Tag | Source branch | Purpose |
|-----|-----------------|------------|
| `develop` | `develop` | Staging (updated via systemd timer) |
| `main` | `main` | Production (CD) |
| `latest` | `main` | Production (points to latest) |
| `sha-<commit>` | `main` or `develop` | Immutable reference |
| `vX.Y.Z` | Git tag `v*` | Official release |
| `release-x.y.z` | `release/*` | BHS |

## Issue triage

Every open issue carries exactly one **category** label and one **urgency** label. The Toolbox uses the same scheme as the core; the criteria for each label are in the core's [issue triage guide](https://github.com/A11yDevs/acessilia/blob/develop/CONTRIBUTING.md#issue-triage).

- **Category:** `architecture`, `performance`, `security`, `reliability`, `code-quality`, `documentation`, `process`, `ci-cd` or `product`.
- **Urgency:** `urgency:critical`, `urgency:high`, `urgency:medium` or `urgency:low`.

## Reporting bugs

Use the [bug report form](.github/ISSUE_TEMPLATE/bug.yml). It asks for the
version and deployment, a self-contained reproduction, and the expected and
actual results. GitHub builds the "New issue" chooser from the default branch
(`main`), so merging the form into `develop` does not publish it to reporters
until the normal promotion to `main`.

## Pull Requests

1. Make sure your branch is up to date with `develop` (`git rebase origin/develop`).
2. Run `pytest tests/ -v` and verify all tests pass.
3. Clearly describe what the PR does and what problem it solves.
4. Reference related issues. Use `Closes #42` only when the PR targets `main`; for any other target use `Part of #42` or `Refs #42` and close the issue by hand after the merge.
5. Wait for review and adjust if needed.

## Questions?

Open an [issue](https://github.com/A11yDevs/acessilia-toolbox/issues). For a reproducible defect, use the [bug report form](.github/ISSUE_TEMPLATE/bug.yml).
