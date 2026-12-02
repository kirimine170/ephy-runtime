#!/usr/bin/env python3
"""Run and review the ephy stability experiment."""

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from packages.stability_eval import data, judge, review
from packages.stability_eval.runner import LIMIT_NOTE, redact, run
from packages.stability_eval.summary import summarize


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    execute = commands.add_parser("run")
    execute.add_argument("--trial", action="store_true")
    execute.add_argument("--model")
    execute.add_argument("--temperature", type=float)
    execute.add_argument("--max-tokens", type=int)
    execute.add_argument("--max-calls", type=int)
    execute.add_argument("--seed", type=int)
    execute.add_argument("--label", default="stability")
    execute.add_argument("--pricing", type=Path)
    execute.add_argument("--allow-stale-pricing", action="store_true")
    execute.add_argument("--run-cap")
    execute.add_argument("--month-cap")
    execute.add_argument("--i-know-month-cap", action="store_true")
    execute.add_argument("--dry-run", action="store_true")
    execute.add_argument("--resume")
    execute.add_argument("--prompt", help="リポジトリ内のシステムプロンプト（既定は v3）")
    execute.add_argument("--probe-set", choices=sorted(data.PROBE_SETS))
    execute.add_argument("--rubric", choices=sorted(data.RUBRICS))
    execute.add_argument("--reps", type=int, help="各問の回数の上限")
    execute.add_argument("--allow-no-relation-layer", action="store_true",
                         help="関係別の質問を関係層のないプロンプトで回す（基準を取るときだけ）")

    commands.add_parser("check-key")
    for name in ("judge-pack", "judge-ingest", "add-concern", "hand-sheet", "calibrate", "summarize"):
        command = commands.add_parser(name)
        if name == "add-concern":
            command.add_argument("--run-id", required=True)
        else:
            command.add_argument("run_id")
        if name == "judge-ingest":
            command.add_argument("results", type=Path)
            command.add_argument("--allow-partial", action="store_true")
        if name in {"add-concern", "hand-sheet"}:
            command.add_argument("--rep", type=int, required=True)
        if name == "add-concern":
            for field in ("probe-id", "quoted-span", "category", "source"):
                command.add_argument(f"--{field}", required=True)
            command.add_argument("--note", default="")
            command.add_argument("--candidate-id")
            command.add_argument("--created-at")
        if name == "calibrate":
            command.add_argument("--sheet", required=True, type=Path)
        if name == "summarize":
            command.add_argument("--previous")
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    key = os.environ.get("OPENAI_API_KEY")
    if args.command == "check-key":
        print("set" if key else "not set")
        return 0
    try:
        if args.command == "run":
            result = run(args)
            if args.dry_run:
                print(json.dumps(result, ensure_ascii=False))
                return 0
            if result["stop_reason"] == "http_429":
                print(LIMIT_NOTE, file=sys.stderr)
            print(json.dumps({field: result[field] for field in ("run_id", "stop_reason", "stop_detail")},
                             ensure_ascii=False))
            return {"completed": 0, "interrupted": 130}.get(result["stop_reason"], 1)

        path = data.run_path(args.run_id)
        if args.command == "judge-pack":
            print(f"採点用の応答 {judge.prepare(path)}件．")
        elif args.command == "judge-ingest":
            print(f"採点結果 {judge.ingest(path, args.results, args.allow_partial)}件．")
        elif args.command == "add-concern":
            row = judge.concern(path, args.probe_id, args.rep, args.quoted_span, args.category,
                                args.note, args.candidate_id, args.source, args.created_at)
            judge.append_concerns(path, [redact(row, key)])
        elif args.command == "hand-sheet":
            print(f"手採点シートに応答 {review.hand_sheet(path, args.rep)}件．")
        elif args.command == "calibrate":
            report = review.calibrate(path, args.sheet)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            low = [axis for axis, stats in report.items()
                   if stats["within_one"] is not None and stats["within_one"] < .8]
            if low:
                print(f"1点差以内の一致が80%未満の観点（{'，'.join(low)}）は，採点例を見直してください．")
        elif args.command == "summarize":
            previous = data.run_path(args.previous) if args.previous else None
            print(summarize(path, previous))
        return 0
    except (KeyError, TypeError, ValueError, OSError) as error:
        print(redact(str(error), key), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
