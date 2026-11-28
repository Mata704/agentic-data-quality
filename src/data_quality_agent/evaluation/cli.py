"""Command-line entry point for reproducible Data Quality evaluations."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from data_quality_agent.evaluation import load_cases
from data_quality_agent.evaluation.runner import evaluate_comparison
from data_quality_agent.harness.model import DEFAULT_MODEL, configured_model, validate_model_name


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate agent trajectories across one to three OpenAI models.",
    )
    parser.add_argument(
        "--model", action="append", dest="models",
        help="OpenAI model identifier; repeat up to three times (default: gpt-4.1-mini).",
    )
    parser.add_argument(
        "--scenario", action="append", dest="scenario_ids",
        help="Evaluate only this scenario ID; may be supplied more than once.",
    )
    parser.add_argument(
        "--split", choices=("all", "development", "held_out"), default="all",
        help="Evaluate all cases, development cases, or the held-out regression suite.",
    )
    parser.add_argument(
        "--output", type=Path,
        help="Write the JSON report to this path instead of stdout.",
    )
    parser.add_argument(
        "--workdir", type=Path,
        help="Keep per-case SQLite files in a unique subdirectory here for later inspection.",
    )
    args = parser.parse_args(argv)

    try:
        known = {case.scenario_id for case in load_cases()}
        unknown = set(args.scenario_ids or []) - known
        if unknown:
            parser.error(f"unknown scenario ID(s): {', '.join(sorted(unknown))}")
        names = [validate_model_name(name) for name in (args.models or [DEFAULT_MODEL])]
        if not 1 <= len(names) <= 3 or len(set(names)) != len(names):
            raise ValueError("Select one to three distinct models.")
        models = [configured_model(name) for name in names]
        report = evaluate_comparison(
            models,
            scenario_ids=args.scenario_ids,
            split=args.split,
            workdir=args.workdir,
        )
    except (OSError, ValueError) as error:
        print(f"Evaluation could not run: {error}", file=sys.stderr)
        return 2

    report_json = report.model_dump_json(indent=2)
    if args.output is None:
        print(report_json)
    else:
        try:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(report_json + "\n", encoding="utf-8")
        except OSError as error:
            print(f"Could not write evaluation report: {error}", file=sys.stderr)
            return 2
        print(f"Evaluation report written to {args.output}")
    if report.error:
        return 2
    return 0 if all(item.failed_cases == 0 for item in report.reports) else 1
