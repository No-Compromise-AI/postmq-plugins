"""Offline regression cases for policy boundaries, not plugin runtime qualification."""

import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import check_public_repo as check


class IsolatedGitTestCase(unittest.TestCase):
    def setUp(self):
        self.git_environment_temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.git_environment_temp.cleanup)
        self.empty_git_directory = Path(self.git_environment_temp.name) / "empty"
        self.empty_git_directory.mkdir()
        # Change only this test process's environment; all Git operations remain real subprocesses.
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1", GIT_TEMPLATE_DIR=str(self.empty_git_directory), XDG_CONFIG_HOME=str(self.empty_git_directory))
        isolation = patch.dict(os.environ, environment, clear=True)
        isolation.start()
        self.addCleanup(isolation.stop)

    def fixture_git(self, root, *arguments):
        return subprocess.run(["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={self.empty_git_directory}", "-c", f"core.excludesFile={os.devnull}", "-c", f"core.attributesFile={os.devnull}", *arguments], capture_output=True, text=True, timeout=15)

    def copy_tracked_files(self, source, destination):
        result = self.fixture_git(source, "ls-files", "-z")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        names = [name for name in result.stdout.split("\0") if name]
        self.assertTrue(names, "tracked fixture source must not be empty")
        destination.mkdir()
        for name in names:
            relative = Path(name)
            self.assertFalse(relative.is_absolute() or ".." in relative.parts, name)
            original = source / relative
            self.assertTrue(original.is_file(), f"missing tracked fixture file: {name}")
            self.assertFalse(any(path.is_symlink() for path in [original, *original.parents] if path.is_relative_to(source)), f"tracked fixture source is a symlink: {name}")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original, target)


class RequiredRunnerTests(IsolatedGitTestCase):
    def test_empty_skipped_failed_and_passing_real_suites(self):
        # Bug shape: ordinary unittest returns success for skipped or empty required verification.
        cases = [
            ("empty", "", 1, "run=0, skipped=0"),
            ("skipped", "import unittest\nclass Check(unittest.TestCase):\n @unittest.skip('synthetic prerequisite absent')\n def test_required(self): self.fail('must not run')\n", 1, "run=1, skipped=1"),
            ("failed", "import unittest\nclass Check(unittest.TestCase):\n def test_required(self): self.assertEqual('actual', 'expected')\n", 1, "failures=1"),
            ("passed", "import unittest\nclass Check(unittest.TestCase):\n def test_required(self): self.assertEqual(2 + 2, 4)\n", 0, "1 tests, zero skips"),
        ]
        for name, source, code, evidence in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                (Path(directory) / "test_required.py").write_text(source)
                result = subprocess.run([sys.executable, str(check.ROOT / "tools/run_tests.py"), "--start-directory", directory], capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                self.assertIn(evidence, result.stdout + result.stderr)

    def test_ci_whitespace_command_checks_the_actual_committed_patch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                return self.fixture_git(root, *args)
            self.assertEqual(git("init", "-q").returncode, 0)
            (root / "example.txt").write_text("synthetic trailing whitespace  \n")
            self.assertEqual(git("add", "example.txt").returncode, 0)
            self.assertEqual(git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "Disposable whitespace regression").returncode, 0)
            result = git("show", "--format=", "--check", "--diff-merges=first-parent", "HEAD")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("trailing whitespace", result.stdout)
            # A clean working tree would otherwise hide the committed defect.
            self.assertEqual(git("diff", "--check").returncode, 0)

    def test_shallow_ci_checkout_checks_the_merge_first_parent_patch(self):
        # Bug shape: checking a merge without its base can inspect the wrong tree/patch.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            def git(where, *args):
                return self.fixture_git(where, *args)
            def succeed(where, *args):
                result = git(where, *args)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            succeed(source, "init", "-q", "-b", "main")
            (source / "old.txt").write_text("legacy whitespace  \n")
            succeed(source, "add", "old.txt")
            succeed(source, "commit", "-qm", "Disposable base")
            succeed(source, "checkout", "-qb", "feature")
            (source / "new.txt").write_text("new defect  \n")
            succeed(source, "add", "new.txt")
            succeed(source, "commit", "-qm", "Disposable proposed change")
            succeed(source, "checkout", "-q", "main")
            succeed(source, "merge", "--no-ff", "--no-edit", "feature")
            clone = root / "clone"
            succeed(root, "clone", "--depth", "2", "--branch", "main", source.as_uri(), str(clone))
            succeed(clone, "rev-parse", "--verify", "HEAD^1")
            result = git(clone, "show", "--format=", "--check", "--diff-merges=first-parent", "HEAD")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("new.txt:1: trailing whitespace", result.stdout)
            self.assertNotIn("old.txt", result.stdout)
            self.assertEqual(git(clone, "diff", "--check").returncode, 0)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow = check.load_json(check.ROOT / ".github/workflows/public-checks.yml")
        check.check_workflow(self.workflow)

    def test_safe_workflow_is_accepted(self):
        check.check_workflow(self.workflow)
        self.assertEqual(self.workflow["jobs"]["public-checks"]["name"], "Public repository checks")

    def test_unsafe_workflow_changes_are_rejected(self):
        # Bug shape: a fork can reach persistent infrastructure or privileged credentials.
        cases = [
            (("on",), {"pull_request_target": {}}, "workflow triggers"),
            (("on",), {"pull_request": {"paths": ["docs/**"]}}, "workflow triggers"),
            (("permissions",), {"contents": "write"}, "read-only permissions"),
            (("env",), {"TOKEN": "${{ secrets.TOKEN }}"}, "workflow keys"),
            (("jobs", "public-checks", "runs-on"), ["self-hosted", "linux"], "hosted runner"),
            (("jobs", "public-checks", "permissions"), {"id-token": "write"}, "job keys"),
            (("jobs", "public-checks", "if"), "false", "job keys"),
            (("jobs", "public-checks", "container"), "private/image", "job keys"),
            (("jobs", "public-checks", "timeout-minutes"), 600, "bounded job timeout"),
            (("jobs", "public-checks", "steps", 0, "uses"), "actions/checkout@main", "full official action SHA"),
            (("jobs", "public-checks", "steps", 0, "uses"), "untrusted/checkout@" + "a" * 40, "full official action SHA"),
            (("jobs", "public-checks", "steps", 0, "with", "persist-credentials"), True, "retain credentials"),
            (("jobs", "public-checks", "steps", 0, "with", "fetch-depth"), 1, "fetch two commits"),
            (("jobs", "public-checks", "steps", 0, "with", "ref"), "${{ github.event.pull_request.head.ref }}", "override ref"),
            (("jobs", "public-checks", "steps", 1, "run"), "echo success", "required check command"),
            (("jobs", "public-checks", "steps", 1, "continue-on-error"), True, "check step keys"),
            (("jobs", "public-checks", "steps", 1, "env"), {"KEY": "${{ secrets.KEY }}"}, "check step keys"),
            (("jobs", "public-checks", "steps", 1, "name"), "${{ github.event.pull_request.title }}", "expressions"),
        ]
        for path, value, reason in cases:
            with self.subTest(path=path, value=value):
                mutant = copy.deepcopy(self.workflow)
                destination = mutant
                for part in path[:-1]:
                    destination = destination[part]
                destination[path[-1]] = value
                with self.assertRaisesRegex(ValueError, reason):
                    check.check_workflow(mutant)


class GeneratedOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in ("plugins", ".claude-plugin"):
            shutil.copytree(check.ROOT / name, self.root / name)
        for name in (check.COPILOT_CATALOG, check.COPILOT_INVENTORY):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(check.ROOT / name, path)
        self.manifest = {
            "schema_version": 1,
            "generator": "postmq/claude-plugin",
            "plugin_versions": {},
            "files": {},
        }
        for path in self.root.rglob("*"):
            if path.is_file() and check.generated_path(path.relative_to(self.root).as_posix()):
                self.record(path)
        for name in check.PLUGINS:
            plugin = check.load_json(self.root / f"plugins/{name}/.claude-plugin/plugin.json")
            self.manifest["plugin_versions"][name] = plugin["version"]
        check.check_generated(self.root, self.manifest)

    def record(self, path):
        self.manifest["files"][path.relative_to(self.root).as_posix()] = {
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "executable": bool(path.stat().st_mode & 0o111),
        }

    def test_real_distribution_inventory_is_accepted(self):
        check.check_generated(self.root, self.manifest)
        self.assertIn(".claude-plugin/marketplace.json", self.manifest["files"])

    def test_publisher_cannot_own_maintained_paths_or_escape(self):
        # Bug shape: a generated manifest takes ownership of public policy or docs.
        for name in ("README.md", "AGENTS.md", "LICENSE", "docs/publishing.md", "../outside", "/absolute", "plugins/../README.md", "plugins/other/file", "plugins/postmq-session//file", "plugins\\postmq-session\\file", ".postmq-generated.json"):
            with self.subTest(name=name):
                mutant = copy.deepcopy(self.manifest)
                mutant["files"][name] = {"sha256": "a" * 64, "executable": False}
                with self.assertRaisesRegex(ValueError, "outside allowed namespace"):
                    check.check_generated(self.root, mutant)

    def test_changed_generated_bytes_fail(self):
        path = self.root / ".claude-plugin/marketplace.json"
        path.write_text(path.read_text() + "\n")
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            check.check_generated(self.root, self.manifest)

    def test_copilot_packages_cannot_drift_or_claim_maintained_files(self):
        artifacts = check.check_copilot_generated(self.root)
        self.assertIn(check.COPILOT_CATALOG, artifacts)
        path = self.root / "plugins/postmq-copilot/hooks.json"
        original = path.read_bytes()
        path.write_bytes(original + b"\n")
        with self.assertRaisesRegex(ValueError, "generated digest mismatch: plugins/postmq-copilot/hooks.json"):
            check.check_generated(self.root, self.manifest)
        path.write_bytes(original)
        file = self.root / check.COPILOT_INVENTORY
        inventory = check.load_json(file)
        inventory["files"][".github/workflows/public-checks.yml"] = {"sha256": "a" * 64, "executable": False}
        file.write_text(json.dumps(inventory), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "outside allowed namespace: .github/workflows/public-checks.yml"):
            check.check_generated(self.root, self.manifest)

    def test_unsafe_portable_names_are_rejected_before_filesystem_access(self):
        # Bug shape: a manifest accepts a path that the canonical publisher refuses.
        for name in ("plugins/postmq-session/name:stream", "plugins/postmq-session/control\x00", "plugins/postmq-session/control\x01", "plugins/postmq-session/control\t", "plugins/postmq-session/control\n", "plugins/postmq-session/control\x7f", "plugins/postmq-session/.git/config"):
            with self.subTest(name=repr(name)):
                self.assertFalse(check.generated_path(name), repr(name))
                mutant = copy.deepcopy(self.manifest)
                mutant["files"][name] = {"sha256": "a" * 64, "executable": False}
                with self.assertRaisesRegex(ValueError, "outside allowed namespace"):
                    check.check_generated(self.root, mutant)

    def test_present_unsafe_generated_file_is_not_legitimized_by_its_digest(self):
        for suffix in ("name:stream", "control\t", "control\n", "control\x7f", ".git/config"):
            with self.subTest(suffix=repr(suffix)):
                path = self.root / "plugins/postmq-session" / suffix
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("synthetic generated content")
                self.record(path)
                try:
                    with self.assertRaisesRegex(ValueError, "outside allowed namespace"):
                        check.check_generated(self.root, self.manifest)
                finally:
                    del self.manifest["files"][path.relative_to(self.root).as_posix()]
                    path.unlink()

    def test_changed_executable_mode_fails(self):
        path = self.root / ".claude-plugin/marketplace.json"
        path.chmod(path.stat().st_mode ^ 0o100)
        with self.assertRaisesRegex(ValueError, "mode mismatch"):
            check.check_generated(self.root, self.manifest)

    def test_unowned_file_fails(self):
        (self.root / "plugins/postmq-session/unowned.txt").write_text("synthetic")
        with self.assertRaisesRegex(ValueError, "inventory mismatch: unowned=.*unowned.txt"):
            check.check_generated(self.root, self.manifest)

    def test_unowned_copilot_catalog_file_fails(self):
        path = (self.root / check.COPILOT_CATALOG).with_name("extra.json")
        path.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, r"inventory mismatch: unowned=.*\.github/plugin/extra\.json"):
            check.check_generated(self.root, self.manifest)

    def test_symlink_fails_even_if_target_has_same_bytes(self):
        path = self.root / ".claude-plugin/marketplace.json"
        target = self.root / "copy.json"
        target.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "generated symlink"):
            check.check_generated(self.root, self.manifest)

    def test_marketplace_identity_drift_fails_with_matching_hash(self):
        path = self.root / ".claude-plugin/marketplace.json"
        value = check.load_json(path)
        value["name"] = "renamed"
        path.write_text(json.dumps(value))
        self.record(path)
        with self.assertRaisesRegex(ValueError, "marketplace identity changed"):
            check.check_generated(self.root, self.manifest)

    def test_plugin_version_drift_fails_with_matching_hash(self):
        path = self.root / "plugins/postmq-session/.claude-plugin/plugin.json"
        value = check.load_json(path)
        value["version"] = "99.0.0"
        path.write_text(json.dumps(value))
        self.record(path)
        with self.assertRaisesRegex(ValueError, "plugin version drift"):
            check.check_generated(self.root, self.manifest)


class DocumentationTests(unittest.TestCase):
    def test_real_local_links_and_anchors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "target.md").write_text("# Target\n\n## Same\n\n## Same\n")
            page = root / "README.md"
            page.write_text("[target](target.md#same-1)\n[external](https://example.org/)\n")
            check.check_links(root, page)
            # Bug shape: a renamed section leaves a seemingly valid file link broken.
            page.write_text("[target](target.md#missing)\n")
            with self.assertRaisesRegex(ValueError, "broken Markdown anchor"):
                check.check_links(root, page)
            page.write_text("[target](missing.md)\n")
            with self.assertRaisesRegex(ValueError, "broken local link"):
                check.check_links(root, page)
            page.write_text("[target](../outside.md)\n")
            with self.assertRaisesRegex(ValueError, "escapes repository"):
                check.check_links(root, page)

    def test_duplicate_json_keys_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text('{"permissions":"read","permissions":"write"}')
            with self.assertRaisesRegex(ValueError, "duplicate JSON key: permissions"):
                check.load_json(path)


class HostileGitFixtureTests(unittest.TestCase):
    def test_real_release_fixtures_ignore_host_config_environment_and_local_artifacts(self):
        # Bug shape: a maintainer's ignore/config or ignored local file breaks fixture commits.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            empty = root / "empty-template"
            empty.mkdir()
            clean = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            clean.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1", GIT_TEMPLATE_DIR=str(empty), XDG_CONFIG_HOME=str(empty), PYTHONDONTWRITEBYTECODE="1")
            source = root / "source"
            cloned = subprocess.run(["git", "-C", str(root), "clone", "--no-hardlinks", str(check.ROOT), str(source)], env=clean, capture_output=True, text=True, timeout=15)
            self.assertEqual(cloned.returncode, 0, cloned.stdout + cloned.stderr)
            tracked = subprocess.run(["git", "-C", str(check.ROOT), "ls-files", "-z"], env=clean, capture_output=True, check=True).stdout
            # Overlay tracked current bytes so precommit test development exercises this patch.
            for entry in tracked.split(b"\0"):
                if entry:
                    name = os.fsdecode(entry)
                    target = source / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(check.ROOT / name, target)
            excludes = root / "global-ignore"
            excludes.write_text("AGENTS.md\nCLAUDE.md\n")
            global_config = root / "global-gitconfig"
            global_config.write_text(f"[core]\n\texcludesFile = {excludes}\n[commit]\n\tgpgsign = true\n")
            system_config = root / "system-gitconfig"
            system_config.write_text(f"[core]\n\texcludesFile = {excludes}\n")
            configs = dict(clean, GIT_CONFIG_GLOBAL=str(global_config), GIT_CONFIG_SYSTEM=str(system_config))
            configs.pop("GIT_CONFIG_NOSYSTEM")
            hostile_template = root / "hostile-template"
            hostile_template.mkdir()
            (hostile_template / "template-marker").write_text("must not enter fixture Git metadata")
            injected = dict(configs, GIT_DIR=str(root / "absent-git-dir"), GIT_WORK_TREE=str(root / "wrong-tree"), GIT_INDEX_FILE=str(root / "wrong-index"), GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.filemode", GIT_CONFIG_VALUE_0="false", GIT_TEMPLATE_DIR=str(hostile_template))
            xdg_ignore = root / "hostile-xdg-ignore"
            (xdg_ignore / "git").mkdir(parents=True)
            (xdg_ignore / "git/ignore").write_text("AGENTS.md\nCLAUDE.md\n")
            ignore_environment = dict(clean, XDG_CONFIG_HOME=str(xdg_ignore))
            ignore_probe = subprocess.run(["git", "-C", str(source), "check-ignore", "--no-index", "AGENTS.md", "CLAUDE.md"], env=ignore_environment, capture_output=True, text=True, timeout=15)
            self.assertEqual(ignore_probe.returncode, 0, ignore_probe.stdout + ignore_probe.stderr)
            self.assertEqual(set(ignore_probe.stdout.splitlines()), {"AGENTS.md", "CLAUDE.md"})
            xdg_attributes = root / "hostile-xdg-attributes"
            (xdg_attributes / "git").mkdir(parents=True)
            (xdg_attributes / "git/attributes").write_text("* text eol=crlf\n")
            attributes_environment = dict(clean, XDG_CONFIG_HOME=str(xdg_attributes))
            attributes_probe = subprocess.run(["git", "-C", str(source), "check-attr", "eol", "--", "AGENTS.md"], env=attributes_environment, capture_output=True, text=True, timeout=15)
            self.assertEqual(attributes_probe.returncode, 0, attributes_probe.stdout + attributes_probe.stderr)
            self.assertEqual(attributes_probe.stdout.strip(), "AGENTS.md: eol: crlf")
            for label, environment, ignored_file in (("hostile-global-and-system", configs, False), ("ignored-local-artifact", clean, True), ("injected-GIT-environment", injected, False), ("default-XDG-ignore", ignore_environment, False), ("default-XDG-attributes", attributes_environment, False)):
                with self.subTest(case=label):
                    artifact = source / ".DS_Store"
                    if ignored_file:
                        artifact.write_text("synthetic ignored local data")
                    result = subprocess.run([sys.executable, "-B", "-m", "unittest", "test_public_repo.PluginReleaseVersionTests", "-v"], cwd=source / "tests", env=environment, capture_output=True, text=True, timeout=30)
                    if ignored_file:
                        self.assertEqual(artifact.read_text(), "synthetic ignored local data")
                        artifact.unlink()
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("Ran 10 tests", result.stderr)
                    self.assertIn("\nOK\n", result.stderr)


class PluginReleaseVersionTests(IsolatedGitTestCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        self.copy_tracked_files(check.ROOT, self.root)
        self.manifest = check.load_json(self.root / ".postmq-generated.json")
        (self.root / ".postmq-generated.json").unlink()
        self.git("init", "-q", "-b", "main")
        self.assertFalse((self.root / ".git/template-marker").exists(), "fixture inherited a host Git template")
        self.commit("Legacy distribution without an ownership manifest")
        self.assertFalse((self.root / ".postmq-generated.json").exists())

    def git(self, *arguments):
        result = self.fixture_git(self.root, *arguments)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def commit(self, message):
        names = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file() and ".git" not in p.relative_to(self.root).parts and "__pycache__" not in p.parts)
        self.git("add", "--", *names)
        self.git("commit", "-qm", message)

    def refresh_manifest(self):
        for name in self.manifest["files"]:
            path = self.root / name
            self.manifest["files"][name] = {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "executable": bool(path.stat().st_mode & 0o111)}
        (self.root / ".postmq-generated.json").write_text(json.dumps(self.manifest, indent=2) + "\n")
        # Updated ownership hashes alone must not make a stale cache version acceptable.
        check.check_generated(self.root, self.manifest)

    def change_skill(self):
        path = self.root / "plugins/postmq-session/skills/start-session/SKILL.md"
        path.write_text(path.read_text() + "\nSynthetic changed skill content.\n")

    def test_legacy_base_and_ownership_metadata_only_need_no_version_bump(self):
        self.refresh_manifest()
        self.commit("Add only ownership metadata")
        check.check_plugin_versions(self.root)

    def test_changed_skill_and_updated_hash_require_a_higher_version(self):
        self.change_skill()
        self.refresh_manifest()
        self.commit("Changed skill with the same version")
        with self.assertRaisesRegex(ValueError, "postmq-session.*strictly higher"):
            check.check_plugin_versions(self.root)

    def test_changed_copilot_hook_requires_a_higher_version(self):
        path = self.root / "plugins/postmq-copilot/hooks.json"
        path.write_bytes(path.read_bytes() + b"\n")
        self.commit("Changed Copilot hook bytes with the same version")
        with self.assertRaisesRegex(ValueError, "changed Copilot files require a higher version"):
            check.check_plugin_versions(self.root)

    def test_required_cli_rejects_changed_skill_with_a_self_consistent_manifest(self):
        self.change_skill()
        self.refresh_manifest()
        self.commit("Changed skill with the same version")
        result = subprocess.run([sys.executable, "-B", str(self.root / "tools/check_public_repo.py")], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("postmq-session requires a strictly higher", result.stderr)

    def test_changed_skill_with_higher_canonical_version_passes(self):
        self.change_skill()
        version = self.manifest["plugin_versions"]["postmq-session"]
        major, minor, patch = check.canonical_version(version, "test baseline")
        higher = f"{major}.{minor}.{patch + 1}"
        for relative, field in ((".claude-plugin/plugin.json", "version"), ("postmq-kit.json", "kit_version")):
            path = self.root / "plugins/postmq-session" / relative
            data = check.load_json(path)
            data[field] = higher
            path.write_text(json.dumps(data) + "\n")
        self.manifest["plugin_versions"]["postmq-session"] = higher
        self.refresh_manifest()
        self.commit("Changed skill with a higher version")
        check.check_plugin_versions(self.root)

    def test_executable_mode_only_change_requires_a_higher_version(self):
        path = self.root / "plugins/postmq-session/skills/start-session/SKILL.md"
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        path.chmod(path.stat().st_mode ^ 0o100)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
        self.refresh_manifest()
        self.commit("Executable mode changed without changing bytes")
        self.assertIn("100755", self.git("ls-tree", "HEAD", "--", "plugins/postmq-session/skills/start-session/SKILL.md"))
        with self.assertRaisesRegex(ValueError, "postmq-session.*strictly higher"):
            check.check_plugin_versions(self.root)

    def test_generated_metadata_readme_change_needs_no_plugin_version_bump(self):
        path = self.root / ".claude-plugin/README.md"
        path.write_text(path.read_text() + "\nSynthetic publisher metadata note.\n")
        self.refresh_manifest()
        self.commit("Only publisher metadata changed")
        check.check_plugin_versions(self.root)

    def test_missing_first_parent_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "checkout must include HEAD and its first parent"):
            check.check_plugin_versions(self.root)

    def test_shallow_pr_merge_checks_all_plugin_changes_against_target_parent(self):
        self.git("checkout", "-qb", "candidate")
        self.change_skill()
        self.refresh_manifest()
        self.commit("Unversioned plugin change earlier in the proposal")
        path = self.root / "CONTRIBUTING.md"
        path.write_text(path.read_text() + "\nSynthetic final documentation-only commit.\n")
        self.commit("Last proposal commit changes only documentation")
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "--no-edit", "candidate")
        clone = Path(self.temp.name) / "pr-ci"
        self.git("clone", "--depth", "2", "--branch", "main", self.root.as_uri(), str(clone))
        check.check_generated(clone, check.load_json(clone / ".postmq-generated.json"))
        # The merge's first parent is the target branch, not just the proposal's last commit.
        with self.assertRaisesRegex(ValueError, "postmq-session.*strictly higher"):
            check.check_plugin_versions(clone)

    def test_version_numbers_are_canonical_and_numeric(self):
        self.assertGreater(check.canonical_version("1.11.10", "higher"), check.canonical_version("1.11.9", "lower"))
        for value in ("01.2.3", "1.02.3", "1.2.03", "1.2", "1.2.3-beta", "1.2.3+build", "v1.2.3", 1):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "canonical major.minor.patch"):
                check.canonical_version(value, "synthetic invalid version")


class SecurityConfigurationTests(unittest.TestCase):
    def test_safe_configuration_is_accepted(self):
        check.check_security_config(check.ROOT)
        self.assertTrue((check.ROOT / ".github/rulesets/main-integrity.json").is_file())

    def test_integrity_bypass_and_weakened_required_checks_fail(self):
        # Bug shape: an owner exception accidentally bypasses required CI as well as reviews.
        mutations = [
            ("bypass", "integrity must have no bypass"),
            ("check", "strict app-bound required check"),
            ("review", "code-owner review policy"),
            ("scope", "ruleset scope"),
        ]
        for mutation, reason in mutations:
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                shutil.copytree(check.ROOT / ".github", root / ".github")
                path = root / ".github/rulesets/main-integrity.json"
                data = check.load_json(path)
                if mutation == "bypass":
                    data["bypass_actors"] = [{"actor_type": "RepositoryRole", "actor_id": 5, "bypass_mode": "always"}]
                elif mutation == "check":
                    next(r for r in data["rules"] if r["type"] == "required_status_checks")["parameters"]["strict_required_status_checks_policy"] = False
                elif mutation == "scope":
                    data["conditions"]["ref_name"]["exclude"] = ["refs/heads/main"]
                else:
                    path = root / ".github/rulesets/main-review.json"
                    data = check.load_json(path)
                    data["rules"][0]["parameters"]["require_code_owner_review"] = False
                path.write_text(json.dumps(data))
                with self.assertRaisesRegex(ValueError, reason):
                    check.check_security_config(root)


if __name__ == "__main__":
    unittest.main()
