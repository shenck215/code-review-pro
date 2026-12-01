#!/usr/bin/env python3
"""Local command-line entry point for code-review-pro."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys

# Running an installed skill should not create files in its source directory.
sys.dont_write_bytecode = True

from collection import VERSION, batch_tasks, collect, normalize_task
from git_scope import ReviewError
from policy import Policy, read_json
from reporting import render
from snapshots import index_lines
from verification import (
    coverage_summary, entries_by_id, manifest_at, previous_review_at, read_snapshot,
    recheck_summary, review_inputs, review_start,
)


ROOT = Path(__file__).resolve().parents[1]


def output_json(payload):
    print(json.dumps(payload, indent=2, ensure_ascii=True))


def brief_scope(scope):
    if scope is None:
        return None
    return {**{key: value for key, value in scope.items() if key != "selected_commits"},
            "selected_commit_count": len(scope["selected_commits"])}


def prepare(args):
    if args.mode == "batch":
        tasks = batch_tasks(args.tasks.resolve())
    else:
        task = {"id": "review", "mode": args.mode}
        for key in ("repo", "paths", "base", "head", "strategy", "view", "author_email",
                    "author_name", "since", "until", "merges", "mailmap"):
            value = getattr(args, key, None)
            if value is not None:
                task[key] = value
        tasks = [normalize_task(task, Path.cwd())]
    if bool(args.previous_run) != bool(args.previous_review):
        raise ReviewError("--previous-run 和 --previous-review 须同时提供")
    prior = previous_review_at(args.previous_run.expanduser().resolve(),
                               args.previous_review.expanduser()) if args.previous_run else None
    manifest = collect(tasks, Policy(args.config, ROOT / "rules"), args.out.expanduser(), prior)
    print(f"清单已生成：{args.out.expanduser().resolve() / 'manifest.json'}", file=sys.stderr)
    result = []
    for task in manifest["tasks"]:
        row = {key: task[key] for key in ("id", "mode", "repository", "status", "error")}
        row["scope"] = brief_scope(task["scope"])
        row["entries_by_state"] = dict(Counter(item["state"] for item in task["entries"]))
        result.append(row)
    summary = {"run_id": manifest["run_id"], "provenance": manifest["provenance"], "tasks": result}
    if prior is not None:
        summary["previous_review"] = {"run_id": prior["run_id"], "finding_count": len(prior["findings"])}
    output_json(summary)
    return 3 if any(task["status"] == "failed" for task in manifest["tasks"]) else 0


def load_or_default(args, manifest):
    return read_json(args.review) if args.review else review_start(manifest)


def review_command(args):
    run = args.run.expanduser().resolve()
    manifest = manifest_at(run)
    if args.command == "list":
        if args.offset < 0 or not 1 <= args.limit <= 500:
            raise ReviewError("offset 须非负，limit 须为 1 至 500")
        end = args.offset + args.limit
        prior = manifest.get("previous_review")
        if args.previous:
            if prior is None:
                raise ReviewError("清单没有上轮审查结果")
            if args.task or args.state:
                raise ReviewError("--previous 按上轮问题分页，无须指定 --task 或 --state")
            items = prior["findings"]
            output_json({**prior, "findings_total": len(items), "findings": items[args.offset:end],
                         "next_offset": end if end < len(items) else None})
            return 0
        tasks = [task for task in manifest["tasks"] if args.task is None or task["id"] == args.task]
        if not tasks:
            raise ReviewError(f"找不到任务：{args.task!r}")
        result = []
        for task in tasks:
            entries = task["entries"] if args.state is None else [
                item for item in task["entries"] if item["state"] == args.state
            ]
            result.append({**task, "scope": brief_scope(task["scope"]), "entries_total": len(entries),
                           "next_offset": end if end < len(entries) else None,
                           "entries": entries[args.offset:end]})
        listing = {"run_id": manifest["run_id"], "rule_files": manifest["rule_files"], "tasks": result}
        if "provenance" in manifest:
            listing["provenance"] = manifest["provenance"]
        if prior is not None:
            listing["previous_review"] = {"run_id": prior["run_id"], "finding_count": len(prior["findings"])}
        output_json(listing)
        return 0
    if args.command == "inspect":
        return inspect(run, manifest, args)
    if args.command == "init-review":
        output_json(review_start(manifest))
        return 0
    payload = load_or_default(args, manifest)
    records, findings, duplicates = review_inputs(manifest, run, payload)
    rechecks = recheck_summary(manifest, payload, findings)
    coverage = coverage_summary(manifest, records)
    complete = coverage["total"]["complete"]
    if rechecks is not None:
        complete = complete and rechecks["complete"]
        coverage.update(rechecks=rechecks, complete=complete)
    if args.command == "validate":
        validation = {"run_id": manifest["run_id"], "findings": findings,
                      "duplicates_removed": duplicates}
        if rechecks is not None:
            validation["rechecks"] = rechecks
        output_json(validation)
        return 0
    if args.command == "coverage":
        output_json(coverage)
    else:
        template = (ROOT / "templates" / "review-report.md").read_text(encoding="utf-8")
        print(render(manifest, coverage, findings, duplicates, template), end="")
    return 0 if complete or args.allow_partial else 3


def inspect(run, manifest, args):
    entry = entries_by_id(manifest).get(args.entry)
    if entry is None:
        raise ReviewError(f"找不到条目：{args.entry!r}")
    if entry["state"] != "eligible":
        raise ReviewError(f"条目不可审查：{entry['reason']}")
    part = entry[args.part]
    if part is None:
        if args.part == "patch":
            print("此文件只有元数据或路径变化，或者为空文件。", file=sys.stderr)
            return 0
        raise ReviewError("此变更不存在请求的快照侧")
    data = read_snapshot(run, args.entry, args.part, part)
    lines = index_lines(data)
    start = 1 if args.start is None else args.start
    end = args.end if args.end is not None else min(len(lines), start + 199)
    if not lines and args.start is None and args.end is None:
        return 0
    if not 1 <= start <= end <= len(lines):
        raise ReviewError(f"查看区间需位于 1..{len(lines)}")
    for number, line in enumerate(lines[start - 1:end], start):
        # Preserve tabs and escape other control characters from untrusted source.
        decoded = line.decode("utf-8")
        visible = "".join(ch if ch.isprintable() or ch == "\t" else
                          ch.encode("unicode_escape").decode("ascii") for ch in decoded)
        prefix = f"{number:>6} " if args.part != "patch" else ""
        print(prefix + visible)
    if end < len(lines):
        print(f"已显示至 {end}/{len(lines)} 行，可用 --start {end + 1} 继续。", file=sys.stderr)
    return 0


def parser():
    main = argparse.ArgumentParser(description="只读采集 Git 变更并校验审查结果")
    main.add_argument("--version", action="version", version=f"code-review-pro {VERSION}")
    commands = main.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("collect", help="生成任务清单与快照")
    modes = prepare_parser.add_subparsers(dest="mode", required=True)
    for mode in ("workspace", "branch", "author", "batch"):
        command = modes.add_parser(mode)
        command.add_argument("--out", type=Path, required=True, help="仓库外尚未存在的输出目录")
        command.add_argument("--config", type=Path, default=ROOT / "config.json")
        command.add_argument("--previous-run", type=Path, help="上轮审查的快照目录")
        command.add_argument("--previous-review", type=Path, help="上轮填写后的结果 JSON")
        if mode == "batch":
            command.add_argument("--tasks", type=Path, required=True)
            continue
        command.add_argument("--repo", default=".")
        command.add_argument("--path", dest="paths", action="append", help="相对仓库根的文件或目录，可重复")
        if mode == "workspace":
            command.add_argument("--view", choices=("combined", "staged", "unstaged"))
            continue
        command.add_argument("--base", required=mode == "branch")
        command.add_argument("--head")
        if mode == "branch":
            command.add_argument("--strategy", choices=("merge-base", "direct"))
            continue
        command.add_argument("--author-email", action="append")
        command.add_argument("--author-name", action="append")
        command.add_argument("--since")
        command.add_argument("--until")
        command.add_argument("--merges", choices=("exclude", "first-parent"))
        command.add_argument("--mailmap", action="store_true", default=None)
    listing = commands.add_parser("list", help="列出清单和条目")
    listing.add_argument("--run", required=True, type=Path)
    listing.add_argument("--task")
    listing.add_argument("--previous", action="store_true", help="分页列出需要复验的上轮问题")
    listing.add_argument("--state", choices=("eligible", "excluded", "unavailable"))
    listing.add_argument("--offset", type=int, default=0)
    listing.add_argument("--limit", type=int, default=40)
    view = commands.add_parser("inspect", help="查看指定快照或 patch")
    view.add_argument("--run", required=True, type=Path)
    view.add_argument("--entry", required=True)
    view.add_argument("--part", choices=("old", "new", "patch"), default="patch")
    view.add_argument("--start", type=int)
    view.add_argument("--end", type=int)
    start = commands.add_parser("init-review", help="输出待填写的结果 JSON")
    start.add_argument("--run", required=True, type=Path)
    for name in ("validate", "coverage", "report"):
        command = commands.add_parser(name)
        command.add_argument("--run", required=True, type=Path)
        command.add_argument("--review", type=Path, required=name == "validate")
        if name != "validate":
            command.add_argument("--allow-partial", action="store_true")
    return main


def main():
    args = parser().parse_args()
    try:
        return prepare(args) if args.command == "collect" else review_command(args)
    except (ReviewError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.stderr.reconfigure(errors="backslashreplace")
    raise SystemExit(main())
