# Upgrade a Cloudwright project to 2.0

Before upgrading, copy the saved ArchSpec and its associated project files into a dated backup directory. Keep the original 1.x environment and a receipt for the installed wheels. Some 1.x specs already carry architecture revisions under `history`. Those revisions travel with the saved ArchSpec.

Create a separate environment for 2.0. The four Cloudwright package versions align. Companion packages require core `>=2.0.0,<3`, and standalone MCP also requires CLI `>=2.0.0,<3`. The MCP SDK uses its own bounds. Installing `cloudwright-ai[all]==2.0.0` selects the matching CLI, web and MCP packages.

Open a copy of the saved design under 2.0 and verify its architecture revisions. Approve the imported design in the intended project before using the new history features. For a portable history backup, export the project as versioned JSON and reimport the archive into a separate database for the same project. Verify the recorded design and the counts before relying on the restored copy.

To resume with 1.x, install the exact 1.x wheels in a fresh environment and restore the pre-upgrade project files into a separate directory. Open the restored ArchSpec and verify its recorded revisions. Retain the 2.0 SQLite database and the portable JSON archive with their original 2.0 project.

## Rehearse with local release candidates

Build the four wheels from each exact source revision and put those wheels and their platform dependencies in one local wheelhouse. The rehearsal installs each 2.x core extra and standalone MCP into its own environment. It rejects mixed-major dependency requests and records exact wheel digests and pip resolution reports.

```sh
python scripts/rehearse_major_upgrade.py \
  --wheelhouse /path/to/local-wheelhouse \
  --design examples/change-review/base.yaml \
  --evidence /path/to/new-rehearsal-directory \
  --legacy-version 1.14.0 --candidate-version 2.0.0
```

The evidence directory must be new. It contains a pre-upgrade ArchSpec, a separately restored 1.x copy, the upgraded history and its independent reimport, plus hashes for readback. Use a public fixture for shared receipts. Keep backups made from your own project private.

A successful rehearsal verifies the exact local wheel set supplied to the command. After distribution, rerun using the published wheels and record their public digests separately.
