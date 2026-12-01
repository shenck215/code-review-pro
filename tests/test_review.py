"""End-to-end tests with isolated Git config and temporary repositories."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SKILL = Path(__file__).resolve().parents[1]
CLI = SKILL / "scripts" / "review.py"


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="review-pro-test-")
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name).resolve()
        self.repo = self.temp / "repo"
        self.repo.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_OPTIONAL_LOCKS="0", PYTHONNOUSERSITE="1")
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Committer")
        self.git("config", "user.email", "committer@example.com")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "core.fileMode", "true")

    def git(self, *args, env=None, cwd=None):
        result = subprocess.run(
            ["git", "-C", str(cwd or self.repo), *args], env=env or self.env,
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, f"{args!r} {result.stderr}")
        return result.stdout.strip()

    def write(self, path, content):
        destination = self.repo / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            destination.write_bytes(content)
        else:
            destination.write_text(content, encoding="utf-8")
        return destination

    def commit(self, message, author="Alice", email="alice@example.com",
               date="2026-11-30T00:00:00+08:00", allow_empty=False):
        self.git("add", "-A")
        env = {**self.env, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": "2026-12-28T00:00:00+08:00"}
        args = ["--allow-empty"] if allow_empty else []
        self.git("commit", "-m", message, "--author", f"{author} <{email}>", *args, env=env)
        return self.git("rev-parse", "HEAD")

    def cli(self, *args, code=0, env=None):
        result = subprocess.run(
            [sys.executable, "-B", str(CLI), *map(str, args)], env=env or self.env,
            capture_output=True, text=True, cwd=self.temp,
        )
        self.assertEqual(result.returncode, code, f"{args!r}\n{result.stdout}\n{result.stderr}")
        return result

    def collect(self, mode, *args, name=None, code=0):
        path = self.temp / (name or mode)
        options = ("--repo", self.repo) if mode != "batch" else ()
        self.cli("collect", mode, *options, "--out", path, *args, code=code)
        data = json.loads((path / "manifest.json").read_text())
        return path, data

    def json_file(self, name, value):
        path = self.temp / name
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def entries(self, manifest):
        return {
            (entry["new"] or entry["old"])["path"]: entry
            for entry in manifest["tasks"][0]["entries"]
        }

    def fingerprint(self):
        result = {}
        for path in self.repo.rglob("*"):
            if path.is_file() and not path.is_symlink():
                result[path.relative_to(self.repo)] = sha256(path.read_bytes()).hexdigest()
        return result

    def test_workspace_views_and_git_index_are_unchanged(self):
        self.write("app.ts", "a\nold\nlast\n")
        self.write(".gitignore", "ignored.ts\n")
        self.commit("baseline")
        self.write("app.ts", "a\nstaged\nlast\n")
        self.git("add", "app.ts")
        self.write("app.ts", "a\nunstaged\nlast\n")
        self.write("untracked.ts", "hello")
        self.write("ignored.ts", "invisible\n")
        fingerprint = self.fingerprint()

        run, combined = self.collect("workspace")
        entries = self.entries(combined)
        self.assertEqual(set(entries), {"app.ts", "untracked.ts"})
        self.assertEqual(entries["app.ts"]["new"]["changed"], [[2, 2]])
        text = self.cli("inspect", "--run", run, "--entry", entries["app.ts"]["id"],
                        "--part", "new").stdout
        self.assertIn("2 unstaged", text)
        self.assertNotIn("2 staged", text)
        staged_run, staged = self.collect("workspace", "--view", "staged", name="staged")
        self.assertEqual(set(self.entries(staged)), {"app.ts"})
        staged_file = self.entries(staged)["app.ts"]["new"]["file"]
        self.assertIn(b"staged\n", (staged_run / staged_file).read_bytes())
        unstaged_run, unstaged = self.collect("workspace", "--view", "unstaged", name="unstaged")
        old_file = self.entries(unstaged)["app.ts"]["old"]["file"]
        self.assertEqual((unstaged_run / old_file).read_bytes(), b"a\nstaged\nlast\n")
        self.assertEqual(self.fingerprint(), fingerprint)

    def test_unborn_intent_to_add_and_staged_cancellation(self):
        self.write("only.ts", "one\n")
        self.git("add", "-N", "only.ts")
        _, combined = self.collect("workspace")
        self.assertEqual(self.entries(combined)["only.ts"]["status"], "A")
        _, staged = self.collect("workspace", "--view", "staged", name="unborn-staged")
        self.assertEqual(self.entries(staged), {})
        self.commit("initial")
        self.write("only.ts", "two\n")
        self.git("add", "only.ts")
        self.write("only.ts", "one\n")
        _, cancelled = self.collect("workspace", name="cancelled")
        self.assertEqual(self.entries(cancelled), {})

    def test_staged_delete_recreated_in_worktree_is_net_one_entry(self):
        self.write("same.ts", "old\n")
        self.commit("baseline")
        self.git("rm", "same.ts")
        self.write("same.ts", "new\n")
        run, manifest = self.collect("workspace")
        entry, = manifest["tasks"][0]["entries"]
        self.assertEqual(entry["status"], "M")
        self.assertEqual((run / entry["new"]["file"]).read_bytes(), b"new\n")

    def test_branch_merge_base_and_direct_with_unchecked_head(self):
        self.write("common.ts", "base\n")
        ancestor = self.commit("common")
        self.git("checkout", "-b", "feature")
        self.write("feature.ts", "feature\n")
        head = self.commit("feature")
        self.git("checkout", "main")
        self.write("base-only.ts", "main\n")
        base = self.commit("main moved")
        self.write("feature.ts", "local untracked diverges\n")
        run, manifest = self.collect("branch", "--base", "main", "--head", "feature")
        scope = manifest["tasks"][0]["scope"]
        self.assertEqual((scope["base"], scope["head"], scope["comparison_base"]), (base, head, ancestor))
        entry = self.entries(manifest)["feature.ts"]
        self.assertEqual((run / entry["new"]["file"]).read_text(), "feature\n")
        self.assertEqual(set(self.entries(manifest)), {"feature.ts"})
        _, direct = self.collect("branch", "--base", "main", "--head", "feature",
                                 "--strategy", "direct", name="direct")
        self.assertEqual(self.entries(direct)["base-only.ts"]["status"], "D")
        self.assertEqual(self.git("branch", "--show-current"), "main")

    def test_author_exact_identity_time_window_and_shared_file(self):
        self.write("app.ts", "base\nunchanged\n")
        root = self.commit("root", date="2026-11-29T23:59:59+08:00")
        self.write("app.ts", "Alice\nunchanged\n")
        alice = self.commit("Alice change")
        self.write("app.ts", "Bob\nunchanged\n")
        bob = self.commit("Bob change", author="Bob", email="bob@example.com",
                          date="2026-11-30T14:00:00+08:00")
        self.write("app.ts", "Different Alice\nunchanged\n")
        self.commit("same name other inbox", email="alice@elsewhere.example",
                    date="2026-11-30T15:00:00+08:00")
        self.write("app.ts", "At exclusive boundary\nunchanged\n")
        self.commit("at end", date="2026-12-01T00:00:00+08:00")
        run, manifest = self.collect("author", "--base", root,
                                     "--author-email", "ALICE@EXAMPLE.COM", "--author-email", "bob@example.com",
                                     "--since", "2026-11-30T00:00:00+08:00",
                                     "--until", "2026-12-01T00:00:00+08:00")
        entries = manifest["tasks"][0]["entries"]
        self.assertEqual([entry["unit"]["after"] for entry in entries], [alice, bob])
        self.assertEqual({entry["new"]["path"] for entry in entries}, {"app.ts"})
        self.assertEqual((run / entries[0]["new"]["file"]).read_text(), "Alice\nunchanged\n")
        self.assertEqual((run / entries[1]["old"]["file"]).read_text(), "Alice\nunchanged\n")
        self.assertEqual((run / entries[1]["new"]["file"]).read_text(), "Bob\nunchanged\n")
        _, none = self.collect("author", "--author-email", "alice", name="exact-only")
        self.assertEqual(self.entries(none), {})

    def test_author_root_and_optional_mailmap(self):
        self.write("root.ts", "root\n")
        root = self.commit("root", author="Alias", email="alias@example.com")
        self.write(".mailmap", "Official <official@example.com> Alias <alias@example.com>\n")
        self.commit("mailmap", author="Other", email="other@example.com")
        _, raw = self.collect("author", "--author-email", "official@example.com")
        self.assertEqual(self.entries(raw), {})
        _, mapped = self.collect("author", "--author-email", "official@example.com", "--mailmap",
                                 name="mapped")
        entry = self.entries(mapped)["root.ts"]
        self.assertEqual(entry["unit"]["after"], root)
        self.assertIsNone(entry["unit"]["before"])
        self.assertEqual(entry["unit"]["author"]["name"], "Official")
        self.assertIsNone(entry["old"])

    def test_merges_are_explicit_and_never_credited_as_ordinary_authorship(self):
        self.write("base.ts", "baseline\n")
        root = self.commit("root")
        self.git("checkout", "-b", "side")
        self.write("side.ts", "Bob side\n")
        bob = self.commit("side", author="Bob", email="bob@example.com")
        self.git("checkout", "main")
        self.write("main.ts", "main\n")
        main = self.commit("main")
        self.git("-c", "user.name=Alice", "-c", "user.email=alice@example.com",
                 "merge", "--no-ff", "side", "-m", "merge")
        merge = self.git("rev-parse", "HEAD")
        _, default = self.collect("author", "--base", root, "--author-email", "alice@example.com")
        self.assertNotIn("side.ts", self.entries(default))
        folder, first = self.collect("author", "--base", root, "--author-email", "alice@example.com",
                                     "--merges", "first-parent", name="merges")
        entry = self.entries(first)["side.ts"]
        self.assertEqual(entry["unit"]["parents"], [main, bob])
        self.assertEqual(entry["unit"]["after"], merge)
        self.assertEqual(entry["unit"]["kind"], "merge_first_parent")
        report = self.cli("report", "--run", folder, code=3).stdout
        self.assertIn("合并提交（第一父提交差异）", report)

    def test_rename_path_filter_mode_change_and_unusual_paths(self):
        path = "old/界\tline\nbreak.ts"
        target = "new/界\tline\nbreak.ts"
        self.write(path, "same\n")
        executable = self.write("mode.ts", "body\n")
        base = self.commit("base")
        (self.repo / "new").mkdir()
        self.git("mv", path, target)
        executable.chmod(0o755)
        self.commit("move and mode")
        _, scoped = self.collect("branch", "--base", base, "--path", "old")
        entry = self.entries(scoped)[target]
        self.assertEqual((entry["status"], entry["similarity"]), ("R", 100))
        self.assertEqual(entry["old"]["path"], path)
        self.assertTrue(entry["file_anchor"])
        self.assertIsNone(entry["patch"])
        full, manifest = self.collect("branch", "--base", base, name="full")
        mode = self.entries(manifest)["mode.ts"]
        self.assertTrue(mode["file_anchor"])
        self.assertEqual(mode["new"]["mode"], "100755")
        review = {
            "schema_version": 1, "run_id": manifest["run_id"],
            "coverage": [{"entry_id": mode["id"], "status": "reviewed", "note": "核对了执行入口"}],
            "findings": [self.finding(mode, "file", None)],
        }
        self.cli("validate", "--run", full, "--review", self.json_file("file.json", review))

    def test_monorepo_frameworks_and_filtered_globs(self):
        for folder, dependency, path in (
            ("apps/store", "next", "app/page.tsx"),
            ("apps/admin", "@umijs/max", "src/calc.ts"),
            ("apps/pay", "vue", "src/calc.ts"),
            ("packages/shared", "react", "lib/render.jsx"),
        ):
            self.write(f"{folder}/package.json", json.dumps({"devDependencies": {dependency: "*"}}))
            self.write(f"{folder}/{path}", "export const a = 1;\n")
        self.write("apps/admin/node_modules/dep/foo.ts", "vendored\n")
        self.write("apps/store/pnpm-lock.yaml", "lock\n")
        self.write("docs/readme.md", "prose\n")
        _, manifest = self.collect("workspace")
        entries = self.entries(manifest)
        self.assertIn("nextjs", entries["apps/store/app/page.tsx"]["rules"])
        admin = entries["apps/admin/src/calc.ts"]
        self.assertIn("umi", admin["rules"])
        self.assertNotIn("nextjs", admin["rules"])
        self.assertEqual(admin["packages"]["new"]["root"], "apps/admin")
        self.assertIn("vue", entries["apps/pay/src/calc.ts"]["rules"])
        self.assertIn("react", entries["packages/shared/lib/render.jsx"]["rules"])
        for path in ("apps/admin/node_modules/dep/foo.ts", "apps/store/pnpm-lock.yaml"):
            self.assertEqual(entries[path]["state"], "excluded")
        self.assertEqual(entries["docs/readme.md"]["state"], "eligible")
        self.assertNotIn("vue", admin["rules"])

    def test_unknown_language_and_extensionless_script_complete_the_review_workflow(self):
        self.write("src/rates.hs", "rate = 1\n")
        self.write("bin/check", "#!/bin/sh\nexit 0\n")
        base = self.commit("baseline")
        self.write("src/rates.hs", "rate = 2\n")
        self.write("bin/check", "#!/bin/sh\nexit 1\n")
        self.write("src/wide.unfamiliar", "UTF-8：启动\n")
        self.commit("mixed changes")
        run, manifest = self.collect("branch", "--base", base)
        entries = self.entries(manifest)
        self.assertEqual(set(entries), {"src/rates.hs", "bin/check", "src/wide.unfamiliar"})
        for entry in entries.values():
            self.assertEqual(entry["state"], "eligible")
            self.assertEqual(set(entry["rules"]), {"common", "security", "performance", "company"})
        text = self.cli("inspect", "--run", run, "--entry", entries["bin/check"]["id"],
                        "--part", "new").stdout
        self.assertIn("2 exit 1", text)
        self.assertEqual(entries["src/rates.hs"]["new"]["changed"], [[1, 1]])
        review = {
            "schema_version": 1, "run_id": manifest["run_id"],
            "coverage": [{"entry_id": entry["id"], "status": "reviewed", "note": "核对变更与上下文"}
                         for entry in entries.values()],
            "findings": [self.finding(entries["bin/check"], "new", 2, title="检查脚本总是失败")],
        }
        report = self.cli("report", "--run", run, "--review",
                          self.json_file("mixed.json", review)).stdout
        self.assertTrue(report.startswith("# 代码审查报告\n"))
        self.assertIn("100.00%", report)
        self.assertIn("bin/check 第 2 行", report)

    def test_specialized_rules_for_mixed_frontend_and_backend(self):
        for path, dependency in (("apps/http", "@nestjs/core"), ("apps/web", "next")):
            self.write(f"{path}/package.json", json.dumps({"dependencies": {dependency: "*"}}))
        self.write("apps/http/src/index.ts", "export const app = 1;\n")
        self.write("apps/web/app/page.tsx", "export const page = 1;\n")
        self.write("apps/web/app/v1/route.ts", "export const GET = () => null;\n")
        self.write("services/orders/Order.java", "class Order {}\n")
        self.write("services/orders/Mapper.kt", "class Mapper\n")
        self.write("services/worker/main.go", "package main\n")
        self.write("services/etl/runner.py", "def run(): pass\n")
        self.write("db/migrations/001.sql", "SELECT 1;\n")
        _, manifest = self.collect("workspace")
        entries = self.entries(manifest)
        for path, rule_ids in {
            "apps/http/src/index.ts": {"typescript", "backend"},
            "apps/web/app/page.tsx": {"typescript", "react", "nextjs"},
            "apps/web/app/v1/route.ts": {"nextjs", "backend"},
            "services/orders/Order.java": {"jvm", "backend"},
            "services/orders/Mapper.kt": {"jvm", "backend"},
            "services/worker/main.go": {"go", "backend"},
            "services/etl/runner.py": {"python", "backend"},
            "db/migrations/001.sql": {"sql", "backend"},
        }.items():
            with self.subTest(path=path):
                self.assertEqual(entries[path]["state"], "eligible")
                self.assertTrue(rule_ids.issubset(entries[path]["rules"]))
        self.assertNotIn("nextjs", entries["apps/http/src/index.ts"]["rules"])
        self.assertNotIn("backend", entries["apps/web/app/page.tsx"]["rules"])

    def test_taro_detection_uses_historical_package_and_preserves_framework_rules(self):
        packages = {
            "apps/mini-react": {"@tarojs/taro": "*", "@tarojs/plugin-framework-react": "*"},
            "apps/mini-vue": {"@tarojs/plugin-framework-vue3": "*"},
            "apps/web": {"react": "*"},
            "apps/dashboard": {"vue": "*"},
        }
        for package, dependencies in packages.items():
            self.write(f"{package}/package.json", json.dumps({"dependencies": dependencies}))
            self.write(f"{package}/src/app.config.ts", "export default { pages: ['pages/start'] }\n")
        base = self.commit("baseline")
        for package in packages:
            self.write(f"{package}/src/app.config.ts", "export default { pages: ['pages/home'] }\n")
        target = self.commit("update page registry")
        self.write("apps/mini-react/package.json", '{"dependencies":{"react":"*"}}')

        _, manifest = self.collect("branch", "--base", base, "--head", target)
        self.assertEqual(manifest["rule_files"]["taro"], "taro.md")
        entries = self.entries(manifest)
        for package, ui in (
            ("apps/mini-react", "react"), ("apps/mini-vue", "vue"),
            ("apps/web", "react"), ("apps/dashboard", "vue"),
        ):
            with self.subTest(package=package):
                entry = entries[f"{package}/src/app.config.ts"]
                self.assertEqual(entry["packages"]["new"]["root"], package)
                self.assertTrue({ui, "typescript"}.issubset(entry["rules"]))
                self.assertEqual("taro" in entry["rules"], package.startswith("apps/mini-"))

    def test_taro_rule_can_target_subproject_with_hoisted_dependencies(self):
        self.write("package.json", '{"devDependencies":{"@tarojs/taro":"*"}}')
        for package in ("apps/miniapp", "apps/web"):
            self.write(f"{package}/package.json", '{"dependencies":{"react":"*"}}')
            self.write(f"{package}/src/app.config.ts", "export default { pages: [] }\n")
        config = json.loads((SKILL / "config.json").read_text())
        taro = next(rule for rule in config["rules"] if rule["id"] == "taro")
        taro["globs"] = ["apps/miniapp/**"]

        _, manifest = self.collect("workspace", "--config", self.json_file("taro.json", config))
        entries = self.entries(manifest)
        miniapp = entries["apps/miniapp/src/app.config.ts"]
        web = entries["apps/web/src/app.config.ts"]
        self.assertEqual(miniapp["packages"]["new"]["frameworks"], ["react"])
        self.assertIn("taro", miniapp["rules"])
        self.assertNotIn("taro", web["rules"])

    def test_all_languages_keeps_exclusions_and_custom_includes(self):
        for path, content in {
            "main.rs": "fn main() {}\n", "task.py": "pass\n", "go.sum": "module checksum\n",
            ".env.example": "MODE=test\n", ".env.production": "MODE=example\n",
            "target/generated.c": "int x;\n", "logo.png": b"\0 PNG",
            "unknown.format": b"\0 unknown",
        }.items():
            self.write(path, content)
        _, manifest = self.collect("workspace")
        entries = self.entries(manifest)
        self.assertEqual(entries[".env.example"]["state"], "eligible")
        self.assertEqual(entries["unknown.format"]["state"], "unavailable")
        for path in ("go.sum", ".env.production", "target/generated.c", "logo.png"):
            self.assertEqual(entries[path]["state"], "excluded")
        config = json.loads((SKILL / "config.json").read_text())
        config["include"] = ["**/*.rs"]
        _, narrowed = self.collect("workspace", "--config", self.json_file("rust.json", config),
                                   name="rust")
        self.assertEqual({path for path, entry in self.entries(narrowed).items()
                          if entry["state"] == "eligible"}, {"main.rs"})

    def test_output_protection_and_batch_failed_task_retained(self):
        self.write("x.ts", "added\n")
        self.cli("collect", "workspace", "--repo", self.repo, "--out", self.repo / "output", code=2)
        self.cli("collect", "workspace", "--repo", self.repo, "--out", self.repo / ".git" / "output", code=2)
        self.assertFalse((self.repo / "output").exists())
        tasks = self.json_file("tasks.json", {"schema_version": 1, "tasks": [
            {"id": "broken", "mode": "branch", "repo": "repo", "base": "missing"},
            {"id": "good", "mode": "workspace", "repo": "repo"},
            {"id": "absent", "mode": "workspace", "repo": "does-not-exist"},
        ]})
        run, manifest = self.collect("batch", "--tasks", tasks, code=3)
        self.assertEqual([row["status"] for row in manifest["tasks"]], ["failed", "collected", "failed"])
        report = self.cli("report", "--run", run, code=3).stdout
        self.assertIn("部分完成", report)
        self.assertIn("采集失败任务 2", report)
        self.assertIn("x\\.ts", report)
        self.cli("report", "--run", run, "--allow-partial")

    def test_unavailable_entries_in_coverage_and_symlinks_are_not_read(self):
        self.write("binary.ts", b"null\0byte\n")
        self.write("bad.ts", b"\xff")
        self.write("huge.ts", b"x" * 524289)
        self.write("real.ts", "legit\n")
        outside = self.temp / "outside.txt"
        outside.write_text("PRIVATE-FIXTURE-SHOULD-STAY-OUTSIDE\n")
        (self.repo / "link.ts").symlink_to(outside)
        run, manifest = self.collect("workspace")
        entries = self.entries(manifest)
        self.assertEqual({path for path, entry in entries.items() if entry["state"] == "unavailable"},
                         {"binary.ts", "bad.ts", "huge.ts", "link.ts"})
        for item in (run / "snapshots").iterdir():
            self.assertNotIn(b"PRIVATE-FIXTURE-SHOULD-STAY-OUTSIDE", item.read_bytes())
        payload = {"schema_version": 1, "run_id": manifest["run_id"], "coverage": [
            {"entry_id": entries["real.ts"]["id"], "status": "reviewed", "note": "已逐行查看"}],
            "findings": []}
        path = self.json_file("review.json", payload)
        stats = self.cli("coverage", "--run", run, "--review", path, code=3)
        total = json.loads(stats.stdout)["total"]
        self.assertEqual((total["reviewed"], total["denominator"], total["percent"]), (1, 5, 20.0))

    @staticmethod
    def finding(entry, side, line, **changes):
        target = (entry["new"] or entry["old"]) if side == "file" else entry[side]
        data = {
            "entry_id": entry["id"], "side": side, "path": target["path"],
            "severity": "P2", "category": "bug", "title": "返回值变化",
            "impact": "重复加载时显示过期数据", "evidence": "变更更新了返回条件",
            "verification": "核对旧版条件与调用者读取顺序", "recommendation": "保留原条件",
        }
        if line is not None:
            data.update(start_line=line, end_line=line)
        data.update(changes)
        return data

    def test_verified_positions_deduplication_and_snapshot_stability(self):
        self.write("app.ts", "top\nold\nmiddle\nend\n")
        root = self.commit("root")
        self.write("app.ts", "top\nnew\nmiddle\nend\nappend without newline")
        run, manifest = self.collect("workspace")
        entry = self.entries(manifest)["app.ts"]
        self.assertEqual(entry["new"]["changed"], [[2, 2], [5, 5]])
        self.assertEqual(entry["new"]["lines"], 5)
        self.assertEqual(entry["old"]["changed"], [[2, 2]])
        self.write("app.ts", "edited after collection\n")
        self.assertEqual(self.git("rev-parse", "HEAD"), root)
        payload = json.loads(self.cli("init-review", "--run", run).stdout)
        payload["coverage"] = [{"entry_id": entry["id"], "status": "reviewed", "note": "核对两次变更"}]
        original = self.finding(entry, "new", 5)
        payload["findings"] = [
            original, {**original, "severity": "P1"},
            self.finding(entry, "old", 2, title="旧分支被删除"),
        ]
        path = self.json_file("valid.json", payload)
        checked = json.loads(self.cli("validate", "--run", run, "--review", path).stdout)
        self.assertEqual((len(checked["findings"]), checked["duplicates_removed"]), (2, 1))
        self.assertEqual(checked["findings"][0]["severity"], "P1")
        report = self.cli("report", "--run", run, "--review", path).stdout
        self.assertIn("100.00%", report)
        self.assertIn("第 5 行", report)
        self.assertIn("旧版", report)
        for invalid in (
            {**original, "path": "other.ts"},
            {**original, "start_line": 3, "end_line": 3},
            {**original, "start_line": 2, "end_line": 5},
            {**original, "end_line": 6},
            {**original, "start_line": True},
        ):
            bad = self.json_file("invalid.json", {**payload, "findings": [invalid]})
            self.cli("validate", "--run", run, "--review", bad, code=2)
        snapshot = run / entry["new"]["file"]
        snapshot.write_text("tampered\n")
        result = self.cli("validate", "--run", run, "--review", path, code=2)
        self.assertIn("快照内容与清单不符", result.stderr)

    def test_recheck_legacy_review_blocks_completion_until_previous_issues_are_disposed(self):
        self.write("a.ts", "base\n")
        self.write("b.ts", "base\n")
        base = self.commit("base")
        self.write("a.ts", "defect a\n")
        self.write("b.ts", "defect b\n")
        old_head = self.commit("old head")
        old_run, old = self.collect("branch", "--base", base, name="old")
        self.assertEqual(old["provenance"]["rule_sha256"]["react"],
                         sha256((SKILL / "rules/react.md").read_bytes()).hexdigest())
        self.assertIn(old["provenance"]["skill_version"], self.cli("--version").stdout)
        old.pop("provenance")
        (old_run / "manifest.json").write_text(json.dumps(old), encoding="utf-8")
        old_entries = self.entries(old)
        old_review = self.json_file("old-review.json", {
            "schema_version": 1, "run_id": old["run_id"],
            "coverage": [
                {"entry_id": item["id"], "status": "reviewed", "note": "检查调用"}
                for item in old_entries.values()
            ],
            "findings": [self.finding(old_entries[path], "new", 1, title=title)
                         for path, title in (("a.ts", "问题 A"), ("b.ts", "问题 B"))],
        })
        self.write("a.ts", "fixed a\n")
        self.commit("fix A")
        new_run, new = self.collect("branch", "--base", old_head, "--previous-run", old_run,
                                    "--previous-review", old_review, name="new")
        self.assertEqual(set(self.entries(new)), {"a.ts"})
        first_page = json.loads(self.cli("list", "--run", new_run, "--previous", "--limit", 1).stdout)
        second_page = json.loads(self.cli("list", "--run", new_run, "--previous", "--limit", 1,
                                          "--offset", first_page["next_offset"]).stdout)
        self.assertIsNone(first_page["skill_version"])
        self.assertEqual(first_page["findings"][0]["after"], old_head)
        self.assertEqual(second_page["findings"][0]["finding"]["path"], "b.ts")
        self.assertIsNone(second_page["next_offset"])

        result = json.loads(self.cli("init-review", "--run", new_run).stdout)
        self.assertEqual([row["status"] for row in result["rechecks"]], ["pending", "pending"])
        current_entry = self.entries(new)["a.ts"]
        result["coverage"] = [{"entry_id": current_entry["id"], "status": "reviewed", "note": "核对修复"}]
        closed, remaining = [row["id"] for row in result["rechecks"]]
        result["rechecks"] = [{"id": closed, "status": "fixed", "note": "当前快照已修复 A"}]
        review = self.json_file("new-review.json", result)
        stats = json.loads(self.cli("coverage", "--run", new_run, "--review", review, code=3).stdout)
        self.assertEqual(stats["total"]["percent"], 100)
        self.assertFalse(stats["complete"])
        self.assertEqual(stats["rechecks"]["counts"]["pending"], 1)
        incomplete = self.cli("report", "--run", new_run, "--review", review, code=3).stdout
        self.assertIn("部分完成", incomplete)
        self.assertIn("问题 B", incomplete)
        self.cli("report", "--run", new_run, "--review", review, "--allow-partial")

        result["rechecks"].append({"id": remaining, "status": "unverified", "note": "依赖暂不可用"})
        self.json_file("new-review.json", result)
        self.cli("coverage", "--run", new_run, "--review", review, code=3)
        result["rechecks"][-1].update(status="open", note="当前 B 的触发条件仍存在")
        self.json_file("new-review.json", result)
        report = self.cli("report", "--run", new_run, "--review", review).stdout
        self.assertIn("已修复 1", report)
        self.assertIn("仍存在 1", report)
        self.assertIn("当前 B 的触发条件仍存在", report)

        _, third = self.collect("branch", "--base", old_head, "--previous-run", new_run,
                                "--previous-review", review, name="third")
        carried, = third["previous_review"]["findings"]
        self.assertEqual(carried["finding"]["title"], "问题 B")
        self.assertEqual(carried["source_run_id"], old["run_id"])

    def test_recheck_rejects_invalid_inputs_and_carries_linked_current_finding_once(self):
        self.write("app.ts", "base\n")
        base = self.commit("base")
        self.write("app.ts", "previous\n")
        self.commit("first")
        previous_run, previous = self.collect("branch", "--base", base, name="previous")
        old_entry = self.entries(previous)["app.ts"]
        source = {"schema_version": 1, "run_id": previous["run_id"],
                  "coverage": [{"entry_id": old_entry["id"], "status": "reviewed", "note": "已核对"}],
                  "findings": [self.finding(old_entry, "new", 1, title="原问题")]}
        source_file = self.json_file("previous.json", source)
        self.cli("collect", "branch", "--repo", self.repo, "--base", base, "--out",
                 self.temp / "incomplete-args", "--previous-run", previous_run, code=2)
        mismatched = self.json_file("mismatched.json", {**source, "run_id": "another-run"})
        self.cli("collect", "branch", "--repo", self.repo, "--base", base, "--out",
                 self.temp / "mismatched", "--previous-run", previous_run, "--previous-review", mismatched, code=2)

        self.write("app.ts", "current\n")
        self.commit("second")
        new_run, new = self.collect("branch", "--base", base, "--previous-run", previous_run,
                                    "--previous-review", source_file, name="new")
        entry = self.entries(new)["app.ts"]
        updated = self.finding(entry, "new", 1, title="重新核实的问题")
        result = {"schema_version": 1, "run_id": new["run_id"], "findings": [updated],
                  "coverage": [{"entry_id": entry["id"], "status": "reviewed", "note": "复核结论"}]}
        prior_id = new["previous_review"]["findings"][0]["id"]
        linked = {"id": prior_id, "status": "open", "note": "原因和路径仍然成立",
                  "current": {"entry_id": entry["id"], "title": updated["title"]}}
        for rows in (
            [{**linked, "id": "missing"}],
            [{**linked, "status": "fixed"}],
            [{**linked, "note": ""}],
            [linked, linked],
            [{**linked, "current": {"entry_id": entry["id"], "title": "未知问题"}}],
        ):
            bad = self.json_file("invalid.json", {**result, "rechecks": rows})
            self.cli("validate", "--run", new_run, "--review", bad, code=2)
        review = self.json_file("current.json", {**result, "rechecks": [linked]})
        self.cli("validate", "--run", new_run, "--review", review)
        _, third = self.collect("branch", "--base", base, "--previous-run", new_run,
                                "--previous-review", review, name="third")
        carried, = third["previous_review"]["findings"]
        self.assertEqual(carried["finding"], updated)
        self.assertEqual(carried["source_run_id"], new["run_id"])

    def test_deleted_lines_and_empty_file_anchor(self):
        self.write("delete.ts", "a\nb\n")
        self.commit("root")
        (self.repo / "delete.ts").unlink()
        self.write("empty.ts", "")
        run, manifest = self.collect("workspace")
        entries = self.entries(manifest)
        deleted = entries["delete.ts"]
        empty = entries["empty.ts"]
        self.assertIsNone(deleted["new"])
        self.assertEqual(deleted["old"]["changed"], [[1, 2]])
        self.assertTrue(empty["file_anchor"])
        payload = json.loads(self.cli("init-review", "--run", run).stdout)
        payload["coverage"] = [
            {"entry_id": entry["id"], "status": "reviewed", "note": "已核对"}
            for entry in (deleted, empty)
        ]
        payload["findings"] = [self.finding(deleted, "old", 2), self.finding(empty, "file", None)]
        report = self.cli("report", "--run", run, "--review", self.json_file("review.json", payload)).stdout
        self.assertIn("第 2 行", report)
        self.assertIn("文件级", report)

    def test_unmerged_workspace_fails_without_resolving_conflict(self):
        self.write("conflict.ts", "base\n")
        self.commit("base")
        self.git("checkout", "-b", "feature")
        self.write("conflict.ts", "feature\n")
        self.commit("feature")
        self.git("checkout", "main")
        self.write("conflict.ts", "main\n")
        self.commit("main")
        process = subprocess.run(["git", "-C", str(self.repo), "merge", "feature"],
                                 env=self.env, capture_output=True)
        self.assertNotEqual(process.returncode, 0)
        before = self.fingerprint()
        _, manifest = self.collect("workspace", code=3)
        self.assertIn("未解决", manifest["tasks"][0]["error"])
        self.assertEqual(self.fingerprint(), before)

    def test_staged_rename_with_recreated_source_describes_final_paths(self):
        self.write("old.ts", "same\n")
        self.commit("base")
        self.git("mv", "old.ts", "new.ts")
        self.write("old.ts", "recreated\n")
        run, manifest = self.collect("workspace")
        entries = self.entries(manifest)
        self.assertEqual({path: entry["status"] for path, entry in entries.items()},
                         {"old.ts": "M", "new.ts": "A"})
        self.assertEqual((run / entries["old.ts"]["new"]["file"]).read_text(), "recreated\n")

    def test_ambiguous_merge_base_requires_explicit_comparison(self):
        self.write("root.ts", "root\n")
        root = self.commit("root")
        tree = self.git("rev-parse", "HEAD^{tree}")
        a = self.git("commit-tree", tree, "-p", root, "-m", "a")
        b = self.git("commit-tree", tree, "-p", root, "-m", "b")
        left = self.git("commit-tree", tree, "-p", a, "-p", b, "-m", "left")
        right = self.git("commit-tree", tree, "-p", b, "-p", a, "-m", "right")
        _, ambiguous = self.collect("branch", "--base", left, "--head", right, code=3)
        self.assertIn("2 个共同基线", ambiguous["tasks"][0]["error"])
        _, direct = self.collect("branch", "--base", left, "--head", right,
                                 "--strategy", "direct", name="direct")
        self.assertEqual(direct["tasks"][0]["scope"]["comparison_base"], left)

    def test_shallow_history_fails_explicitly_and_direct_tree_comparison_works(self):
        self.write("x.ts", "base\n")
        self.commit("base")
        self.write("x.ts", "head\n")
        self.commit("head")
        shallow = self.temp / "shallow"
        self.git("clone", "--depth=2", self.repo.as_uri(), str(shallow), cwd=self.temp)
        self.repo = shallow
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository"), "true")
        _, author = self.collect("author", "--author-email", "alice@example.com", code=3)
        self.assertIn("浅克隆", author["tasks"][0]["error"])
        _, branch = self.collect("branch", "--base", "HEAD~1", code=3)
        self.assertIn("浅克隆", branch["tasks"][0]["error"])
        _, direct = self.collect("branch", "--base", "HEAD~1", "--strategy", "direct", name="direct")
        self.assertEqual(self.entries(direct)["x.ts"]["new"]["changed"], [[1, 1]])

    def test_linked_worktree_output_and_context(self):
        self.write("shared.ts", "baseline\n")
        self.commit("base")
        main = self.repo
        linked = self.temp / "linked"
        self.git("worktree", "add", "-b", "linked-topic", str(linked))
        self.repo = linked
        self.write("shared.ts", "changed in linked tree\n")
        self.cli("collect", "workspace", "--repo", linked, "--out", main / ".git" / "bad", code=2)
        run, manifest = self.collect("workspace")
        entry = self.entries(manifest)["shared.ts"]
        self.assertEqual(manifest["tasks"][0]["scope"]["branch"], "linked-topic")
        self.assertEqual((run / entry["new"]["file"]).read_text(), "changed in linked tree\n")
        self.assertEqual((main / "shared.ts").read_text(), "baseline\n")

    def test_listing_pages_and_normalized_author_grouping(self):
        self.write("a.ts", "first\n")
        self.write("b.ts", "one\n")
        self.commit("a")
        self.write("b.ts", "two\n")
        self.commit("b", author="Alice Alternate", email="ALICE@EXAMPLE.COM")
        run, manifest = self.collect("author", "--author-email", "alice@example.com")
        first_args = ("list", "--run", run, "--state", "eligible", "--limit", "2")
        first = json.loads(self.cli(*first_args).stdout)["tasks"][0]
        second = json.loads(self.cli(*first_args, "--offset", first["next_offset"]).stdout)["tasks"][0]
        self.assertEqual(first["entries_total"], 3)
        self.assertIsNone(second["next_offset"])
        all_entries = first["entries"] + second["entries"]
        self.assertEqual(len({entry["id"] for entry in all_entries}), 3)
        review = {"schema_version": 1, "run_id": manifest["run_id"], "findings": [], "coverage": [
            {"entry_id": all_entries[0]["id"], "status": "reviewed", "note": "检查调用条件"}]}
        report = self.cli("report", "--run", run, "--review",
                          self.json_file("review.json", review), code=3).stdout
        self.assertIn("Alice、Alice Alternate", report)
        self.assertIn("| 2 | 1/3 |", report)

    def test_workspace_does_not_execute_repository_clean_filter(self):
        marker = self.temp / "filter-marker"
        self.write(".gitattributes", "*.ts filter=review-test\n")
        self.write("x.ts", "old\n")
        self.commit("base")
        self.git("config", "filter.review-test.clean", f'touch "{marker}"; cat')
        self.git("config", "filter.review-test.required", "true")
        self.write("x.ts", "new\n")
        _, manifest = self.collect("workspace")
        self.assertEqual(self.entries(manifest)["x.ts"]["state"], "eligible")
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
