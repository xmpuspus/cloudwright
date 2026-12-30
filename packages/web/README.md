# cloudwright-web

Web UI for [Cloudwright](https://github.com/xmpuspus/cloudwright) architecture and migration intelligence. FastAPI backend with React frontend.

## Install

```bash
pip install 'cloudwright-ai[web]'
```

## Usage

```bash
cloudwright chat --web
```

The browser opens at `http://localhost:8765`. The workspace covers design, cost, validation,
compliance, deploy checks, migration planning, evidence checks, review, export, and spec editing.

The Migration tab runs a packaged PH telco proof project through the industry-neutral planner. It
shows ordered waves, supplied costs, and closure evidence. The API exposes
`/api/migration/packs`, `/api/migration/plan`, `/api/migration/verify`, and `/api/migration/demo`.

These routes work without a model key:

- `GET /api/spec/example` returns the packaged example design.
- `POST /api/spec/open` reads a YAML or JSON design of at most 256 KiB. Send `document` and `format`.
- `GET /api/health/live` answers while the process runs.
- `GET /api/health/catalog` answers 200 when the catalog has prices, and 503 when it does not.

`GET /api/health` answers 503 without a model key. Its `capabilities` field reports `generation_configured`
and `catalog_ready`.

Under Cost, upload the reconciliation manifest and AWS FOCUS CSV or the inference workload and
dated rates. Download the resulting JSON from each panel. The server handles these at
`POST /api/cost/reconcile` and `POST /api/cost/inference`, with its configured authentication and
request limits.
[Billing reconciliation](https://github.com/xmpuspus/cloudwright/blob/main/docs/finops-reconciliation.md) · [Inference costs](https://github.com/xmpuspus/cloudwright/blob/main/docs/inference-costs.md)

See the [main project README](https://github.com/xmpuspus/cloudwright) for full documentation.
