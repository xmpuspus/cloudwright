# Releasing Cloudwright

This repo publishes four PyPI packages from one monorepo: `cloudwright-ai` (core),
`cloudwright-ai-cli`, `cloudwright-ai-web`, `cloudwright-ai-mcp`. All four always ship
together at the same version number.

## 1. Bump the version in all four packages

Edit `__version__` in:

- `packages/core/cloudwright/__init__.py`
- `packages/cli/cloudwright_cli/__init__.py`
- `packages/web/cloudwright_web/__init__.py`
- `packages/mcp/cloudwright_mcp/__init__.py`

Then update the `==X.Y.Z` extras pins in `packages/core/pyproject.toml`
(`cli`, `web`, `mcp`, `all`) to match.

## 2. Bump server.json

`server.json` describes the MCP registry entry. Update both:

- the top-level `"version"` field
- `"packages"[0]["version"]`

Keep `"description"` at 100 characters or fewer. The MCP registry rejects longer values.

## 3. Update the changelog

Add a new `## [X.Y.Z] - YYYY-MM-DD` section to `CHANGELOG.md` under `[Unreleased]`,
following the existing Keep a Changelog format. Update the README "What's new" section
if the release changes user-facing behavior.

## 4. Check version sync locally

```bash
python3 scripts/check_version_sync.py
```

This checks that all four `__init__.py` files, the core package's extras pins, and
both version fields in `server.json` agree. It exits 1 with a listing of every
mismatched source if they don't. The same check runs in CI (`version-sync` job) and
gates every push, PR, and tag build.

Optionally pass an expected version to check against a specific tag:

```bash
python3 scripts/check_version_sync.py 1.7.0
```

## 5. Branch, PR, merge

- Cut a feature branch off `origin/main` for the version bump and changelog entry.
- Open a PR. Wait for CI to go green: `lint`, `test`, `security`, `version-sync`, `build`.
- Squash-merge to `main`.

## 6. Tag and push

```bash
git checkout main
git pull origin main
git tag -a vX.Y.Z -m "vX.Y.Z"
git push origin vX.Y.Z
```

Pushing a `v*` tag triggers `.github/workflows/publish.yml`, which re-runs the full CI
workflow and publishes the four wheels and four source archives that CI checked. If the
publish job fails, select **Re-run failed jobs** within 30 days. Never upload files by hand.

Watch the run:

```bash
gh run list --workflow=publish.yml
```

## 7. Smoke test the published wheels

PyPI's CDN can lag a minute or two after a successful publish. Once the workflow
succeeds:

```bash
python3 -m venv /tmp/release-verify
source /tmp/release-verify/bin/activate
pip install 'cloudwright-ai[cli]==X.Y.Z'
cloudwright --help
# exercise every new or changed CLI command with a minimal real input
```

Do not rely on an editable install for this step. Editable installs skip packaging
concerns entirely: missing bundled data files, wheel layout paths, and entry-point
bugs only show up against the built wheel.

## 8. Publish to the MCP registry

The maintainer logs in after PyPI lists the wheels. The registry checks that the package and version exist.

```bash
mcp-publisher login github
mcp-publisher validate server.json
mcp-publisher publish server.json
```

After this, Glama's tool re-introspection for the updated server is a manual click in
the Glama dashboard and must be done by the maintainer separately.

## 9. Check distribution after each release

Record the date, version, public URL and command output for each channel. Use a clean profile for each install. Track directory submissions separately until the directory lists the release.

- Update the Claude, Gemini and Cursor manifests, `mcp.json`, README commands and `cloudwrightServerVersion` to match the wheel version.
- Run `claude plugin validate . --profile directory --strict`. Install the marketplace, Gemini extension and skills from GitHub.
- Compare the installed skill files with `skills/`. Check the Gemini gallery and Claude, Cursor, Cline, GitHub, Glama and community listings.
- Call `list_services` for AWS through each installed MCP server and check for S3.
- Release the standalone [Action](https://github.com/xmpuspus/cloudwright-action), update both Action pins in `marketplace-action-smoke.yml` and run it on main.
- Check both review reports and the Marketplace version.
- Give each npm launcher release a new version. Launcher patches can keep the current Python server pin.
- Dispatch `publish-npm.yml` with the launcher version. Check both versions with `npx --yes cloudwright-mcp --launcher-version` and run an MCP call.
- Check both [release containers](distribution/docker/README.md) by digest from a signed-out client. Check the catalog entry separately.
- Update the [Homebrew tap](https://github.com/xmpuspus/homebrew-tap) and both conda recipes. Check the archive hashes, install in fresh environments and run `cloudwright --version`.
