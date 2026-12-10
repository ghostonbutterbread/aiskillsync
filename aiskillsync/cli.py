"""Command line interface for aiskillsync."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlparse

from . import __version__
from .agents import apply_agent_sync_plan, build_agent_sync_plan, resolve_agent_sync_request
from .config import (
    BridgeConfig,
    Config,
    ConfigError,
    DEFAULT_CONFIG_TEXT,
    DEFAULT_REPO_DIR,
    ProfileSetConfig,
    _format_scalar,
    _split_key_value,
    _strip_inline_comment,
    atomic_write_text,
    config_from_mapping,
    default_config_path,
    ensure_default_config,
    expand_path,
    load_config,
    parse_simple_yaml,
)
from .discovery import (
    BridgeDiscovery,
    build_doctor_report,
    classify_destination,
    destination_summary,
    discover_bridges,
    enabled_skills,
)
from .lanes import effective_config, load_active_lanes, resolve_switch, save_active_lane
from .windows_mount import is_windows_destination
from .sync import (
    ADOPTION_RECEIPT_NAME,
    SyncAction,
    SyncPlan,
    add_profile_manifest_prunes,
    apply_prune_actions,
    apply_sync_plan,
    build_sync_plan,
    git_checkout_state,
    make_backup_root,
    materialize_repositories_for_sync,
    missing_include_error,
    remove_pruned_profile_manifest_records,
    select_bridge_configs,
    update_profile_projection_manifest,
)


DESTINATION_GROUPS = ("main", "codex", "claude", "ghost", "openclaw", "opencode", "all")
ROOT_CONTEXT_DESTINATIONS = {"codex": "CODEX.md", "claude": "CLAUDE.md", "opencode": "AGENTS.md"}
MANAGED_START = "<!-- AIPOLICIES_MANAGED_START -->"
MANAGED_END = "<!-- AIPOLICIES_MANAGED_END -->"


@dataclass(frozen=True)
class SyncRequest:
    config: Config
    repo_selectors: tuple[str, ...]
    destinations: tuple[str, ...]
    notices: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    category_filters: dict[str, tuple[str, ...]] = field(default_factory=dict)
    exclude_category_filters: dict[str, tuple[str, ...]] = field(default_factory=dict)
    include_skill_filters: dict[str, tuple[str, ...]] = field(default_factory=dict)
    profile_name: str | None = None


@dataclass(frozen=True)
class SyncRepoPreflight:
    notices: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    skip_clone_bridges: tuple[str, ...] = ()
    skip_pull_bridges: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConfigTextBlock:
    start: int
    end: int


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aiskillsync",
        description="Sync AI skill repos into provider skill paths.",
    )
    parser.add_argument("--version", action="version", version=f"aiskillsync {__version__}")
    parser.add_argument(
        "--config",
        type=Path,
        help=f"config file path (default: {default_config_path()})",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="create a default config")
    init_parser.add_argument("--dry-run", action="store_true", help="print the config without writing")
    init_parser.add_argument("--force", action="store_true", help="overwrite an existing config")
    init_parser.set_defaults(func=cmd_init)

    config_parser = subparsers.add_parser("config", help="show loaded config")
    config_parser.add_argument(
        "--default",
        "--show-default",
        dest="show_default",
        action="store_true",
        help="print the default config template without loading a config file",
    )
    config_parser.set_defaults(func=cmd_config)

    list_parser = subparsers.add_parser("list", help="show repos and discovered skills")
    list_parser.set_defaults(func=cmd_list)

    doctor_parser = subparsers.add_parser("doctor", help="validate config and filesystem state")
    doctor_parser.set_defaults(func=cmd_doctor)

    sync_parser = subparsers.add_parser(
        "sync",
        help="apply or preview skill symlinks",
        description=(
            "Apply or preview skill symlinks. Preferred syntax is destination-first: "
            "sync main, sync codex --repo bounty-harness, sync openclaw --repo <url>. "
            "Legacy repo-first selector syntax remains supported with --dest."
        ),
    )
    sync_parser.add_argument(
        "terms",
        nargs="*",
        help=(
            "destination groups (main, codex, claude, ghost/openclaw, all) "
            "or legacy repo selectors"
        ),
    )
    sync_parser.add_argument(
        "--dest",
        action="append",
        default=[],
        help="legacy destination name to sync; repeat for multiple destinations",
    )
    sync_parser.add_argument(
        "--repo",
        action="append",
        default=[],
        help=(
            "configured repo name or repo URL to sync; repeat for multiple repos. "
            "Unconfigured URLs are cloned under repo_dir when applying."
        ),
    )
    sync_parser.add_argument(
        "--profile",
        help="named profile_sets entry to sync",
    )
    sync_parser.add_argument(
        "--skill",
        action="append",
        default=[],
        help="only sync/adopt this skill name; repeat for multiple skills",
    )
    sync_parser.add_argument(
        "--exclude-skill",
        action="append",
        default=[],
        help="skip this skill name during sync/adoption; repeat for multiple skills",
    )
    sync_parser.add_argument(
        "--denylist",
        action="append",
        type=Path,
        default=[],
        help="file of skill names to skip during sync/adoption; comments and blank lines ignored",
    )
    sync_parser.add_argument(
        "--adopt",
        action="store_true",
        help=(
            "opt-in migration mode: back up existing same-name destination entries "
            "and replace them with symlinks to the selected repo skills"
        ),
    )
    sync_parser.add_argument(
        "--overwrite",
        "--overwrite-local-copies",
        dest="overwrite_local_copies",
        action="store_true",
        help=(
            "alias for --adopt: back up existing destination copies/conflicts "
            "and replace them with symlinks to the selected repo skills; when "
            "pull_before_sync is enabled, also force-refresh selected git repos "
            "from their remote before syncing"
        ),
    )
    sync_parser.add_argument(
        "--no-pull",
        action="store_true",
        help=(
            "do not pull or force-refresh existing repo checkouts this run, even when "
            "pull_before_sync is enabled; missing repos may still be cloned. Without it, "
            "a --skill run pulls only the repos that provide the selected skills"
        ),
    )
    sync_parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help=(
            "increase sync output detail; -v shows skipped/no-op destination actions, "
            "-vv also shows file diffs for comparable skill directories"
        ),
    )
    mode_group = sync_parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="preview changes without cloning, pulling, or mutating destination paths",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="apply sync changes (accepted for compatibility; sync applies by default)",
    )
    sync_parser.set_defaults(func=cmd_sync)

    switch_parser = subparsers.add_parser(
        "switch",
        help="activate a configured stable/beta lane and reconcile its skill links",
    )
    switch_parser.add_argument("terms", nargs="+", help="<lane> or <group> <lane>")
    switch_parser.add_argument(
        "--dest", action="append", default=[], help="destination name to switch; repeat for multiple destinations"
    )
    switch_parser.add_argument("--dry-run", action="store_true", help="preview the lane switch without changes")
    switch_parser.add_argument(
        "--no-pull", action="store_true", help="do not pull existing repo checkouts this run"
    )
    switch_parser.add_argument("-v", "--verbose", action="count", default=0, help="increase sync output detail")
    switch_parser.set_defaults(func=cmd_switch)

    root_parser = subparsers.add_parser(
        "root-context",
        help="sync managed Codex/Claude root-context templates",
        description=(
            "Sync managed root-context blocks from a bridge's root-context/ "
            "directory into provider root files such as ~/.codex/CODEX.md and "
            "~/.claude/CLAUDE.md."
        ),
    )
    root_parser.add_argument(
        "destinations",
        nargs="*",
        help="destination group or names: main, codex, claude, or all (default: main)",
    )
    root_parser.add_argument(
        "--repo",
        action="append",
        default=[],
        help="configured repo name or URL to read root-context templates from",
    )
    root_parser.add_argument("--dry-run", action="store_true", help="preview changes without writing")
    root_parser.set_defaults(func=cmd_root_context)

    agents_parser = subparsers.add_parser("agents", help="sync explicitly configured agent .md files (not skills)")
    agents_parser.add_argument("--repo", action="append", default=[], help="configured source bridge; repeat to select several")
    agents_parser.add_argument("--dest", action="append", default=[], help="explicit ai_agent_paths destination; repeat to select several")
    agents_parser.add_argument("--dry-run", action="store_true", help="preview without any filesystem changes")
    agents_parser.add_argument("--profile", help="profile_sets entry whose sources and agent destinations may be synced")
    agents_parser.add_argument("--agent", action="append", default=[], help="only sync this frontmatter name; repeat to select several")
    agents_parser.add_argument("--adopt", action="store_true", help="back up same-name destination conflicts before replacing them")
    agents_parser.add_argument("--former-agent-source", action="append", default=[], metavar="BRIDGE=ABSOLUTE_DIR",
                               help="migrate matching reviewed native projections from this former source directory; repeat per bridge")
    agents_parser.set_defaults(func=cmd_agents)

    repo_parser = subparsers.add_parser("repo", help="manage configured repos")
    repo_subparsers = repo_parser.add_subparsers(dest="repo_command", required=True)

    repo_add_parser = repo_subparsers.add_parser("add", help="add a repo to config")
    repo_add_parser.add_argument("repo", metavar="repo-or-path", help="repo URL or local path to add")
    repo_add_parser.add_argument(
        "location",
        nargs="?",
        type=Path,
        help="local checkout path for URL repos (default: repo_dir/<name>)",
    )
    repo_add_parser.add_argument("--name", help="configured repo name (default: repo slug or path basename)")
    repo_add_parser.add_argument(
        "--path",
        dest="path",
        type=Path,
        help=argparse.SUPPRESS,
    )
    repo_add_parser.add_argument(
        "--skills-path",
        default="skills",
        help="skills directory inside the repo (default: skills)",
    )
    repo_add_parser.add_argument("--branch", help="branch to clone when missing")
    repo_add_parser.add_argument(
        "--disabled",
        action="store_true",
        help="add the repo disabled",
    )
    repo_add_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preview the config change without writing",
    )
    repo_add_parser.set_defaults(func=cmd_repo_add)

    external_parser = subparsers.add_parser(
        "external", help="manage externally maintained skill sources"
    )
    external_subparsers = external_parser.add_subparsers(dest="external_command", required=True)
    external_add_parser = external_subparsers.add_parser(
        "add", help="add an external skill source to config"
    )
    external_add_parser.add_argument("repo", metavar="repo-url", help="external Git repository URL")
    external_add_parser.add_argument(
        "location",
        nargs="?",
        type=Path,
        help="local checkout path (default: config_dir/external/plugins/<name>)",
    )
    external_add_parser.add_argument("--name", help="configured source name (default: repo slug)")
    external_add_parser.add_argument("--path", type=Path, help=argparse.SUPPRESS)
    external_add_parser.add_argument(
        "--skills-path", default="skills", help="skills directory inside the external repository"
    )
    external_add_parser.add_argument(
        "--skill",
        action="append",
        default=[],
        help="only assign this discovered skill to the selected profiles; repeat for multiple skills",
    )
    external_add_parser.add_argument("--branch", help="branch to clone when missing")
    external_add_parser.add_argument(
        "--profile",
        action="append",
        required=True,
        help="profile_sets entry to receive this source; repeat or use 'all'",
    )
    external_add_parser.add_argument("--disabled", action="store_true", help="add the source disabled")
    external_add_parser.add_argument("--dry-run", action="store_true", help="preview the config change without writing")
    external_add_parser.set_defaults(func=cmd_repo_add, source_kind="external")

    repo_remove_parser = repo_subparsers.add_parser("remove", help="remove a repo from config")
    repo_remove_parser.add_argument("repo", help="repo name, index, or URL to remove")
    repo_remove_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preview the config change without writing",
    )
    repo_remove_parser.set_defaults(func=cmd_repo_remove)

    add_parser = subparsers.add_parser("add", help="add a repo to config")
    add_parser.add_argument("repo", metavar="repo-or-path", help="repo URL or local path to add")
    add_parser.add_argument(
        "location",
        nargs="?",
        type=Path,
        help="local checkout path for URL repos (default: repo_dir/<name>)",
    )
    add_parser.add_argument("--name", help="configured repo name (default: repo slug or path basename)")
    add_parser.add_argument("--path", type=Path, help=argparse.SUPPRESS)
    add_parser.add_argument(
        "--skills-path",
        default="skills",
        help="skills directory inside the repo (default: skills)",
    )
    add_parser.add_argument("--branch", help="branch to clone when missing")
    add_parser.add_argument("--disabled", action="store_true", help="add the repo disabled")
    add_parser.add_argument("--dry-run", action="store_true", help="preview the config change without writing")
    add_parser.set_defaults(func=cmd_repo_add)

    remove_parser = subparsers.add_parser("remove", help="remove a repo from config")
    remove_parser.add_argument("repo", help="repo name, index, or URL to remove")
    remove_parser.add_argument("--dry-run", action="store_true", help="preview the config change without writing")
    remove_parser.set_defaults(func=cmd_repo_remove)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args, sys.stdout, sys.stderr)
    except ConfigError as exc:
        print(f"aiskillsync: {exc}", file=sys.stderr)
        return 2


def cmd_init(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    config_path = expand_path(args.config) if args.config else default_config_path()
    if args.dry_run:
        print(f"Would write config to {config_path}", file=stdout)
        print(DEFAULT_CONFIG_TEXT.rstrip(), file=stdout)
        return 0

    if config_path.exists() and not args.force:
        print(
            f"config already exists: {config_path}; pass --force to overwrite",
            file=stderr,
        )
        return 1

    atomic_write_text(config_path, DEFAULT_CONFIG_TEXT)
    print(f"Wrote config: {config_path}", file=stdout)
    return 0


def cmd_config(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    if args.show_default:
        print(DEFAULT_CONFIG_TEXT.rstrip(), file=stdout)
        return 0

    config = _load_config(args)
    print(f"Config: {config.path}", file=stdout)
    print("", file=stdout)
    print(f"Repo directory: {config.repo_dir}", file=stdout)
    print("", file=stdout)
    print("Repos:", file=stdout)
    if config.bridges:
        for index, bridge in enumerate(config.bridges, start=1):
            state = "enabled" if bridge.enabled else "disabled"
            print(f"  {index}. {bridge.name} ({state})", file=stdout)
            print(f"     repo: {bridge.repo or '-'}", file=stdout)
            print(f"     path: {bridge.path}", file=stdout)
            print(f"     skills_path: {bridge.skills_path}", file=stdout)
            print(f"     skills_dir: {bridge.skills_dir}", file=stdout)
            if bridge.agents_path is not None:
                print(f"     agents_path: {bridge.agents_path}", file=stdout)
            print(f"     branch: {bridge.branch or '-'}", file=stdout)
    else:
        print("  none", file=stdout)

    print("", file=stdout)
    print("AI skill paths:", file=stdout)
    if config.ai_skill_paths:
        for key, path in sorted(config.ai_skill_paths.items()):
            print(f"  {key}: {path}", file=stdout)
    else:
        print("  none", file=stdout)

    print("", file=stdout)
    print("AI agent paths:", file=stdout)
    for key, path in sorted(config.ai_agent_paths.items()):
        print(f"  {key}: {path}", file=stdout)
    print("", file=stdout)
    print("Sync:", file=stdout)
    print(f"  mode: {config.sync.mode}", file=stdout)
    print(f"  pull_before_sync: {str(config.sync.pull_before_sync).lower()}", file=stdout)
    print(f"  clone_if_missing: {str(config.sync.clone_if_missing).lower()}", file=stdout)
    print(
        "  default_destinations: "
        + (", ".join(config.sync.default_destinations) if config.sync.default_destinations else "-"),
        file=stdout,
    )
    print(
        "  migration_denylist: "
        + (", ".join(config.sync.migration_denylist) if config.sync.migration_denylist else "-"),
        file=stdout,
    )
    return 0


def cmd_list(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    config = _load_config(args)
    discoveries = discover_bridges(config)
    skills = enabled_skills(discoveries)
    summary = destination_summary(config.ai_skill_paths, skills)

    print("Repos:", file=stdout)
    if not discoveries:
        print("  none", file=stdout)
    for index, discovery in enumerate(discoveries, start=1):
        bridge = discovery.bridge
        state = "enabled" if bridge.enabled else "disabled"
        exists = "found" if discovery.exists else "missing"
        print(
            f"  {index}. {bridge.name} [{state}, {exists}] "
            f"{len(discovery.skills)} skills",
            file=stdout,
        )
        print(f"     path: {bridge.path}", file=stdout)
        print(f"     repo: {bridge.repo or '-'}", file=stdout)
        print(f"     branch: {bridge.branch or '-'}", file=stdout)
        print(f"     skills_dir: {discovery.skills_dir}", file=stdout)
        if discovery.skills:
            for skill in discovery.skills:
                print(f"     - {skill.name}", file=stdout)
        if discovery.missing_skill_md:
            print(
                f"     missing SKILL.md dirs: {len(discovery.missing_skill_md)}",
                file=stdout,
            )

    print("", file=stdout)
    print("Destination status summary:", file=stdout)
    if not config.ai_skill_paths:
        print("  none", file=stdout)
    for dest_name, counts in sorted(summary.items()):
        rendered = ", ".join(f"{key}={counts[key]}" for key in sorted(counts))
        print(f"  {dest_name}: {rendered or 'no enabled skills'}", file=stdout)
    return 0


def cmd_doctor(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    config_path = expand_path(args.config) if args.config else ensure_default_config()
    if not config_path.exists():
        print(f"FAIL config exists: {config_path}", file=stdout)
        return 1
    print(f"OK config exists: {config_path}", file=stdout)

    try:
        text = config_path.read_text(encoding="utf-8")
        raw = parse_simple_yaml(text)
        configured = config_from_mapping(raw, config_path)
        config = effective_config(configured)
    except (OSError, ConfigError) as exc:
        print(f"FAIL config parses: {exc}", file=stdout)
        return 1
    print("OK config parses", file=stdout)

    report = build_doctor_report(config)
    _print_bridge_name_checks(report.duplicate_bridge_names, stdout)
    _print_destination_checks(config, report.missing_default_destinations, stdout)
    _print_bridge_checks(report.bridge_discoveries, stdout)
    _print_bridge_git_state(report.bridge_discoveries, stdout)
    _print_skill_conflicts(report.duplicate_skill_names, stdout)
    if config.profile_sets:
        for error in report.profile_selector_errors:
            print(f"FAIL {error}", file=stdout)
        if not report.profile_selector_errors:
            print("OK profile_sets selectors match discovered categories and skills", file=stdout)
    _print_destination_classification(config, report.bridge_discoveries, stdout)
    return 1 if report.has_errors else 0


def cmd_repo_add(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    config = _load_config(args)
    source_kind = getattr(args, "source_kind", "managed")
    selected_skill_names = tuple(dict.fromkeys(getattr(args, "skill", ())))
    profile_names, profile_errors = _external_add_profiles(
        config, source_kind, getattr(args, "profile", ())
    )
    if profile_errors:
        for error in profile_errors:
            print(f"aiskillsync: {error}", file=stderr)
        return 2
    location = getattr(args, "location", None)
    path_alias = args.path
    if location is not None and path_alias is not None:
        print("aiskillsync: use either positional location or --path, not both", file=stderr)
        return 2

    source_is_local_path = _looks_like_local_path(args.repo)
    if source_is_local_path and (location is not None or path_alias is not None):
        print("aiskillsync: local path repos use the first argument as their path", file=stderr)
        return 2

    source_path = expand_path(args.repo) if source_is_local_path else None
    name = args.name or (
        _repo_name_from_path(source_path) if source_path is not None else _repo_slug(args.repo)
    )
    if not _valid_repo_name(name):
        print(f"aiskillsync: invalid repo name: {name!r}", file=stderr)
        return 2
    if not args.skills_path:
        print("aiskillsync: --skills-path must be non-empty", file=stderr)
        return 2

    location_path = path_alias if path_alias is not None else location
    config_text = _read_config_text(config.path)
    path_literal = _repo_add_path_literal(
        config.path, config_text, args.repo, source_path, location_path, name, source_kind
    )
    path = source_path or expand_path(path_literal)
    new_repo = BridgeConfig(
        name=name,
        repo=None if source_path is not None else args.repo,
        path=path,
        skills_path=args.skills_path,
        branch=args.branch,
        enabled=not args.disabled,
        kind=source_kind,
    )

    errors = _repo_add_conflicts(config, new_repo)
    if errors:
        for error in errors:
            print(f"aiskillsync: {error}", file=stderr)
        return 1

    state = "enabled" if new_repo.enabled else "disabled"
    label = "external source" if new_repo.kind == "external" else "repo"
    if args.dry_run:
        print(
            f"Would add {label} {new_repo.name} ({state}): "
            f"{_repo_source_label(new_repo)} -> {new_repo.path}",
            file=stdout,
        )
        return 0

    _write_config_bridge_add(
        config.path, config_text, new_repo, path_literal, profile_names, selected_skill_names
    )
    print(f"Added {label} {new_repo.name} ({state}): {_repo_source_label(new_repo)}", file=stdout)
    print(f"Local path: {new_repo.path}", file=stdout)
    if profile_names:
        print(f"Profiles: {', '.join(profile_names)}", file=stdout)
    print("No repo directory was cloned or modified", file=stdout)
    return 0


def cmd_repo_remove(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    config = _load_config(args)
    repo, index, errors = _select_configured_repo_with_index(config, args.repo)
    if errors:
        for error in errors:
            print(f"aiskillsync: {error}", file=stderr)
        return 1

    if args.dry_run:
        print(f"Would remove repo {repo.name} from config", file=stdout)
        print(f"Local path would be left untouched: {repo.path}", file=stdout)
        return 0

    _write_config_bridge_remove(config.path, _read_config_text(config.path), index)
    print(f"Removed repo {repo.name} from config", file=stdout)
    print(f"Left local path untouched: {repo.path}", file=stdout)
    return 0


def _project_bbh_launcher(configured: Config, bridge: BridgeConfig) -> Path | None:
    """Atomically point the optional shared bbh command at a selected checkout."""
    destination = configured.bbh_launcher_path
    if destination is None:
        return None
    source = bridge.path / "scripts" / "bbh"
    if not source.is_file() or not os.access(source, os.X_OK):
        raise ConfigError(f"selected BBH launcher is missing or not executable: {source}")
    if destination.exists() and not destination.is_symlink():
        raise ConfigError(f"refusing to replace unmanaged bbh launcher: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mktemp(prefix=f".{destination.name}.", dir=destination.parent))
    try:
        temporary.symlink_to(source)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return source


def cmd_switch(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    """Select one configured lane, sync it, then persist selection on success."""
    configured = _load_config(args)
    group, lane = resolve_switch(configured, tuple(args.terms))
    active_before = load_active_lanes(configured)
    group_config = next(item for item in configured.lanes if item.name == group)
    old_bridge_name = group_config.variants[active_before[group]]
    new_bridge_name = group_config.variants[lane]
    old_bridge = next(item for item in configured.bridges if item.name == old_bridge_name)
    new_config = effective_config(configured, {group: lane})
    new_bridge = next(item for item in new_config.bridges if item.name == new_bridge_name)
    destinations = tuple(args.dest) or configured.sync.default_destinations
    switch_profiles = None
    if configured.profile_sets:
        lane_sources = {old_bridge_name, new_bridge_name}
        switch_profiles = tuple(profile for profile in configured.profile_sets
                                if lane_sources.intersection(source.bridge for source in profile.sources)
                                and any(name in configured.ai_skill_paths for name in profile.destinations))
        switch_destinations = tuple(dict.fromkeys(name for profile in switch_profiles
                                                  for name in profile.destinations
                                                  if name in configured.ai_skill_paths))
        if args.dest and set(args.dest) != set(switch_destinations):
            raise ConfigError("switch --dest must include exactly the affected profile destinations")
        destinations = switch_destinations
    else:
        switch_destinations = destinations
    for name in switch_destinations:
        root = configured.ai_skill_paths.get(name)
        if root is not None and (name in configured.sync.copy_destinations or is_windows_destination(root)):
            raise ConfigError(f"lane switch is unsupported for copy destination {name}; use separate destinations or manually move the copy and its record")
    _ensure_switch_collisions_safe(old_bridge.skills_dir, new_bridge.skills_dir, destinations, configured)
    stale = _lane_stale_links(old_bridge.skills_dir, new_bridge.skills_dir, destinations, configured)
    sync_args = argparse.Namespace(
        config=args.config,
        terms=("all",),
        repo=[],
        dest=args.dest,
        skill=[],
        exclude_skill=[],
        denylist=[],
        adopt=True,
        overwrite_local_copies=False,
        dry_run=args.dry_run,
        apply=False,
        no_pull=args.no_pull,
        verbose=args.verbose,
        lane_overrides={group: lane},
        # Links into the outgoing lane are ours: repoint them, do not back them up.
        managed_link_roots=(old_bridge.skills_dir,),
        skills_only=True,
        switch_profiles=tuple(profile.name for profile in switch_profiles) if switch_profiles is not None else None,
    )
    print(f"Switching {group} to lane {lane}", file=stdout)
    if stale:
        print("Stale lane symlinks:", file=stdout)
        for path in stale:
            print(f"  PRUNE {path}", file=stdout)
    result = 0 if switch_profiles == () else cmd_sync(sync_args, stdout, stderr)
    if result == 0 and not args.dry_run:
        try:
            if group == configured.bbh_launcher_lane_group:
                _project_bbh_launcher(configured, new_bridge)
            save_active_lane(configured, group, lane)
        except (ConfigError, OSError) as exc:
            print(f"aiskillsync: could not persist active lane; restoring prior skill links: {exc}", file=stderr)
            rollback_args = argparse.Namespace(**vars(sync_args))
            rollback_args.lane_overrides = {}
            rollback_args.managed_link_roots = (new_bridge.skills_dir,)
            rollback_result = 0 if switch_profiles == () else cmd_sync(rollback_args, stdout, stderr)
            if group == configured.bbh_launcher_lane_group:
                try:
                    _project_bbh_launcher(configured, old_bridge)
                except (ConfigError, OSError) as rollback_exc:
                    print(f"aiskillsync: launcher rollback failed: {rollback_exc}", file=stderr)
                    rollback_result = 1
            if rollback_result != 0:
                print("aiskillsync: rollback failed; inspect destination links before retrying", file=stderr)
            return 1
        for path in stale:
            # Profile manifest pruning may already have removed the same link.
            if not path.exists() and not path.is_symlink():
                continue
            if not path.is_symlink() or not path.resolve(strict=False).is_relative_to(old_bridge.skills_dir.resolve(strict=False)):
                print(f"aiskillsync: stale lane entry changed; preserve and inspect: {path}", file=stderr)
                return 1
            path.unlink()
        if stale:
            print("Removed stale lane symlinks:", file=stdout)
            for path in stale:
                print(f"  {path}", file=stdout)
        print(f"Active lane saved: {group}={lane}", file=stdout)
        print(f"Active runtime context saved: {configured.path.parent / 'active-stack.json'}", file=stdout)
    return result


def _ensure_switch_collisions_safe(
    old_root: Path, new_root: Path, destinations: tuple[str, ...], configured: Config
) -> None:
    """Reject a switch before it could replace an unmanaged destination entry."""
    old_root = old_root.resolve(strict=False)
    new_root = new_root.resolve(strict=False)
    if not new_root.is_dir():
        return
    for destination in destinations:
        root = configured.ai_skill_paths.get(destination)
        if root is None or not root.is_dir():
            continue
        for skill in new_root.iterdir():
            if not skill.is_dir() or not (skill / "SKILL.md").is_file():
                continue
            entry = root / skill.name
            if not (entry.exists() or entry.is_symlink()):
                continue
            if not entry.is_symlink():
                raise ConfigError(
                    f"switch would replace unmanaged destination entry: {destination}:{skill.name}"
                )
            target = entry.resolve(strict=False)
            if not (target.is_relative_to(old_root) or target.is_relative_to(new_root)):
                raise ConfigError(
                    f"switch would replace unmanaged destination symlink: {destination}:{skill.name}"
                )


def _lane_stale_links(
    old_root: Path, new_root: Path, destinations: tuple[str, ...], configured: Config
) -> tuple[Path, ...]:
    """Identify only links owned by the prior lane that vanished from the next lane."""
    if old_root == new_root:
        return ()
    old_root = old_root.resolve(strict=False)
    new_names = {
        item.name
        for item in new_root.iterdir()
        if item.is_dir() and (item / "SKILL.md").is_file()
    } if new_root.is_dir() else set()
    stale: list[Path] = []
    for destination in destinations:
        root = configured.ai_skill_paths.get(destination)
        if root is None or not root.is_dir():
            continue
        for entry in root.iterdir():
            if not entry.is_symlink() or entry.name in new_names:
                continue
            target = entry.resolve(strict=False)
            if target.is_relative_to(old_root):
                stale.append(entry)
    return tuple(stale)


def cmd_sync(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    configured = _load_config(args)
    config = effective_config(configured, getattr(args, "lane_overrides", None))
    if getattr(args, "no_pull", False):
        config = replace(config, sync=replace(config.sync, pull_before_sync=False))
    if config.sync.mode != "symlink":
        print(
            f"aiskillsync: unsupported sync.mode {config.sync.mode!r}; only 'symlink' is supported",
            file=stderr,
        )
        return 2

    requests = _resolve_sync_requests(config, args)
    request = _combine_sync_requests(requests)
    dry_run = args.dry_run
    adopt = args.adopt or args.overwrite_local_copies
    denylist, denylist_errors = _sync_denylist(config, args)
    backup_root = make_backup_root() if adopt else None
    # `sync all` is the broad operation; focused skill invocations remain
    # focused and do not unexpectedly adopt unrelated agent files.
    sync_agents = (tuple(args.terms) == ("all",) and not args.repo and not args.dest
                   and not getattr(args, "profile", None) and not args.skill
                   and not args.exclude_skill and not args.denylist and not denylist
                   and not getattr(args, "skills_only", False))
    agent_profiles: tuple[str | None, ...] = ()
    if sync_agents and config.ai_agent_paths:
        if config.profile_sets:
            agent_profiles = tuple(
                profile.name for profile in config.profile_sets
                if any(name in config.ai_agent_paths for name in profile.destinations)
                and any(bridge.enabled and bridge.agents_path is not None
                        and bridge.name in {source.bridge for source in profile.sources}
                        for bridge in config.bridges)
            )
        elif any(bridge.enabled and bridge.agents_path is not None for bridge in config.bridges):
            agent_profiles = (None,)
    agent_sources = tuple(dict.fromkeys(
        bridge.name for profile_name in agent_profiles
        for bridge in resolve_agent_sync_request(
            configured, (), tuple(config.ai_agent_paths) if profile_name is None else (), profile_name,
            lane_overrides=getattr(args, "lane_overrides", None),
        )[1]
    ))
    if "all" not in request.repo_selectors:
        request = replace(request, repo_selectors=tuple(dict.fromkeys((*request.repo_selectors, *agent_sources))))
    pull_bridges = _focused_pull_bridges(request.config, request.repo_selectors, tuple(args.skill))
    repo_preflight = _sync_repo_preflight(
        request.config,
        request.repo_selectors,
        dry_run=dry_run,
        stdin=sys.stdin,
        stdout=stdout,
        pull_bridges=pull_bridges,
    )
    materialization = materialize_repositories_for_sync(
        request.config,
        request.repo_selectors,
        dry_run=dry_run,
        force_repo_refresh=args.overwrite_local_copies,
        skip_clone_bridges=frozenset(repo_preflight.skip_clone_bridges),
        skip_pull_bridges=frozenset(repo_preflight.skip_pull_bridges),
        pull_bridges=pull_bridges,
    )
    agent_only = bool(sync_agents and agent_profiles and (
        (config.profile_sets and not any(name in config.ai_skill_paths for profile in config.profile_sets
                                        for name in profile.destinations))
        or (not config.profile_sets and not config.ai_skill_paths)
    ))
    if agent_only:
        plan = SyncPlan(dry_run=dry_run, adopt=adopt, destinations=(), selected_discoveries=(),
                        notices=(*repo_preflight.notices, *materialization.notices),
                        errors=(*denylist_errors, *repo_preflight.errors, *materialization.errors),
                        backup_root=backup_root)
    else:
        plan = _build_sync_requests_plan(
            requests, args, dry_run=dry_run, adopt=adopt, denylist=denylist, backup_root=backup_root,
            preflight_notices=(*repo_preflight.notices, *materialization.notices),
            preflight_errors=(*denylist_errors, *repo_preflight.errors, *materialization.errors),
            skipped_missing_repos=materialization.skipped_missing_roots,
        )
    if (
        not dry_run
        and not adopt
        and plan.conflicts
        and not plan.errors
        and not plan.duplicate_skills
        and _interactive_prompt_available(sys.stdin, stdout)
        and _confirm_conflict_overwrite(plan.conflicts, sys.stdin, stdout)
    ):
        adopt = True
        backup_root = make_backup_root()
        plan = _build_sync_requests_plan(
            requests, args, dry_run=dry_run, adopt=True, denylist=denylist, backup_root=backup_root,
            preflight_notices=(*repo_preflight.notices, *materialization.notices,
                               "WARN destination conflicts accepted for overwrite; existing entries will be backed up first"),
            preflight_errors=(*denylist_errors, *repo_preflight.errors, *materialization.errors),
            skipped_missing_repos=materialization.skipped_missing_roots,
        )
    agent_adopt = args.adopt or args.overwrite_local_copies
    agent_plans = tuple(
        build_agent_sync_plan(
            configured, (), tuple(config.ai_agent_paths) if profile_name is None else (),
            dry_run=dry_run, adopt=agent_adopt, native_adopt=args.adopt,
            backup_root=backup_root if agent_adopt else None, profile_name=profile_name,
            lane_overrides=getattr(args, "lane_overrides", None),
        )
        for profile_name in agent_profiles
    )
    # A skill link may turn a currently nonexistent agent parent into a path
    # inside the skill source. Compare both the future entry and its current
    # resolved target, so already-projected links and aliased parents are safe.
    projected_skills = tuple(action for action in plan.actions
                             if action.action in {"link", "adopt", "repoint", "skip", "copy-create", "copy-refresh", "copy-migrate"})
    for agent_plan in agent_plans:
        for agent_action in agent_plan.actions:
            root = agent_action.path.parent.resolve(strict=False)
            for skill_action in projected_skills:
                path = skill_action.status.path
                future_entry = path.parent.resolve(strict=False) / path.name
                source = skill_action.skill.path.resolve(strict=False)
                if (root.is_relative_to(future_entry) or root.is_relative_to(path.resolve(strict=False))
                        or root.is_relative_to(source)):
                    print(f"ERROR agent destination {root} overlaps projected skill {path}", file=stderr)
                    _print_sync_summary(plan, "blocked", stdout)
                    return 1
    _print_sync_plan(plan, stdout, verbosity=args.verbose)
    for agent_plan in agent_plans:
        for notice in agent_plan.notices:
            print(notice, file=stdout)
        for error in agent_plan.errors:
            print(f"ERROR {error}", file=stdout)
        for action in agent_plan.actions:
            print(f"{action.action.upper()} agent {action.destination}:{action.agent.name} "
                  f"{action.path} -> {action.agent.path}", file=stdout)
    if any(agent_plan.has_blockers for agent_plan in agent_plans):
        print("Agent sync blocked by errors or conflicts; no destination changes made", file=stderr)
        _print_sync_summary(plan, "blocked", stdout)
        return 1

    if plan.has_blockers:
        copy_blocker = bool(plan.copies) or any(error.startswith(("copy ", "managed copy ")) for error in plan.errors)
        if plan.prunes and not dry_run and not copy_blocker:
            try:
                pruned = apply_prune_actions(plan)
                remove_pruned_profile_manifest_records(plan, config.path)
            except (OSError, ValueError) as exc:
                print(f"aiskillsync: prune failed: {exc}", file=stderr)
                _print_sync_summary(plan, "blocked", stdout)
                return 1
            if pruned:
                print("Removed stale symlinks:", file=stdout)
                for item in pruned:
                    print(f"  {item}", file=stdout)
        print(_colorize("Apply blocked by errors or conflicts", "red", stdout), file=stdout)
        _print_sync_summary(plan, "blocked", stdout)
        return 1
    if dry_run:
        print(_colorize("Dry run only; no filesystem changes were made", "blue", stdout), file=stdout)
        _print_sync_summary(plan, "dry-run", stdout)
        return 0

    try:
        result = apply_sync_plan(plan)
        update_profile_projection_manifest(plan, config.path)
    except (OSError, ValueError) as exc:
        print(f"aiskillsync: apply failed; earlier destination actions may have completed, inspect before retrying: {exc}", file=stderr)
        _print_sync_summary(plan, "blocked", stdout)
        return 1
    completed_agent_paths = []
    try:
        created_agents = []
        for agent_plan in agent_plans:
            if any(action.action in {"adopt", "refresh"} for action in agent_plan.actions):
                assert agent_plan.backup_root is not None
                print(f"Agent recovery index: {agent_plan.backup_root / 'agents'}", file=stdout, flush=True)
            created_agents.extend(apply_agent_sync_plan(agent_plan))
            completed_agent_paths.extend(str(action.path) for action in agent_plan.actions if action.action != "skip")
            if any(action.action in {"adopt", "refresh"} for action in agent_plan.actions):
                assert agent_plan.backup_root is not None
                print(f"Agent backups written to: {agent_plan.backup_root / 'agents'}", file=stdout)
    except (OSError, ValueError) as exc:
        print(f"aiskillsync: agent sync failed after skill apply; inspect and retry: {exc}", file=stderr)
        if completed_agent_paths:
            print("Earlier agent plans applied these paths; stop consumers and inspect before retrying: "
                  + ", ".join(completed_agent_paths), file=stderr)
        _print_sync_summary(plan, "blocked", stdout)
        return 1
    if agent_plans:
        native = any(action.content is not None for p in agent_plans for action in p.actions)
        message = (f"Applied {len(created_agents)} agent projection(s)" if native
                   else f"Created {len(created_agents)} agent symlink(s)")
        print(message if created_agents
              else ("No agent projections needed" if native else "No agent symlinks needed"), file=stdout)
    copy_names = {f"{action.destination}:{action.skill.name}" for action in plan.copies}
    linked = [item for item in result.created if item not in copy_names]
    copied = [item for item in result.created if item in copy_names]
    unlinked = [item for item in result.pruned if item not in copy_names]
    removed_copies = [item for item in result.pruned if item in copy_names]
    for label, items in (("Removed stale symlinks:", unlinked), ("Removed stale managed copies:", removed_copies),
                         ("Created symlinks:", linked), ("Applied managed copies:", copied)):
        if items:
            print(label, file=stdout)
            for item in items:
                print(f"  {item}", file=stdout)
    if linked and plan.backup_root is not None and plan.adoptions:
        print(f"Backups written to: {plan.backup_root}", file=stdout)
        print(f"Adoption receipt: {plan.backup_root / ADOPTION_RECEIPT_NAME}", file=stdout)
    if not result.created and not result.pruned:
        print("No symlinks needed" if not any(a.status.key == "managed-copy" for a in plan.actions)
              else "No managed copies needed", file=stdout)
    _print_sync_summary(plan, "applied", stdout)
    return 0


def cmd_agents(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    # Unlike historical commands, even a missing default config must not make a
    # preview write a template. Configure agent paths explicitly before use.
    config = load_config(args.config or default_config_path())
    selectors = tuple(args.repo)
    former_sources = {}
    for item in args.former_agent_source:
        name, separator, path = item.partition('=')
        if not separator or not name or not path or name in former_sources or not Path(path).is_absolute():
            raise ConfigError('--former-agent-source requires a unique BRIDGE=ABSOLUTE_DIR')
        former_sources[name] = Path(path)
    effective, bridges, _ = resolve_agent_sync_request(config, selectors, tuple(args.dest), args.profile)
    source_selectors = tuple(bridge.name for bridge in bridges)
    source_notices: tuple[str, ...] = ()
    source_errors: tuple[str, ...] = ()
    if not former_sources:
        preflight = _sync_repo_preflight(effective, source_selectors, dry_run=args.dry_run, stdin=sys.stdin, stdout=stdout)
        materialization = materialize_repositories_for_sync(
            effective, source_selectors, dry_run=args.dry_run,
            skip_clone_bridges=frozenset(preflight.skip_clone_bridges),
            skip_pull_bridges=frozenset(preflight.skip_pull_bridges),
            report_skill_changes=False,
        )
        source_notices = (*preflight.notices, *materialization.notices)
        source_errors = (*preflight.errors, *materialization.errors)
    else:
        source_notices = ('Migration does not clone or pull; fetch and fast-forward sources separately, then re-preview.',)
    plan = build_agent_sync_plan(
        config, selectors, tuple(args.dest), dry_run=args.dry_run, profile_name=args.profile,
        adopt=args.adopt, backup_root=make_backup_root() if args.adopt else None,
        include_agents=tuple(args.agent),
        former_agent_sources=former_sources,
    )
    plan = replace(plan, notices=(*source_notices, *plan.notices), errors=(*source_errors, *plan.errors))
    for notice in plan.notices:
        print(notice, file=stdout)
    for error in plan.errors:
        print(f"ERROR {error}", file=stdout)
    for action in plan.actions:
        print(f"{action.action.upper()} agent {action.destination}:{action.agent.name} {action.path} -> {action.agent.path}", file=stdout)
    if plan.has_blockers:
        print("Agent sync blocked by errors or conflicts", file=stderr)
        return 1
    if args.dry_run:
        print("Dry run only; no filesystem changes were made", file=stdout)
        return 0
    if any(action.action in {"adopt", "refresh"} for action in plan.actions):
        assert plan.backup_root is not None
        print(f"Agent recovery index: {plan.backup_root / 'agents'}", file=stdout, flush=True)
    try:
        created = apply_agent_sync_plan(plan)
    except (OSError, ValueError) as exc:
        print(f"aiskillsync: agent sync failed: {exc}", file=stderr)
        return 1
    native = any(action.content is not None for action in plan.actions)
    message = (f"Applied {len(created)} agent projection(s)" if native
               else f"Created {len(created)} agent symlink(s)")
    print(message if created
          else ("No agent projections needed" if native else "No agent symlinks needed"), file=stdout)
    if created and any(action.action in {"adopt", "refresh"} for action in plan.actions):
        assert plan.backup_root is not None
        print(f"Backups written to: {plan.backup_root / 'agents'}", file=stdout)
    return 0


def cmd_root_context(args: argparse.Namespace, stdout: TextIO, stderr: TextIO) -> int:
    config = _load_config(args)
    destinations, destination_errors = _resolve_root_context_destinations(
        tuple(args.destinations or ("main",))
    )
    if destination_errors:
        for error in destination_errors:
            print(f"aiskillsync: {error}", file=stderr)
        return 2

    bridges, bridge_errors = select_bridge_configs(config.bridges, tuple(args.repo or ("all",)))
    if bridge_errors:
        for error in bridge_errors:
            print(f"aiskillsync: {error}", file=stderr)
        return 1
    enabled_bridges = tuple(bridge for bridge in bridges if bridge.enabled)

    planned: list[tuple[str, BridgeConfig, Path, Path]] = []
    errors: list[str] = []
    for destination in destinations:
        if destination not in config.ai_skill_paths:
            errors.append(f"missing ai_skill_paths.{destination} in config")
            continue
        template_name = ROOT_CONTEXT_DESTINATIONS[destination]
        candidates = tuple(
            (bridge, bridge.path / "root-context" / template_name)
            for bridge in enabled_bridges
            if (bridge.path / "root-context" / template_name).is_file()
        )
        if not candidates:
            selector_hint = ", ".join(args.repo) if args.repo else "enabled bridges"
            errors.append(f"no root-context/{template_name} found in {selector_hint}")
            continue
        if len(candidates) > 1:
            names = ", ".join(bridge.name for bridge, _ in candidates)
            errors.append(
                f"multiple root-context/{template_name} templates found ({names}); use --repo"
            )
            continue
        bridge, template = candidates[0]
        target = config.ai_skill_paths[destination].parent / template_name
        planned.append((destination, bridge, template, target))

    if errors:
        for error in errors:
            print(f"aiskillsync: {error}", file=stderr)
        return 1

    if args.dry_run:
        for destination, bridge, template, target in planned:
            print(
                f"PLAN root-context {destination}: {template} -> {target} "
                f"(repo {bridge.name})",
                file=stdout,
            )
        print("Dry run only; no root-context files were changed", file=stdout)
        return 0

    written: list[Path] = []
    for destination, bridge, template, target in planned:
        try:
            rendered = _render_root_context_target(template, target)
            atomic_write_text(target, rendered)
        except OSError as exc:
            print(f"aiskillsync: could not sync {destination} root-context: {exc}", file=stderr)
            return 1
        written.append(target)
        print(
            f"SYNC root-context {destination}: {template} -> {target} (repo {bridge.name})",
            file=stdout,
        )
    print(f"Updated {len(written)} root-context file(s)", file=stdout)
    return 0


def _load_config(args: argparse.Namespace) -> Config:
    return load_config(args.config)


def _resolve_root_context_destinations(
    terms: tuple[str, ...]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    selected: list[str] = []
    errors: list[str] = []
    for term in terms:
        if term == "main":
            selected.extend(("codex", "claude"))
        elif term == "all":
            selected.extend(ROOT_CONTEXT_DESTINATIONS)
        elif term in ROOT_CONTEXT_DESTINATIONS:
            selected.append(term)
        else:
            errors.append(f"unknown root-context destination: {term}")
    return tuple(dict.fromkeys(selected)), tuple(errors)


def _render_root_context_target(template: Path, target: Path) -> str:
    template_text = template.read_text(encoding="utf-8").strip() + "\n"
    if MANAGED_START not in template_text or MANAGED_END not in template_text:
        raise OSError(f"template missing managed markers: {template}")
    if not target.exists():
        return template_text
    existing = target.read_text(encoding="utf-8")
    start = existing.find(MANAGED_START)
    end = existing.find(MANAGED_END)
    if start == -1 or end == -1 or end < start:
        separator = "\n\n" if existing and not existing.endswith("\n\n") else ""
        return f"{existing}{separator}{template_text}"
    end += len(MANAGED_END)
    if end < len(existing) and existing[end : end + 1] == "\n":
        end += 1
    return f"{existing[:start]}{template_text}{existing[end:]}"


def _sync_denylist(
    config: Config, args: argparse.Namespace
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    names: list[str] = [*args.exclude_skill]
    if args.adopt or args.overwrite_local_copies:
        names.extend(config.sync.migration_denylist)
    errors: list[str] = []
    for path in args.denylist:
        try:
            names.extend(_read_skill_denylist(path))
        except OSError as exc:
            errors.append(f"could not read denylist {path}: {exc}")
    return tuple(dict.fromkeys(names)), tuple(errors)


def _read_skill_denylist(path: Path) -> tuple[str, ...]:
    names: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name = stripped.split("#", 1)[0].strip()
        if name:
            names.append(name)
    return tuple(names)


def _resolve_sync_requests(config: Config, args: argparse.Namespace) -> tuple[SyncRequest, ...]:
    switch_profiles = getattr(args, "switch_profiles", None)
    if switch_profiles is not None:
        return tuple(_profile_sync_request(config, profile) for profile in config.profile_sets
                     if profile.name in switch_profiles)
    if getattr(args, "profile", None):
        return (_resolve_sync_request(config, args),)
    if config.profile_sets:
        if tuple(args.terms) == ("all",) and not args.repo and not args.dest:
            return tuple(
                _profile_sync_request(config, profile)
                for profile in config.profile_sets
                if any(destination in config.ai_skill_paths for destination in profile.destinations)
            ) or (SyncRequest(config, (), (), errors=("no skill destinations configured in profile_sets",)),)
        return (
            SyncRequest(
                config=config,
                repo_selectors=(),
                destinations=(),
                errors=("profile_sets are active; use 'sync all' or '--profile <name>'",),
            ),
        )
    return (_resolve_sync_request(config, args),)


def _profile_sync_request(config: Config, profile: ProfileSetConfig) -> SyncRequest:
    destinations = tuple(name for name in profile.destinations if name in config.ai_skill_paths)
    if not destinations:
        return SyncRequest(
            config=config,
            repo_selectors=(),
            destinations=(),
            errors=(f"PROFILE {profile.name}: no destinations configured",),
        )
    selectors: list[str] = []
    categories: dict[str, tuple[str, ...]] = {}
    excluded_categories: dict[str, tuple[str, ...]] = {}
    included_skills: dict[str, tuple[str, ...]] = {}
    for source in profile.sources:
        selectors.append(source.bridge)
        categories[source.bridge] = source.include_categories
        excluded_categories[source.bridge] = source.exclude_categories
        included_skills[source.bridge] = source.include_skills
    return SyncRequest(
        config=config,
        repo_selectors=tuple(selectors),
        destinations=destinations,
        notices=(f"PROFILE {profile.name}: destinations {', '.join(destinations)}",),
        category_filters=categories,
        exclude_category_filters=excluded_categories,
        include_skill_filters=included_skills,
        profile_name=profile.name,
    )


def _combine_sync_requests(requests: tuple[SyncRequest, ...]) -> SyncRequest:
    first = requests[0]
    return SyncRequest(
        config=first.config,
        repo_selectors=tuple(dict.fromkeys(selector for request in requests for selector in request.repo_selectors)),
        destinations=tuple(dict.fromkeys(destination for request in requests for destination in request.destinations)),
        notices=tuple(notice for request in requests for notice in request.notices),
        errors=tuple(error for request in requests for error in request.errors),
    )


def _build_sync_requests_plan(
    requests: tuple[SyncRequest, ...],
    args: argparse.Namespace,
    *,
    dry_run: bool,
    adopt: bool,
    denylist: tuple[str, ...],
    backup_root: Path | None,
    preflight_notices: tuple[str, ...],
    preflight_errors: tuple[str, ...],
    skipped_missing_repos: tuple[str, ...],
) -> SyncPlan:
    plans = tuple(
        build_sync_plan(
            request.config,
            request.repo_selectors,
            request.destinations,
            dry_run=dry_run,
            adopt=adopt,
            include_skills=tuple(args.skill),
            include_skill_filters=request.include_skill_filters,
            exclude_skills=denylist,
            category_filters=request.category_filters,
            exclude_category_filters=request.exclude_category_filters,
            preflight_notices=(*request.notices, *(preflight_notices if index == 0 else ())),
            preflight_errors=(*request.errors, *(preflight_errors if index == 0 else ())),
            skipped_missing_repos=skipped_missing_repos,
            backup_root=backup_root,
            profile_name=request.profile_name,
            report_missing_includes=len(requests) == 1,
            managed_link_roots=tuple(getattr(args, "managed_link_roots", ())),
        )
        for index, request in enumerate(requests)
    )
    # Across several profiles a selected skill only has to exist in one of them.
    missing_everywhere = (
        frozenset.intersection(*(frozenset(plan.missing_include_skills) for plan in plans))
        if len(plans) > 1
        else frozenset()
    )
    # A --repo narrowed profile is a partial projection, like --skill; it must
    # not prune the profile's records for sources it left out.
    if not args.skill and not args.repo and not denylist:
        plans = tuple(
            add_profile_manifest_prunes(plan, request.config.path)
            for plan, request in zip(plans, requests)
        )
    return SyncPlan(
        dry_run=dry_run,
        adopt=adopt,
        destinations=tuple(dict.fromkeys(destination for plan in plans for destination in plan.destinations)),
        selected_discoveries=tuple(
            dict.fromkeys(discovery for plan in plans for discovery in plan.selected_discoveries)
        ),
        actions=tuple(action for plan in plans for action in plan.actions),
        notices=tuple(notice for plan in plans for notice in plan.notices),
        errors=(
            *(error for plan in plans for error in plan.errors),
            *((missing_include_error(missing_everywhere),) if missing_everywhere else ()),
        ),
        backup_root=backup_root,
        duplicate_skills={name: skills for plan in plans for name, skills in plan.duplicate_skills.items()},
    )


def _resolve_sync_request(config: Config, args: argparse.Namespace) -> SyncRequest:
    profile_name = getattr(args, "profile", None)
    if profile_name:
        if args.terms or args.dest:
            return SyncRequest(
                config=config,
                repo_selectors=(),
                destinations=(),
                errors=("--profile cannot be combined with destinations; use --repo to narrow it to its sources",),
            )
        profile = next((item for item in config.profile_sets if item.name == profile_name), None)
        if profile is None:
            return SyncRequest(
                config=config,
                repo_selectors=(),
                destinations=(),
                errors=(f"unknown profile: {profile_name}",),
            )
        request = _profile_sync_request(config, profile)
        if not args.repo:
            return request
        sources = tuple(source.bridge for source in profile.sources)
        outside = [repo for repo in args.repo if repo not in sources]
        if outside:
            return SyncRequest(
                config=config,
                repo_selectors=(),
                destinations=(),
                errors=(
                    f"--repo with --profile {profile_name} must name its sources ({', '.join(sources)}); "
                    f"not a source: {', '.join(outside)}",
                ),
            )
        return replace(request, repo_selectors=tuple(name for name in sources if name in args.repo))

    terms = tuple(args.terms)
    repo_options = tuple(args.repo)

    if args.dest:
        return _with_adhoc_repositories(
            config,
            (*terms, *repo_options) or ("all",),
            tuple(args.dest),
        )

    if terms == ("all",) and not repo_options:
        return _with_adhoc_repositories(config, ("all",), ())

    destination_terms: list[str] = []
    positional_repos: list[str] = []
    for term in terms:
        if term in DESTINATION_GROUPS:
            destination_terms.append(term)
        else:
            positional_repos.append(term)

    if destination_terms:
        destinations = _expand_destination_groups(config, tuple(destination_terms))
        repo_selectors = (*repo_options, *positional_repos) or ("all",)
        return _with_adhoc_repositories(config, repo_selectors, destinations)

    repo_selectors = (*repo_options, *terms) or ("all",)
    return _with_adhoc_repositories(config, repo_selectors, ())


def _focused_pull_bridges(
    config: Config, selectors: tuple[str, ...], skills: tuple[str, ...]
) -> frozenset[str] | None:
    """Selected bridges a --skill run should pull: those providing a selected skill.

    None means pull every selected bridge, as an unfocused sync does. That is
    also the answer when a selected skill is in no local checkout yet, because
    it may exist only upstream.
    """

    if not skills:
        return None
    selected, errors = select_bridge_configs(config.bridges, selectors)
    if errors:
        return None
    selected_names = {bridge.name for bridge in selected}
    providers: dict[str, set[str]] = {}
    for discovery in discover_bridges(config):
        if discovery.bridge.name not in selected_names:
            continue
        for skill in discovery.skills:
            if skill.name in skills:
                providers.setdefault(skill.name, set()).add(discovery.bridge.name)
    if set(skills) - set(providers):
        return None
    return frozenset(name for names in providers.values() for name in names)


def _sync_repo_preflight(
    config: Config,
    selectors: tuple[str, ...],
    *,
    dry_run: bool,
    stdin: TextIO,
    stdout: TextIO,
    pull_bridges: frozenset[str] | None = None,
) -> SyncRepoPreflight:
    if dry_run:
        return SyncRepoPreflight()

    selected, selection_errors = select_bridge_configs(config.bridges, selectors)
    if selection_errors:
        return SyncRepoPreflight()

    notices: list[str] = []
    skip_clone_bridges: list[str] = []
    skip_pull_bridges: list[str] = []
    auth_by_host: dict[str, bool] = {}

    for bridge in selected:
        if not bridge.enabled or bridge.repo is None:
            continue

        action = _repo_git_sync_action(config, bridge)
        if action is None or (action == "pull" and pull_bridges is not None and bridge.name not in pull_bridges):
            continue

        auth_url = _repo_auth_url(bridge, action)
        if not _repo_url_uses_ssh(auth_url):
            continue

        host = _github_repo_host(auth_url)
        if host is None:
            continue

        authenticated = auth_by_host.get(host)
        if authenticated is None:
            authenticated = _github_ssh_auth_configured(host)
            auth_by_host[host] = authenticated
        if authenticated:
            continue

        if _interactive_prompt_available(stdin, stdout):
            if _confirm_github_sync_continue(bridge.name, host, action, stdin, stdout):
                notices.append(
                    f"WARN repo {bridge.name}: GitHub auth not detected for {host} before {action}; continuing by user choice"
                )
            elif action == "clone":
                skip_clone_bridges.append(bridge.name)
            else:
                skip_pull_bridges.append(bridge.name)
            continue

        notices.append(
            f"WARN repo {bridge.name}: GitHub auth not detected for {host} before {action}; non-interactive mode will continue"
        )

    return SyncRepoPreflight(
        notices=tuple(notices),
        skip_clone_bridges=tuple(skip_clone_bridges),
        skip_pull_bridges=tuple(skip_pull_bridges),
    )


def _expand_destination_groups(config: Config, groups: tuple[str, ...]) -> tuple[str, ...]:
    destinations: list[str] = []
    for group in groups:
        if group == "main":
            candidates = ("codex", "claude")
        elif group == "openclaw":
            candidates = ("ghost",) if "ghost" in config.ai_skill_paths else ("openclaw",)
        elif group == "ghost":
            candidates = ("ghost",) if "ghost" in config.ai_skill_paths else ("openclaw",)
        elif group == "all":
            candidates = tuple(config.ai_skill_paths)
        else:
            candidates = (group,)
        for candidate in candidates:
            if candidate not in destinations:
                destinations.append(candidate)
    return tuple(destinations)


def _with_adhoc_repositories(
    config: Config,
    selectors: tuple[str, ...],
    destinations: tuple[str, ...],
) -> SyncRequest:
    bridges = list(config.bridges)
    resolved_selectors: list[str] = []
    notices: list[str] = []
    errors: list[str] = []

    for selector in selectors:
        if not _looks_like_repo_url(selector) or _configured_repo_url(config, selector):
            resolved_selectors.append(selector)
            continue

        bridge = _adhoc_bridge_for_url(config, selector)
        path_owner = _configured_repo_by_path(config, bridge.path)
        if path_owner is not None:
            errors.append(
                f"repo URL {selector} resolves to {bridge.path}, already used by "
                f"configured repo {path_owner.name}"
            )
            resolved_selectors.append(bridge.name)
            continue
        bridges.append(bridge)
        resolved_selectors.append(bridge.name)
        notices.append(
            f"ADHOC repo {bridge.name}: {bridge.repo} -> {bridge.path}"
        )

    if len(bridges) == len(config.bridges):
        resolved_config = config
    else:
        resolved_config = Config(
            path=config.path,
            repo_dir=config.repo_dir,
            bridges=tuple(bridges),
            lanes=config.lanes,
            ai_skill_paths=config.ai_skill_paths,
            ai_agent_paths=config.ai_agent_paths,
            agent_formats=config.agent_formats,
            agent_overlays=config.agent_overlays,
            bbh_launcher_path=config.bbh_launcher_path,
            bbh_launcher_lane_group=config.bbh_launcher_lane_group,
            sync=config.sync,
            profile_sets=config.profile_sets,
        )
    return SyncRequest(
        config=resolved_config,
        repo_selectors=tuple(resolved_selectors),
        destinations=destinations,
        notices=tuple(notices),
        errors=tuple(errors),
    )


def _read_config_text(path: Path) -> str:
    try:
        with path.open(encoding="utf-8", newline="") as handle:
            return handle.read()
    except OSError as exc:
        raise ConfigError(f"could not read config {path}: {exc}") from exc


def _repo_add_path_literal(
    config_path: Path,
    config_text: str,
    repo_arg: str,
    source_path: Path | None,
    location_path: Path | None,
    name: str,
    kind: str = "managed",
) -> str:
    if source_path is not None:
        return repo_arg
    if location_path is not None:
        return str(location_path)
    repo_dir_literal = _top_level_string_value(config_text, "repo_dir")
    if repo_dir_literal is None:
        repo_dir_literal = str(DEFAULT_REPO_DIR)
    if kind == "external":
        return str(config_path.parent / "external" / "plugins" / name)
    return str(Path(repo_dir_literal) / name)


def _top_level_string_value(text: str, key: str) -> str | None:
    raw = parse_simple_yaml(text)
    if not isinstance(raw, dict):
        return None
    value = raw.get(key)
    return value if isinstance(value, str) and value else None


def _write_config_bridge_add(
    path: Path,
    original_text: str,
    bridge: BridgeConfig,
    path_literal: str,
    profile_names: tuple[str, ...] = (),
    selected_skill_names: tuple[str, ...] = (),
) -> None:
    expected = parse_simple_yaml(original_text)
    if _top_level_string_value(original_text, "repo_dir") is None:
        expected["repo_dir"] = str(DEFAULT_REPO_DIR)
    entry: dict[str, Any] = {
        "name": bridge.name,
        "path": path_literal,
        "skills_path": bridge.skills_path,
        "enabled": bridge.enabled,
    }
    if bridge.repo is not None:
        entry["repo"] = bridge.repo
    if bridge.branch is not None:
        entry["branch"] = bridge.branch
    if bridge.kind != "managed":
        entry["kind"] = bridge.kind
    expected["bridges"] = [*(expected.get("bridges") or []), entry]
    for profile_name in profile_names:
        source: dict[str, Any] = {"bridge": bridge.name}
        if selected_skill_names:
            source["include_skills"] = list(selected_skill_names)
        expected["profile_sets"][profile_name]["sources"].append(source)
    try:
        updated = _add_bridge_entry_text(original_text, bridge, path_literal)
        for profile_name in profile_names:
            updated = _add_profile_source_entry_text(
                updated, profile_name, bridge.name, selected_skill_names
            )
        _validate_config_edit(path, updated, expected)
        atomic_write_text(path, updated)
    except OSError as exc:
        raise ConfigError(f"could not write config {path}: {exc}") from exc


def _write_config_bridge_remove(path: Path, original_text: str, bridge_index: int) -> None:
    expected = parse_simple_yaml(original_text)
    del expected["bridges"][bridge_index]
    try:
        updated = _remove_bridge_entry_text(original_text, bridge_index)
        _validate_config_edit(path, updated, expected)
        atomic_write_text(path, updated)
    except OSError as exc:
        raise ConfigError(f"could not write config {path}: {exc}") from exc


def _validate_config_edit(path: Path, text: str, expected: dict) -> None:
    """Reject edits that alter any unintended parsed value or yield invalid config."""
    try:
        text.encode("utf-8")
        actual = parse_simple_yaml(text)
        if actual != expected:
            raise ConfigError("edit would change unintended config values")
        config_from_mapping(actual, path)
    except (ConfigError, UnicodeError) as exc:
        raise ConfigError(f"config edit cannot be saved safely: {exc}") from exc


def _add_bridge_entry_text(text: str, bridge: BridgeConfig, path_literal: str) -> str:
    lines = text.splitlines(keepends=True)
    block = _find_top_level_block(lines, "bridges")
    # Diagnose the original, validated config, not a generated candidate.
    if block is not None:
        for line in lines[block.start + 1:]:
            logical = _logical_line(line)
            if logical is None:
                continue
            if logical[0] == 0 and logical[1].startswith("- "):
                raise ConfigError(
                    f"cannot edit indentless bridges sequence near line {block.start + 1}; "
                    "indent the sequence and its contents under bridges, or edit the config manually"
                )
            break

    text = _ensure_repo_dir_text(text)
    lines = text.splitlines(keepends=True)
    newline = _preferred_newline(text)
    block = _find_top_level_block(lines, "bridges")
    if block is None:
        prefix = text
        if prefix and not prefix.endswith(("\n", "\r")):
            prefix += newline
        if prefix and prefix.strip():
            prefix += newline
        return prefix + "bridges:" + newline + _bridge_entry_text(
            bridge, path_literal, newline, "  "
        )

    indent = _bridge_item_indent(lines, block) or "  "
    entry = _bridge_entry_text(bridge, path_literal, newline, indent).splitlines(
        keepends=True
    )
    insert_at = _bridge_insert_index(lines, block)
    if _top_level_value_is_empty_list(lines[block.start]):
        lines[block.start] = _set_key_line_value(lines[block.start], "")
        insert_at = block.start + 1
    lines[insert_at:insert_at] = entry
    return "".join(lines)


def _external_add_profiles(
    config: Config, source_kind: str, requested: tuple[str, ...] | list[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Resolve explicit external-source routing without changing regular repo add."""

    if source_kind != "external":
        return (), ()
    selected = tuple(dict.fromkeys(requested))
    if not selected:
        return (), ("external add requires at least one --profile",)
    if "all" in selected:
        if selected != ("all",):
            return (), ("--profile all cannot be combined with named profiles",)
        if not config.profile_sets:
            return (), ("--profile all requires configured profile_sets",)
        return tuple(profile.name for profile in config.profile_sets), ()
    available = {profile.name for profile in config.profile_sets}
    unknown = tuple(name for name in selected if name not in available)
    if unknown:
        return (), ("unknown profile: " + ", ".join(unknown),)
    return selected, ()


def _add_profile_source_entry_text(
    text: str,
    profile_name: str,
    bridge_name: str,
    selected_skill_names: tuple[str, ...] = (),
) -> str:
    """Append one bridge source to a named profile without rewriting its config."""

    lines = text.splitlines(keepends=True)
    profile_sets = _find_top_level_block(lines, "profile_sets")
    if profile_sets is None:
        raise ConfigError("external add requires a profile_sets block")
    profile_block = _find_mapping_child_block(lines, profile_sets, profile_name)
    if profile_block is None:
        raise ConfigError(f"could not locate profile_sets.{profile_name} in config text")
    sources_block = _find_mapping_child_block(lines, profile_block, "sources")
    if sources_block is None:
        raise ConfigError(f"could not locate profile_sets.{profile_name}.sources in config text")
    item_indent = _bridge_item_indent(lines, sources_block) or " " * (_block_indent(lines, sources_block) + 2)
    newline = _preferred_newline(text)
    insert_at = _bridge_content_end(lines, sources_block)
    entry_lines = [f"{item_indent}- bridge: {_format_scalar(bridge_name)}{newline}"]
    if selected_skill_names:
        child_indent = item_indent + "  "
        entry_lines.append(f"{child_indent}include_skills:{newline}")
        entry_lines.extend(
            f"{child_indent}  - {_format_scalar(skill_name)}{newline}"
            for skill_name in selected_skill_names
        )
    lines[insert_at:insert_at] = entry_lines
    return "".join(lines)


def _find_mapping_child_block(
    lines: list[str], parent: ConfigTextBlock, key: str
) -> ConfigTextBlock | None:
    candidates: list[tuple[int, int]] = []
    for index in range(parent.start + 1, parent.end):
        logical = _logical_line(lines[index])
        if logical is None:
            continue
        indent, content = logical
        key_value = _split_key_value(content)
        if indent > 0 and key_value == (key, ""):
            candidates.append((index, indent))
    if not candidates:
        return None
    child_indent = min(indent for _, indent in candidates)
    start = next(index for index, indent in candidates if indent == child_indent)
    end = parent.end
    for index in range(start + 1, parent.end):
        logical = _logical_line(lines[index])
        if logical is not None and logical[0] <= child_indent:
            end = index
            break
    return ConfigTextBlock(start=start, end=end)


def _block_indent(lines: list[str], block: ConfigTextBlock) -> int:
    logical = _logical_line(lines[block.start])
    if logical is None:
        raise ConfigError("could not determine config block indentation")
    return logical[0]


def _ensure_repo_dir_text(text: str) -> str:
    if _top_level_string_value(text, "repo_dir") is not None:
        return text
    lines = text.splitlines(keepends=True)
    newline = _preferred_newline(text)
    insert_at = 0
    while insert_at < len(lines) and _logical_line(lines[insert_at]) is None:
        insert_at += 1
    lines[insert_at:insert_at] = [f"repo_dir: {DEFAULT_REPO_DIR}{newline}", newline]
    return "".join(lines)


def _remove_bridge_entry_text(text: str, bridge_index: int) -> str:
    lines = text.splitlines(keepends=True)
    block = _find_top_level_block(lines, "bridges")
    if block is None:
        raise ConfigError("config has no bridges block")
    spans = _bridge_item_spans(lines, block)
    if bridge_index < 0 or bridge_index >= len(spans):
        raise ConfigError(f"could not locate bridges[{bridge_index + 1}] in config text")

    remove_start, remove_end = spans[bridge_index]
    while remove_end > remove_start + 1 and _is_blank_or_comment(lines[remove_end - 1]):
        remove_end -= 1
    updated = [*lines[:remove_start], *lines[remove_end:]]
    if len(spans) == 1:
        updated[block.start] = _set_key_line_value(lines[block.start], "[]")
    return "".join(updated)


def _find_top_level_block(lines: list[str], key: str) -> ConfigTextBlock | None:
    start: int | None = None
    for index, line in enumerate(lines):
        logical = _logical_line(line)
        if logical is None:
            continue
        indent, content = logical
        key_value = _split_key_value(content)
        if indent == 0 and key_value is not None and key_value[0] == key:
            start = index
            break
    if start is None:
        return None

    end = len(lines)
    for index in range(start + 1, len(lines)):
        logical = _logical_line(lines[index])
        if logical is None:
            continue
        indent, content = logical
        if indent == 0 and _split_key_value(content) is not None:
            end = index
            break
    return ConfigTextBlock(start=start, end=end)


def _bridge_item_spans(
    lines: list[str], block: ConfigTextBlock
) -> list[tuple[int, int]]:
    candidates: list[tuple[int, int]] = []
    for index in range(block.start + 1, block.end):
        logical = _logical_line(lines[index])
        if logical is None:
            continue
        indent, content = logical
        if indent > 0 and content.startswith("- "):
            candidates.append((index, indent))

    if not candidates:
        return []
    item_indent = min(indent for _, indent in candidates)
    starts = [index for index, indent in candidates if indent == item_indent]

    spans: list[tuple[int, int]] = []
    content_end = _bridge_content_end(lines, block)
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else content_end
        spans.append((start, end))
    return spans


def _bridge_item_indent(lines: list[str], block: ConfigTextBlock) -> str | None:
    spans = _bridge_item_spans(lines, block)
    if not spans:
        return None
    line = lines[spans[0][0]]
    return line[: len(line) - len(line.lstrip(" "))]


def _bridge_insert_index(lines: list[str], block: ConfigTextBlock) -> int:
    return _bridge_content_end(lines, block)


def _bridge_content_end(lines: list[str], block: ConfigTextBlock) -> int:
    insert_at = block.end
    while insert_at > block.start + 1 and _is_blank_or_comment(lines[insert_at - 1]):
        insert_at -= 1
    return insert_at


def _bridge_entry_text(
    bridge: BridgeConfig, path_literal: str, newline: str, item_indent: str
) -> str:
    child_indent = item_indent + "  "
    lines = [
        f"{item_indent}- name: {_format_scalar(bridge.name)}",
    ]
    if bridge.repo is not None:
        lines.append(f"{child_indent}repo: {_format_scalar(bridge.repo)}")
    lines.extend(
        [
            f"{child_indent}path: {_format_scalar(path_literal)}",
            f"{child_indent}skills_path: {_format_scalar(bridge.skills_path)}",
        ]
    )
    if bridge.branch is not None:
        lines.append(f"{child_indent}branch: {_format_scalar(bridge.branch)}")
    if bridge.kind != "managed":
        lines.append(f"{child_indent}kind: {_format_scalar(bridge.kind)}")
    lines.append(f"{child_indent}enabled: {str(bridge.enabled).lower()}")
    return newline.join(lines) + newline


def _logical_line(line: str) -> tuple[int, str] | None:
    body = line.rstrip("\r\n").rstrip()
    without_comment = _strip_inline_comment(body)
    if not without_comment.strip():
        return None
    indent = len(without_comment) - len(without_comment.lstrip(" "))
    return indent, without_comment.strip()


def _is_blank_or_comment(line: str) -> bool:
    return _logical_line(line) is None


def _top_level_value_is_empty_list(line: str) -> bool:
    logical = _logical_line(line)
    if logical is None:
        return False
    _, content = logical
    key_value = _split_key_value(content)
    return key_value is not None and key_value[1] == "[]"


def _set_key_line_value(line: str, value: str) -> str:
    body = line.rstrip("\r\n")
    newline = line[len(body) :]
    logical = _strip_inline_comment(body)
    comment = body[len(logical) :]
    key = logical.split(":", 1)[0].rstrip()
    if value:
        updated = f"{key}: {value}"
    else:
        updated = f"{key}:"
    if comment:
        updated = f"{updated} {comment.lstrip()}"
    return updated + newline


def _preferred_newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _configured_repo_url(config: Config, repo_url: str) -> bool:
    normalized = _normalize_repo_url(repo_url)
    return any(
        bridge.repo is not None and _normalize_repo_url(bridge.repo) == normalized
        for bridge in config.bridges
    )


def _looks_like_repo_url(value: str) -> bool:
    parsed = urlparse(value)
    if parsed.scheme in {"http", "https", "ssh", "git", "file"}:
        return True
    return "@" in value and ":" in value


def _looks_like_local_path(value: str) -> bool:
    if _looks_like_repo_url(value):
        return False
    path = expand_path(value)
    if path.exists():
        return True
    if value.startswith(("~", ".", "/", "\\")):
        return True
    if "/" in value or "\\" in value:
        return True
    return bool(Path(value).suffix)


def _normalize_repo_url(value: str) -> str:
    return value.strip().rstrip("/")


def _adhoc_bridge_for_url(config: Config, repo_url: str) -> BridgeConfig:
    normalized = _normalize_repo_url(repo_url)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
    slug = _repo_slug(normalized)
    name = f"{slug}-{digest}"
    return BridgeConfig(
        name=name,
        repo=repo_url,
        path=config.repo_dir / name,
        skills_path="skills",
        branch=None,
        enabled=True,
    )


def _repo_slug(repo_url: str) -> str:
    parsed = urlparse(repo_url)
    tail = Path(parsed.path).name if parsed.path else repo_url.rsplit("/", 1)[-1]
    if tail.endswith(".git"):
        tail = tail[:-4]
    slug = "".join(char.lower() if char.isalnum() else "-" for char in tail).strip("-")
    return slug or "repo"


def _repo_name_from_path(path: Path) -> str:
    name = path.name
    if name in {"", ".", ".."}:
        name = _canonical_path(path).name
    return name


def _repo_source_label(repo: BridgeConfig) -> str:
    return repo.repo if repo.repo is not None else "local path"


def _configured_repo_by_path(config: Config, path: Path) -> BridgeConfig | None:
    canonical_path = _canonical_path(path)
    for bridge in config.bridges:
        if _canonical_path(bridge.path) == canonical_path:
            return bridge
    return None


def _repo_git_sync_action(config: Config, bridge: BridgeConfig) -> str | None:
    root_exists = bridge.path.exists()
    if not root_exists:
        if bridge.repo and config.sync.clone_if_missing:
            return "clone"
        return None
    if not bridge.path.is_dir():
        return None
    if config.sync.pull_before_sync:
        return "pull"
    return None


def _github_repo_host(repo_url: str) -> str | None:
    parsed = urlparse(repo_url)
    host = parsed.hostname
    if host is None and "://" not in repo_url and "@" in repo_url and ":" in repo_url:
        host = repo_url.rsplit("@", 1)[1].split(":", 1)[0]
    if host is None:
        return None
    host = host.lower()
    if host == "github.com" or host.startswith("github."):
        return host
    return None


def _repo_auth_url(bridge: BridgeConfig, action: str) -> str:
    if action == "pull":
        remote_url = _git_origin_url(bridge.path)
        if remote_url:
            return remote_url
    return bridge.repo or ""


def _git_origin_url(path: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "remote", "get-url", "origin"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    remote = result.stdout.strip()
    return remote or None


def _repo_url_uses_ssh(repo_url: str) -> bool:
    parsed = urlparse(repo_url)
    if parsed.scheme in {"ssh", "git+ssh"}:
        return True
    return "://" not in repo_url and "@" in repo_url and ":" in repo_url


def _github_ssh_auth_configured(host: str) -> bool:
    try:
        result = subprocess.run(
            [
                "ssh",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=accept-new",
                f"git@{host}",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError:
        return False
    output = f"{result.stdout}\n{result.stderr}".lower()
    return "successfully authenticated" in output


def _interactive_prompt_available(stdin: TextIO, stdout: TextIO) -> bool:
    stdin_isatty = getattr(stdin, "isatty", None)
    stdout_isatty = getattr(stdout, "isatty", None)
    return bool(stdin_isatty and stdin_isatty() and stdout_isatty and stdout_isatty())


def _confirm_github_sync_continue(
    repo_name: str,
    host: str,
    action: str,
    stdin: TextIO,
    stdout: TextIO,
) -> bool:
    prompt = (
        f"GitHub auth not detected for repo {repo_name} on {host} before {action}. "
        "Continue anyway? [Y/n] "
    )
    print(prompt, end="", file=stdout, flush=True)
    answer = stdin.readline()
    if not answer:
        print("", file=stdout)
        return True
    print("", file=stdout)
    return answer.strip().lower() not in {"n", "no"}


def _confirm_conflict_overwrite(
    conflicts: tuple[SyncAction, ...],
    stdin: TextIO,
    stdout: TextIO,
) -> bool:
    print(
        "Destination skill conflicts would be backed up and overwritten with "
        "symlinks to the selected repo skills:",
        file=stdout,
    )
    for action in conflicts[:10]:
        print(
            f"  - {action.destination}:{action.skill.name} {action.status.label} "
            f"({action.status.detail})",
            file=stdout,
        )
    if len(conflicts) > 10:
        print(f"  - ... {len(conflicts) - 10} more", file=stdout)
    print("Overwrite these destination entries after backup? [y/N] ", end="", file=stdout, flush=True)
    answer = stdin.readline()
    if not answer:
        print("", file=stdout)
        return False
    print("", file=stdout)
    return answer.strip().lower() in {"y", "yes"}


def _repo_add_conflicts(config: Config, repo: BridgeConfig) -> tuple[str, ...]:
    errors: list[str] = []
    if any(bridge.name == repo.name for bridge in config.bridges):
        errors.append(f"repo name already configured: {repo.name}")
    if any(
        bridge.repo is not None
        and repo.repo is not None
        and _normalize_repo_url(bridge.repo) == _normalize_repo_url(repo.repo)
        for bridge in config.bridges
    ):
        errors.append(f"repo URL already configured: {repo.repo}")
    path_owner = _configured_repo_by_path(config, repo.path)
    if path_owner is not None:
        errors.append(f"local path already used by repo {path_owner.name}: {repo.path}")
    if repo.path.exists() and not repo.path.is_dir():
        errors.append(f"local path exists and is not a directory: {repo.path}")
    return tuple(errors)


def _select_configured_repo(
    config: Config, selector: str
) -> tuple[BridgeConfig | None, tuple[str, ...]]:
    repo, _, errors = _select_configured_repo_with_index(config, selector)
    return repo, errors


def _select_configured_repo_with_index(
    config: Config, selector: str
) -> tuple[BridgeConfig | None, int, tuple[str, ...]]:
    if selector.isdigit():
        index = int(selector)
        if index < 1 or index > len(config.bridges):
            return None, -1, (f"repo index out of range: {selector}",)
        return config.bridges[index - 1], index - 1, ()

    matches = [
        (index, bridge)
        for index, bridge in enumerate(config.bridges)
        if bridge.name == selector
        or (
            bridge.repo is not None
            and _normalize_repo_url(bridge.repo) == _normalize_repo_url(selector)
        )
    ]
    if not matches:
        return None, -1, (f"unknown repo: {selector}",)
    if len(matches) > 1:
        return None, -1, (f"ambiguous repo: {selector}",)
    index, bridge = matches[0]
    return bridge, index, ()


def _valid_repo_name(value: str) -> bool:
    if not value or value in {".", ".."}:
        return False
    return all(char.isalnum() or char in {"-", "_", "."} for char in value)


def _canonical_path(path: Path) -> Path:
    try:
        return path.resolve(strict=False)
    except OSError:
        return path.absolute()


def _print_bridge_name_checks(duplicates: tuple[str, ...], stdout: TextIO) -> None:
    if duplicates:
        print(f"FAIL repo names unique: {', '.join(duplicates)}", file=stdout)
    else:
        print("OK repo names unique", file=stdout)


def _print_destination_checks(
    config: Config, missing_default_destinations: tuple[str, ...], stdout: TextIO
) -> None:
    names = list(config.ai_skill_paths)
    if len(names) == len(set(names)):
        print("OK destination names unique", file=stdout)
    else:
        print("FAIL destination names unique", file=stdout)
    if missing_default_destinations:
        print(
            "FAIL sync.default_destinations configured: "
            + ", ".join(missing_default_destinations)
            + " (not in ai_skill_paths; list configured destinations or set"
            " 'default_destinations: []')",
            file=stdout,
        )
    elif not config.sync.default_destinations and not config.profile_sets:
        # Profile sets reject a bare sync anyway; without them it would fail
        # with "no destinations selected".
        print(
            "WARN sync.default_destinations is empty: a bare `sync` or `sync all` selects no "
            "destination; name one (`sync <destination>`), pass --dest, or configure "
            "default_destinations",
            file=stdout,
        )
    else:
        print("OK sync.default_destinations configured", file=stdout)


def _print_bridge_checks(discoveries: tuple[BridgeDiscovery, ...], stdout: TextIO) -> None:
    for discovery in discoveries:
        bridge = discovery.bridge
        prefix = f"repo {bridge.name}:"
        if not bridge.enabled:
            print(f"SKIP {prefix} disabled", file=stdout)
            if not discovery.root_exists:
                print(f"SKIP {prefix} disabled local path check: {bridge.path}", file=stdout)
            elif not discovery.root_is_dir:
                print(f"SKIP {prefix} disabled local path is not a directory: {bridge.path}", file=stdout)
            elif not discovery.exists:
                print(
                    f"SKIP {prefix} disabled skills_path check: {discovery.skills_dir}",
                    file=stdout,
                )
            else:
                print(
                    f"SKIP {prefix} disabled skill dir checks: {discovery.skills_dir}",
                    file=stdout,
                )
            if discovery.missing_skill_md:
                print(
                    f"SKIP {prefix} disabled skill dirs missing SKILL.md: "
                    f"{len(discovery.missing_skill_md)}",
                    file=stdout,
                )
            continue

        if not bridge.skills_path:
            print(f"FAIL {prefix} enabled repo has skills_path", file=stdout)
        else:
            print(f"OK {prefix} enabled repo has skills_path", file=stdout)

        if not discovery.root_exists:
            if bridge.repo:
                print(
                    f"WARN {prefix} local path missing but repo is cloneable: {bridge.path}",
                    file=stdout,
                )
            else:
                print(
                    f"FAIL {prefix} local path missing and no repo is configured: "
                    f"{bridge.path}",
                    file=stdout,
                )
        elif not discovery.root_is_dir:
            print(f"FAIL {prefix} local path is not a directory: {bridge.path}", file=stdout)
        elif discovery.exists:
            print(f"OK {prefix} local path exists: {bridge.path}", file=stdout)
            print(f"OK {prefix} local skills path exists: {discovery.skills_dir}", file=stdout)
        else:
            print(
                f"WARN {prefix} local skills path missing under existing repo root: "
                f"{discovery.skills_dir}",
                file=stdout,
            )

        for missing in discovery.missing_skill_md:
            print(f"FAIL {prefix} skill dir missing SKILL.md: {missing}", file=stdout)
        if discovery.exists and not discovery.missing_skill_md:
            print(f"OK {prefix} discovered skill dirs have SKILL.md", file=stdout)


def _print_bridge_git_state(discoveries: tuple[BridgeDiscovery, ...], stdout: TextIO) -> None:
    """WARN when an enabled source checkout would project unreviewed or stale skills."""

    for discovery in discoveries:
        bridge = discovery.bridge
        if not bridge.enabled or not discovery.root_is_dir:
            continue
        state = git_checkout_state(bridge.path)
        if state is None:
            continue
        prefix = f"repo {bridge.name}:"
        if state.error is not None:
            print(f"WARN {prefix} could not read git state: {state.error}", file=stdout)
            continue
        problems = False
        if state.branch is None:
            problems = True
            print(f"WARN {prefix} detached HEAD; pulls cannot fast-forward it", file=stdout)
        if state.dirty_paths:
            problems = True
            print(
                f"WARN {prefix} {state.dirty_paths} uncommitted path(s); projected skills may "
                "include unreviewed edits and pull --ff-only may fail",
                file=stdout,
            )
        if state.behind:
            problems = True
            print(
                f"WARN {prefix} {state.behind} commit(s) behind {state.upstream} as of the last fetch",
                file=stdout,
            )
        if state.ahead:
            problems = True
            print(f"WARN {prefix} {state.ahead} unpushed commit(s) ahead of {state.upstream}", file=stdout)
        if not problems:
            tracking = f"level with {state.upstream} as of the last fetch" if state.upstream else "no upstream"
            print(f"OK {prefix} git checkout clean on {state.branch} ({tracking})", file=stdout)


def _print_skill_conflicts(
    conflicts: dict[str, tuple[object, ...]], stdout: TextIO
) -> None:
    if not conflicts:
        print("OK duplicate skill names across enabled repos: none", file=stdout)
        return
    for name, skills in conflicts.items():
        locations = ", ".join(str(skill.path) for skill in skills)
        print(f"FAIL duplicate skill name {name}: {locations}", file=stdout)


def _print_destination_classification(
    config: Config, discoveries: tuple[BridgeDiscovery, ...], stdout: TextIO
) -> None:
    skills = enabled_skills(discoveries)
    if not config.ai_skill_paths:
        print("WARN no ai_skill_paths configured", file=stdout)
        return
    if not skills:
        print("WARN no enabled skills discovered for destination classification", file=stdout)
        return
    for dest_name, dest_path in sorted(config.ai_skill_paths.items()):
        print(f"Destination {dest_name}: {dest_path}", file=stdout)
        for skill in skills:
            status = classify_destination(dest_path, skill)
            print(f"  {skill.name}: {status.label} ({status.detail})", file=stdout)


def _print_sync_plan(plan: SyncPlan, stdout: TextIO, *, verbosity: int = 0) -> None:
    mode = "dry-run" if plan.dry_run else "apply"
    print(f"Sync plan ({mode})", file=stdout)
    if plan.selected_discoveries:
        bridges = ", ".join(item.bridge.name for item in plan.selected_discoveries)
    else:
        bridges = "-"
    print(f"Repos: {bridges}", file=stdout)
    print(
        "Destinations: " + (", ".join(plan.destinations) if plan.destinations else "-"),
        file=stdout,
    )
    for notice in plan.notices:
        print(_colorize_notice(notice, stdout), file=stdout)
    for error in plan.errors:
        print(_colorize(f"ERROR {error}", "red", stdout), file=stdout)
    for name, skills in plan.duplicate_skills.items():
        locations = ", ".join(str(skill.path) for skill in skills)
        print(
            _colorize(f"ERROR duplicate selected skill name {name}: {locations}", "red", stdout),
            file=stdout,
        )
    if plan.backup_root is not None and plan.adoptions:
        verb = "PLAN backup root" if plan.dry_run else "BACKUP root"
        print(_colorize(f"{verb}: {plan.backup_root}", "blue", stdout), file=stdout)

    visible_actions = _visible_sync_actions(plan, verbosity=verbosity)
    hidden_skips = len(plan.actions) - len(visible_actions)

    if not plan.actions:
        print("No destination actions", file=stdout)
        return

    if not visible_actions:
        print(
            f"No destination actions to show ({hidden_skips} skipped; use --verbose to show no-ops)",
            file=stdout,
        )
        return

    suffix = (
        f" ({hidden_skips} skipped hidden; use --verbose to show no-ops)"
        if hidden_skips
        else ""
    )
    print(f"Destination actions:{suffix}", file=stdout)
    for action in visible_actions:
        print(f"  {_format_sync_action(action, stdout, dry_run=plan.dry_run)}", file=stdout)

    if verbosity >= 2:
        _print_sync_diffs(plan, stdout)


def _visible_sync_actions(plan: SyncPlan, *, verbosity: int) -> tuple[SyncAction, ...]:
    if verbosity >= 1:
        return plan.actions
    return tuple(action for action in plan.actions if action.action != "skip")


def _print_sync_diffs(plan: SyncPlan, stdout: TextIO) -> None:
    diffs = tuple(_iter_sync_diffs(plan))
    if not diffs:
        print("File diffs: none", file=stdout)
        return

    print("File diffs:", file=stdout)
    for line in diffs:
        print(line, file=stdout)


def _iter_sync_diffs(plan: SyncPlan) -> tuple[str, ...]:
    lines: list[str] = []
    for action in plan.actions:
        destination_path = _diffable_destination_path(action)
        if destination_path is None:
            continue
        diff = _skill_directory_diff(action.skill.path, destination_path)
        if not diff:
            continue
        lines.append(f"--- {action.destination}:{action.skill.name}")
        lines.extend(diff)
    return tuple(lines)


def _diffable_destination_path(action: SyncAction) -> Path | None:
    path = action.status.path
    if path.is_symlink():
        resolved = path.resolve()
        return resolved if resolved.is_dir() else None
    if path.is_dir():
        return path
    return None


def _skill_directory_diff(source: Path, destination: Path) -> tuple[str, ...]:
    source_files = _relative_text_file_paths(source)
    destination_files = _relative_text_file_paths(destination)
    diff_lines: list[str] = []
    for relative in sorted(source_files | destination_files):
        source_file = source / relative
        destination_file = destination / relative
        source_text = _read_text_for_diff(source_file)
        destination_text = _read_text_for_diff(destination_file)
        if source_text == destination_text:
            continue
        if source_text is None or destination_text is None:
            diff_lines.append(f"Binary or unreadable file differs: {relative}")
            continue
        diff_lines.extend(
            difflib.unified_diff(
                source_text.splitlines(),
                destination_text.splitlines(),
                fromfile=str(source_file),
                tofile=str(destination_file),
                lineterm="",
            )
        )
    return tuple(diff_lines)


def _relative_text_file_paths(root: Path) -> set[Path]:
    if not root.is_dir():
        return set()
    return {
        path.relative_to(root)
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    }


def _read_text_for_diff(path: Path) -> str | None:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None
    except OSError:
        return None


def _format_sync_action(
    action: SyncAction, stdout: TextIO | None = None, *, dry_run: bool = False
) -> str:
    if action.action == "link":
        verb = "LINK"
        color = "blue" if dry_run else "green"
    elif action.action == "adopt":
        verb = "ADOPT"
        color = "blue" if dry_run else "green"
    elif action.action == "repoint":
        verb = "REPOINT"
        color = "blue" if dry_run else "green"
    elif action.action == "prune":
        verb = "PRUNE"
        color = "blue" if dry_run else "green"
    elif action.action.startswith("copy-"):
        verb = action.action.upper()
        color = "blue" if dry_run else "green"
    elif action.action == "skip":
        verb = "SKIP"
        color = "yellow"
    else:
        verb = "CONFLICT"
        color = "red"
    return (
        f"{_colorize(verb, color, stdout)} {action.destination}:{action.skill.name} "
        f"{action.status.label} ({action.status.detail})"
    )


def _print_sync_summary(plan: SyncPlan, final_status: str, stdout: TextIO) -> None:
    repo_counts = _repo_summary_counts(plan)
    destination_counts = _destination_summary_counts(plan)
    status_color = {
        "applied": "green",
        "dry-run": "blue",
        "blocked": "red",
    }.get(final_status, "green")

    print("", file=stdout)
    print("Sync summary:", file=stdout)
    repo_summary = (
        "  repo actions: "
        f"planned={repo_counts['planned']}, "
        f"cloned={repo_counts['cloned']}, "
        f"pulled={repo_counts['pulled']}, "
        f"errors={repo_counts['errors']}"
    )
    if repo_counts["forced"]:
        repo_summary += f", forced={repo_counts['forced']}"
    print(repo_summary, file=stdout)
    print(
        "  destination actions: "
        f"linked={destination_counts['linked']}, "
        + (f"copied={len([a for a in plan.copies if a.action != 'copy-prune'])}, " if plan.copies else "") +
        f"adopted={destination_counts['adopted']}, "
        f"pruned={destination_counts['pruned']}, "
        f"skipped={destination_counts['skipped']}, "
        f"conflicts={destination_counts['conflicts']}, "
        f"errors={destination_counts['errors']}, "
        f"noops={destination_counts['noops']}",
        file=stdout,
    )
    print(
        f"  final status: {_colorize(final_status, status_color, stdout)}",
        file=stdout,
    )


def _repo_summary_counts(plan: SyncPlan) -> dict[str, int]:
    return {
        "planned": sum(1 for notice in plan.notices if notice.startswith("PLAN repo ")),
        "cloned": sum(1 for notice in plan.notices if notice.startswith("CLONE repo ")),
        "pulled": sum(1 for notice in plan.notices if notice.startswith("PULL repo ")),
        "forced": sum(1 for notice in plan.notices if notice.startswith("FORCE repo ")),
        "errors": sum(1 for error in plan.errors if _is_repo_error(error))
        + len(plan.duplicate_skills),
    }


def _destination_summary_counts(plan: SyncPlan) -> dict[str, int]:
    errors = sum(1 for error in plan.errors if _is_destination_error(error))
    return {
        "linked": len(plan.links) + len(plan.repoints),
        "adopted": len(plan.adoptions),
        "pruned": len(plan.prunes) + sum(action.action == "copy-prune" for action in plan.copies),
        "skipped": len(plan.skips),
        "conflicts": len(plan.conflicts),
        "errors": errors,
        "noops": 1 if not plan.actions and errors == 0 else 0,
    }


def _is_repo_error(error: str) -> bool:
    return (
        error.startswith("repo ")
        or error.startswith("repo URL ")
        or error.startswith("unknown repo selector")
        or error.startswith("ambiguous repo selector")
        or error.startswith("repo index ")
        or error.startswith("selector 'all'")
    )


def _is_destination_error(error: str) -> bool:
    return (
        error.startswith("destination ")
        or error.startswith("copy ")
        or error.startswith("managed copy ")
        or error.startswith("selected destinations ")
        or error.startswith("unknown destination")
        or error == "no destinations selected"
    )


def _colorize_notice(text: str, stdout: TextIO) -> str:
    if text.startswith(("CLONE repo ", "PULL repo ", "FORCE repo ")):
        return _colorize(text, "green", stdout)
    if text.startswith("PLAN repo "):
        return _colorize(text, "blue", stdout)
    return text


def _colorize(text: str, color: str, stdout: TextIO | None) -> str:
    if stdout is None or not _should_color(stdout):
        return text
    codes = {
        "green": "32",
        "yellow": "33",
        "blue": "34",
        "red": "31",
    }
    code = codes.get(color)
    if code is None:
        return text
    return f"\033[{code}m{text}\033[0m"


def _should_color(stdout: TextIO) -> bool:
    force = os.environ.get("FORCE_COLOR")
    if force and force != "0":
        return True
    if "NO_COLOR" in os.environ:
        return False
    isatty = getattr(stdout, "isatty", None)
    if not (isatty and isatty()):
        return False
    # Test doubles and in-memory streams can claim TTY status but cannot render
    # terminal control sequences. Require an actual file descriptor unless the
    # caller explicitly requested color through FORCE_COLOR.
    try:
        stdout.fileno()
    except (AttributeError, OSError):
        return False
    return True
