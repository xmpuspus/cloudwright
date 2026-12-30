# Review architecture changes in a terminal

Install the CLI with the terminal interface extra.

```sh
python3 -m pip install 'cloudwright-ai-cli[tui]'
cloudwright tui examples/change-review/head-saved.yaml --base examples/change-review/base.yaml
```

Use `1` through `8` for Changes, Findings, Cost, Spec, Plan, Chat, CALM and Corrections. Type
`/` to search comparison rows, then use the arrow keys and Enter to inspect
a field, edge or finding. Esc returns to the selected row. Terminals at
least 100 columns wide show the list and inspector together. Resize while
inspecting to switch layouts without losing the selection.

Set `CLOUDWRIGHT_HISTORY_DATABASE` and `CLOUDWRIGHT_HISTORY_PROJECT` to open an existing project history with F7. Use the arrow keys to inspect records and their input and evidence digests, R to refresh, and Esc to return to the same review view. The timeline shows recorded designs, CALM and migration milestones, and whether each review matches the current scope inputs. Opening the timeline keeps any draft edits in the workspace.

SOC 2 is the default policy. Use `--compliance hipaa` to choose another
framework or `--compliance ''` to omit framework checks. Opening a single
file still shows its current findings and prices. The Changes view shows
that a baseline is absent, and the monthly comparison remains unknown.
Plan shows the status and reason for the preview evidence in the review.

Open the CALM view with `7` to inspect the schema result, approved pattern
and any relationship diagnostics. Start the TUI with `--calm` for advisory
checks or `--require calm-pattern` to require a passing pattern. Open a
relationship diagnostic with Enter to see its expected and observed
endpoints, protocol and port. Esc returns to its row.

```sh
cloudwright tui examples/change-review/head-fresh.yaml \
  --base examples/change-review/base.yaml --require calm-pattern \
  --calm-pattern examples/calm/by-id.pattern.json \
  --calm-sha256 3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113 \
  --calm-map examples/calm/by-id.relationships.json
```

You can also set the trusted project paths and validator in the environment.
A required pattern that fails or cannot be evaluated leaves the rest of
the review usable and returns exit code 1 when the TUI closes. See the
[CALM profile and validator instructions](calm.md).

Open Corrections with `8` and press O to set a monthly budget, demand
floors such as `web=2`, and the treatment of unmeasured transfer. Tab through
the fields and press Enter on Compare corrections. Use the same pricing
tier and workload flags as the regular review. Inspect a candidate with
Enter to see its price, assumptions and rejection reasons. Esc returns to
that candidate. A opens an eligible candidate in Spec as an unsaved draft.
Edit the draft, apply it with F2, and choose R from Corrections to recheck it.

Use the Spec view to edit YAML. F2 applies a valid draft to the in-memory
architecture, and R recomputes the review from Changes, Findings or Cost.
Until that finishes, the earlier report stays visible with a stale marker.
S in the review views or Ctrl+S in the editor opens Save as. Enter a new
YAML or JSON filename. The editor preserves an existing file and asks
before discarding unsaved edits. Use Q from a review view or Ctrl+Q from
the editor to quit.

Chat uses the configured model for an explicit request and opens the result
as a draft. Chat stays disabled without a model key. Comparing, editing,
saving and inspecting these files work locally.

Use `--no-color` or the `NO_COLOR` environment variable for monochrome.
For scripted comparisons use `cloudwright --json check BASE HEAD` or
`cloudwright --json diff BASE HEAD`.

## Run the terminal acceptance checks

From the checkout root, with the CLI extra and pytest installed, run the
terminal and CLI tests.

```sh
env -u ANTHROPIC_API_KEY -u OPENAI_API_KEY \
  python3 -m pytest packages/cli/tests/test_tui.py packages/cli/tests/test_tui_pty.py
```

Set `CLOUDWRIGHT_TUI_BIN` to the absolute path to a candidate wheel's
installed `cloudwright` executable to run the pseudo-terminal checks against
that artifact. Set `CLOUDWRIGHT_TUI_EVIDENCE` to a scratch directory to keep
the keystroke transcripts and SVG frames.
