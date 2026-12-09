# Releasing

Maintainer guide for cutting a reservoarr release. The pipeline is automated
from squash-merge to published zip and the registry bump PR, which the registry
normally merges by itself. **Merging a `vX.Y.Z — …` PR ships it to every
install:** there is usually no later point at which to stop it.

## The flow

1. Branch, make the change, run `just all` locally.
2. Run `just bump X.Y.Z`. It rewrites the version in lockstep in
   `pyproject.toml`, `plugin/plugin.json` and `plugin/plugin.py` (the `version`
   class attribute), and scaffolds a `## [X.Y.Z] — YYYY-MM-DD` section in
   `CHANGELOG.md`. Fill in that section: it becomes the annotated tag body, and
   therefore the release notes context. CI's `tools/check_versions.py` blocks the
   PR if any of the four drift.
3. Open a PR whose squash-commit subject is exactly `vX.Y.Z — short subject`.
4. Squash-merge once the required `test` check is green.
5. Automation takes over:
   - **`auto-tag.yml`** sees the `vX.Y.Z` subject, verifies it matches
     `pyproject.toml` and is strictly greater than the latest tag, creates the
     annotated tag with the CHANGELOG section as body, and dispatches
     `release.yml` (an explicit dispatch — a tag pushed by `GITHUB_TOKEN`
     doesn't fire tag-triggered workflows). It runs on every push to main and
     fails, rather than skipping, when a subject starts with a version but not
     with `vX.Y.Z ` (a space after it), and when `pyproject.toml` carries a
     version no tag has and no release commit claims it. A squash body that
     carries `[skip ci]` or `[skip actions]` from one of the PR's commits
     keeps it from running at all: the release is then untagged, and later
     pushes only note it. Re-running it for a
     release commit whose tag exists but whose release doesn't dispatches
     `release.yml` again.
   - **`release.yml`** re-checks version sync, builds the reproducible zip via
     `tools/build_zip.sh` (`SOURCE_DATE_EPOCH` pinned to the tag commit's
     timestamp), and publishes the GitHub Release with sha256s for both the
     zip and the standalone `reservoarr.py`. It never replaces a file already
     on the release: a re-run fails if its rebuild differs from it. Its last
     step dispatches `registry-pr.yml`.
   - **`registry-pr.yml`** opens the Dispatcharr/Plugins PR (none if ours is open already) that
     bumps `plugins/reservoarr/plugin.json`'s `version`, through the GitHub API
     with the `REGISTRY_PR_TOKEN` secret (a classic PAT scoped to `public_repo`;
     the workflow's header explains why). A first step fast-forwards the
     brko7/Plugins fork's main over SSH with the `REGISTRY_FORK_DEPLOY_KEY`
     secret (a write deploy key on the fork only), because the PAT can't bring
     upstream's workflow-file changes into the fork. It is an explicit dispatch because
     `workflow_run` doesn't fire for tag-associated runs (#43).
6. The registry's bot merges that PR once its checks pass, usually within about
   5 minutes. Check that it did: some cases wait for a maintainer
   ([REGISTRY.md](REGISTRY.md)). Once merged, the registry re-publishes the zip
   and every Dispatcharr install picks it up on its ~6h registry refresh.

## Reproducibility is load-bearing

The release body lists the sha256 of the zip and of `reservoarr.py`, the
registry PR carries the zip's, and the README's Ansible pattern pins the
script by its sha256. `tools/build_zip.sh` is the single source of truth for
the zip recipe; CI's reproducibility check builds it twice (with perturbed
mtimes and file modes) on any PR touching the recipe or zip contents and fails
on divergence. Don't fork or bypass the recipe. A rebuild of a published tag
must produce the same bytes: `release.yml` refuses to replace a published file
with a different one.

## What needs a release

Anything that changes zip contents needs a version bump: `reservoarr.py`,
`plugin/plugin.py`, `plugin/plugin.json`, `plugin/logo.png`, `README.md`,
`LICENSE`. Packaging-only releases (byte-identical `reservoarr.py`, versions
bumped together) are normal — v6.2.2 and v6.2.3 were exactly that.

Doc-only changes (`docs/`, `CHANGELOG.md`) and dev tooling (`tests/`,
`tools/` except `build_zip.sh` behaviour, `justfile`) don't need a release.

## Manual fallback

If auto-tag misfires, or you need to rebuild an existing tag (a rebuild only
adds files the release is missing; to replace a published file, delete it
from the release first, and know that its old sha256 stops matching):

- Actions → **release** → Run workflow → enter `vX.Y.Z` (the tag must already
  exist), or
- tag locally: `git tag -a vX.Y.Z && git push origin vX.Y.Z` (a human-pushed
  tag triggers `release.yml` directly).

`release.yml` hard-fails if the tag doesn't match `pyproject.toml` at that
commit, so a mistyped tag can't publish a mismatched zip.

If the registry PR doesn't open (e.g. the token expired), re-run it with
`gh workflow run registry-pr.yml -R brko7/reservoarr -f tag=vX.Y.Z`, or open it
by hand as described in [REGISTRY.md](REGISTRY.md).
