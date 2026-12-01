"""Capture bounded source snapshots and derive exact changed ranges from Git hunks."""
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from git_scope import git_command, git_environment, read_workspace, Unavailable


HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
REGULAR = {"100644", "100755", "worktree", "000000"}


def line_count(data):
    if not data:
        return 0
    return data.count(b"\n") + (not data.endswith(b"\n"))


def index_lines(data):
    lines = data.split(b"\n")
    return lines[:-1] if lines[-1] == b"" else lines


def text_source(data):
    if b"\0" in data:
        raise Unavailable("二进制内容")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Unavailable("内容不是 UTF-8 文本") from exc
    return data


class SnapshotWriter:
    def __init__(self, output):
        self.output = output
        self.temporary = TemporaryDirectory(prefix=".hunks-", dir=output)
        self.folder = output / "snapshots"
        self.folder.mkdir()
        self.env = git_environment()
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ATTR_NOSYSTEM="1")

    def close(self):
        self.temporary.cleanup()

    def patch(self, old, new):
        if old == new:
            return b"", [], []
        scratch = Path(self.temporary.name)
        (scratch / "old").write_bytes(old)
        (scratch / "new").write_bytes(new)
        raw = git_command(
            scratch, ["-c", f"core.attributesFile={os.devnull}", "diff", "--no-index",
                      "--no-ext-diff", "--no-textconv", "--no-color", "--text",
                      "--diff-algorithm=myers", "--no-indent-heuristic", "--unified=0",
                      "--inter-hunk-context=0", "--", "old", "new"],
            allowed=(0, 1), env=self.env,
        ).stdout
        old_ranges, new_ranges = [], []
        first_hunk = None
        offset = 0
        for line in raw.split(b"\n"):
            match = HUNK.match(line)
            if match:
                if first_hunk is None:
                    first_hunk = offset
                for ranges, start, size in (
                    (old_ranges, match[1], match[2]), (new_ranges, match[3], match[4]),
                ):
                    count = int(size or b"1")
                    if count:
                        begin = int(start)
                        ranges.append([begin, begin + count - 1])
            offset += len(line) + 1
        if first_hunk is None:
            raise Unavailable("内容不同，但 Git 未生成可定位的文本 hunk")
        return raw[first_hunk:], old_ranges, new_ranges

    def save(self, entry_id, suffix, data):
        path = self.folder / f"{entry_id}.{suffix}"
        path.write_bytes(data)
        return {"file": path.relative_to(self.output).as_posix(),
                "sha256": sha256(data).hexdigest(), "lines": line_count(data)}

    def capture(self, repo, unit, change, entry, limit):
        if change.old_mode not in REGULAR or change.new_mode not in REGULAR:
            raise Unavailable("符号链接、子模块或其他 Git 特殊类型")
        old = b"" if not change.old_path else text_source(repo.blob(change.old_oid, limit))
        new = b""
        if change.new_path:
            if unit["after"] == "worktree":
                new, mode = read_workspace(repo.root, change.new_path, limit)
                if change.new_mode != mode:
                    # Git's raw mode remains authoritative for tracked files (core.fileMode).
                    if change.new_mode == "worktree":
                        change = replace(change, new_mode=mode)
                    entry["new"]["mode"] = change.new_mode
            else:
                new = repo.blob(change.new_oid, limit)
            new = text_source(new)
        if old == new and change.status == "M" and change.old_mode == change.new_mode:
            return False
        patch, old_ranges, new_ranges = self.patch(old, new)
        for side, data, ranges in (("old", old, old_ranges), ("new", new, new_ranges)):
            if entry[side] is not None:
                entry[side].update(self.save(entry["id"], side, data), changed=ranges)
        entry["patch"] = self.save(entry["id"], "patch", patch) if patch else None
        entry["file_anchor"] = (
            not old_ranges and not new_ranges
            or change.status in {"R", "C", "T"}
            or bool(change.old_path and change.new_path and change.old_mode != change.new_mode)
        )
        return True
