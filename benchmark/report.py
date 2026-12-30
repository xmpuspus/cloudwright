#!/usr/bin/env python3
"""Generate a markdown benchmark report from evaluated results.

Usage:
    python3 benchmark/report.py benchmark/results/benchmark_results_evaluated.json
    python3 benchmark/report.py benchmark/results/benchmark_results_evaluated.json --output report.md
"""

import json
import sys
from datetime import date
from pathlib import Path

try:
    from benchmark.history import format_trend
except ImportError:
    try:
        from history import format_trend
    except ImportError:
        format_trend = None

METRICS = [
    "structural_validity",
    "cost_accuracy",
    "service_correctness",
    "compliance_completeness",
    "export_quality",
    "diff_capability",
    "reproducibility",
    "time_to_iac",
    "architecture_quality",
    "cost_granularity",
]

METRIC_LABELS = {
    "structural_validity": "Structural Validity",
    "cost_accuracy": "Cost Accuracy",
    "service_correctness": "Service Correctness",
    "compliance_completeness": "Compliance Completeness",
    "export_quality": "Export Quality (IaC)",
    "diff_capability": "Diff Capability",
    "reproducibility": "Reproducibility",
    "time_to_iac": "Time to IaC",
    "architecture_quality": "Architecture Quality",
    "cost_granularity": "Per-Component Cost",
}

CATEGORY_ORDER = [
    "greenfield",
    "compliance",
    "cost",
    "import",
    "microservices",
    "data",
    "industry",
    "migration",
    "edge",
    "comparison",
]


def metric_score(entry: dict, metric: str) -> float | None:
    result = entry["scores"].get(metric, {})
    if metric == "cost_accuracy" and result.get("status") != "measured":
        return None
    return result.get("score", 0)


def avg_score(entries: list[dict], metric: str) -> float | None:
    scores = [score for entry in entries if (score := metric_score(entry, metric)) is not None]
    return sum(scores) / len(scores) if scores else None


def overall_avg(entries: list[dict]) -> float | None:
    scores = [score for metric in METRICS if (score := avg_score(entries, metric)) is not None]
    return sum(scores) / len(scores) if scores else None


def wins(cw_entries: list[dict], raw_entries: list[dict]) -> int:
    pairs = [(avg_score(cw_entries, metric), avg_score(raw_entries, metric)) for metric in METRICS]
    return sum(left > right for left, right in pairs if left is not None and right is not None)


def format_score(score: float | None) -> str:
    return "N/A" if score is None else f"{score:.1f}%"


def format_delta(delta: float | None) -> str:
    return "N/A" if delta is None else f"{delta:+.1f}%"


def score_delta(left: float | None, right: float | None) -> float | None:
    return left - right if left is not None and right is not None else None


def build_report(evaluated: list[dict], history: list[dict] | None = None) -> str:
    cw_all = [e for e in evaluated if e["tool"] == "cloudwright"]
    raw_all = [e for e in evaluated if e["tool"] == "claude_raw"]

    n_cases = max(len(cw_all), len(raw_all))
    run_date = date.today().isoformat()

    lines = []
    lines.append("# Cloudwright Benchmark Report")
    lines.append("")
    lines.append(f"**Date:** {run_date}  ")
    lines.append(f"**Use cases:** {n_cases}  ")
    lines.append(f"**Cloudwright wins:** {wins(cw_all, raw_all)}/{len(METRICS)} metrics  ")
    lines.append("")
    lines.append("---")
    lines.append("")

    # Summary table
    lines.append("## Summary")
    lines.append("")
    lines.append("| Metric | Cloudwright | Claude-raw | Delta |")
    lines.append("|--------|------------|-----------|-------|")
    for m in METRICS:
        cw_s = avg_score(cw_all, m)
        raw_s = avg_score(raw_all, m)
        delta = score_delta(cw_s, raw_s)
        winner = " [W]" if delta and delta > 0 else " [L]" if delta and delta < 0 else ""
        lines.append(
            f"| {METRIC_LABELS[m]} | {format_score(cw_s)}{winner} | {format_score(raw_s)} | {format_delta(delta)} |"
        )
    lines.append(
        f"| **Overall** | **{format_score(overall_avg(cw_all))}** | **{format_score(overall_avg(raw_all))}** | **{format_delta(score_delta(overall_avg(cw_all), overall_avg(raw_all)))}** |"
    )
    lines.append("")
    lines.append("---")
    lines.append("")

    lines.append("## Forecast error and budget")
    lines.append("")
    lines.append("Forecast error uses matched component charges in the same currency and period.")
    lines.append("")
    lines.append(
        "| Case | Tool | Reference | Actual less forecast | Absolute error | Component absolute error | "
        "Matched components | Forecast coverage | Budget |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in evaluated:
        accuracy = row["scores"].get("cost_accuracy", {})
        status = accuracy.get("status", "historical")
        budget = row.get("budget_compliance", {}).get("status", "unknown")
        coverage = accuracy.get("forecast_coverage")
        fraction = f"{float(coverage):.0%}" if coverage is not None else "N/A"
        lines.append(
            f"| {row.get('case_id', '')} | {row['tool']} | {status} | {accuracy.get('signed_variance') or 'N/A'} | "
            f"{accuracy.get('absolute_error') or 'N/A'} | {accuracy.get('component_absolute_error') or 'N/A'} | "
            f"{accuracy.get('sample_size', 0)} | {fraction} | {budget} |"
        )
    lines.append("")

    # Per-category breakdown
    lines.append("## Results by Category")
    lines.append("")

    # Group by case_id prefix mapping to category — infer from case_id ranges
    def infer_category(case_id: str) -> str:
        try:
            n = int(case_id)
        except (ValueError, TypeError):
            return "unknown"
        if 1 <= n <= 5:
            return "greenfield"
        if 6 <= n <= 10:
            return "compliance"
        if 11 <= n <= 15:
            return "cost"
        if 16 <= n <= 20:
            return "import"
        if 21 <= n <= 25:
            return "microservices"
        if 26 <= n <= 30:
            return "data"
        if 31 <= n <= 35:
            return "industry"
        if 36 <= n <= 40:
            return "migration"
        if 41 <= n <= 45:
            return "edge"
        if 46 <= n <= 50:
            return "comparison"
        return "unknown"

    categories: dict[str, dict[str, list[dict]]] = {}
    for e in evaluated:
        cat = infer_category(e.get("case_id", ""))
        if cat not in categories:
            categories[cat] = {"cloudwright": [], "claude_raw": []}
        categories[cat][e["tool"]].append(e)

    for cat in CATEGORY_ORDER:
        if cat not in categories:
            continue
        cw_cat = categories[cat]["cloudwright"]
        raw_cat = categories[cat]["claude_raw"]
        n = max(len(cw_cat), len(raw_cat))
        if n == 0:
            continue

        lines.append(f"### {cat.replace('_', ' ').title()} ({n} cases)")
        lines.append("")
        lines.append("| Metric | Cloudwright | Claude-raw | Delta |")
        lines.append("|--------|------------|-----------|-------|")
        for m in METRICS:
            cw_s = avg_score(cw_cat, m)
            raw_s = avg_score(raw_cat, m)
            delta = score_delta(cw_s, raw_s)
            lines.append(
                f"| {METRIC_LABELS[m]} | {format_score(cw_s)} | {format_score(raw_s)} | {format_delta(delta)} |"
            )
        lines.append("")

    # Model comparison — only when multiple distinct models appear in evaluated data
    models = sorted({e.get("model") for e in evaluated if e.get("model")})
    if len(models) > 1:
        lines.append("---")
        lines.append("")
        lines.append("## Model Comparison (Cloudwright)")
        lines.append("")
        lines.append("Cloudwright results broken out by underlying LLM:")
        lines.append("")
        header_cols = "| Metric |" + "".join(f" {m} |" for m in models)
        sep_cols = "|--------|" + "".join("---------|" for _ in models)
        lines.append(header_cols)
        lines.append(sep_cols)
        for metric in METRICS:
            row = f"| {METRIC_LABELS[metric]} |"
            for model in models:
                model_entries = [e for e in cw_all if e.get("model") == model]
                row += f" {format_score(avg_score(model_entries, metric))} |"
            lines.append(row)
        overall_row = "| **Overall** |"
        for model in models:
            model_entries = [e for e in cw_all if e.get("model") == model]
            overall_row += f" **{format_score(overall_avg(model_entries))}** |"
        lines.append(overall_row)
        lines.append("")

    lines.append("---")
    lines.append("")

    # Failure analysis — cases where Cloudwright underperformed
    lines.append("## Failure Analysis")
    lines.append("")
    lines.append("Cases where Cloudwright scored lower than Claude-raw on any metric:")
    lines.append("")

    failures = []
    # Pair up results by case_id
    cw_by_id = {e["case_id"]: e for e in cw_all}
    raw_by_id = {e["case_id"]: e for e in raw_all}
    all_ids = sorted(set(cw_by_id) | set(raw_by_id))

    for case_id in all_ids:
        cw_e = cw_by_id.get(case_id)
        raw_e = raw_by_id.get(case_id)
        if not (cw_e and raw_e):
            continue
        for m in METRICS:
            cw_s = metric_score(cw_e, m)
            raw_s = metric_score(raw_e, m)
            if raw_s is not None and cw_s is not None and raw_s > cw_s + 5:  # 5-point tolerance for noise
                failures.append(
                    {
                        "case_id": case_id,
                        "case_name": cw_e.get("case_name", ""),
                        "metric": m,
                        "cloudwright": cw_s,
                        "claude_raw": raw_s,
                        "gap": raw_s - cw_s,
                    }
                )

    if failures:
        failures.sort(key=lambda x: -x["gap"])
        lines.append("| Case | Metric | Cloudwright | Claude-raw | Gap |")
        lines.append("|------|--------|------------|-----------|-----|")
        for f in failures[:20]:  # cap at 20 to keep report readable
            lines.append(
                f"| [{f['case_id']}] {f['case_name'][:35]} "
                f"| {METRIC_LABELS.get(f['metric'], f['metric'])} "
                f"| {format_score(f['cloudwright'])} "
                f"| {format_score(f['claude_raw'])} "
                f"| {format_delta(-f['gap'])} |"
            )
    else:
        lines.append("No significant failures — Cloudwright outperformed on all metrics.")

    lines.append("")
    lines.append("---")
    lines.append("")

    # History trend (optional)
    if history and format_trend is not None:
        lines.append("## Score History")
        lines.append("")
        lines.append(format_trend(history))
        lines.append("")
        lines.append("---")
        lines.append("")

    lines.append("## Methodology")
    lines.append("")
    lines.append("- **Cloudwright pipeline:** design -> cost -> validate -> export (Terraform)")
    lines.append(f"- **Claude raw:** same prompt, generic system prompt, `{date.today().year}` Claude Sonnet model")
    lines.append("- **Cost accuracy:** compares forecasts with mapped actual charges in the same currency and period.")
    lines.append("- **Budget:** compares a complete estimate with the stated spending limit.")
    lines.append(
        "- **Reproducibility:** measured empirically across multiple runs where available; falls back to schema-constraint estimate for single-run data"
    )
    lines.append(
        "- **Time to IaC:** Cloudwright = automated elapsed seconds; Claude raw = API time + 30min manual extraction estimate"
    )
    lines.append(
        "- **Export quality:** includes `terraform validate` syntax check when run with --terraform-validate; unvalidated exports score lower"
    )
    lines.append(
        "- **Architecture quality:** tiering, redundancy, security posture, and provider-native service selection"
    )
    lines.append(
        "- **Cost granularity:** per-component itemization with instance-level detail, vs flat estimates or prose descriptions"
    )
    lines.append("")

    return "\n".join(lines)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Generate benchmark markdown report")
    parser.add_argument("evaluated_file", help="Path to *_evaluated.json from evaluate.py")
    parser.add_argument("--output", default=None, help="Output path for markdown report")
    parser.add_argument("--history", default=None, help="Path to history.jsonl for trend section")
    args = parser.parse_args()

    evaluated_path = Path(args.evaluated_file)
    if not evaluated_path.exists():
        print(f"Error: {evaluated_path} not found", file=sys.stderr)
        sys.exit(1)

    with open(evaluated_path) as f:
        evaluated = json.load(f)

    history = None
    if args.history:
        history_path = Path(args.history)
        if not history_path.exists():
            print(f"Warning: history file {history_path} not found, skipping trend section", file=sys.stderr)
        else:
            history = []
            with open(history_path) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            history.append(json.loads(line))
                        except json.JSONDecodeError:
                            pass

    report = build_report(evaluated, history=history)

    if args.output:
        out = Path(args.output)
    else:
        out = evaluated_path.parent / "benchmark_report.md"

    out.write_text(report)
    print(f"Report written to {out}")

    # Also print summary to stdout
    cw = [e for e in evaluated if e["tool"] == "cloudwright"]
    raw = [e for e in evaluated if e["tool"] == "claude_raw"]
    print(f"\nCloudwright overall: {format_score(overall_avg(cw))}")
    print(f"Claude-raw overall:  {format_score(overall_avg(raw))}")
    print(f"Cloudwright wins:    {wins(cw, raw)}/{len(METRICS)} metrics")


if __name__ == "__main__":
    main()
