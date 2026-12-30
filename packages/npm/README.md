# Cloudwright MCP launcher

This launcher starts the matching Cloudwright MCP release from PyPI over stdio. It needs Node.js 22 or later and [uv with `uvx` on PATH](https://docs.astral.sh/uv/getting-started/installation/). The first run downloads the Python package and its dependencies with uv. The launcher passes extra arguments to the server.

## Test the local package

Run these commands from `packages/npm`.

```sh
npm test
out=$(mktemp -d)
npm pack --pack-destination "$out"
npx --yes --package "$out/cloudwright-mcp-2.0.0.tgz" cloudwright-mcp --help
```

For a local MCP client, use command `npx` with arguments `["--yes", "--package", "/absolute/path/cloudwright-mcp-2.0.0.tgz", "cloudwright-mcp"]`. Add `"--tools", "review"` to load only the review tools. Use the server's standard environment variables for features that need credentials.

After the public npm release, use `npx --yes cloudwright-mcp@2.0.0` in place of the local tarball.
