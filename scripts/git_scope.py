"""Read local Git data and describe exactly what each review unit compares."""
from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import re
import stat
import subprocess


class ReviewError(Exception):
    pass


class Unavailable(ReviewError):
    pass


class NoRepository(ReviewError):
    pass


def git_environment():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        LC_ALL="C", GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0",
    )
    return env


def git_command(cwd, args, *, allowed=(0,), env=None, input_bytes=None):
    command = ["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
               *args]
    try:
        result = subprocess.run(
            command, cwd=cwd, env=env or git_environment(), input=input_bytes,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
        )
    except OSError as exc:
        raise ReviewError(f"无法运行 Git（{cwd}）：{exc}") from exc
    if result.returncode not in allowed:
        message = result.stderr.decode("utf-8", "backslashreplace").strip()
        raise ReviewError(f"Git {args[0]} 失败（{result.returncode}）：{message}")
    return result


def git_line(data):
    return os.fsdecode(data[:-1] if data.endswith(b"\n") else data)


def tokens(data):
    if not data:
        return []
    if not data.endswith(b"\0"):
        raise ReviewError("Git 输出缺少 NUL 终止符")
    return data[:-1].split(b"\0")


def valid_path(path):
    return (
        isinstance(path, str) and bool(path) and "\0" not in path
        and all(part not in {"", ".", ".."} for part in path.split("/"))
    )


def validate_path(path):
    if not valid_path(path):
        raise ReviewError(f"路径须为仓库根目录相对路径：{path!r}")
    return path


def within(path, root):
    return path == root or root in path.parents


@dataclass(frozen=True)
class Change:
    status: str
    old_path: str
    new_path: str
    old_mode: str
    new_mode: str
    old_oid: str
    new_oid: str
    similarity: int = None


MISSING_OID = "0"


def parse_raw(data):
    parts = iter(tokens(data))
    try:
        for item in parts:
            if not item.startswith(b":"):
                raise ReviewError("无法解析 Git --raw 记录")
            old_mode, new_mode, old_oid, new_oid, change = item[1:].decode("ascii").split()
            status = change[0]
            path = validate_path(os.fsdecode(next(parts)))
            target = validate_path(os.fsdecode(next(parts))) if status in {"R", "C"} else path
            yield Change(status, path if status != "A" else None,
                         target if status != "D" else None,
                         old_mode, new_mode, old_oid, new_oid,
                         int(change[1:]) if len(change) > 1 else None)
    except (StopIteration, ValueError) as exc:
        raise ReviewError("Git --raw 记录不完整") from exc


DIFF_RAW = [
    "--raw", "-z", "--no-abbrev", "--no-ext-diff", "--no-textconv",
    "--no-color", "--ignore-submodules=dirty", "-M50%", "-l0",
]


class Repository:
    def __init__(self, path):
        self.env = git_environment()
        location = Path(path).expanduser().resolve()
        if not location.is_dir():
            raise NoRepository(f"仓库目录不存在：{location}")
        probe = git_command(
            location, ["rev-parse", "--show-toplevel"], allowed=(0, 128), env=self.env,
        )
        if probe.returncode != 0:
            reason = git_line(probe.stderr)
            if "not a git repository" in reason:
                raise NoRepository(f"目录不在 Git 工作树内：{location}")
            raise ReviewError(f"无法读取 Git 工作树 {location}：{reason}")
        self.root = Path(git_line(probe.stdout)).resolve()
        self.git_dir = Path(git_line(self.run("rev-parse", "--absolute-git-dir"))).resolve()
        common = Path(git_line(self.run("rev-parse", "--git-common-dir")))
        self.common_dir = (self.root / common).resolve()

    def run(self, *args, **kwargs):
        return git_command(self.root, args, env=self.env, **kwargs).stdout

    def commit(self, ref, *, optional=False):
        result = git_command(
            self.root, ["rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}"],
            allowed=(0, 1), env=self.env,
        )
        if result.returncode != 0:
            if optional:
                return None
            raise ReviewError(f"引用无法解析为本地提交：{ref!r}")
        return git_line(result.stdout)

    def empty_tree(self):
        return git_line(self.run("hash-object", "-t", "tree", "--stdin", input_bytes=b""))

    def require_history(self):
        if self.run("rev-parse", "--is-shallow-repository") == b"true\n":
            raise ReviewError("浅克隆缺少完整历史。请使用已有完整历史的本地仓库")

    def tree_changes(self, before, after):
        return list(parse_raw(self.run("diff", *DIFF_RAW, before, after, "--")))

    def workspace_changes(self, head, view):
        # Git config can define executable clean/process filters. Disable them for this read.
        config_keys = self.run(
            "config", "--null", "--name-only", "--get-regexp",
            r"^filter\..*\.(clean|smudge|process|required)$", allowed=(0, 1),
        )
        overrides = []
        for key in sorted({os.fsdecode(key) for key in tokens(config_keys)}):
            value = "false" if key.endswith(".required") else ""
            overrides.extend(["-c", f"{key}={value}"])
        comparison = {
            "combined": [head or self.empty_tree()],
            "staged": ["--cached", head or self.empty_tree()],
            "unstaged": [],
        }[view]
        options = [*overrides, "diff", *DIFF_RAW, "--ita-invisible-in-index"]
        changes = list(parse_raw(self.run(*options, *comparison, "--")))
        if view == "staged":
            return changes
        untracked = tokens(self.run("ls-files", "--others", "--exclude-standard", "-z", "--"))
        removed_paths = {change.old_path: index for index, change in enumerate(changes)
                         if change.status in {"D", "R"}}
        for raw_path in untracked:
            # ls-files can report an embedded repository as a directory.
            path = validate_path(os.fsdecode(raw_path).removesuffix("/"))
            index = removed_paths.get(path)
            if index is not None:
                removed = changes[index]
                changes[index] = Change(
                    "M", path, path, removed.old_mode, "worktree", removed.old_oid, MISSING_OID,
                )
                if removed.status == "R":
                    # A staged rename with its source recreated is a net modification plus addition.
                    changes.append(Change("A", None, removed.new_path, "000000",
                                          removed.new_mode, MISSING_OID, removed.new_oid))
            else:
                changes.append(Change("A", None, path, "000000", "worktree",
                                      MISSING_OID, MISSING_OID))
        return changes

    def blob(self, oid, limit):
        if int(oid, 16) == 0:
            raise Unavailable("Git 未提供对象标识")
        try:
            size = int(self.run("cat-file", "-s", oid))
            if size > limit:
                raise Unavailable(f"文件超过 {limit} 字节")
            return self.run("cat-file", "blob", oid)
        except ReviewError as exc:
            raise Unavailable(str(exc)) from exc

    def package(self, path, source):
        if source == "worktree":
            data, _mode = read_workspace(self.root, path, 262144)
            return data
        if source == "index":
            target = ":" + path
        elif source:
            target = f"{source}:{path}"
        else:
            return None
        result = git_command(
            self.root, ["rev-parse", "--verify", "--quiet", "--end-of-options", target],
            allowed=(0, 1, 128), env=self.env,
        )
        return self.blob(git_line(result.stdout), 262144) if result.returncode == 0 else None


def read_workspace(root, path, limit):
    parts = validate_path(path).split("/")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    current = None
    try:
        current = os.open(root, directory_flags)
        for part in parts[:-1]:
            child = os.open(part, directory_flags, dir_fd=current)
            os.close(current)
            current = child
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open(parts[-1], flags, dir_fd=current)
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise Unavailable("工作树目标为目录、嵌入仓库或其他非普通文件")
            if before.st_size > limit:
                raise Unavailable(f"文件超过 {limit} 字节")
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            current_stat = os.stat(parts[-1], dir_fd=current, follow_symlinks=False)
            if (len(data) > limit or before.st_size != len(data)
                    or file_identity(before) != file_identity(after)
                    or file_identity(after) != file_identity(current_stat)):
                raise Unavailable("文件在采集期间发生变化")
            mode = "100755" if before.st_mode & stat.S_IXUSR else "100644"
            return data, mode
    except OSError as exc:
        raise Unavailable(f"无法读取工作树文件：{exc.strerror}") from exc
    finally:
        if current is not None:
            os.close(current)


def file_identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def parse_time(value):
    if value is None:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})", value):
        raise ReviewError(f"时间需包含秒及明确时区，例如 2026-12-01T00:00:00+08:00：{value!r}")
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except (ValueError, OverflowError) as exc:
        raise ReviewError(f"无效时间：{value!r}") from exc


def scope_label(before, after, kind, identifier=None):
    return {"id": identifier or kind, "kind": kind, "before": before, "after": after}


def plan_review(repo, task):
    mode = task["mode"]
    if mode == "workspace":
        view = task.get("view", "combined")
        head = repo.commit("HEAD", optional=True)
        if repo.run("ls-files", "--unmerged", "-z", "--"):
            raise ReviewError("索引含未解决的合并冲突，无法建立单一工作区快照")
        # Resolve head only once. Stage and worktree snapshots are captured while collecting.
        before = "index" if view == "unstaged" else head
        after = "index" if view == "staged" else "worktree"
        unit = scope_label(before, after, f"workspace_{view}")
        branch = git_line(repo.run("symbolic-ref", "--quiet", "--short", "HEAD", allowed=(0, 1)))
        scope = {"head": head, "branch": branch or None, "view": view, "selected_commits": []}
        return scope, [(unit, repo.workspace_changes(head, view))]
    requested_head = task.get("head", "HEAD")
    requested_base = task.get("base")
    head = repo.commit(requested_head)
    base = repo.commit(requested_base) if requested_base is not None else None
    scope = {
        "requested_head": requested_head, "head": head,
        "requested_base": requested_base, "base": base, "selected_commits": [],
    }
    if mode == "branch":
        strategy = task.get("strategy", "merge-base")
        if strategy == "merge-base":
            repo.require_history()
            bases = repo.run("merge-base", "--all", base, head, allowed=(0, 1)).splitlines()
            if len(bases) != 1:
                raise ReviewError(f"找到 {len(bases)} 个共同基线。请明确指定基线并使用 --strategy direct")
            comparison = bases[0].decode("ascii")
        else:
            comparison = base
        scope.update(strategy=strategy, comparison_base=comparison)
        unit = scope_label(comparison, head, "branch")
        return scope, [(unit, repo.tree_changes(comparison, head))]
    repo.require_history()
    merge_policy = task.get("merges", "exclude")
    emails = [value.casefold() for value in task.get("author_email", [])]
    names = task.get("author_name", [])
    since = parse_time(task.get("since"))
    until = parse_time(task.get("until"))
    scope.update(
        author_email=task.get("author_email", []), author_name=names,
        since=task.get("since"), until=task.get("until"), time_field="author",
        merges=merge_policy, mailmap=task.get("mailmap", False),
        revision_range=f"{base}..{head}" if base else head,
    )
    return scope, author_units(repo, scope, emails, names, since, until)


def author_units(repo, scope, emails, names, since, until):
    fmt = "%H%x00%P%x00%at%x00%aN%x00%aE" if scope["mailmap"] else "%H%x00%P%x00%at%x00%an%x00%ae"
    fields = tokens(repo.run(
        "log", "-z", "--reverse", "--topo-order", "--no-show-signature", "--no-notes",
        "--no-decorate", "--no-color", f"--format={fmt}", scope["revision_range"], "--",
    ))
    if len(fields) % 5:
        raise ReviewError("无法解析提交及作者元数据")
    for i in range(0, len(fields), 5):
        oid, parent_text, stamp, name, email = (
            field.decode("utf-8", "surrogateescape") for field in fields[i:i + 5]
        )
        if email.casefold() not in emails and name not in names:
            continue
        timestamp = int(stamp)
        if (since is not None and timestamp < since) or (until is not None and timestamp >= until):
            continue
        parents = parent_text.split()
        if len(parents) > 1 and scope["merges"] == "exclude":
            continue
        parent = parents[0] if parents else None
        kind = "merge_first_parent" if len(parents) > 1 else "author_commit"
        unit = scope_label(parent, oid, kind, oid)
        unit.update(author={"name": name, "email": email, "timestamp": timestamp}, parents=parents)
        scope["selected_commits"].append(unit)
        yield unit, repo.tree_changes(parent or repo.empty_tree(), oid)
