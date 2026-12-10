from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from aiskillsync import cli as cli_module
from aiskillsync.config import DEFAULT_CONFIG_TEXT, load_config, parse_simple_yaml
from aiskillsync.sync import tree_digest


ROOT = Path(__file__).resolve().parents[1]


class CliSmokeTests(unittest.TestCase):
    def run_cli(
        self, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        child_env = os.environ.copy()
        if env:
            child_env.update(env)
        return subprocess.run(
            [sys.executable, "-m", "aiskillsync", *args],
            cwd=ROOT,
            env=child_env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    def write_skill(self, root: Path, name: str, body: str = "ok") -> Path:
        skill_dir = root / name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(body, encoding="utf-8")
        return skill_dir

    def write_fake_git(self, root: Path) -> Path:
        bin_dir = root / "bin"
        bin_dir.mkdir()
        git = bin_dir / "git"
        git.write_text(
            """#!/usr/bin/env python3
import os
import pathlib
import sys

args = sys.argv[1:]
log = os.environ.get("AISKILLSYNC_FAKE_GIT_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(" ".join(args) + "\\n")

if args and args[0] == "clone":
    exit_code = int(os.environ.get("AISKILLSYNC_FAKE_GIT_CLONE_EXIT", "0"))
    if exit_code:
        print("fake clone failed", file=sys.stderr)
        sys.exit(exit_code)
    target = pathlib.Path(args[-1])
    skill = os.environ.get("AISKILLSYNC_FAKE_GIT_CLONE_SKILL", "cloned-skill")
    (target / ".git").mkdir(parents=True)
    skill_dir = target / "skills" / skill
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("cloned", encoding="utf-8")
    sys.exit(0)

if len(args) == 4 and args[0] == "-C" and args[2:] == ["pull", "--ff-only"]:
    exit_code = int(os.environ.get("AISKILLSYNC_FAKE_GIT_PULL_EXIT", "0"))
    if exit_code:
        print("fake pull failed", file=sys.stderr)
    pull_output = os.environ.get("AISKILLSYNC_FAKE_GIT_PULL_OUTPUT")
    if pull_output:
        print(pull_output)
    created_skill = os.environ.get("AISKILLSYNC_FAKE_GIT_PULL_CREATE_SKILL")
    if created_skill:
        skill_dir = pathlib.Path(args[1]) / "skills" / created_skill
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("created during pull", encoding="utf-8")
    modified_skill = os.environ.get("AISKILLSYNC_FAKE_GIT_PULL_MODIFY_SKILL")
    if modified_skill:
        skill_dir = pathlib.Path(args[1]) / "skills" / modified_skill
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("modified during pull", encoding="utf-8")
    if not exit_code and pull_output not in {"Already up to date.", "Already up-to-date."}:
        (pathlib.Path(args[1]) / ".fake_git_head").write_text("after", encoding="utf-8")
    sys.exit(exit_code)

if len(args) == 4 and args[0] == "-C" and args[2:] == ["fetch", "--prune"]:
    exit_code = int(os.environ.get("AISKILLSYNC_FAKE_GIT_FETCH_EXIT", "0"))
    if exit_code:
        print("fake fetch failed", file=sys.stderr)
    fetch_output = os.environ.get("AISKILLSYNC_FAKE_GIT_FETCH_OUTPUT")
    if fetch_output:
        print(fetch_output)
    sys.exit(exit_code)

if len(args) == 5 and args[0] == "-C" and args[2:4] == ["reset", "--hard"]:
    exit_code = int(os.environ.get("AISKILLSYNC_FAKE_GIT_RESET_EXIT", "0"))
    if exit_code:
        print("fake reset failed", file=sys.stderr)
    reset_output = os.environ.get("AISKILLSYNC_FAKE_GIT_RESET_OUTPUT")
    if reset_output:
        print(reset_output)
    created_skill = os.environ.get("AISKILLSYNC_FAKE_GIT_RESET_CREATE_SKILL")
    if created_skill:
        skill_dir = pathlib.Path(args[1]) / "skills" / created_skill
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("created during reset", encoding="utf-8")
    modified_skill = os.environ.get("AISKILLSYNC_FAKE_GIT_RESET_MODIFY_SKILL")
    if modified_skill:
        skill_dir = pathlib.Path(args[1]) / "skills" / modified_skill
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("modified during reset", encoding="utf-8")
    (pathlib.Path(args[1]) / ".fake_git_head").write_text("after", encoding="utf-8")
    sys.exit(exit_code)

if len(args) == 4 and args[0] == "-C" and args[2:] == ["clean", "-fd"]:
    exit_code = int(os.environ.get("AISKILLSYNC_FAKE_GIT_CLEAN_EXIT", "0"))
    if exit_code:
        print("fake clean failed", file=sys.stderr)
    clean_output = os.environ.get("AISKILLSYNC_FAKE_GIT_CLEAN_OUTPUT")
    if clean_output:
        print(clean_output)
    remove_skill = os.environ.get("AISKILLSYNC_FAKE_GIT_CLEAN_REMOVE_SKILL")
    if remove_skill:
        skill_dir = pathlib.Path(args[1]) / "skills" / remove_skill
        if skill_dir.exists():
            import shutil
            shutil.rmtree(skill_dir)
    sys.exit(exit_code)

if len(args) == 4 and args[0] == "-C" and args[2:] == ["rev-parse", "--is-inside-work-tree"]:
    print("true")
    sys.exit(0)

if len(args) == 4 and args[0] == "-C" and args[2:] == ["rev-parse", "HEAD"]:
    marker = pathlib.Path(args[1]) / ".fake_git_head"
    print("after" if marker.exists() else "before")
    sys.exit(0)

if len(args) == 8 and args[0] == "-C" and args[2:5] == ["diff", "--name-status", "before"]:
    created_skill = os.environ.get("AISKILLSYNC_FAKE_GIT_PULL_CREATE_SKILL") or os.environ.get("AISKILLSYNC_FAKE_GIT_RESET_CREATE_SKILL")
    modified_skill = os.environ.get("AISKILLSYNC_FAKE_GIT_PULL_MODIFY_SKILL") or os.environ.get("AISKILLSYNC_FAKE_GIT_RESET_MODIFY_SKILL")
    removed_skill = os.environ.get("AISKILLSYNC_FAKE_GIT_CLEAN_REMOVE_SKILL")
    if created_skill:
        print(f"A\\tskills/{created_skill}/SKILL.md")
    if modified_skill:
        print(f"M\\tskills/{modified_skill}/SKILL.md")
    if removed_skill:
        print(f"D\\tskills/{removed_skill}/SKILL.md")
    sys.exit(0)

print("unsupported fake git invocation: " + " ".join(args), file=sys.stderr)
sys.exit(9)
""",
            encoding="utf-8",
        )
        git.chmod(0o755)
        gh = bin_dir / "gh"
        gh.write_text(
            """#!/usr/bin/env python3
import os
import sys

sys.exit(int(os.environ.get("AISKILLSYNC_FAKE_GH_AUTH_EXIT", "1")))
""",
            encoding="utf-8",
        )
        gh.chmod(0o755)
        return bin_dir

    def write_config(self, path: Path, bridge: Path, codex: Path, claude: Path) -> None:
        path.write_text(
            f"""bridges:
  - name: local-bridge
    repo: https://example.invalid/local-bridge.git
    path: {bridge}
    skills_path: skills
    branch: main
    enabled: true

ai_skill_paths:
  codex: {codex}
  claude: {claude}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: false
  default_destinations:
    - codex
    - claude
""",
            encoding="utf-8",
        )

    def write_phase3_config(
        self,
        path: Path,
        bridges: list[tuple[str, Path]],
        destinations: dict[str, Path],
        *,
        mode: str = "symlink",
        default_destinations: tuple[str, ...] = ("codex",),
    ) -> None:
        bridge_lines = ["bridges:"]
        for name, bridge_path in bridges:
            bridge_lines.extend(
                [
                    f"  - name: {name}",
                    f"    path: {bridge_path}",
                    "    skills_path: skills",
                    "    enabled: true",
                ]
            )
        dest_lines = ["ai_skill_paths:"]
        for name, dest_path in destinations.items():
            dest_lines.append(f"  {name}: {dest_path}")
        default_lines = ["  default_destinations:"]
        for name in default_destinations:
            default_lines.append(f"    - {name}")
        path.write_text(
            "\n".join(
                [
                    *bridge_lines,
                    "",
                    *dest_lines,
                    "",
                    "sync:",
                    f"  mode: {mode}",
                    "  pull_before_sync: false",
                    "  clone_if_missing: false",
                    *default_lines,
                    "",
                ]
            ),
            encoding="utf-8",
        )

    def test_init_dry_run(self) -> None:
        result = self.run_cli("init", "--dry-run")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Would write config", result.stdout)
        self.assertIn("bridges:", result.stdout)
        self.assertIn("ai_skill_paths:", result.stdout)
        self.assertIn("codex: ~/.codex/skills", result.stdout)

    def test_init_does_not_overwrite_without_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"

            first = self.run_cli("--config", str(config), "init")
            config.write_text("sentinel: true\n", encoding="utf-8")
            second = self.run_cli("--config", str(config), "init")

            content = config.read_text(encoding="utf-8")

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 1, second.stderr)
        self.assertIn("config already exists", second.stderr)
        self.assertEqual(content, "sentinel: true\n")

    def test_config_default_prints_template_without_existing_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_config = Path(tmp) / "missing.yaml"

            default_result = self.run_cli("--config", str(missing_config), "config", "--default")
            strict_result = self.run_cli("--config", str(missing_config), "config")
            strict_list_result = self.run_cli("--config", str(missing_config), "list")

        self.assertEqual(default_result.returncode, 0, default_result.stderr)
        self.assertIn("bridges:", default_result.stdout)
        self.assertIn("ai_skill_paths:", default_result.stdout)
        self.assertEqual(strict_result.returncode, 2)
        self.assertIn("config does not exist", strict_result.stderr)
        self.assertEqual(strict_list_result.returncode, 2)
        self.assertIn("config does not exist", strict_list_result.stderr)

    def test_default_config_auto_created_for_first_run_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            config = home / ".config" / "aiskillsync" / "config.yaml"

            result = self.run_cli("config", env={"HOME": str(home)})
            content = config.read_text(encoding="utf-8") if config.exists() else ""

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Config: {config}", result.stdout)
        self.assertEqual(content, DEFAULT_CONFIG_TEXT)

    def test_config_default_does_not_create_default_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            config = home / ".config" / "aiskillsync" / "config.yaml"

            result = self.run_cli("config", "--default", env={"HOME": str(home)})
            exists = config.exists()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("bridges:", result.stdout)
        self.assertFalse(exists)

    def test_root_context_sync_updates_provider_managed_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            root_context = bridge / "root-context"
            root_context.mkdir(parents=True)
            (bridge / "skills" / "policy").mkdir(parents=True)
            (bridge / "skills" / "policy" / "SKILL.md").write_text("policy", encoding="utf-8")
            codex_template = (
                "<!-- AIPOLICIES_MANAGED_START -->\n"
                "codex shared template\n"
                "<!-- AIPOLICIES_MANAGED_END -->\n"
            )
            claude_template = (
                "<!-- AIPOLICIES_MANAGED_START -->\n"
                "claude shared template\n"
                "<!-- AIPOLICIES_MANAGED_END -->\n"
            )
            (root_context / "CODEX.md").write_text(codex_template, encoding="utf-8")
            (root_context / "CLAUDE.md").write_text(claude_template, encoding="utf-8")
            codex_skills = base / "codex" / "skills"
            claude_skills = base / "claude" / "skills"
            codex_skills.mkdir(parents=True)
            claude_skills.mkdir(parents=True)
            codex_root = codex_skills.parent / "CODEX.md"
            codex_root.write_text(
                "local prefix\n"
                "<!-- AIPOLICIES_MANAGED_START -->\n"
                "old\n"
                "<!-- AIPOLICIES_MANAGED_END -->\n"
                "local suffix\n",
                encoding="utf-8",
            )
            config = base / "config.yaml"
            self.write_config(config, bridge, codex_skills, claude_skills)

            result = self.run_cli(
                "--config",
                str(config),
                "root-context",
                "main",
                "--repo",
                "local-bridge",
            )
            codex_content = codex_root.read_text(encoding="utf-8")
            claude_content = (claude_skills.parent / "CLAUDE.md").read_text(encoding="utf-8")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SYNC root-context codex", result.stdout)
        self.assertIn("SYNC root-context claude", result.stdout)
        self.assertIn("local prefix", codex_content)
        self.assertIn("codex shared template", codex_content)
        self.assertIn("local suffix", codex_content)
        self.assertIn("claude shared template", claude_content)

    def test_root_context_dry_run_does_not_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            root_context = bridge / "root-context"
            root_context.mkdir(parents=True)
            (bridge / "skills" / "policy").mkdir(parents=True)
            (bridge / "skills" / "policy" / "SKILL.md").write_text("policy", encoding="utf-8")
            (root_context / "CODEX.md").write_text(
                "<!-- AIPOLICIES_MANAGED_START -->\n"
                "codex shared template\n"
                "<!-- AIPOLICIES_MANAGED_END -->\n",
                encoding="utf-8",
            )
            codex_skills = base / "codex" / "skills"
            claude_skills = base / "claude" / "skills"
            codex_skills.mkdir(parents=True)
            claude_skills.mkdir(parents=True)
            config = base / "config.yaml"
            self.write_config(config, bridge, codex_skills, claude_skills)

            result = self.run_cli(
                "--config",
                str(config),
                "root-context",
                "codex",
                "--repo",
                "local-bridge",
                "--dry-run",
            )
            exists = (codex_skills.parent / "CODEX.md").exists()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PLAN root-context codex", result.stdout)
        self.assertFalse(exists)

    def test_pyproject_exposes_only_aiskillsync_console_script(self) -> None:
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")

        self.assertIn("aiskillsync = \"aiskillsync.cli:main\"", text)
        self.assertNotIn("migrate_aiskillsync_personal", text)

    def test_repo_add_rejects_unrepresentable_path_without_touching_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            original = "# keep header\nbridges: [] # keep comment\ncustom: keep\n"
            config.write_text(original, encoding="utf-8")
            bad_path = str(Path(tmp) / "repo") + "\u2028    repo: https://example.invalid/injected.git"
            result = self.run_cli("--config", str(config), "repo", "add", bad_path, "--name", "safe")
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("aiskillsync:", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_repo_remove_rejects_dangling_profile_without_touching_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            original = ("# keep header\nbridges:\n  - name: one\n    path: /synthetic/one\n"
                        "ai_skill_paths:\n  codex: /synthetic/codex\n"
                        "profile_sets:\n  profile:\n    destination: codex\n"
                        "    sources:\n      - bridge: one\n")
            config.write_text(original, encoding="utf-8")
            result = self.run_cli("--config", str(config), "repo", "remove", "one")
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("aiskillsync:", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_repo_remove_last_entry_preserves_neighboring_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            config.write_text("bridges: # section\n  # before\n  - name: only\n"
                              "    path: /synthetic/only\n\n# after\ncustom: retained\n", encoding="utf-8")
            result = self.run_cli("--config", str(config), "repo", "remove", "only")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            text = config.read_text(encoding="utf-8")
            for comment in ("# section", "# before", "# after"):
                self.assertIn(comment, text)
            self.assertEqual(parse_simple_yaml(text), {"bridges": [], "custom": "retained"})

    def test_repo_add_preserves_crlf_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            original = b"# header\r\nrepo_dir: /synthetic/repos\r\nbridges: [] # section\r\ncustom: retained\r\n"
            config.write_bytes(original)
            result = self.run_cli("--config", str(config), "repo", "add", "/synthetic/new", "--name", "new")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            content = config.read_bytes()
            self.assertNotIn(b"\n", content.replace(b"\r\n", b""))
            self.assertIn(b"# header\r\n", content)
            self.assertIn(b"custom: retained\r\n", content)
            self.assertEqual(load_config(config).bridges[0].name, "new")

    def test_repo_remove_preserves_comment_before_next_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            config.write_text("bridges:\n  - name: first\n    path: /synthetic/first\n"
                              "  # describes second\n  - name: second\n    path: /synthetic/second\n", encoding="utf-8")
            result = self.run_cli("--config", str(config), "repo", "remove", "first")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            text = config.read_text(encoding="utf-8")
            self.assertIn("# describes second", text)
            self.assertEqual(load_config(config).bridges[0].name, "second")

    def test_repo_add_reports_unsupported_indentless_bridges_without_touching_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            original = (b"# header\r\nrepo_dir: /synthetic/repos\r\nbridges: # section\r\n"
                        b"# first entry\r\n- name: first\r\n  path: /synthetic/first\r\n"
                        b"custom: retained\r\n")
            config.write_bytes(original)
            result = self.run_cli("--config", str(config), "repo", "add", "/synthetic/new", "--name", "new")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("indentless", result.stderr)
            self.assertIn("bridges sequence near line 3", result.stderr)
            self.assertIn("indent", result.stderr)
            self.assertIn("manually", result.stderr)
            self.assertNotIn("could not parse config near line", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(config.read_bytes(), original)

    def test_repo_add_indentless_diagnostic_line_uses_original_without_repo_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            original = b"# header\nbridges:\n- name: first\n  path: /synthetic/first\n"
            config.write_bytes(original)
            result = self.run_cli("--config", str(config), "repo", "add", "/synthetic/new", "--name", "new")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("indentless bridges sequence near line 2", result.stderr)
            self.assertEqual(config.read_bytes(), original)

    def test_repo_add_with_unrelated_indentless_list_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            original = ("custom:\n- preserved\nbridges:\n  - name: first\n"
                        "    path: /synthetic/first\n")
            config.write_text(original, encoding="utf-8")
            result = self.run_cli("--config", str(config), "repo", "add", "/synthetic/new", "--name", "new")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(parse_simple_yaml(config.read_text(encoding="utf-8"))["custom"], ["preserved"])
            self.assertEqual([bridge.name for bridge in load_config(config).bridges], ["first", "new"])

    def test_repo_add_malformed_config_does_not_report_indentless_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            original = b"bridges:\n- name: first\n  path: /synthetic/first\nbroken line\n"
            config.write_bytes(original)
            result = self.run_cli("--config", str(config), "repo", "add", "/synthetic/new", "--name", "new")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("expected key/value mapping", result.stderr)
            self.assertNotIn("indentless", result.stderr)
            self.assertEqual(config.read_bytes(), original)

    def test_repo_remove_rejects_wrong_indentless_span_without_touching_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            original = ("# retain\nbridges:\n- name: first\n  path: /synthetic/first\n"
                        "  labels:\n    - preserved\n- name: second\n  path: /synthetic/second\n"
                        "other: unchanged\n")
            config.write_text(original, encoding="utf-8")
            result = self.run_cli("--config", str(config), "repo", "remove", "first")
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("aiskillsync:", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_repo_add_and_remove_preserve_exact_values_and_other_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            original = ("# header remains\nrepo_dir: /synthetic/repos\nbridges:\n"
                        "  - name: original\n    path: /synthetic/original\n"
                        "    custom: retained\n# footer remains\ncustom_top: untouched\n")
            config.write_text(original, encoding="utf-8")
            before = parse_simple_yaml(original)
            path = str(Path(tmp) / "repo:it's")
            result = self.run_cli("--config", str(config), "repo", "add", path, "--name", "new",
                                  "--branch", "release:it's", "--skills-path", "tools:skills")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            added = parse_simple_yaml(config.read_text(encoding="utf-8"))
            self.assertEqual(added["bridges"][0], before["bridges"][0])
            self.assertEqual(added["bridges"][1], {"name": "new", "path": path,
                "skills_path": "tools:skills", "branch": "release:it's", "enabled": True})
            self.assertEqual(str(load_config(config).bridges[1].path), path)
            result = self.run_cli("--config", str(config), "repo", "remove", "new")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            after = config.read_text(encoding="utf-8")
            self.assertEqual(parse_simple_yaml(after), before)
            self.assertIn("# header remains", after)
            self.assertIn("# footer remains", after)

    def test_external_add_rejects_unrepresentable_skill_without_touching_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            original = ("# retain\nbridges:\n  - name: base\n    path: /synthetic/base\n"
                        "ai_skill_paths:\n  codex: /synthetic/codex\n"
                        "profile_sets:\n  profile:\n    destination: codex\n"
                        "    sources:\n      - bridge: base\n")
            config.write_text(original, encoding="utf-8")
            result = self.run_cli("--config", str(config), "external", "add",
                "https://example.invalid/repo.git", "--name", "external", "--profile", "profile",
                "--skill", "safe\u2028          - injected")
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("aiskillsync:", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_repo_add_uses_repo_dir_and_sync_apply_clones_configured_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            repo_dir = base / "repos"
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""repo_dir: {repo_dir}

bridges: []

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: true
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            add_result = self.run_cli(
                "--config",
                str(config),
                "repo",
                "add",
                "https://example.invalid/toolkit.git",
                "--branch",
                "main",
            )
            content_after_add = config.read_text(encoding="utf-8")
            sync_result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "codex",
                "--repo",
                "toolkit",
                "--apply",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_CLONE_SKILL": "from-added",
                },
            )
            link = codex / "from-added"
            target = link.resolve() if link.is_symlink() else None

        self.assertEqual(add_result.returncode, 0, add_result.stdout + add_result.stderr)
        self.assertIn("Added repo toolkit", add_result.stdout)
        self.assertIn(f"path: {repo_dir / 'toolkit'}", content_after_add)
        self.assertIn("branch: main", content_after_add)
        self.assertEqual(sync_result.returncode, 0, sync_result.stdout + sync_result.stderr)
        self.assertIn(f"CLONE repo toolkit: git clone --branch main", sync_result.stdout)
        self.assertEqual(target, (repo_dir / "toolkit" / "skills" / "from-added").resolve())

    def test_external_add_uses_external_checkout_and_persists_kind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo_dir = base / "repos"
            baseline = base / "baseline"
            self.write_skill(baseline / "skills", "core")
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""repo_dir: {repo_dir}

bridges:
  - name: baseline
    path: {baseline}
    skills_path: skills

ai_skill_paths:
  codex: {codex}

profile_sets:
  android:
    destination: codex
    sources:
      - bridge: baseline

sync:
  pull_before_sync: false
  clone_if_missing: false
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "external",
                "add",
                "https://github.com/example/android-skill.git",
                "--name",
                "android-skill",
                "--profile",
                "android",
                "--skills-path",
                "plugins/android/skills",
                "--branch",
                "master",
            )
            content = config.read_text(encoding="utf-8")
            source_root = config.parent / "external" / "plugins" / "android-skill"
            source = source_root / "plugins" / "android" / "skills"
            self.write_skill(source, "android-reverse-engineering")
            self.write_skill(source, "android-api-notes")
            subprocess.run(
                ["git", "init", "--initial-branch=master", str(source_root)],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            sync_result = self.run_cli(
                "--config", str(config), "sync", "--profile", "android"
            )
            link = codex / "android-reverse-engineering"
            second_link = codex / "android-api-notes"
            target = link.resolve() if link.is_symlink() else None
            second_target = second_link.resolve() if second_link.is_symlink() else None

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Added external source android-skill", result.stdout)
        self.assertIn("kind: external", content)
        self.assertIn(f"path: {config.parent / 'external' / 'plugins' / 'android-skill'}", content)
        self.assertIn("skills_path: plugins/android/skills", content)
        self.assertIn("branch: master", content)
        self.assertEqual(sync_result.returncode, 0, sync_result.stdout + sync_result.stderr)
        self.assertIn("LINK codex:android-reverse-engineering", sync_result.stdout)
        self.assertIn("LINK codex:android-api-notes", sync_result.stdout)
        self.assertEqual(target, (source / "android-reverse-engineering").resolve())
        self.assertEqual(second_target, (source / "android-api-notes").resolve())

    def test_external_add_assigns_source_to_all_configured_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            baseline = base / "baseline"
            self.write_skill(baseline / "skills", "core")
            hunter = base / "hunter"
            coder = base / "coder"
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: baseline
    path: {baseline}
    skills_path: skills

ai_skill_paths:
  hunter: {hunter}
  coder: {coder}

profile_sets:
  hunter:
    destination: hunter
    sources:
      - bridge: baseline
  coder:
    destination: coder
    sources:
      - bridge: baseline

sync:
  pull_before_sync: false
  clone_if_missing: false
  default_destinations:
    - hunter
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "external",
                "add",
                "https://github.com/example/android-skill.git",
                "--name",
                "android-skill",
                "--profile",
                "all",
            )
            content = config.read_text(encoding="utf-8")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Added external source android-skill", result.stdout)
        self.assertIn("Profiles: hunter, coder", result.stdout)
        self.assertIn(f"path: {base / 'external' / 'plugins' / 'android-skill'}", content)
        self.assertIn("kind: external", content)
        self.assertEqual(content.count("- bridge: android-skill"), 2)

    def test_external_add_selected_skill_projects_only_that_skill_to_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            baseline = base / "baseline"
            self.write_skill(baseline / "skills", "core")
            destination = base / "hunter"
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: baseline
    path: {baseline}
    skills_path: skills

ai_skill_paths:
  hunter: {destination}

profile_sets:
  hunter:
    destination: hunter
    sources:
      - bridge: baseline

sync:
  pull_before_sync: false
  clone_if_missing: false
  default_destinations:
    - hunter
""",
                encoding="utf-8",
            )
            add_result = self.run_cli(
                "--config", str(config), "external", "add",
                "https://github.com/example/android-skill.git",
                "--name", "android-skill",
                "--profile", "hunter",
                "--skill", "android-reverse-engineering",
            )
            content = config.read_text(encoding="utf-8")
            source = base / "external" / "plugins" / "android-skill" / "skills"
            self.write_skill(source, "android-reverse-engineering")
            self.write_skill(source, "android-api-notes")
            sync_result = self.run_cli("--config", str(config), "sync", "--profile", "hunter")
            selected = destination / "android-reverse-engineering"
            unselected = destination / "android-api-notes"
            selected_is_symlink = selected.is_symlink()
            unselected_exists = unselected.exists()

        self.assertEqual(add_result.returncode, 0, add_result.stdout + add_result.stderr)
        self.assertIn("include_skills:", content)
        self.assertEqual(sync_result.returncode, 0, sync_result.stdout + sync_result.stderr)
        self.assertTrue(selected_is_symlink)
        self.assertFalse(unselected_exists)

    def test_repo_add_without_repo_dir_defaults_to_config_aiskillsync_repos_not_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges: []

ai_skill_paths:
  codex: {codex}

sync:
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "repo",
                "add",
                "https://example.invalid/defaulted.git",
                env={"HOME": str(home)},
            )
            content = config.read_text(encoding="utf-8")

        default_repo_dir = home / ".config" / "aiskillsync" / "repos"
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("repo_dir: ~/.config/aiskillsync/repos", content)
        self.assertIn("path: ~/.config/aiskillsync/repos/defaulted", content)
        self.assertNotIn(f"path: {default_repo_dir / 'defaulted'}", content)
        self.assertNotIn("path: defaulted", content)

    def test_repo_add_preserves_comments_unknown_keys_and_repo_dir_literal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""# top comment
custom_top:
  keep: true

repo_dir: ~/skill-repos # keep repo dir literal

bridges: [] # managed repos

# destination comment
ai_skill_paths:
  codex: {codex}

unknown_after: keep-me

sync:
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "repo",
                "add",
                "https://example.invalid/toolkit.git",
                env={"HOME": str(home)},
            )
            content = config.read_text(encoding="utf-8")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("# top comment", content)
        self.assertIn("custom_top:", content)
        self.assertIn("unknown_after: keep-me", content)
        self.assertIn("repo_dir: ~/skill-repos # keep repo dir literal", content)
        self.assertIn("bridges: # managed repos", content)
        self.assertIn("path: ~/skill-repos/toolkit", content)
        self.assertNotIn(str(home / "skill-repos" / "toolkit"), content)
        self.assertLess(content.index("custom_top:"), content.index("repo_dir:"))
        self.assertLess(content.index("unknown_after:"), content.index("sync:"))

    def test_repo_add_creates_bridges_block_without_rewriting_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""# no bridges yet
ai_skill_paths:
  codex: {codex}

custom_tail: preserved
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "repo",
                "add",
                "https://example.invalid/new-one.git",
            )
            content = config.read_text(encoding="utf-8")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("# no bridges yet", content)
        self.assertIn("repo_dir: ~/.config/aiskillsync/repos", content)
        self.assertIn("custom_tail: preserved", content)
        self.assertIn("\nbridges:\n  - name: new-one\n", content)
        self.assertIn("path: ~/.config/aiskillsync/repos/new-one", content)

    def test_repo_add_url_explicit_positional_location(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo_dir = base / "repos"
            checkout = base / "custom" / "toolkit"
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""repo_dir: {repo_dir}

bridges: []

ai_skill_paths:
  codex: {codex}

sync:
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "repo",
                "add",
                "https://example.invalid/toolkit.git",
                str(checkout),
            )
            content = config.read_text(encoding="utf-8")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Added repo toolkit", result.stdout)
        self.assertIn(f"path: {checkout}", content)
        self.assertNotIn(f"path: {repo_dir / 'toolkit'}", content)

    def test_top_level_add_alias_still_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            checkout = base / "custom" / "alias"
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges: []

ai_skill_paths:
  codex: {codex}

sync:
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "add",
                "https://example.invalid/alias.git",
                str(checkout),
            )
            content = config.read_text(encoding="utf-8")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Added repo alias", result.stdout)
        self.assertIn(f"path: {checkout}", content)

    def test_repo_add_local_path_uses_path_name_and_does_not_clone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            log = base / "git.log"
            local_repo = base / "local-tools"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(local_repo / "skills", "local-skill")
            config = base / "config.yaml"
            config.write_text(
                f"""repo_dir: {base / 'repos'}

bridges: []

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: true
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            add_result = self.run_cli(
                "--config",
                str(config),
                "repo",
                "add",
                str(local_repo),
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_LOG": str(log),
                },
            )
            content = config.read_text(encoding="utf-8")
            sync_result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "codex",
                "--repo",
                "local-tools",
                "--apply",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_LOG": str(log),
                },
            )
            link = codex / "local-skill"
            target = link.resolve() if link.is_symlink() else None
            git_was_called = log.exists()

        self.assertEqual(add_result.returncode, 0, add_result.stdout + add_result.stderr)
        self.assertIn("Added repo local-tools (enabled): local path", add_result.stdout)
        self.assertIn("  - name: local-tools", content)
        self.assertNotIn("repo: ", content)
        self.assertIn(f"path: {local_repo}", content)
        self.assertEqual(sync_result.returncode, 0, sync_result.stdout + sync_result.stderr)
        self.assertIn("LINK codex:local-skill", sync_result.stdout)
        self.assertEqual(target, (local_repo / "skills" / "local-skill").resolve())
        self.assertFalse(git_was_called)

    def test_repo_add_path_alias_still_sets_checkout_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            checkout = base / "legacy-path"
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges: []

ai_skill_paths:
  codex: {codex}

sync:
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "repo",
                "add",
                "https://example.invalid/legacy.git",
                "--path",
                str(checkout),
            )
            content = config.read_text(encoding="utf-8")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"path: {checkout}", content)

    def test_repo_remove_updates_config_without_deleting_repo_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo_dir = base / "repos"
            checkout = repo_dir / "toolkit"
            checkout.mkdir(parents=True)
            sentinel = checkout / "sentinel.txt"
            sentinel.write_text("keep", encoding="utf-8")
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""repo_dir: {repo_dir}

bridges:
  - name: toolkit
    repo: https://example.invalid/toolkit.git
    path: {checkout}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli("--config", str(config), "repo", "remove", "toolkit")
            content = config.read_text(encoding="utf-8")
            sentinel_exists = sentinel.exists()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Removed repo toolkit from config", result.stdout)
        self.assertIn("Left local path untouched", result.stdout)
        self.assertIn("bridges: []", content)
        self.assertTrue(sentinel_exists)

    def test_repo_remove_by_url_then_name_updates_config_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            first = base / "first"
            second = base / "second"
            first.mkdir()
            second.mkdir()
            codex = base / "codex"
            codex.mkdir()
            first_url = "https://example.invalid/first.git"
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: first
    repo: {first_url}
    path: {first}
    skills_path: skills
    enabled: true
  - name: second
    repo: https://example.invalid/second.git
    path: {second}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            by_url = self.run_cli("--config", str(config), "repo", "remove", first_url)
            content_after_url = config.read_text(encoding="utf-8")
            first_still_exists = first.exists()
            by_name = self.run_cli("--config", str(config), "repo", "remove", "second")
            content_after_name = config.read_text(encoding="utf-8")
            second_still_exists = second.exists()

        self.assertEqual(by_url.returncode, 0, by_url.stdout + by_url.stderr)
        self.assertIn("Removed repo first from config", by_url.stdout)
        self.assertNotIn("name: first", content_after_url)
        self.assertIn("name: second", content_after_url)
        self.assertEqual(by_name.returncode, 0, by_name.stdout + by_name.stderr)
        self.assertIn("Removed repo second from config", by_name.stdout)
        self.assertIn("bridges: []", content_after_name)
        self.assertTrue(first_still_exists)
        self.assertTrue(second_still_exists)

    def test_repo_remove_preserves_comments_unknown_keys_and_other_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            first = base / "first"
            second = base / "second"
            first.mkdir()
            second.mkdir()
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""# preserve header
custom_top: yes

bridges:
  - name: first
    repo: https://example.invalid/first.git
    path: {first}
    skills_path: skills
    enabled: true
  - name: second
    repo: https://example.invalid/second.git
    path: {second}
    skills_path: skills
    enabled: true

# keep destination comment
ai_skill_paths:
  codex: {codex}

unknown_after: still-here
""",
                encoding="utf-8",
            )

            result = self.run_cli("--config", str(config), "repo", "remove", "first")
            content = config.read_text(encoding="utf-8")
            first_still_exists = first.exists()
            second_still_exists = second.exists()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("# preserve header", content)
        self.assertIn("custom_top: yes", content)
        self.assertIn("# keep destination comment", content)
        self.assertIn("unknown_after: still-here", content)
        self.assertNotIn("name: first", content)
        self.assertIn("name: second", content)
        self.assertNotIn("bridges: []", content)
        self.assertTrue(first_still_exists)
        self.assertTrue(second_still_exists)

    def test_repo_remove_ignores_nested_lists_when_selecting_repo_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            first = base / "first"
            second = base / "second"
            first.mkdir()
            second.mkdir()
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: first
    repo: https://example.invalid/first.git
    path: {first}
    skills_path: skills
    enabled: true
    labels:
      - keep-a
      - keep-b
  - name: second
    repo: https://example.invalid/second.git
    path: {second}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}
""",
                encoding="utf-8",
            )

            result = self.run_cli("--config", str(config), "repo", "remove", "second")
            content = config.read_text(encoding="utf-8")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("name: first", content)
        self.assertIn("labels:", content)
        self.assertIn("- keep-a", content)
        self.assertIn("- keep-b", content)
        self.assertNotIn("name: second", content)

    def test_doctor_auto_creates_default_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            config = home / ".config" / "aiskillsync" / "config.yaml"

            result = self.run_cli("doctor", env={"HOME": str(home)})
            exists = config.exists()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"OK config exists: {config}", result.stdout)
        self.assertIn("OK config parses", result.stdout)
        self.assertTrue(exists)

    def test_config_list_and_doctor_classify_destinations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            skills = bridge / "skills"
            codex = base / "codex"
            claude = base / "claude"
            codex.mkdir()
            claude.mkdir()
            self.write_skill(skills, "appmap", "appmap")
            brainstorm = self.write_skill(skills, "brainstorm-spec", "brainstorm")
            (claude / "appmap").mkdir()
            (claude / "appmap" / "SKILL.md").write_text("copied", encoding="utf-8")
            (codex / "brainstorm-spec").symlink_to(brainstorm, target_is_directory=True)
            config = base / "config.yaml"
            self.write_config(config, bridge, codex, claude)

            config_result = self.run_cli("--config", str(config), "config")
            list_result = self.run_cli("--config", str(config), "list")
            doctor_result = self.run_cli("--config", str(config), "doctor")

        self.assertEqual(config_result.returncode, 0, config_result.stderr)
        self.assertIn("local-bridge", config_result.stdout)
        self.assertEqual(list_result.returncode, 0, list_result.stderr)
        self.assertIn("appmap", list_result.stdout)
        self.assertIn("brainstorm-spec", list_result.stdout)
        self.assertIn("directory-copy=1", list_result.stdout)
        self.assertEqual(doctor_result.returncode, 0, doctor_result.stdout + doctor_result.stderr)
        self.assertIn("appmap: missing", doctor_result.stdout)
        self.assertIn("appmap: regular directory/copy", doctor_result.stdout)
        self.assertIn("brainstorm-spec: already linked to correct source", doctor_result.stdout)

    def test_doctor_reports_duplicate_enabled_skill_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge_a = base / "bridge-a"
            bridge_b = base / "bridge-b"
            dest = base / "codex"
            dest.mkdir()
            self.write_skill(bridge_a / "skills", "shared")
            self.write_skill(bridge_b / "skills", "shared")
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: a
    path: {bridge_a}
    skills_path: skills
    enabled: true
  - name: b
    path: {bridge_b}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {dest}

sync:
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli("--config", str(config), "doctor")

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL duplicate skill name shared", result.stdout)

    def test_doctor_warns_when_skills_path_missing_under_existing_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            dest = base / "codex"
            bridge.mkdir()
            dest.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: local-bridge
    repo: https://example.invalid/local-bridge.git
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {dest}

sync:
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli("--config", str(config), "doctor")

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("WARN repo local-bridge: local skills path missing", result.stdout)
        self.assertNotIn("repo is cloneable", result.stdout)

    def test_doctor_skips_disabled_bridge_skill_dir_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            bad_skill = bridge / "skills" / "bad-skill"
            dest = base / "codex"
            bad_skill.mkdir(parents=True)
            dest.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: disabled-bridge
    path: {bridge}
    skills_path: skills
    enabled: false

ai_skill_paths:
  codex: {dest}

sync:
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli("--config", str(config), "doctor")

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("FAIL", result.stdout)
        self.assertIn("SKIP repo disabled-bridge: disabled", result.stdout)
        self.assertIn("disabled skill dirs missing SKILL.md", result.stdout)

    def test_doctor_accepts_profile_only_config_without_default_destinations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            dest = base / "isolated"
            self.write_skill(bridge / "skills", "alpha")
            dest.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: local-bridge
    path: {bridge}
    skills_path: skills

ai_skill_paths:
  isolated: {dest}

profile_sets:
  only:
    destination: isolated
    sources:
      - bridge: local-bridge
""",
                encoding="utf-8",
            )

            result = self.run_cli("--config", str(config), "doctor")
            loaded = load_config(config)

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("OK sync.default_destinations configured", result.stdout)
        self.assertEqual(loaded.sync.default_destinations, ())

    def test_implicit_default_destinations_keep_configured_stock_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            config = base / "config.yaml"
            config.write_text(
                f"""ai_skill_paths:
  claude: {base / "claude"}
  codex: {base / "codex"}
  ghost: {base / "ghost"}
""",
                encoding="utf-8",
            )
            self.assertEqual(load_config(config).sync.default_destinations, ("codex", "claude"))

    def test_doctor_warns_when_bare_sync_has_no_default_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            dest = base / "isolated"
            self.write_skill(bridge / "skills", "alpha")
            dest.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"bridges:\n  - name: local\n    path: {bridge}\n\nai_skill_paths:\n  isolated: {dest}\n",
                encoding="utf-8",
            )

            doctor = self.run_cli("--config", str(config), "doctor")
            bare_sync = self.run_cli("--config", str(config), "sync", "--dry-run")

        self.assertEqual(doctor.returncode, 0, doctor.stdout)
        self.assertIn("WARN sync.default_destinations is empty: a bare `sync`", doctor.stdout)
        self.assertNotIn("OK sync.default_destinations configured", doctor.stdout)
        self.assertIn("no destinations selected", bare_sync.stdout)

    def test_doctor_explains_explicit_unknown_default_destinations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "isolated"
            dest.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""ai_skill_paths:
  isolated: {dest}

sync:
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli("--config", str(config), "doctor")

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL sync.default_destinations configured: codex", result.stdout)
        self.assertIn("default_destinations: []", result.stdout)

    def test_doctor_reports_dirty_behind_ahead_and_detached_sources(self) -> None:
        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-c", "user.email=t@example.test", "-c", "user.name=T", *args],
                check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ).stdout.strip()

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            origin = base / "origin"
            self.write_skill(origin / "skills", "alpha")
            git("init", "-q", "-b", "main", str(origin))
            git("-C", str(origin), "add", ".")
            git("-C", str(origin), "commit", "-qm", "one")
            for name in ("clean", "dirty", "behind", "ahead", "detached"):
                git("clone", "-q", str(origin), str(base / name))
            (base / "dirty" / "skills" / "alpha" / "SKILL.md").write_text("edited", encoding="utf-8")
            (origin / "skills" / "alpha" / "SKILL.md").write_text("upstream", encoding="utf-8")
            git("-C", str(origin), "commit", "-qam", "two")
            git("-C", str(base / "behind"), "fetch", "-q")
            git("-C", str(base / "ahead"), "commit", "-q", "--allow-empty", "-m", "local")
            git("-C", str(base / "detached"), "checkout", "-q", "--detach")
            dest = base / "dest"
            dest.mkdir()
            config = base / "config.yaml"
            bridges = "".join(
                f"  - name: {name}\n    path: {base / name}\n    enabled: {'true' if name == 'clean' else 'false'}\n"
                for name in ("clean", "dirty", "behind", "ahead", "detached")
            )
            config.write_text(f"bridges:\n{bridges}\nai_skill_paths:\n  codex: {dest}\n", encoding="utf-8")
            clean = self.run_cli("--config", str(config), "doctor")
            outputs = {}
            for name in ("dirty", "behind", "ahead", "detached"):
                config.write_text(
                    f"bridges:\n  - name: {name}\n    path: {base / name}\n\nai_skill_paths:\n  codex: {dest}\n",
                    encoding="utf-8",
                )
                outputs[name] = self.run_cli("--config", str(config), "doctor")

        self.assertEqual(clean.returncode, 0, clean.stdout)
        self.assertIn("OK repo clean: git checkout clean on main (level with origin/main", clean.stdout)
        self.assertNotIn("WARN", clean.stdout)
        expected = {
            "dirty": "WARN repo dirty: 1 uncommitted path(s)",
            "behind": "WARN repo behind: 1 commit(s) behind origin/main as of the last fetch",
            "ahead": "WARN repo ahead: 1 unpushed commit(s) ahead of origin/main",
            "detached": "WARN repo detached: detached HEAD",
        }
        for name, line in expected.items():
            with self.subTest(name=name):
                self.assertEqual(outputs[name].returncode, 0, outputs[name].stdout)
                self.assertIn(line, outputs[name].stdout)

    def test_doctor_reports_unreadable_git_state_not_a_clean_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "broken"
            self.write_skill(repo / "skills", "alpha")
            for args in (("init", "-q", "-b", "main", str(repo)), ("-C", str(repo), "add", "."),
                         ("-c", "user.email=t@example.test", "-c", "user.name=T", "-C", str(repo),
                          "commit", "-qm", "one")):
                subprocess.run(["git", *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            # A corrupt index still passes rev-parse, but `git status` fails.
            (repo / ".git" / "index").write_text("garbage", encoding="utf-8")
            dest = base / "dest"
            dest.mkdir()
            config = base / "config.yaml"
            config.write_text(f"bridges:\n  - name: broken\n    path: {repo}\n\nai_skill_paths:\n  codex: {dest}\n",
                              encoding="utf-8")

            result = self.run_cli("--config", str(config), "doctor")

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("WARN repo broken: could not read git state: git status failed:", result.stdout)
        self.assertNotIn("git checkout clean", result.stdout)
        self.assertNotIn("detached HEAD", result.stdout)

    def test_sync_selects_bridge_by_name_and_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge_a = base / "bridge-a"
            bridge_b = base / "bridge-b"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge_a / "skills", "alpha")
            self.write_skill(bridge_b / "skills", "beta")
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("first", bridge_a), ("second", bridge_b)],
                {"codex": codex},
            )

            by_index = self.run_cli("--config", str(config), "sync", "2", "--dest", "codex")
            by_name = self.run_cli("--config", str(config), "sync", "first", "--dest", "codex")

        self.assertEqual(by_index.returncode, 0, by_index.stdout + by_index.stderr)
        self.assertIn("Repos: second", by_index.stdout)
        self.assertIn("codex:beta", by_index.stdout)
        self.assertNotIn("codex:alpha", by_index.stdout)
        self.assertEqual(by_name.returncode, 0, by_name.stdout + by_name.stderr)
        self.assertIn("Repos: first", by_name.stdout)
        self.assertIn("codex:alpha", by_name.stdout)
        self.assertNotIn("codex:beta", by_name.stdout)

    def test_sync_main_destination_group_selects_codex_and_claude(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            claude = base / "claude"
            ghost = base / "ghost"
            codex.mkdir()
            claude.mkdir()
            ghost.mkdir()
            self.write_skill(bridge / "skills", "main-skill")
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("local", bridge)],
                {"codex": codex, "claude": claude, "ghost": ghost},
                default_destinations=("codex",),
            )

            result = self.run_cli("--config", str(config), "sync", "main")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Destinations: codex, claude", result.stdout)
        self.assertIn("LINK codex:main-skill", result.stdout)
        self.assertIn("LINK claude:main-skill", result.stdout)
        self.assertNotIn("ghost:main-skill", result.stdout)

    def test_sync_codex_destination_group_selects_codex_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            claude = base / "claude"
            codex.mkdir()
            claude.mkdir()
            self.write_skill(bridge / "skills", "codex-skill")
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("local", bridge)],
                {"codex": codex, "claude": claude},
                default_destinations=("codex", "claude"),
            )

            result = self.run_cli("--config", str(config), "sync", "codex")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Destinations: codex", result.stdout)
        self.assertIn("LINK codex:codex-skill", result.stdout)
        self.assertNotIn("claude:codex-skill", result.stdout)

    def test_sync_openclaw_destination_group_aliases_ghost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            ghost = base / "ghost"
            codex.mkdir()
            ghost.mkdir()
            self.write_skill(bridge / "skills", "ghost-skill")
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("local", bridge)],
                {"codex": codex, "ghost": ghost},
                default_destinations=("codex",),
            )

            result = self.run_cli("--config", str(config), "sync", "openclaw")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Destinations: ghost", result.stdout)
        self.assertIn("LINK ghost:ghost-skill", result.stdout)
        self.assertNotIn("codex:ghost-skill", result.stdout)

    def test_sync_repo_option_selects_configured_bridge_by_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge_a = base / "bridge-a"
            bridge_b = base / "bridge-b"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge_a / "skills", "alpha")
            self.write_skill(bridge_b / "skills", "beta")
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("first", bridge_a), ("second", bridge_b)],
                {"codex": codex},
            )

            result = self.run_cli(
                "--config", str(config), "sync", "codex", "--repo", "second"
            )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Repos: second", result.stdout)
        self.assertIn("LINK codex:beta", result.stdout)
        self.assertNotIn("codex:alpha", result.stdout)

    def test_sync_repo_option_url_reuses_configured_bridge_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "url-skill")
            repo_url = "https://example.invalid/configured.git"
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: configured
    repo: {repo_url}
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: true
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config", str(config), "sync", "codex", "--repo", repo_url
            )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Repos: configured", result.stdout)
        self.assertIn(f"LINK codex:url-skill missing ({codex / 'url-skill'})", result.stdout)
        self.assertNotIn("ADHOC repo", result.stdout)
        self.assertNotIn(".cache/aiskillsync", result.stdout)

    def test_sync_unconfigured_repo_url_uses_deterministic_repo_dir_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cache = base / "cache"
            repo_dir = base / "repos"
            codex = base / "codex"
            codex.mkdir()
            repo_url = "https://example.invalid/new-skills.git"
            config = base / "config.yaml"
            config.write_text(
                f"""repo_dir: {repo_dir}

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: true
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "codex",
                "--repo",
                repo_url,
                "--dry-run",
                env={"XDG_CACHE_HOME": str(cache)},
            )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ADHOC repo new-skills-", result.stdout)
        self.assertIn(str(repo_dir / "new-skills-"), result.stdout)
        self.assertNotIn(str(cache), result.stdout)
        self.assertIn("PLAN repo new-skills-", result.stdout)
        self.assertIn("No destination actions", result.stdout)

    def test_sync_all_legacy_syntax_uses_config_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            ghost = base / "ghost"
            codex.mkdir()
            ghost.mkdir()
            self.write_skill(bridge / "skills", "legacy-skill")
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("local", bridge)],
                {"codex": codex, "ghost": ghost},
                default_destinations=("codex",),
            )

            result = self.run_cli(
                "--config", str(config), "sync", "all", env={"FORCE_COLOR": "0"}
            )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Repos: local", result.stdout)
        self.assertIn("Destinations: codex", result.stdout)
        self.assertIn("LINK codex:legacy-skill", result.stdout)
        self.assertNotIn("ghost:legacy-skill", result.stdout)

    def test_sync_dry_run_does_not_mutate_and_dest_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            claude = base / "claude"
            ghost = base / "ghost"
            codex.mkdir()
            claude.mkdir()
            ghost.mkdir()
            self.write_skill(bridge / "skills", "only-skill")
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("local", bridge)],
                {"codex": codex, "claude": claude, "ghost": ghost},
                default_destinations=("codex", "claude"),
            )

            result = self.run_cli(
                "--config", str(config), "sync", "all", "--dest", "codex", "--dry-run"
            )
            codex_exists = (codex / "only-skill").exists()
            claude_exists = (claude / "only-skill").exists()
            ghost_exists = (ghost / "only-skill").exists()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Sync plan (dry-run)", result.stdout)
        self.assertIn("LINK codex:only-skill", result.stdout)
        self.assertNotIn("claude:only-skill", result.stdout)
        self.assertNotIn("ghost:only-skill", result.stdout)
        self.assertFalse(codex_exists)
        self.assertFalse(claude_exists)
        self.assertFalse(ghost_exists)

    def test_sync_dry_run_plans_clone_without_running_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            log = base / "git.log"
            missing_bridge = base / "missing-bridge"
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: cloneable
    repo: file:///tmp/fake-remote.git
    path: {missing_bridge}
    skills_path: skills
    branch: main
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: true
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "all",
                "--dry-run",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_LOG": str(log),
                },
            )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            f"PLAN repo cloneable: git clone --branch main file:///tmp/fake-remote.git {missing_bridge}",
            result.stdout,
        )
        self.assertIn("No destination actions", result.stdout)
        self.assertFalse(missing_bridge.exists())
        self.assertFalse(log.exists())

    def test_sync_apply_clones_missing_bridge_before_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            log = base / "git.log"
            bridge = base / "cloned-bridge"
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: cloneable
    repo: file:///tmp/fake-remote.git
    path: {bridge}
    skills_path: skills
    branch: main
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: true
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "all",
                "--apply",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_LOG": str(log),
                    "AISKILLSYNC_FAKE_GIT_CLONE_SKILL": "from-clone",
                },
            )
            link = codex / "from-clone"
            target = link.resolve() if link.is_symlink() else None
            log_text = log.read_text(encoding="utf-8") if log.exists() else ""

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("CLONE repo cloneable: git clone --branch main", result.stdout)
        self.assertIn("LINK codex:from-clone", result.stdout)
        self.assertIn("Created symlinks:", result.stdout)
        self.assertIn(f"clone --branch main file:///tmp/fake-remote.git {bridge}", log_text)
        self.assertEqual(target, (bridge / "skills" / "from-clone").resolve())

    def test_sync_https_clone_does_not_run_auth_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            log = base / "git.log"
            bridge = base / "clone-target"
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: private-tools
    repo: https://ghp_secret_token@github.com/example/private-tools.git
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: true
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "all",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_CLONE_SKILL": "private-skill",
                    "GH_TOKEN": "",
                    "GITHUB_TOKEN": "",
                    "GITHUB_ENTERPRISE_TOKEN": "",
                },
            )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("GitHub auth not detected", result.stdout)
        self.assertIn(
            "CLONE repo private-tools: git clone https://github.com/example/private-tools.git",
            result.stdout,
        )
        self.assertNotIn("ghp_secret_token", result.stdout)

    def test_sync_https_pull_does_not_run_auth_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "needs-pull")
            (bridge / ".git").mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: private-tools
    repo: https://github.com/example/private-tools.git
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: true
  clone_if_missing: false
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "all",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "GH_TOKEN": "",
                    "GITHUB_TOKEN": "",
                    "GITHUB_ENTERPRISE_TOKEN": "",
                },
            )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("GitHub auth not detected", result.stdout)
        self.assertIn(f"PULL repo private-tools: git -C {bridge} pull --ff-only", result.stdout)

    def test_sync_reports_pulled_skill_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "needs-pull")
            (bridge / ".git").mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: private-tools
    repo: https://github.com/example/private-tools.git
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: true
  clone_if_missing: false
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "all",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_PULL_OUTPUT": "Fast-forward",
                },
            )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            "UPDATED repo private-tools: pulled new source changes; linked skills now use the updated files",
            result.stdout,
        )

    def test_sync_overwrite_force_refreshes_repo_before_linking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            log = base / "git.log"
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "existing", "before")
            (bridge / ".git").mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: private-tools
    repo: https://github.com/example/private-tools.git
    path: {bridge}
    skills_path: skills
    branch: main
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: true
  clone_if_missing: false
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "all",
                "--overwrite",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_LOG": str(log),
                    "AISKILLSYNC_FAKE_GIT_RESET_OUTPUT": "HEAD is now at abc123 remote",
                    "AISKILLSYNC_FAKE_GIT_RESET_MODIFY_SKILL": "existing",
                },
            )
            link = codex / "existing"
            target = link.resolve() if link.is_symlink() else None
            log_text = log.read_text(encoding="utf-8") if log.exists() else ""

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"FORCE repo private-tools: git -C {bridge} fetch --prune", result.stdout)
        self.assertIn("reset --hard origin/main", result.stdout)
        self.assertIn("UPDATED skills in repo private-tools: existing", result.stdout)
        self.assertIn(f"-C {bridge} fetch --prune", log_text)
        self.assertIn(f"-C {bridge} reset --hard origin/main", log_text)
        self.assertIn(f"-C {bridge} clean -fd", log_text)
        self.assertNotIn("pull --ff-only", log_text)
        self.assertEqual(target, (bridge / "skills" / "existing").resolve())

    def test_sync_overwrite_force_refresh_failure_blocks_destination_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            log = base / "git.log"
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "blocked")
            (bridge / ".git").mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: private-tools
    repo: https://github.com/example/private-tools.git
    path: {bridge}
    skills_path: skills
    branch: main
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: true
  clone_if_missing: false
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "all",
                "--overwrite",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_LOG": str(log),
                    "AISKILLSYNC_FAKE_GIT_RESET_EXIT": "7",
                },
            )
            created = (codex / "blocked").exists()
            log_text = log.read_text(encoding="utf-8") if log.exists() else ""

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("ERROR repo private-tools: git reset --hard origin/main failed with exit 7", result.stdout)
        self.assertIn(f"-C {bridge} fetch --prune", log_text)
        self.assertIn(f"-C {bridge} reset --hard origin/main", log_text)
        self.assertNotIn(f"-C {bridge} clean -fd", log_text)
        self.assertFalse(created)

    def test_sync_reports_added_skills_from_pull(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "existing")
            (bridge / ".git").mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: private-tools
    repo: https://github.com/example/private-tools.git
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: true
  clone_if_missing: false
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "all",
                "--skill",
                "fresh-skill",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_PULL_OUTPUT": "Fast-forward",
                    "AISKILLSYNC_FAKE_GIT_PULL_CREATE_SKILL": "fresh-skill",
                },
            )
            link = codex / "fresh-skill"
            target = link.resolve() if link.is_symlink() else None

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ADDED skills in repo private-tools: fresh-skill", result.stdout)
        self.assertIn("LINK codex:fresh-skill", result.stdout)
        self.assertEqual(target, (bridge / "skills" / "fresh-skill").resolve())

    def test_sync_reports_updated_existing_skills_from_pull(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "existing", "before")
            (bridge / ".git").mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: private-tools
    repo: https://github.com/example/private-tools.git
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: true
  clone_if_missing: false
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "all",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_PULL_OUTPUT": "Fast-forward",
                    "AISKILLSYNC_FAKE_GIT_PULL_MODIFY_SKILL": "existing",
                },
            )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("UPDATED skills in repo private-tools: existing", result.stdout)

    def test_sync_reports_unchanged_pulled_repos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "needs-pull")
            (bridge / ".git").mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: private-tools
    repo: https://github.com/example/private-tools.git
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: true
  clone_if_missing: false
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "all",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_PULL_OUTPUT": "Already up to date.",
                },
            )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("UNCHANGED repo private-tools: already up to date", result.stdout)


    def test_sync_noninteractive_warns_before_github_ssh_clone_without_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            bridge = base / "clone-target"
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: private-tools
    repo: git@github.com:example/private-tools.git
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: true
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            parser = cli_module.build_parser()
            args = parser.parse_args(["--config", str(config), "sync", "all"])
            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_CLONE_SKILL": "private-skill",
                },
                clear=False,
            ):
                with mock.patch.object(cli_module, "_github_ssh_auth_configured", return_value=False):
                    result = cli_module.cmd_sync(args, stdout, stderr)

        self.assertEqual(result, 0, stderr.getvalue())
        self.assertIn(
            "WARN repo private-tools: GitHub auth not detected for github.com before clone; non-interactive mode will continue",
            stdout.getvalue(),
        )
        self.assertIn("CLONE repo private-tools: git clone git@github.com:example/private-tools.git", stdout.getvalue())


    def test_sync_pull_uses_local_ssh_remote_for_github_auth_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "needs-pull")
            (bridge / ".git").mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: private-tools
    repo: https://github.com/example/private-tools.git
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: true
  clone_if_missing: false
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            parser = cli_module.build_parser()
            args = parser.parse_args(["--config", str(config), "sync", "all"])
            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {"PATH": f"{fake_git}:{os.environ['PATH']}"},
                clear=False,
            ):
                with mock.patch.object(
                    cli_module, "_git_origin_url", return_value="git@github.com:example/private-tools.git"
                ), mock.patch.object(
                    cli_module, "_github_ssh_auth_configured", return_value=True
                ) as ssh_auth:
                    result = cli_module.cmd_sync(args, stdout, stderr)

        self.assertEqual(result, 0, stderr.getvalue())
        self.assertNotIn("GitHub auth not detected", stdout.getvalue())
        ssh_auth.assert_called_once_with("github.com")
        self.assertIn(f"PULL repo private-tools: git -C {bridge} pull --ff-only", stdout.getvalue())

    def test_sync_interactive_github_prompt_can_skip_clone(self) -> None:
        class TtyInput(io.StringIO):
            def isatty(self) -> bool:
                return True

        class TtyOutput(io.StringIO):
            def isatty(self) -> bool:
                return True

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            log = base / "git.log"
            bridge = base / "clone-target"
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: private-tools
    repo: git@github.com:example/private-tools.git
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: true
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            parser = cli_module.build_parser()
            args = parser.parse_args(["--config", str(config), "sync", "all"])
            stdout = TtyOutput()
            stderr = io.StringIO()
            stdin = TtyInput("n\n")

            with mock.patch.dict(
                os.environ,
                {
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "FORCE_COLOR": "0",
                    "NO_COLOR": "1",
                    "GH_TOKEN": "",
                    "GITHUB_TOKEN": "",
                    "GITHUB_ENTERPRISE_TOKEN": "",
                },
                clear=False,
            ):
                with mock.patch.object(sys, "stdin", stdin):
                    result = cli_module.cmd_sync(args, stdout, stderr)

            log_text = log.read_text(encoding="utf-8") if log.exists() else ""

        self.assertEqual(result, 0, stderr.getvalue())
        self.assertIn(
            "GitHub auth not detected for repo private-tools on github.com before clone. Continue anyway? [Y/n]",
            stdout.getvalue(),
        )
        self.assertIn(
            "SKIP repo private-tools: clone skipped because GitHub auth was not confirmed",
            stdout.getvalue(),
        )
        self.assertIn("No destination actions", stdout.getvalue())
        self.assertIn("final status: applied", stdout.getvalue())
        self.assertEqual(log_text, "")

    def test_sync_interactive_github_prompt_can_skip_clone_with_skill_filter(self) -> None:
        class TtyInput(io.StringIO):
            def isatty(self) -> bool:
                return True

        class TtyOutput(io.StringIO):
            def isatty(self) -> bool:
                return True

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            log = base / "git.log"
            bridge = base / "clone-target"
            codex = base / "codex"
            codex.mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: private-tools
    repo: git@github.com:example/private-tools.git
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: true
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            parser = cli_module.build_parser()
            args = parser.parse_args(
                [
                    "--config",
                    str(config),
                    "sync",
                    "codex",
                    "--repo",
                    "private-tools",
                    "--skill",
                    "xss",
                ]
            )
            stdout = TtyOutput()
            stderr = io.StringIO()
            stdin = TtyInput("n\n")

            with mock.patch.dict(
                os.environ,
                {
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "FORCE_COLOR": "0",
                    "NO_COLOR": "1",
                    "GH_TOKEN": "",
                    "GITHUB_TOKEN": "",
                    "GITHUB_ENTERPRISE_TOKEN": "",
                },
                clear=False,
            ):
                with mock.patch.object(sys, "stdin", stdin):
                    result = cli_module.cmd_sync(args, stdout, stderr)

            log_text = log.read_text(encoding="utf-8") if log.exists() else ""

        self.assertEqual(result, 0, stderr.getvalue())
        self.assertIn(
            "SKIP repo private-tools: clone skipped because GitHub auth was not confirmed",
            stdout.getvalue(),
        )
        self.assertIn(
            "SKIP selected skill lookup because repo sync was skipped: xss",
            stdout.getvalue(),
        )
        self.assertIn("final status: applied", stdout.getvalue())
        self.assertEqual(log_text, "")

    def test_sync_applies_by_default_and_creates_only_missing_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            claude = base / "claude"
            codex.mkdir()
            claude.mkdir()
            skill = self.write_skill(bridge / "skills", "sync-me")
            (claude / "sync-me").symlink_to(skill, target_is_directory=True)
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("local", bridge)],
                {"codex": codex, "claude": claude},
                default_destinations=("codex", "claude"),
            )

            result = self.run_cli(
                "--config", str(config), "sync", "all", env={"FORCE_COLOR": "0"}
            )
            codex_link = codex / "sync-me"
            claude_link = claude / "sync-me"

            codex_target = codex_link.resolve() if codex_link.is_symlink() else None
            claude_target = claude_link.resolve() if claude_link.is_symlink() else None

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("LINK codex:sync-me", result.stdout)
        self.assertNotIn("SKIP claude:sync-me", result.stdout)
        self.assertIn("1 skipped hidden; use --verbose to show no-ops", result.stdout)
        self.assertIn("Created symlinks:", result.stdout)
        self.assertIn("final status: applied", result.stdout)
        self.assertNotIn("\x1b[", result.stdout)
        self.assertEqual(codex_target, skill.resolve())
        self.assertEqual(claude_target, skill.resolve())

    def test_sync_prunes_deleted_managed_skill_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            kept_skill = self.write_skill(bridge / "skills", "kept")
            deleted_skill = self.write_skill(bridge / "skills", "deleted")
            outside = base / "outside"
            outside.mkdir()
            (outside / "SKILL.md").write_text("outside", encoding="utf-8")
            (codex / "kept").symlink_to(kept_skill, target_is_directory=True)
            (codex / "deleted").symlink_to(deleted_skill, target_is_directory=True)
            (codex / "unrelated").symlink_to(outside, target_is_directory=True)
            (deleted_skill / "SKILL.md").unlink()
            deleted_skill.rmdir()
            config = base / "config.yaml"
            self.write_phase3_config(config, [("local", bridge)], {"codex": codex})

            dry_run = self.run_cli("--config", str(config), "sync", "all", "--dry-run")
            deleted_after_dry_run = (codex / "deleted").is_symlink()
            apply_result = self.run_cli("--config", str(config), "sync", "all")
            deleted_after_apply = (codex / "deleted").exists() or (codex / "deleted").is_symlink()
            kept_target = (codex / "kept").resolve() if (codex / "kept").is_symlink() else None
            unrelated_target = (
                (codex / "unrelated").resolve() if (codex / "unrelated").is_symlink() else None
            )

        self.assertEqual(dry_run.returncode, 0, dry_run.stdout + dry_run.stderr)
        self.assertIn("PRUNE codex:deleted", dry_run.stdout)
        self.assertIn("pruned=1", dry_run.stdout)
        self.assertTrue(deleted_after_dry_run)

        self.assertEqual(apply_result.returncode, 0, apply_result.stdout + apply_result.stderr)
        self.assertIn("PRUNE codex:deleted", apply_result.stdout)
        self.assertIn("Removed stale symlinks:", apply_result.stdout)
        self.assertIn("codex:deleted", apply_result.stdout)
        self.assertFalse(deleted_after_apply)
        self.assertEqual(kept_target, kept_skill.resolve())
        self.assertEqual(unrelated_target, outside.resolve())

    def test_sync_does_not_prune_symlink_when_skill_exists_in_another_selected_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            old_bridge = base / "old-bridge"
            new_bridge = base / "new-bridge"
            codex = base / "codex"
            codex.mkdir()
            old_skill = self.write_skill(old_bridge / "skills", "shared-name")
            new_skill = self.write_skill(new_bridge / "skills", "shared-name")
            (codex / "shared-name").symlink_to(old_skill, target_is_directory=True)
            (old_skill / "SKILL.md").unlink()
            old_skill.rmdir()
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("old", old_bridge), ("new", new_bridge)],
                {"codex": codex},
            )

            result = self.run_cli("--config", str(config), "sync", "all", "--dry-run")
            still_linked = (codex / "shared-name").is_symlink()
            target = (codex / "shared-name").resolve(strict=False)
            new_skill_existed = new_skill.is_dir()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("CONFLICT codex:shared-name", result.stdout)
        self.assertNotIn("PRUNE codex:shared-name", result.stdout)
        self.assertTrue(still_linked)
        self.assertEqual(target, old_skill.resolve(strict=False))
        self.assertTrue(new_skill_existed)

    def test_sync_applies_prunes_even_when_unrelated_conflicts_block_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            blocked = self.write_skill(bridge / "skills", "blocked")
            deleted = self.write_skill(bridge / "skills", "deleted")
            (codex / "blocked").mkdir()
            (codex / "deleted").symlink_to(deleted, target_is_directory=True)
            (deleted / "SKILL.md").unlink()
            deleted.rmdir()
            config = base / "config.yaml"
            self.write_phase3_config(config, [("local", bridge)], {"codex": codex})

            result = self.run_cli("--config", str(config), "sync", "all")
            blocked_exists = (codex / "blocked").is_dir()
            deleted_exists = (codex / "deleted").exists() or (codex / "deleted").is_symlink()
            blocked_source_linked = (codex / "blocked").is_symlink()
            blocked_source_exists = blocked.is_dir()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("PRUNE codex:deleted", result.stdout)
        self.assertIn("Removed stale symlinks:", result.stdout)
        self.assertIn("Apply blocked", result.stdout)
        self.assertTrue(blocked_exists)
        self.assertFalse(deleted_exists)
        self.assertFalse(blocked_source_linked)
        self.assertTrue(blocked_source_exists)

    def test_sync_verbose_shows_skipped_destination_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            claude = base / "claude"
            codex.mkdir()
            claude.mkdir()
            skill = self.write_skill(bridge / "skills", "already-linked")
            (codex / "already-linked").symlink_to(skill, target_is_directory=True)
            (claude / "already-linked").symlink_to(skill, target_is_directory=True)
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("local", bridge)],
                {"codex": codex, "claude": claude},
                default_destinations=("codex", "claude"),
            )

            quiet = self.run_cli("--config", str(config), "sync", "all")
            verbose = self.run_cli("--config", str(config), "sync", "all", "-v")

        self.assertEqual(quiet.returncode, 0, quiet.stdout + quiet.stderr)
        self.assertIn(
            "No destination actions to show (2 skipped; use --verbose to show no-ops)",
            quiet.stdout,
        )
        self.assertNotIn("SKIP codex:already-linked", quiet.stdout)
        self.assertIn("skipped=2", quiet.stdout)

        self.assertEqual(verbose.returncode, 0, verbose.stdout + verbose.stderr)
        self.assertIn("SKIP codex:already-linked", verbose.stdout)
        self.assertIn("SKIP claude:already-linked", verbose.stdout)
        self.assertNotIn("File diffs", verbose.stdout)

    def test_sync_double_verbose_shows_file_diffs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            source_skill = self.write_skill(bridge / "skills", "copy-skill", "new body\n")
            copied_skill = codex / "copy-skill"
            copied_skill.mkdir()
            (copied_skill / "SKILL.md").write_text("old body\n", encoding="utf-8")
            config = base / "config.yaml"
            self.write_phase3_config(config, [("local", bridge)], {"codex": codex})

            quiet = self.run_cli("--config", str(config), "sync", "all")
            single_verbose = self.run_cli("--config", str(config), "sync", "all", "-v")
            double_verbose = self.run_cli("--config", str(config), "sync", "all", "-vv")

        self.assertEqual(quiet.returncode, 1, quiet.stdout + quiet.stderr)
        self.assertIn("CONFLICT codex:copy-skill", quiet.stdout)
        self.assertNotIn("File diffs:", quiet.stdout)

        self.assertEqual(single_verbose.returncode, 1, single_verbose.stdout + single_verbose.stderr)
        self.assertIn("CONFLICT codex:copy-skill", single_verbose.stdout)
        self.assertNotIn("File diffs:", single_verbose.stdout)

        self.assertEqual(double_verbose.returncode, 1, double_verbose.stdout + double_verbose.stderr)
        self.assertIn("File diffs:", double_verbose.stdout)
        self.assertIn(str(source_skill / "SKILL.md"), double_verbose.stdout)
        self.assertIn(str(copied_skill / "SKILL.md"), double_verbose.stdout)
        self.assertIn("-new body", double_verbose.stdout)
        self.assertIn("+old body", double_verbose.stdout)

    def test_sync_missing_skills_path_skips_repo_and_applies_others(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            missing_bridge = base / "missing-bridge"
            ready_bridge = base / "ready-bridge"
            codex = base / "codex"
            missing_bridge.mkdir()
            codex.mkdir()
            config = base / "config.yaml"
            self.write_skill(ready_bridge / "skills", "ready-skill")
            config.write_text(
                f"""bridges:
  - name: missing
    path: {missing_bridge}
    skills_path: skills
    enabled: true
  - name: ready
    path: {ready_bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: false
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli("--config", str(config), "sync", "all")
            link = codex / "ready-skill"
            target = link.resolve() if link.is_symlink() else None

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            f"SKIP repo missing: local skills path missing: {missing_bridge / 'skills'}",
            result.stdout,
        )
        self.assertIn("LINK codex:ready-skill", result.stdout)
        self.assertIn("Created symlinks:", result.stdout)
        self.assertIn("Sync summary:", result.stdout)
        self.assertIn("repo actions: planned=0, cloned=0, pulled=0, errors=0", result.stdout)
        self.assertIn("final status: applied", result.stdout)
        self.assertNotIn("\x1b[", result.stdout)
        self.assertEqual(target, (ready_bridge / "skills" / "ready-skill").resolve())

    def test_sync_conflict_blocks_apply_and_creates_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            claude = base / "claude"
            codex.mkdir()
            claude.mkdir()
            self.write_skill(bridge / "skills", "blocked")
            (codex / "blocked").mkdir()
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("local", bridge)],
                {"codex": codex, "claude": claude},
                default_destinations=("codex", "claude"),
            )

            result = self.run_cli("--config", str(config), "sync", "all", "--apply")
            claude_exists = (claude / "blocked").exists()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("CONFLICT codex:blocked", result.stdout)
        self.assertIn("Apply blocked", result.stdout)
        self.assertFalse(claude_exists)

    def test_sync_adopt_backs_up_existing_directory_and_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            source = self.write_skill(bridge / "skills", "legacy", "repo-owned")
            old = codex / "legacy"
            old.mkdir()
            (old / "SKILL.md").write_text("legacy-copy", encoding="utf-8")
            (old / "local-note.md").write_text("keep me", encoding="utf-8")
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("local", bridge)],
                {"codex": codex},
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "codex",
                "--repo",
                "local",
                "--skill",
                "legacy",
                "--adopt",
                env={"HOME": str(home)},
            )
            link = codex / "legacy"
            target = link.resolve() if link.is_symlink() else None
            backups = list((home / ".local" / "state" / "aiskillsync" / "backups").glob("*/codex/legacy"))
            backup_note = backups[0] / "local-note.md" if backups else None
            backup_note_exists = backup_note is not None and backup_note.is_file()
            receipt_path = backups[0].parent.parent / "receipt.json" if backups else None
            receipt = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path else {}
            backup_digest = tree_digest(backups[0]) if backups else None

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ADOPT codex:legacy", result.stdout)
        self.assertIn("Backups written to:", result.stdout)
        self.assertIn(f"Adoption receipt: {receipt_path}", result.stdout)
        self.assertEqual(target, source.resolve())
        self.assertEqual(len(backups), 1)
        self.assertTrue(backup_note_exists)
        [entry] = receipt["entries"]
        self.assertEqual(entry["destination"], "codex")
        self.assertEqual(entry["skill"], "legacy")
        self.assertEqual(entry["former_path"], str(old))
        self.assertEqual(entry["backup_path"], str(backups[0]))
        self.assertEqual(entry["kind"], "directory")
        self.assertEqual(entry["source_bridge"], "local")
        self.assertEqual(entry["sha256"], backup_digest)
        self.assertFalse(entry["identical_to_source"])

    def test_tree_digest_tracks_contents_and_symlink_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            first = self.write_skill(base / "a", "skill", "same")
            second = self.write_skill(base / "b", "skill", "same")
            self.assertEqual(tree_digest(first), tree_digest(second))
            (second / "extra.md").write_text("more", encoding="utf-8")
            self.assertNotEqual(tree_digest(first), tree_digest(second))
            (second / "extra.md").unlink()
            (first / "link").symlink_to("SKILL.md")
            (second / "link").symlink_to("other.md")
            self.assertNotEqual(tree_digest(first), tree_digest(second))

    @unittest.skipIf(os.geteuid() == 0, "root reads mode-000 files")
    def test_sync_adopt_records_unreadable_file_instead_of_aborting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "legacy", "repo-owned")
            old = codex / "legacy"
            old.mkdir()
            (old / "SKILL.md").write_text("legacy-copy", encoding="utf-8")
            secret = old / "locked.md"
            secret.write_text("no read", encoding="utf-8")
            secret.chmod(0)
            config = base / "config.yaml"
            self.write_phase3_config(config, [("local", bridge)], {"codex": codex})

            try:
                result = self.run_cli("--config", str(config), "sync", "codex", "--repo", "local",
                                      "--skill", "legacy", "--adopt", env={"HOME": str(home)})
                receipts = list((home / ".local" / "state" / "aiskillsync" / "backups").glob("*/receipt.json"))
                receipt = json.loads(receipts[0].read_text(encoding="utf-8")) if receipts else {}
                moved = list((home / ".local" / "state" / "aiskillsync" / "backups").glob("*/codex/legacy/locked.md"))
                linked = (codex / "legacy").is_symlink()
            finally:
                for path in (*home.rglob("locked.md"), secret):
                    if path.exists():
                        path.chmod(0o600)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(linked)
        self.assertEqual(len(moved), 1)
        [entry] = receipt["entries"]
        self.assertEqual(entry["unreadable"], ["locked.md"])
        self.assertEqual(entry["kind"], "directory")
        self.assertFalse(entry["identical_to_source"])

    def test_sync_overwrite_alias_backs_up_existing_directory_and_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            source = self.write_skill(bridge / "skills", "legacy", "repo-owned")
            old = codex / "legacy"
            old.mkdir()
            (old / "SKILL.md").write_text("legacy-copy", encoding="utf-8")
            config = base / "config.yaml"
            self.write_phase3_config(config, [("local", bridge)], {"codex": codex})

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "codex",
                "--repo",
                "local",
                "--skill",
                "legacy",
                "--overwrite",
                env={"HOME": str(home)},
            )
            link = codex / "legacy"
            target = link.resolve() if link.is_symlink() else None
            backups = list((home / ".local" / "state" / "aiskillsync" / "backups").glob("*/codex/legacy"))

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ADOPT codex:legacy", result.stdout)
        self.assertEqual(target, source.resolve())
        self.assertEqual(len(backups), 1)

    def test_sync_interactive_conflict_yes_overwrites_after_backup(self) -> None:
        class TtyInput(io.StringIO):
            def isatty(self) -> bool:
                return True

        class TtyOutput(io.StringIO):
            def isatty(self) -> bool:
                return True

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            source = self.write_skill(bridge / "skills", "legacy", "repo-owned")
            old = codex / "legacy"
            old.mkdir()
            (old / "SKILL.md").write_text("legacy-copy", encoding="utf-8")
            config = base / "config.yaml"
            self.write_phase3_config(config, [("local", bridge)], {"codex": codex})
            parser = cli_module.build_parser()
            args = parser.parse_args(
                ["--config", str(config), "sync", "codex", "--repo", "local", "--skill", "legacy"]
            )
            stdout = TtyOutput()
            stderr = io.StringIO()

            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                with mock.patch.object(sys, "stdin", TtyInput("y\n")):
                    result = cli_module.cmd_sync(args, stdout, stderr)
            link = codex / "legacy"
            target = link.resolve() if link.is_symlink() else None
            backups = list((home / ".local" / "state" / "aiskillsync" / "backups").glob("*/codex/legacy"))

        self.assertEqual(result, 0, stdout.getvalue() + stderr.getvalue())
        self.assertIn("Overwrite these destination entries after backup? [y/N]", stdout.getvalue())
        self.assertIn("ADOPT codex:legacy", stdout.getvalue())
        self.assertEqual(target, source.resolve())
        self.assertEqual(len(backups), 1)

    def test_sync_interactive_conflict_no_still_blocks(self) -> None:
        class TtyInput(io.StringIO):
            def isatty(self) -> bool:
                return True

        class TtyOutput(io.StringIO):
            def isatty(self) -> bool:
                return True

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "legacy", "repo-owned")
            old = codex / "legacy"
            old.mkdir()
            (old / "SKILL.md").write_text("legacy-copy", encoding="utf-8")
            config = base / "config.yaml"
            self.write_phase3_config(config, [("local", bridge)], {"codex": codex})
            parser = cli_module.build_parser()
            args = parser.parse_args(
                ["--config", str(config), "sync", "codex", "--repo", "local", "--skill", "legacy"]
            )
            stdout = TtyOutput()
            stderr = io.StringIO()

            with mock.patch.object(sys, "stdin", TtyInput("n\n")):
                result = cli_module.cmd_sync(args, stdout, stderr)
            destination_is_dir = old.is_dir()
            destination_is_symlink = old.is_symlink()

        self.assertEqual(result, 1, stdout.getvalue() + stderr.getvalue())
        self.assertIn("Overwrite these destination entries after backup? [y/N]", stdout.getvalue())
        self.assertIn("CONFLICT codex:legacy", stdout.getvalue())
        self.assertTrue(destination_is_dir)
        self.assertFalse(destination_is_symlink)

    def test_sync_adopt_dry_run_does_not_mutate_existing_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "legacy", "repo-owned")
            old = codex / "legacy"
            old.mkdir()
            (old / "SKILL.md").write_text("legacy-copy", encoding="utf-8")
            config = base / "config.yaml"
            self.write_phase3_config(config, [("local", bridge)], {"codex": codex})

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "codex",
                "--repo",
                "local",
                "--skill",
                "legacy",
                "--adopt",
                "--dry-run",
                env={"HOME": str(home)},
            )
            old_is_dir = old.is_dir()
            old_is_link = old.is_symlink()
            backups_root_exists = (home / ".local" / "state" / "aiskillsync" / "backups").exists()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PLAN backup root:", result.stdout)
        self.assertIn("ADOPT codex:legacy", result.stdout)
        self.assertTrue(old_is_dir)
        self.assertFalse(old_is_link)
        self.assertFalse(backups_root_exists)

    def test_sync_skill_filter_and_denylist_keep_migration_focused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "migrate-me")
            self.write_skill(bridge / "skills", "never-migrate")
            (codex / "migrate-me").mkdir()
            (codex / "never-migrate").mkdir()
            denylist = base / "denylist.txt"
            denylist.write_text("# local-only skills\nnever-migrate\n", encoding="utf-8")
            config = base / "config.yaml"
            self.write_phase3_config(config, [("local", bridge)], {"codex": codex})

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "codex",
                "--repo",
                "local",
                "--adopt",
                "--denylist",
                str(denylist),
                "--dry-run",
            )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ADOPT codex:migrate-me", result.stdout)
        self.assertNotIn("codex:never-migrate", result.stdout)
        self.assertIn("SKIP migration denylist: never-migrate", result.stdout)

    def test_sync_config_migration_denylist_is_honored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "local-only")
            (codex / "local-only").mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: local
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: false
  default_destinations:
    - codex
  migration_denylist:
    - local-only
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config", str(config), "sync", "codex", "--repo", "local", "--adopt"
            )
            destination_is_dir = (codex / "local-only").is_dir()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SKIP migration denylist: local-only", result.stdout)
        self.assertNotIn("codex:local-only", result.stdout)
        self.assertTrue(destination_is_dir)

    def test_sync_duplicate_destination_roots_block_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            shared = base / "shared-dest"
            shared.mkdir()
            self.write_skill(bridge / "skills", "dupe-root")
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("local", bridge)],
                {"codex": shared, "mirror": shared},
                default_destinations=("codex", "mirror"),
            )

            result = self.run_cli("--config", str(config), "sync", "all", "--apply")
            created = (shared / "dupe-root").exists()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("ERROR selected destinations share root path", result.stdout)
        self.assertIn("codex, mirror", result.stdout)
        self.assertIn("Apply blocked", result.stdout)
        self.assertFalse(created)

    def test_sync_clone_failure_blocks_apply_without_symlink_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            log = base / "git.log"
            existing_bridge = base / "existing-bridge"
            missing_bridge = base / "missing-bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(existing_bridge / "skills", "present-skill")
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: existing
    path: {existing_bridge}
    skills_path: skills
    enabled: true
  - name: cloneable
    repo: https://example.invalid/cloneable.git
    path: {missing_bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: false
  clone_if_missing: true
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "all",
                "--apply",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_LOG": str(log),
                    "AISKILLSYNC_FAKE_GIT_CLONE_EXIT": "4",
                },
            )
            created = (codex / "present-skill").exists()
            log_text = log.read_text(encoding="utf-8") if log.exists() else ""

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("CLONE repo cloneable: git clone", result.stdout)
        self.assertIn("ERROR repo cloneable: git clone failed with exit 4", result.stdout)
        self.assertIn("Apply blocked", result.stdout)
        self.assertIn(f"clone https://example.invalid/cloneable.git {missing_bridge}", log_text)
        self.assertFalse(created)

    def test_sync_pull_failure_blocks_symlink_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            log = base / "git.log"
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "needs-pull")
            (bridge / ".git").mkdir()
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: local
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: true
  clone_if_missing: false
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "all",
                "--apply",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_LOG": str(log),
                    "AISKILLSYNC_FAKE_GIT_PULL_EXIT": "7",
                },
            )
            created = (codex / "needs-pull").exists()
            log_text = log.read_text(encoding="utf-8") if log.exists() else ""

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"PULL repo local: git -C {bridge} pull --ff-only", result.stdout)
        self.assertIn("ERROR repo local: git pull --ff-only failed with exit 7", result.stdout)
        self.assertIn(f"-C {bridge} pull --ff-only", log_text)
        self.assertFalse(created)

    def _two_pulled_bridges(self, base: Path) -> tuple[Path, Path, Path, Path]:
        alpha, beta, codex = base / "alpha", base / "beta", base / "codex"
        codex.mkdir()
        for bridge, skill in ((alpha, "xss"), (beta, "other")):
            self.write_skill(bridge / "skills", skill)
            (bridge / ".git").mkdir()
        config = base / "config.yaml"
        config.write_text(
            f"""bridges:
  - name: alpha
    path: {alpha}
    skills_path: skills
  - name: beta
    path: {beta}
    skills_path: skills

ai_skill_paths:
  codex: {codex}

sync:
  pull_before_sync: true
  clone_if_missing: false
  default_destinations:
    - codex
""",
            encoding="utf-8",
        )
        return config, alpha, beta, codex

    def test_focused_skill_sync_pulls_only_repos_providing_the_skill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            log = base / "git.log"
            config, alpha, beta, codex = self._two_pulled_bridges(base)
            env = {"PATH": f"{fake_git}:{os.environ['PATH']}", "AISKILLSYNC_FAKE_GIT_LOG": str(log)}

            result = self.run_cli("--config", str(config), "sync", "all", "--skill", "xss", env=env)
            log_text = log.read_text(encoding="utf-8") if log.exists() else ""
            linked = (codex / "xss").is_symlink()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"-C {alpha} pull --ff-only", log_text)
        self.assertNotIn(f"-C {beta} pull", log_text)
        self.assertIn("SKIP repo beta: not pulled; it provides none of the selected skills", result.stdout)
        self.assertTrue(linked)

    def test_focused_skill_sync_pulls_every_repo_when_skill_is_not_local(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config, alpha, beta, _codex = self._two_pulled_bridges(Path(tmp))

            result = self.run_cli("--config", str(config), "sync", "all", "--skill", "upstream-only", "--dry-run")

        self.assertIn(f"PLAN repo alpha: git -C {alpha} pull --ff-only", result.stdout)
        self.assertIn(f"PLAN repo beta: git -C {beta} pull --ff-only", result.stdout)

    def test_sync_no_pull_skips_every_pull_for_the_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            log = base / "git.log"
            config, _alpha, _beta, codex = self._two_pulled_bridges(base)
            env = {"PATH": f"{fake_git}:{os.environ['PATH']}", "AISKILLSYNC_FAKE_GIT_LOG": str(log)}

            result = self.run_cli("--config", str(config), "sync", "all", "--no-pull", env=env)
            log_text = log.read_text(encoding="utf-8") if log.exists() else ""
            linked = sorted(path.name for path in codex.iterdir())

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("pull", log_text)
        self.assertEqual(linked, ["other", "xss"])

    def test_sync_pull_before_sync_blocks_existing_non_git_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_git = self.write_fake_git(base)
            log = base / "git.log"
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "non-git")
            config = base / "config.yaml"
            config.write_text(
                f"""bridges:
  - name: local
    path: {bridge}
    skills_path: skills
    enabled: true

ai_skill_paths:
  codex: {codex}

sync:
  mode: symlink
  pull_before_sync: true
  clone_if_missing: false
  default_destinations:
    - codex
""",
                encoding="utf-8",
            )

            result = self.run_cli(
                "--config",
                str(config),
                "sync",
                "all",
                "--apply",
                env={
                    "PATH": f"{fake_git}:{os.environ['PATH']}",
                    "AISKILLSYNC_FAKE_GIT_LOG": str(log),
                },
            )
            created = (codex / "non-git").exists()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("ERROR repo local: pull_before_sync requires a git repo", result.stdout)
        self.assertFalse(log.exists())
        self.assertFalse(created)

    def test_sync_destination_root_ancestor_conflict_blocks_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            good = base / "good"
            blocker = base / "blocker"
            blocker.write_text("not a directory", encoding="utf-8")
            self.write_skill(bridge / "skills", "ancestor-conflict")
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("local", bridge)],
                {"bad": blocker / "child", "good": good},
                default_destinations=("bad", "good"),
            )

            result = self.run_cli("--config", str(config), "sync", "all", "--apply")
            good_created = (good / "ancestor-conflict").exists()
            blocker_is_file = blocker.is_file()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("ERROR destination bad: root path has non-directory ancestor", result.stdout)
        self.assertIn(str(blocker), result.stdout)
        self.assertIn("Apply blocked", result.stdout)
        self.assertFalse(good_created)
        self.assertTrue(blocker_is_file)

    def test_sync_unsupported_mode_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bridge = base / "bridge"
            codex = base / "codex"
            codex.mkdir()
            self.write_skill(bridge / "skills", "skill")
            config = base / "config.yaml"
            self.write_phase3_config(
                config,
                [("local", bridge)],
                {"codex": codex},
                mode="copy",
            )

            result = self.run_cli("--config", str(config), "sync", "all")

        self.assertEqual(result.returncode, 2)
        self.assertIn("unsupported sync.mode", result.stderr)


if __name__ == "__main__":
    unittest.main()
