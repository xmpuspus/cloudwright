# Cloudwright release containers

The release containers install the matching Cloudwright wheels from PyPI. The MCP image runs the stdio server as an unprivileged user. The web image serves the packaged canvas and needs `CLOUDWRIGHT_API_KEY` at startup.

Build and check the images locally from the repository root.

```sh
docker build -t cloudwright-mcp:2.0.0 -f distribution/docker/Dockerfile.mcp distribution/docker
docker build -t cloudwright-web:2.0.0 -f distribution/docker/Dockerfile.web distribution/docker
python3 distribution/docker/smoke.py cloudwright-mcp:2.0.0 cloudwright-web:2.0.0
```

After each tagged release, the **Publish Cloudwright containers** workflow checks both images before it pushes versioned tags to GHCR. It downloads both images by digest and checks them again. For a retry, select the published version tag from `main` and enable publication. The workflow keeps existing tags and checks their source revision. Check package visibility before sharing the image references.

The [Docker MCP Catalog docs](https://docs.docker.com/ai/mcp-catalog-and-toolkit/catalog/#contribute-an-mcp-server-to-the-catalog) direct contributors to [Docker's MCP Registry repository](https://github.com/docker/mcp-registry), which Docker archived on December 16, 2026. `server.yaml` is a draft in that repository's external-image format. It points to the proposed MCP image. Docker documents [custom catalogs](https://docs.docker.com/ai/mcp-catalog-and-toolkit/catalog/#custom-catalogs) separately from the curated catalog.
