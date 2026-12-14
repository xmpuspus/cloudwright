# Project CALM pattern approvals

Cloudwright stores local CALM approvals in SQLite. A project maintainer can approve a version, grant access, archive the active selection, or roll back to an earlier approved version with its original digest. A reviewer can resolve the active version and read the redacted project history. Configure the project and its acting identity on the host that runs Cloudwright. A request's architecture and options cannot select a project role.

The FINOS Hub adapter looks up a named pattern in its namespace, lists its versions, and fetches an explicitly chosen version. An approval requires its expected canonical SHA-256. For the bundled [Conference Signup Pattern 1.0.0](https://hub.calm.finos.org/api/calm/namespaces/workshop/patterns/2/versions/1.0.0), the canonical digest is `bd788088d50bbb9c6d2c5fb7163553636405f629beeef2749f1907bbfde58331`. Hub lookup ID `2` and document ID ending in `/patterns/1/versions/1.0.0` are preserved independently. The offline copy is packaged with the [upstream license](../packages/core/cloudwright/data/calm/workshop/LICENSE.txt) and [notice](../packages/core/cloudwright/data/calm/workshop/NOTICE.txt).

Lookup returns the approved bytes from local storage. Explicit refresh checks the same version against the Hub and never changes the local approval. A transport outage reports `offline_pinned`. A missing version, different digest or invalid document reports `refresh_failed` and keeps the current pin. An approved rollback adds a new event recording the previous version. Archival clears the active selection and retains the event history. Redacted exports omit actor identities, authored URLs and pattern contents. Architecture designs stay local.

The same stored approval supplies existing CALM checks in CLI, API, browser, TUI, CI, and MCP processes. Configure the store, project, actor, and pattern selection together.

```sh
export CLOUDWRIGHT_PATTERN_DB=/path/to/local/patterns.db
export CLOUDWRIGHT_PATTERN_PROJECT=retail
export CLOUDWRIGHT_PATTERN_ACTOR=retail-reviewer
export CLOUDWRIGHT_PATTERN_NAME=conference-signup
```

Existing installations can continue to use their approved pattern file and raw-byte digest. Configure one source at a time. The store uses canonical JSON digests for new approvals. A local operator can initialize an isolated namespace through `PatternStore.initialize_project`. The actor identity belongs to the host or session that calls the store.

With `CLOUDWRIGHT_PATTERN_ACTOR` set to the local maintainer, use the operator CLI to initialize, grant, and pin the bundled pattern.

```sh
cloudwright patterns init
cloudwright patterns grant retail-reviewer reviewer
cloudwright patterns discover 'Conference Signup Pattern'
cloudwright patterns approve 1.0.0 bd788088d50bbb9c6d2c5fb7163553636405f629beeef2749f1907bbfde58331 --bundled
cloudwright --json patterns lookup --version 1.0.0 --refresh
cloudwright --json patterns history
```

Run `cloudwright mcp --tools patterns` to expose `get_approved_pattern`. It returns a redacted receipt and accepts an optional exact `version` and `refresh` flag. The server configuration supplies the project and identity. Set `CLOUDWRIGHT_PATTERN_HUB_ORIGIN` only when the provider differs from the public FINOS Hub. Existing review tools continue to assess policies under the shared project configuration.
