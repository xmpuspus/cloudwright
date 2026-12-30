# Cloudwright MCP launcher

The launcher starts Cloudwright's Python MCP server over stdio. It needs Node.js 22 or later and [uv with `uvx` on PATH](https://docs.astral.sh/uv/getting-started/installation/). On its first start, uv downloads the pinned server and its dependencies.

Use this entry in a client's `mcpServers` object.

```json
{
  "cloudwright": {
    "command": "npx",
    "args": ["--yes", "cloudwright-mcp@2.0.1"]
  }
}
```

Run `npx --yes cloudwright-mcp@2.0.1 --launcher-version` to check the launcher and server versions without starting Python. Launcher 2.0.1 runs `cloudwright-ai-mcp` 2.0.0. To load only the review tools, append `"--tools", "review"` to the arguments.

## Test the local package

Run these commands from `packages/npm`.

```sh
npm test
out=$(mktemp -d)
npm pack --pack-destination "$out"
npx --yes --package "$out/cloudwright-mcp-2.0.1.tgz" cloudwright-mcp --help
```
