"""Public command-line entry point; offline stages do not need credentials."""
import argparse
from dataclasses import replace
from pathlib import Path
import sys

from .config import Settings, redact
from .storage import read_jsonl


def _positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description="Evaluate LiteratureExplorer with cached evidence")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("collect", "coverage"):
        p = sub.add_parser(name)
        p.add_argument("--limit", type=int)
        p.add_argument("--workers", type=int, choices=(1, 2), default=2)
        p.add_argument("--budget", type=int, default=900)
    p = sub.add_parser("system")
    p.add_argument("--budget", type=int, default=900)
    p = sub.add_parser("evaluate")
    p.add_argument("--limit", type=int)
    p.add_argument("--max-workers", type=int, choices=(1, 2, 3, 4), default=4)
    p.add_argument("--retry-failed", action="store_true", help="Retry saved judge failures, reusing successful scores")
    p.add_argument("--require-verified-config", action="store_true",
                   help="Require scores with recorded judge configuration; do not replay legacy unverified scores")
    p.add_argument("--output-dir", type=Path,
                   help="Separate judge results directory; defaults to a model-specific run directory")
    p.add_argument("--judge-model-name", help="Select a catalogue display name for this run")
    p.add_argument("--allow-legacy-judge", action="store_true",
                   help="Explicitly permit a selected legacy judge listed in the catalogue")
    p.add_argument("--judge-max-completion-tokens", type=_positive_int,
                   help="Override the completion token budget for this run")
    p = sub.add_parser("challenge", help="Collect or inspect the separately frozen challenge benchmark")
    actions = p.add_subparsers(dest="challenge_action", required=True)
    action = actions.add_parser("collect")
    action.add_argument("--workers", type=int, choices=(1, 2), default=2)
    action.add_argument("--limit", type=int)
    action.add_argument("--budget", type=int, default=900)
    actions.add_parser("summarize")
    action = actions.add_parser("evaluate")
    action.add_argument("--max-workers", type=int, choices=(1, 2, 3, 4), default=1)
    action.add_argument("--limit", type=int)
    action.add_argument("--retry-failed", action="store_true")
    action.add_argument("--require-verified-config", action="store_true")
    action.add_argument("--output-dir", type=Path)
    action.add_argument("--judge-model-name", help="Select a catalogue display name for this run")
    action.add_argument("--allow-legacy-judge", action="store_true",
                        help="Explicitly permit a selected legacy judge listed in the catalogue")
    action.add_argument("--judge-max-completion-tokens", type=_positive_int,
                        help="Override the completion token budget for this run")
    sub.add_parser("summarize")
    sub.add_parser("models", help="List available Lehmus judge IDs and display names")
    p = sub.add_parser("package")
    p.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    settings = Settings.load(root)
    if getattr(args, "judge_model_name", None) is not None:
        settings = replace(settings, judge_model="", judge_model_name=args.judge_model_name.strip(),
                           resolved_judge_model_name="")
    if getattr(args, "judge_max_completion_tokens", None) is not None:
        settings = replace(settings, judge_max_completion_tokens=args.judge_max_completion_tokens)
    try:
        if args.command == "collect":
            from .runner import collect
            rows = collect(root, settings, workers=args.workers, limit=args.limit, budget=args.budget)
            print(f"Collected/replayed {len(rows)} cases; results/dataset.jsonl")
        elif args.command == "coverage":
            from .runner import probe_coverage
            rows = probe_coverage(root, settings, workers=args.workers, limit=args.limit, budget=args.budget)
            print(f"Collected/replayed {len(rows)} title probes; results/coverage.jsonl")
        elif args.command == "system":
            from .runner import system_tests
            rows = system_tests(root, settings, budget=args.budget)
            print(f"Protocol checks: {sum(r['passed'] for r in rows)}/{len(rows)} passed")
        elif args.command == "evaluate":
            from .models import default_judge_output, resolve_judge, validate_judge_output
            settings = resolve_judge(settings, allow_legacy=args.allow_legacy_judge)
            output_dir = ((root / args.output_dir).resolve() if args.output_dir
                          else default_judge_output(root, settings))
            validate_judge_output(output_dir, settings.judge_model)
            from .evaluate import evaluate_dataset
            result = evaluate_dataset(read_jsonl(root / "results" / "dataset.jsonl"),
                                      output_dir, settings,
                                      max_workers=args.max_workers, limit=args.limit,
                                      retry_failed=args.retry_failed,
                                      reuse_legacy_cache=not args.require_verified_config)
            print(f"Ragas evaluation: {result.get('status', 'see results/evaluation.json')}")
            print(f"Judge: {settings.judge_model_name} ({settings.judge_model})")
            print(f"Evaluation: {output_dir / 'evaluation.json'}")
            if result.get("legacy_measured_metric_observations"):
                print(f"Replayed {result['legacy_measured_metric_observations']} historical scores; "
                      "their judge settings remain unverified. See results/evaluation.json.")
        elif args.command == "challenge":
            from .challenge import collect_challenge, evaluate_challenge, summarize_challenge
            if args.challenge_action == "collect":
                rows = collect_challenge(root, settings, workers=args.workers, limit=args.limit, budget=args.budget)
                print(f"Collected/replayed {len(rows)} frozen challenge cases; results/challenge/dataset.jsonl")
            elif args.challenge_action == "summarize":
                result = summarize_challenge(root)
                print(f"Challenge collection: {result['collected_cases']}/{result['planned_cases']}; "
                      f"{result['collection_status']}. No automatic answer-accuracy claim.")
            else:
                result, destination = evaluate_challenge(root, settings,
                    output_dir=(root / args.output_dir).resolve() if args.output_dir else None,
                    max_workers=args.max_workers, limit=args.limit, retry_failed=args.retry_failed,
                    require_verified_config=args.require_verified_config,
                    allow_legacy_judge=args.allow_legacy_judge)
                print(f"Challenge Ragas evaluation: {result['status']}; {destination / 'evaluation.json'}")
        elif args.command == "models":
            from .models import list_judge_models
            rows = list_judge_models(settings)
            for row in rows:
                print(f"{row['id']}  {row['name']}")
            if not rows:
                print("No judge models are listed by the configured endpoint.")
        elif args.command == "summarize":
            from .analysis import summarize
            summary = summarize(root)
            print(f"Saved summary: {summary['answered_cases']}/{summary['test_cases_total']} nonempty responses")
        elif args.command == "package":
            from .package import package_submission
            print(package_submission(root, args.output or root / "dist" / "literature-explorer-submission.zip", settings.secret_values()))
    except Exception as exc:
        print(redact(f"{type(exc).__name__}: {exc}", settings.secret_values()), file=sys.stderr)
        return 1
    return 0
