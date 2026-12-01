"""Configuration, repository-relative glob rules, and package-local framework detection."""
from fnmatch import fnmatchcase
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import PurePosixPath
import re

from git_scope import ReviewError, Unavailable, validate_path


def read_json(path):
    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ReviewError(f"JSON 对象含重复字段：{key}")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ReviewError(f"JSON 不支持常量 {value}")

    try:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream, object_pairs_hook=object_pairs, parse_constant=invalid_constant)
    except (OSError, UnicodeError, ValueError) as exc:
        raise ReviewError(f"无法读取 JSON {path}：{exc}") from exc


def write_json(path, value):
    # ASCII escapes preserve Unix filenames containing non-UTF-8 bytes.
    path.write_text(json.dumps(value, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")


def require_object(value, required, optional=()):
    if not isinstance(value, dict):
        raise ReviewError("预期 JSON 对象")
    missing = sorted(set(required) - value.keys())
    extra = sorted(value.keys() - set(required) - set(optional))
    if missing or extra:
        raise ReviewError(f"对象字段不符合要求。缺少 {missing}，未知 {extra}")
    return value


def string_list(value, label):
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() or "\0" in item for item in value
    ):
        raise ReviewError(f"{label} 需为非空字符串组成的数组")
    return value


@lru_cache(maxsize=4096)
def glob_match(pattern, path):
    patterns = pattern.split("/")
    segments = path.split("/")

    @lru_cache(maxsize=None)
    def match(i, j):
        if i == len(patterns):
            return j == len(segments)
        if patterns[i] == "**":
            return match(i + 1, j) or (j < len(segments) and match(i, j + 1))
        return (j < len(segments) and fnmatchcase(segments[j], patterns[i])
                and match(i + 1, j + 1))

    return match(0, 0)


def matches(patterns, path):
    return any(glob_match(pattern, path) for pattern in patterns)


class Policy:
    def __init__(self, path, rule_dir):
        data = require_object(read_json(path), (
            "schema_version", "max_file_bytes", "include", "exclude", "rules", "framework_dependencies",
        ))
        if type(data["schema_version"]) is not int or data["schema_version"] != 1:
            raise ReviewError("不支持的配置 schema_version")
        limit = data["max_file_bytes"]
        if type(limit) is not int or not 1024 <= limit <= 8 * 1024 * 1024:
            raise ReviewError("max_file_bytes 须为 1024 至 8388608 的整数")
        self.limit = limit
        self.include = string_list(data["include"], "include")
        self.exclude = string_list(data["exclude"], "exclude")
        for glob in [*self.include, *self.exclude]:
            validate_path(glob)
        self.frameworks = data["framework_dependencies"]
        if not isinstance(self.frameworks, dict):
            raise ReviewError("framework_dependencies 需为对象")
        for framework, patterns in self.frameworks.items():
            string_list(patterns, framework)
        if not isinstance(data["rules"], list):
            raise ReviewError("rules 需为数组")
        self.rules = []
        ids = set()
        for rule in data["rules"]:
            require_object(rule, ("id", "file"), ("globs", "frameworks"))
            rule_id, file = rule["id"], rule["file"]
            if (not isinstance(rule_id, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", rule_id)
                    or rule_id in ids or file != rule_id + ".md"
                    or not (rule_dir / file).is_file()):
                raise ReviewError(f"无效、重复或缺少文件的规则：{rule!r}")
            for glob in string_list(rule.get("globs", []), "globs"):
                validate_path(glob)
            frameworks = string_list(rule.get("frameworks", []), "frameworks")
            if set(frameworks) - set(self.frameworks):
                raise ReviewError(f"规则 {rule_id} 引用了未知框架")
            ids.add(rule_id)
            self.rules.append(rule)
        self.rule_files = {rule["id"]: rule["file"] for rule in self.rules}
        self.rule_hashes = {
            rule_id: sha256((rule_dir / file).read_bytes()).hexdigest()
            for rule_id, file in self.rule_files.items()
        }
        canonical_config = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        self.config_hash = sha256(canonical_config.encode("utf-8")).hexdigest()

    def select(self, change, path_filters):
        paths = [path for path in (change.old_path, change.new_path) if path]
        scoped = [path for path in paths if not path_filters or any(
            path == prefix or path.startswith(prefix + "/") for prefix in path_filters
        )]
        if not scoped:
            return [], "不在指定路径范围"
        included = [path for path in scoped if not self.include or matches(self.include, path)]
        if not included:
            return [], "未命中包含规则"
        selected = [path for path in included if not matches(self.exclude, path)]
        return selected, None if selected else "命中排除规则"

    def rule_ids(self, paths, frameworks):
        return [
            rule["id"] for rule in self.rules
            if (not rule.get("globs") and not rule.get("frameworks"))
            or set(rule.get("frameworks", [])).intersection(frameworks)
            or any(matches(rule.get("globs", []), path) for path in paths)
        ]


class Packages:
    def __init__(self, repository, policy):
        self.repo = repository
        self.policy = policy
        self.cache = {}

    def detect(self, path, source):
        package_root, frameworks = None, set()
        for parent in PurePosixPath(path).parents:
            manifest = (parent / "package.json").as_posix()
            key = (manifest, source)
            if key not in self.cache:
                self.cache[key] = self.read_manifest(manifest, source)
            dependencies = self.cache[key]
            if dependencies is not None:
                package_root = parent.as_posix()
                frameworks = {
                    framework for framework, patterns in self.policy.frameworks.items()
                    if any(fnmatchcase(dependency, pattern)
                           for dependency in dependencies for pattern in patterns)
                }
                break
        filename = PurePosixPath(path).name
        if filename.endswith(".vue"):
            frameworks.add("vue")
        if filename.startswith("next.config."):
            frameworks.add("nextjs")
        if filename.startswith(".umirc."):
            frameworks.add("umi")
        return {"root": package_root, "frameworks": sorted(frameworks)}

    def read_manifest(self, path, source):
        try:
            data = self.repo.package(path, source)
            package = json.loads(data) if data is not None else None
            if not isinstance(package, dict):
                return None
            return {
                name for field in (
                    "dependencies", "devDependencies", "peerDependencies", "optionalDependencies",
                ) if isinstance(package.get(field), dict) for name in package[field]
            }
        except (Unavailable, ValueError, UnicodeError):
            return None
