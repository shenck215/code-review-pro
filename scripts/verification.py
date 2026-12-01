"""Verify exact snapshot anchors, deduplicate findings, and account for coverage."""
from collections import Counter
from hashlib import sha256
import re
import unicodedata
from uuid import UUID

from git_scope import ReviewError
from policy import read_json, require_object
from snapshots import line_count


SEVERITIES = ("P0", "P1", "P2", "P3")
CATEGORIES = ("bug", "correctness", "security", "performance", "reliability", "accessibility",
              "compatibility", "data", "testing", "team")
RECHECK_STATES = ("pending", "open", "fixed", "out_of_scope", "unverified")


def manifest_at(run):
    data = read_json(run / "manifest.json")
    require_object(data, ("schema_version", "run_id", "rule_files", "configuration", "tasks"),
                   ("provenance", "previous_review"))
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ReviewError("不支持的清单版本")
    try:
        if str(UUID(data["run_id"])) != data["run_id"]:
            raise ValueError()
    except (TypeError, AttributeError, ValueError) as exc:
        raise ReviewError("无效的审查清单 run_id") from exc
    return data


def entries_by_id(manifest):
    return {entry["id"]: entry for task in manifest["tasks"] for entry in task["entries"]}


def review_start(manifest):
    payload = {"schema_version": 1, "run_id": manifest["run_id"], "coverage": [], "findings": []}
    if "previous_review" in manifest:
        payload["rechecks"] = [
            {"id": item["id"], "status": "pending", "note": ""}
            for item in manifest["previous_review"]["findings"]
        ]
    return payload


def read_snapshot(run, entry_id, side, item):
    if not re.fullmatch(r"t\d{3,}-\d{6,}", entry_id):
        raise ReviewError(f"无效的快照 ID：{entry_id!r}")
    expected = f"snapshots/{entry_id}.{side}"
    if item.get("file") != expected:
        raise ReviewError(f"快照路径不匹配：{entry_id}.{side}")
    path = run / expected
    if path.is_symlink() or path.parent.is_symlink():
        raise ReviewError(f"快照不能使用符号链接：{entry_id}.{side}")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ReviewError(f"无法读取快照 {entry_id}.{side}：{exc}") from exc
    if sha256(data).hexdigest() != item["sha256"] or line_count(data) != item["lines"]:
        raise ReviewError(f"快照内容与清单不符：{entry_id}.{side}")
    return data


def nonblank(data, field, limit=4000):
    value = data[field]
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ReviewError(f"{field} 须为非空字符串，最多 {limit} 个字符")
    return value


def review_inputs(manifest, run, payload):
    require_object(payload, ("schema_version", "run_id", "coverage", "findings"), ("rechecks",))
    if type(payload["schema_version"]) is not int or payload["schema_version"] != 1:
        raise ReviewError("不支持的审查结果版本")
    if payload["run_id"] != manifest["run_id"]:
        raise ReviewError("审查结果和清单的 run_id 不匹配")
    if not isinstance(payload["coverage"], list) or not isinstance(payload["findings"], list):
        raise ReviewError("coverage 和 findings 需为数组")
    entries = entries_by_id(manifest)
    records = {}
    errors = []
    for index, record in enumerate(payload["coverage"], 1):
        try:
            require_object(record, ("entry_id", "status", "note"))
            identifier = nonblank(record, "entry_id", 64)
            if identifier not in entries or entries[identifier]["state"] != "eligible":
                raise ReviewError(f"{identifier} 不是可审查条目")
            if identifier in records:
                raise ReviewError(f"{identifier} 的覆盖记录重复")
            if record["status"] not in ("reviewed", "skipped"):
                raise ReviewError("status 需为 reviewed 或 skipped")
            note = nonblank(record, "note")
            if record["status"] == "reviewed":
                for side in ("old", "new"):
                    if entries[identifier][side] is not None:
                        read_snapshot(run, identifier, side, entries[identifier][side])
            records[identifier] = {**record, "entry_id": identifier, "note": note}
        except ReviewError as exc:
            errors.append(f"coverage[{index}] {exc}")
    findings = []
    for index, finding in enumerate(payload["findings"], 1):
        try:
            findings.append(validate_finding(finding, entries, records))
        except ReviewError as exc:
            errors.append(f"findings[{index}] {exc}")
    if errors:
        raise ReviewError("\n".join(errors))
    unique = deduplicate(findings)
    return records, unique, len(findings) - len(unique)


def validate_finding(finding, entries, records):
    fields = ("entry_id", "side", "path", "severity", "category", "title", "impact",
              "evidence", "recommendation", "verification")
    require_object(finding, fields, ("start_line", "end_line"))
    item = {key: nonblank(finding, key, 200 if key == "title" else 4000)
            for key in fields if key != "path"}
    path = finding["path"]
    if not isinstance(path, str):
        raise ReviewError("path 须为字符串")
    item["path"] = path
    entry_id = item["entry_id"]
    entry = entries.get(entry_id)
    if entry is None or records.get(entry_id, {}).get("status") != "reviewed":
        raise ReviewError(f"{entry_id} 没有有效的 reviewed 覆盖记录")
    if item["severity"] not in SEVERITIES or item["category"] not in CATEGORIES:
        raise ReviewError("severity 或 category 不在允许值内")
    side = item["side"]
    if side == "file":
        if "start_line" in finding or "end_line" in finding:
            raise ReviewError("文件级定位不带行号")
        target = entry["new"] or entry["old"]
        if not entry["file_anchor"] or path != target["path"]:
            raise ReviewError("文件级定位与清单路径或变更类型不匹配")
        return item
    if side not in ("old", "new") or entry.get(side) is None:
        raise ReviewError("快照侧无效或该侧不存在")
    target = entry[side]
    if path != target["path"]:
        raise ReviewError(f"路径须匹配 {side} 侧：{target['path']!r}")
    start, end = finding.get("start_line"), finding.get("end_line")
    if type(start) is not int or type(end) is not int or not 1 <= start <= end <= target["lines"]:
        raise ReviewError(f"行号不在 {side} 侧文件范围内")
    if not any(first <= start <= end <= last for first, last in target["changed"]):
        raise ReviewError(f"行号须完全落在 {side} 侧一个变更区间内")
    item.update(start_line=start, end_line=end)
    return item


def finding_sort(finding):
    return (SEVERITIES.index(finding["severity"]), finding["entry_id"], finding["side"],
            finding.get("start_line", 0), finding.get("end_line", 0), finding["title"],
            finding["verification"], finding["evidence"], finding["impact"], finding["recommendation"])


def deduplicate(findings):
    groups = {}
    result = []
    for finding in sorted(findings, key=finding_sort):
        title = " ".join(unicodedata.normalize("NFKC", finding["title"]).casefold().split())
        key = (finding["entry_id"], finding["side"], finding["path"], finding["category"], title)
        start, end = finding.get("start_line", 0), finding.get("end_line", 0)
        ranges = groups.setdefault(key, [])
        if any(start <= last and first <= end for first, last in ranges):
            continue
        ranges.append((start, end))
        result.append(finding)
    return result


def recheck_summary(manifest, payload, findings):
    """Reports missing dispositions as pending even when omitted from the result JSON."""
    prior = manifest.get("previous_review")
    records = payload.get("rechecks", [])
    if not isinstance(records, list):
        raise ReviewError("rechecks 需为数组")
    if prior is None:
        if records:
            raise ReviewError("清单没有上轮问题")
        return None

    dispositions = {
        item["id"]: {"id": item["id"], "status": "pending", "note": ""}
        for item in prior["findings"]
    }
    matches = Counter((finding["entry_id"], finding["title"]) for finding in findings)
    seen = set()
    for record in records:
        require_object(record, ("id", "status", "note"), ("current",))
        identifier = nonblank(record, "id", 64)
        if identifier not in dispositions or identifier in seen:
            raise ReviewError(f"未知或重复的复验编号：{identifier}")
        seen.add(identifier)
        status = record["status"]
        if status not in RECHECK_STATES:
            raise ReviewError(f"{identifier} 的复验状态无效")
        if status == "pending":
            if record["note"] != "":
                raise ReviewError(f"{identifier} 的待复验记录须使用空 note")
        else:
            nonblank(record, "note")
        if "current" in record:
            if status != "open":
                raise ReviewError(f"{identifier} 仅在仍存在时可关联本轮问题")
            current = require_object(record["current"], ("entry_id", "title"))
            match = (nonblank(current, "entry_id", 64), nonblank(current, "title", 200))
            if matches[match] != 1:
                raise ReviewError(f"{identifier} 关联的本轮问题必须存在且唯一")
        dispositions[identifier] = record

    counts = Counter(row["status"] for row in dispositions.values())
    return {
        "previous_run_id": prior["run_id"],
        "counts": {state: counts[state] for state in RECHECK_STATES},
        "complete": not (counts["pending"] or counts["unverified"]),
        "items": list(dispositions.values()),
    }


def previous_review_at(run, result_path):
    """Import the previous result using its original line and snapshot validator."""
    manifest = manifest_at(run)
    payload = read_json(result_path)
    _records, findings, _duplicates = review_inputs(manifest, run, payload)
    rechecks = recheck_summary(manifest, payload, findings)
    entries = entries_by_id(manifest)
    items = []
    for finding in findings:
        entry = entries[finding["entry_id"]]
        unit = entry["unit"]
        use_old = finding["side"] == "old" or entry["new"] is None
        items.append({
            "source_run_id": manifest["run_id"], "before": unit["before"], "after": unit["after"],
            "revision": unit["before"] if use_old else unit["after"], "finding": finding,
        })
    if rechecks:
        previous_items = {item["id"]: item for item in manifest["previous_review"]["findings"]}
        for disposition in rechecks["items"]:
            if disposition["status"] != "fixed" and "current" not in disposition:
                items.append(previous_items[disposition["id"]])

    unique = {}
    for item in items:
        finding = item["finding"]
        key = (item["before"], item["after"], finding["side"], finding["path"],
               finding.get("start_line"), finding.get("end_line"), finding["title"])
        unique.setdefault(key, item)
    return {
        "run_id": manifest["run_id"],
        "skill_version": manifest.get("provenance", {}).get("skill_version"),
        "findings": [
            {**item, "id": f"prev-{index:04d}"}
            for index, item in enumerate(unique.values(), 1)
        ],
    }


def coverage_summary(manifest, records):
    tasks = []
    total = Counter()
    for task in manifest["tasks"]:
        issues = []
        counts = Counter()
        for entry in task["entries"]:
            record = records.get(entry["id"], {})
            state = entry["state"]
            if state == "eligible":
                state = record.get("status", "pending")
            counts[state] += 1
            if state in ("pending", "skipped", "unavailable"):
                issues.append({
                    "entry_id": entry["id"], "state": state,
                    "path": (entry["new"] or entry["old"])["path"], "unit": entry["unit"]["id"],
                    "reason": record.get("note") or entry["reason"],
                })
        failed = int(task["status"] == "failed")
        counts["failed_tasks"] = failed
        total.update(counts)
        tasks.append({"id": task["id"], **metrics(counts), "issues": issues})
    return {"total": metrics(total), "tasks": tasks}


def metrics(counts):
    keys = ("reviewed", "skipped", "pending", "unavailable", "excluded", "failed_tasks")
    result = {key: counts.get(key, 0) for key in keys}
    denominator = sum(result[key] for key in keys[:4])
    result["denominator"] = denominator
    result["percent"] = round(100 * result["reviewed"] / denominator, 2) if denominator else None
    result["complete"] = not any(result[key] for key in ("skipped", "pending", "unavailable", "failed_tasks"))
    return result
