"""Prepare a review manifest and its source snapshots outside working repositories."""
from pathlib import Path
import re
from shutil import rmtree
from uuid import uuid4

from git_scope import NoRepository, Repository, ReviewError, Unavailable, plan_review, parse_time
from git_scope import validate_path, within
from policy import Packages, read_json, require_object, string_list, write_json
from snapshots import SnapshotWriter


VERSION = "1.3.0"
COMMON = {"paths"}
OPTIONS = {
    "workspace": {"view"},
    "branch": {"base", "head", "strategy"},
    "author": {"base", "head", "author_email", "author_name", "since", "until", "merges", "mailmap"},
}
CHOICES = {
    "view": {"combined", "staged", "unstaged"},
    "strategy": {"merge-base", "direct"},
    "merges": {"exclude", "first-parent"},
}


def normalize_task(task, cwd):
    if not isinstance(task, dict) or not isinstance(task.get("mode"), str):
        raise ReviewError("每项任务需要 mode")
    mode = task["mode"]
    if mode not in OPTIONS:
        raise ReviewError(f"未知任务模式：{mode!r}")
    required = {"id", "mode", "repo"}
    if mode == "branch":
        required.add("base")
    require_object(task, required, (COMMON | OPTIONS[mode]) - required)
    task = dict(task)
    if not isinstance(task["id"], str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", task["id"]):
        raise ReviewError("任务 id 需为 1 至 64 位字母、数字、点、下划线或连字符，首位为字母或数字")
    for field in ("repo", "head", "base", "since", "until"):
        if field in task and (
            not isinstance(task[field], str) or not task[field].strip() or "\0" in task[field]
        ):
            raise ReviewError(f"{field} 需为非空字符串")
    for field, choices in CHOICES.items():
        if field in task and (not isinstance(task[field], str) or task[field] not in choices):
            raise ReviewError(f"{field} 需为 {', '.join(sorted(choices))} 之一")
    task["repo"] = str((cwd / Path(task["repo"]).expanduser()).resolve())
    paths = string_list(task.get("paths", []), "paths")
    task["paths"] = sorted({validate_path(path.rstrip("/")) for path in paths if path != "."})
    if "." in paths:
        task["paths"] = []
    if mode == "author":
        emails = string_list(task.get("author_email", []), "author_email")
        names = string_list(task.get("author_name", []), "author_name")
        if not (emails or names):
            raise ReviewError("author 模式需要明确的作者邮箱或 Git 显示名")
        if "mailmap" in task and type(task["mailmap"]) is not bool:
            raise ReviewError("mailmap 需为布尔值")
        since, until = parse_time(task.get("since")), parse_time(task.get("until"))
        if since is not None and until is not None and since >= until:
            raise ReviewError("since 须早于 until")
    return task


def batch_tasks(path):
    data = require_object(read_json(path), ("schema_version", "tasks"))
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ReviewError("不支持的 batch schema_version")
    tasks = data["tasks"]
    if not isinstance(tasks, list) or not tasks:
        raise ReviewError("batch 至少需要一个任务")
    result = [normalize_task(task, path.parent) for task in tasks]
    if len({task["id"] for task in result}) != len(result):
        raise ReviewError("batch 的任务 id 必须唯一")
    return result


def repo_for(task):
    try:
        return Repository(task["repo"]), None
    except ReviewError as exc:
        return None, str(exc)


def safe_output(path, repositories):
    if path.is_symlink():
        raise ReviewError("输出目录不能是符号链接")
    output = path.resolve()
    if output.exists() or not output.parent.is_dir():
        raise ReviewError("输出目录须尚未存在，且父目录须已存在")
    try:
        Repository(output.parent)
    except NoRepository:
        pass
    else:
        raise ReviewError("输出目录需位于 Git 工作树之外")
    if any(within(output, root) for repo, _error in repositories if repo
           for root in (repo.root, repo.git_dir, repo.common_dir)):
        raise ReviewError("输出目录需位于 Git 工作树及 Git 元数据目录之外")
    return output


def collect(tasks, policy, output_path, previous_review=None):
    repositories = [repo_for(task) for task in tasks]
    output = safe_output(output_path, repositories)
    output.mkdir(mode=0o700)
    keep = False
    try:
        writer = SnapshotWriter(output)
        try:
            rows = [collect_task(task, repo, error, policy, writer, index)
                    for index, (task, (repo, error)) in enumerate(zip(tasks, repositories), 1)]
        finally:
            writer.close()
        manifest = {
            "schema_version": 1, "run_id": str(uuid4()), "rule_files": policy.rule_files,
            "provenance": {
                "skill_version": VERSION,
                "configuration_sha256": policy.config_hash,
                "rule_sha256": policy.rule_hashes,
            },
            "configuration": {
                "max_file_bytes": policy.limit, "include": policy.include, "exclude": policy.exclude,
            },
            "tasks": rows,
        }
        if previous_review is not None:
            manifest["previous_review"] = previous_review
        write_json(output / "manifest.json", manifest)
        keep = True
        return manifest
    finally:
        if not keep:
            rmtree(output)


def collect_task(task, repo, error, policy, writer, ordinal):
    result = {
        "id": task["id"], "mode": task["mode"],
        "repository": str(repo.root) if repo else task["repo"],
        "status": "failed", "error": error, "scope": None, "entries": [],
    }
    if error:
        return result
    row_counter = 0
    entries = []
    try:
        scope, units = plan_review(repo, task)
        scope["paths"] = task["paths"]
        packages = Packages(repo, policy)
        for unit, changes in units:
            for change in sorted(changes, key=lambda item: (item.new_path or item.old_path, item.status)):
                row_counter += 1
                entry = collect_entry(
                    f"t{ordinal:03d}-{row_counter:06d}", change, unit, task, repo, policy,
                    packages, writer,
                )
                if entry is not None:
                    entries.append(entry)
    except ReviewError as exc:
        for snapshot in writer.folder.glob(f"t{ordinal:03d}-*"):
            snapshot.unlink()
        result["error"] = str(exc)
    else:
        result.update(status="collected", scope=scope, entries=entries)
    return result


def collect_entry(entry_id, change, unit, task, repo, policy, packages, writer):
    paths, excluded = policy.select(change, task["paths"])
    old = {"path": change.old_path, "mode": change.old_mode} if change.old_path else None
    new = {"path": change.new_path, "mode": change.new_mode} if change.new_path else None
    entry = {
        "id": entry_id, "unit": unit, "status": change.status, "similarity": change.similarity,
        "old": old, "new": new, "state": "excluded" if excluded else "eligible",
        "reason": excluded, "rules": [], "packages": {}, "patch": None, "file_anchor": False,
    }
    if excluded:
        return entry
    for label, path, source in (("old", change.old_path, unit["before"]),
                                ("new", change.new_path, unit["after"])):
        if path is not None:
            entry["packages"][label] = packages.detect(path, source)
    frameworks = {name for package in entry["packages"].values() for name in package["frameworks"]}
    entry["rules"] = policy.rule_ids(paths, frameworks)
    try:
        if not writer.capture(repo, unit, change, entry, policy.limit):
            return None
    except Unavailable as exc:
        entry.update(state="unavailable", reason=str(exc))
    return entry
