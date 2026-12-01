"""Render the checked review and its limits in Chinese Markdown."""
from collections import Counter, defaultdict
import re
from string import Template

from verification import SEVERITIES


MODES = {"workspace": "工作区", "branch": "分支", "author": "作者提交"}
VIEWS = {"combined": "合并视图", "staged": "暂存区", "unstaged": "未暂存区"}
STATES = {"pending": "未审查", "skipped": "人工跳过", "unavailable": "无法采集"}
RECHECK_LABELS = {
    "pending": "待复验", "open": "仍存在", "fixed": "已修复",
    "out_of_scope": "超出本轮范围", "unverified": "证据不足",
}


def display(value):
    return "".join(
        ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii")
        for ch in str(value)
    )


def md(value):
    return re.sub(r"([\\`*_{}\[\]<>()#+.!|~&])", r"\\\1", display(value))


def coverage_text(stats):
    percentage = "无分母" if stats["percent"] is None else f'{stats["percent"]:.2f}%'
    return (
        f'{stats["reviewed"]}/{stats["denominator"]}（{percentage}），'
        f'未审查 {stats["pending"]}，跳过 {stats["skipped"]}，无法采集 {stats["unavailable"]}，'
        f'筛选排除 {stats["excluded"]}，采集失败任务 {stats["failed_tasks"]}。'
    )


def scope_lines(task):
    scope = task["scope"]
    lines = []
    if scope["paths"]:
        lines.append("- 路径范围为 " + "、".join(md(path) for path in scope["paths"]))
    if task["mode"] == "workspace":
        branch = md(scope["branch"]) if scope["branch"] else "分离 HEAD"
        lines.append(f'- 工作区采用{VIEWS[scope["view"]]}，分支为 {branch}，HEAD 为 `{scope["head"] or "无提交"}`。')
    if task["mode"] == "branch":
        strategy = "共同祖先" if scope["strategy"] == "merge-base" else "显式基线"
        lines.extend([
            f'- 基线引用为 {md(scope["requested_base"])}，解析为 `{scope["base"]}`。',
            f'- 目标引用为 {md(scope["requested_head"])}，解析为 `{scope["head"]}`。',
            f'- 比较使用{strategy} `{scope["comparison_base"]}` 到目标提交。',
        ])
    if task["mode"] == "author":
        merge = "排除合并提交" if scope["merges"] == "exclude" else "纳入相对第一父提交的合并差异"
        lines.extend([
            f'- 提交范围为 `{scope["revision_range"]}`，目标引用为 {md(scope["requested_head"])}。',
            "- 邮箱筛选为 " + ("、".join(md(value) for value in scope["author_email"]) or "无") + "。",
            "- 显示名筛选为 " + ("、".join(md(value) for value in scope["author_name"]) or "无") + "。",
            f'- 作者时间为 {md(scope["since"] or "无起点")} 至 {md(scope["until"] or "无终点")}，'
            f'起点包含、终点排除。匹配 {len(scope["selected_commits"])} 个提交，{merge}。',
            "- 身份来自 " + ("Git mailmap 校正后的作者字段。" if scope["mailmap"] else "提交记录中的作者字段。"),
            "- 每项对应单个提交相对其父提交的差异。合并项单列。"
              "这些数据描述提交上下文，人员责任需要结合原始协作记录核实。",
        ])
    return lines


def authors(task, stats, findings, by_entry):
    if task["mode"] != "author":
        return []
    totals, names = defaultdict(Counter), defaultdict(set)
    selected, denominator, reviewed = Counter(), Counter(), Counter()
    gaps = {item["entry_id"] for item in stats["issues"]}
    for unit in task["scope"]["selected_commits"]:
        key = author_group(unit)
        selected[key] += 1
        names[key].add(unit["author"]["name"])
    for entry_id, entry in by_entry.items():
        if entry["state"] != "excluded":
            key = author_group(entry["unit"])
            denominator[key] += 1
            if entry_id not in gaps:
                reviewed[key] += 1
    for finding in findings:
        totals[author_group(by_entry[finding["entry_id"]]["unit"])][finding["severity"]] += 1
    if not selected:
        return ["", "当前范围内没有匹配的作者提交。"]
    lines = ["", "### 按提交作者汇总", "", "| 提交作者 | 提交数 | 已审查 / 范围内 | P0 | P1 | P2 | P3 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for key, count in sorted(selected.items()):
        label = "合并提交（第一父提交差异）"
        if key[0] == "author":
            label = "、".join(md(name) for name in sorted(names[key]))
            label = (label or "无显示名") + (f"（{md(key[1])}）" if key[1] else "")
        counts = " | ".join(str(totals[key][severity]) for severity in SEVERITIES)
        lines.append(f"| {label} | {count} | {reviewed[key]}/{denominator[key]} | {counts} |")
    return lines


def author_group(unit):
    if unit["kind"] == "merge_first_parent":
        return ("merge", "", "")
    author = unit["author"]
    email = author["email"].casefold()
    return ("author", email, "" if email else author["name"])


def finding_lines(finding, entry):
    side = {"old": "旧版", "new": "新版", "file": "文件级"}[finding["side"]]
    location = md(finding["path"])
    if "start_line" in finding:
        start, end = finding["start_line"], finding["end_line"]
        location += f" 第 {start} 行" if start == end else f" 第 {start}–{end} 行"
    unit = entry["unit"]
    lines = [
        "", f'### {finding["severity"]} {md(finding["title"])}', "",
        f'- 位置为 {location}（{side}，条目 `{entry["id"]}`）。',
    ]
    if unit["kind"] in ("author_commit", "merge_first_parent"):
        label = "合并提交第一父差异" if unit["kind"] == "merge_first_parent" else "作者提交"
        author = unit["author"]
        lines.append(f'- {label}为 `{unit["after"]}`，记录作者为 {md(author["name"])}（{md(author["email"])}）。')
    lines.extend([
        f'- 影响为 {md(finding["impact"])}',
        f'- 证据为 {md(finding["evidence"])}',
        f'- 二次核实记录为 {md(finding["verification"])}',
        f'- 修改建议为 {md(finding["recommendation"])}',
    ])
    return lines


def recheck_lines(previous, summary):
    if summary is None:
        return ""
    version = previous["skill_version"]
    totals = "，".join(
        f"{label} {summary['counts'][state]}" for state, label in RECHECK_LABELS.items()
    )
    lines = ["## 上轮问题复验", "",
             f"上轮审查编号为 `{previous['run_id']}`。"
             + (f"技能版本为 {md(version)}。" if version else "技能版本未记录。"),
             f"复验结论为 {totals}。本节单独计数。", ""]
    for item, disposition in zip(previous["findings"], summary["items"]):
        finding = item["finding"]
        location = md(finding["path"])
        if "start_line" in finding:
            location += f" 第 {finding['start_line']} 行"
        revision = item["revision"]
        label = RECHECK_LABELS[disposition["status"]]
        lines.append(f"- `{item['id']}` **{label}** · {finding['severity']} {md(finding['title'])}"
                     f"（原定位为 {location}，快照 `{md(revision or '无提交')}`）。")
        if disposition["note"]:
            lines.append(f"  {md(disposition['note'])}")
    return "\n".join(lines).rstrip() + "\n\n"


def render(manifest, coverage, findings, duplicates, template):
    totals = Counter(finding["severity"] for finding in findings)
    chunks = []
    for task, stats in zip(manifest["tasks"], coverage["tasks"]):
        lines = [f'## {md(task["id"])} · {MODES[task["mode"]]}', "",
                 f'- 仓库为 {md(task["repository"])}。', f'- 覆盖率为 {coverage_text(stats)}']
        if task["status"] == "failed":
            lines.append(f'- 采集失败原因是 {md(task["error"])}')
            chunks.append("\n".join(lines))
            continue
        lines.extend(scope_lines(task))
        by_entry = {entry["id"]: entry for entry in task["entries"]}
        selected = [finding for finding in findings if finding["entry_id"] in by_entry]
        lines.extend(authors(task, stats, selected, by_entry))
        if stats["issues"]:
            lines.extend(["", "### 覆盖缺口", ""])
            for item in stats["issues"]:
                reason = f'。{md(item["reason"])}' if item["reason"] else ""
                lines.append(f'- {STATES[item["state"]]} · {md(item["path"])}'
                             f'（`{item["entry_id"]}`，单元 `{item["unit"]}`）{reason}')
        if selected:
            for finding in selected:
                lines.extend(finding_lines(finding, by_entry[finding["entry_id"]]))
        else:
            text = "在已审查条目中，没有记录经二次核实的问题。"
            if not stats["reviewed"]:
                text = "本任务没有已完成审查的条目。"
            lines.extend(["", text])
        chunks.append("\n".join(lines))
    provenance = manifest.get("provenance", {})
    version = provenance.get("skill_version")
    return Template(template).substitute(
        run_id=manifest["run_id"],
        provenance=(f"- 技能版本为 {md(version)}，配置与规则的 SHA-256 记录在清单中。\n"
                    if version else ""),
        completeness="完整" if coverage.get("complete", coverage["total"]["complete"]) else "部分完成",
        coverage=coverage_text(coverage["total"]),
        finding_totals="，".join(f"{key} {totals[key]}" for key in SEVERITIES),
        duplicates=duplicates,
        rechecks=recheck_lines(manifest.get("previous_review"), coverage.get("rechecks")),
        tasks="\n\n".join(chunks),
    )
