"""Conservative sync planning and symlink application."""

from __future__ import annotations

import hashlib
import os
import subprocess
import shutil
import json
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlparse

from .config import BridgeConfig, Config, atomic_write_text
from . import __version__, managed_copies
from .windows_mount import is_windows_destination
from .discovery import (
    BridgeDiscovery,
    DestinationStatus,
    Skill,
    category_matches,
    classify_destination,
    discover_bridges,
    duplicate_skill_names,
)


MUTABLE_STATUSES = {"missing"}
CONFLICT_STATUSES = {"directory-copy", "unexpected-symlink", "path-conflict"}


@dataclass(frozen=True)
class SyncAction:
    destination: str
    destination_root: Path
    skill: Skill
    status: DestinationStatus
    action: str
    profile_name: str | None = None
    managed_source_root: Path | None = None
    copy_record_path: Path | None = None
    copy_record: dict | None = None
    copy_snapshot: dict | None = None


@dataclass(frozen=True)
class SyncPlan:
    dry_run: bool
    adopt: bool
    destinations: tuple[str, ...]
    selected_discoveries: tuple[BridgeDiscovery, ...]
    actions: tuple[SyncAction, ...] = ()
    notices: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    backup_root: Path | None = None
    duplicate_skills: dict[str, tuple[Skill, ...]] = field(default_factory=dict)
    profile_name: str | None = None
    missing_include_skills: tuple[str, ...] = ()

    @property
    def has_blockers(self) -> bool:
        return bool(self.errors or self.duplicate_skills or self.conflicts)

    @property
    def conflicts(self) -> tuple[SyncAction, ...]:
        return tuple(action for action in self.actions if action.action == "conflict")

    @property
    def links(self) -> tuple[SyncAction, ...]:
        return tuple(action for action in self.actions if action.action == "link")

    @property
    def adoptions(self) -> tuple[SyncAction, ...]:
        return tuple(action for action in self.actions if action.action == "adopt")

    @property
    def repoints(self) -> tuple[SyncAction, ...]:
        return tuple(action for action in self.actions if action.action == "repoint")

    @property
    def prunes(self) -> tuple[SyncAction, ...]:
        return tuple(action for action in self.actions if action.action == "prune")

    @property
    def copies(self) -> tuple[SyncAction, ...]:
        return tuple(action for action in self.actions if action.action.startswith("copy-"))

    @property
    def skips(self) -> tuple[SyncAction, ...]:
        return tuple(action for action in self.actions if action.action == "skip")


@dataclass(frozen=True)
class RepositoryMaterialization:
    notices: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    skipped_missing_roots: tuple[str, ...] = ()

    @property
    def has_errors(self) -> bool:
        return bool(self.errors)


@dataclass(frozen=True)
class PullResult:
    error: str | None = None
    updated: bool = False


@dataclass(frozen=True)
class GitSkillChanges:
    added: tuple[str, ...] = ()
    updated: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApplyResult:
    created: tuple[str, ...] = ()
    pruned: tuple[str, ...] = ()


def materialize_repositories_for_sync(
    config: Config,
    selectors: tuple[str, ...],
    *,
    dry_run: bool,
    force_repo_refresh: bool = False,
    skip_clone_bridges: frozenset[str] = frozenset(),
    skip_pull_bridges: frozenset[str] = frozenset(),
    report_skill_changes: bool = True,
    pull_bridges: frozenset[str] | None = None,
) -> RepositoryMaterialization:
    """Clone or update selected enabled repos for sync only.

    ``pull_bridges`` limits pulls to the named bridges (a focused --skill run);
    other selected bridges are still cloned when missing but not pulled.
    """

    selected, selection_errors = select_bridge_configs(config.bridges, selectors)
    if selection_errors:
        return RepositoryMaterialization()

    groups_by_root: dict[Path, list[BridgeConfig]] = {}
    groups: list[list[BridgeConfig]] = []
    for bridge in selected:
        root = _canonical_path(bridge.path)
        if root not in groups_by_root:
            groups_by_root[root] = []
            groups.append(groups_by_root[root])
        groups_by_root[root].append(bridge)

    def materialize_group(group: list[BridgeConfig]) -> tuple[RepositoryMaterialization, ...]:
        return tuple(
            _materialize_bridge(
                config,
                bridge,
                dry_run=dry_run,
                force_repo_refresh=force_repo_refresh,
                skip_clone=bridge.name in skip_clone_bridges,
                skip_pull=bridge.name in skip_pull_bridges,
                report_skill_changes=report_skill_changes,
                focused_out=pull_bridges is not None and bridge.name not in pull_bridges,
            )
            for bridge in group
        )

    worker_count = min(config.sync.materialization_workers, len(groups))
    if worker_count <= 1:
        grouped_results = [materialize_group(group) for group in groups]
    else:
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [executor.submit(materialize_group, group) for group in groups]
            grouped_results = [future.result() for future in futures]

    notices: list[str] = []
    errors: list[str] = []
    skipped_missing_roots: list[str] = []
    for group_results in grouped_results:
        for result in group_results:
            notices.extend(result.notices)
            errors.extend(result.errors)
            skipped_missing_roots.extend(result.skipped_missing_roots)
    return RepositoryMaterialization(tuple(notices), tuple(errors), tuple(skipped_missing_roots))


def _materialize_bridge(
    config: Config,
    bridge: BridgeConfig,
    *,
    dry_run: bool,
    force_repo_refresh: bool,
    skip_clone: bool,
    skip_pull: bool,
    report_skill_changes: bool,
    focused_out: bool = False,
) -> RepositoryMaterialization:
    if not bridge.enabled:
        return RepositoryMaterialization()
    if not bridge.path.exists():
        if not bridge.repo or not config.sync.clone_if_missing:
            return RepositoryMaterialization()
        if skip_clone:
            return RepositoryMaterialization(
                notices=(f"SKIP repo {bridge.name}: clone skipped because GitHub auth was not confirmed",),
                skipped_missing_roots=(bridge.name,),
            )
        error = None if dry_run else _clone_bridge(bridge)
        return RepositoryMaterialization(
            notices=(_clone_notice(bridge, dry_run=dry_run),),
            errors=(error,) if error is not None else (),
        )
    if not bridge.path.is_dir():
        return RepositoryMaterialization()
    if not force_repo_refresh:
        branch_error = configured_branch_error(bridge)
        if branch_error is not None:
            return RepositoryMaterialization(errors=(branch_error,))
    if not config.sync.pull_before_sync:
        return RepositoryMaterialization()
    if focused_out:
        return RepositoryMaterialization(
            notices=(f"SKIP repo {bridge.name}: not pulled; it provides none of the selected skills",)
        )
    if skip_pull:
        return RepositoryMaterialization(
            notices=(f"SKIP repo {bridge.name}: pull skipped because GitHub auth was not confirmed",)
        )
    notice = _force_refresh_notice(bridge, dry_run=dry_run) if force_repo_refresh else _pull_notice(bridge, dry_run=dry_run)
    if dry_run:
        return RepositoryMaterialization(notices=(notice,))
    if not _is_git_repo_root(bridge.path):
        return RepositoryMaterialization(
            notices=(notice,),
            errors=(f"repo {bridge.name}: pull_before_sync requires a git repo: {bridge.path}",),
        )
    before = _git_revision(bridge.path)
    result = _force_refresh_bridge(bridge) if force_repo_refresh else _pull_bridge(bridge)
    if result.error is not None:
        return RepositoryMaterialization(notices=(notice,), errors=(result.error,))
    after = _git_revision(bridge.path)
    changed = result.updated if before is None or after is None else before != after
    if not changed:
        return RepositoryMaterialization(
            notices=(notice, f"UNCHANGED repo {bridge.name}: already up to date")
        )
    notices = [notice]
    if report_skill_changes and before is not None and after is not None:
        notices.extend(_skill_change_notices(bridge, git_changed_skill_names(bridge, before, after)))
    subject = "linked skills" if report_skill_changes else "linked agent files"
    notices.append(f"UPDATED repo {bridge.name}: pulled new source changes; {subject} now use the updated files")
    return RepositoryMaterialization(notices=tuple(notices))


def build_sync_plan(
    config: Config,
    selectors: tuple[str, ...],
    destination_names: tuple[str, ...],
    *,
    dry_run: bool,
    adopt: bool = False,
    include_skills: tuple[str, ...] = (),
    include_skill_filters: dict[str, tuple[str, ...]] | None = None,
    exclude_skills: tuple[str, ...] = (),
    category_filters: dict[str, tuple[str, ...]] | None = None,
    exclude_category_filters: dict[str, tuple[str, ...]] | None = None,
    preflight_notices: tuple[str, ...] = (),
    preflight_errors: tuple[str, ...] = (),
    skipped_missing_repos: tuple[str, ...] = (),
    backup_root: Path | None = None,
    profile_name: str | None = None,
    report_missing_includes: bool = True,
    managed_link_roots: tuple[Path, ...] = (),
) -> SyncPlan:
    """Build a sync plan without mutating local repos or destination paths.

    With ``report_missing_includes`` false, selected skill names this plan's
    repos lack are left in ``missing_include_skills`` for the caller to judge,
    as a multi-profile sync does across all its profiles.

    A symlink resolving under one of ``managed_link_roots`` (the outgoing lane
    of a switch) is aiskillsync's own link, so it is repointed in place
    without a backup instead of being adopted.
    """

    discoveries = discover_bridges(config)
    selected, selection_errors = select_bridges(discoveries, selectors)
    destinations, destination_errors = select_destinations(config, destination_names)
    errors = [*selection_errors, *destination_errors]
    errors.extend(preflight_errors)
    notices: list[str] = [*preflight_notices]
    skipped_missing_repo_names = set(skipped_missing_repos)
    include_skill_names = set(include_skills)
    include_skill_filters = include_skill_filters or {}
    exclude_skill_names = set(exclude_skills)
    category_filters = category_filters or {}
    exclude_category_filters = exclude_category_filters or {}
    selected_skills: list[Skill] = []

    for discovery in selected:
        bridge = discovery.bridge
        if not bridge.enabled:
            notices.append(f"SKIP repo {bridge.name}: disabled")
            continue
        if not discovery.root_exists:
            if bridge.name in skipped_missing_repo_names:
                continue
            if bridge.repo and config.sync.clone_if_missing:
                if not dry_run:
                    errors.append(
                        f"repo {bridge.name}: local path missing after clone step: {bridge.path}"
                    )
            else:
                errors.append(
                    f"repo {bridge.name}: local path missing and clone is unavailable: {bridge.path}"
                )
            continue
        if not discovery.root_is_dir:
            errors.append(f"repo {bridge.name}: local path is not a directory: {bridge.path}")
            continue
        if not discovery.exists:
            notices.append(
                f"SKIP repo {bridge.name}: local skills path missing: {discovery.skills_dir}"
            )
            continue
        if discovery.missing_skill_md:
            errors.append(
                f"repo {bridge.name}: skill dirs missing SKILL.md: "
                f"{len(discovery.missing_skill_md)}"
            )
            continue
        categories = category_filters.get(bridge.name, ())
        excluded_categories = exclude_category_filters.get(bridge.name, ())
        if (categories or excluded_categories) and bridge.skill_layout != "categorized":
            errors.append(
                f"categories can only be selected from categorized bridge {bridge.name}"
            )
            continue
        if categories == ("all",):
            categories = ()
        available_categories = {skill.category for skill in discovery.skills}
        for category in (*categories, *excluded_categories):
            if not any(category_matches(available, category) for available in available_categories):
                errors.append(
                    f"unknown category {category!r} for categorized bridge {bridge.name}"
                )
        discovered_skills = (
            (
                skill
                for skill in discovery.skills
                if any(
                    skill.category == category or skill.category.startswith(f"{category}/")
                    for category in categories
                )
            )
            if categories
            else discovery.skills
        )
        source_selected_skills = include_skill_filters.get(bridge.name, ())
        available_names = {skill.name for skill in discovery.skills}
        missing_source_skills = sorted(set(source_selected_skills) - available_names)
        if missing_source_skills:
            errors.append(
                f"repo {bridge.name}: selected skills not found: " + ", ".join(missing_source_skills)
            )
            continue
        selected_skills.extend(
            skill
            for skill in discovered_skills
            if not any(
                skill.category == category or skill.category.startswith(f"{category}/")
                for category in excluded_categories
            )
            and (not source_selected_skills or skill.name in source_selected_skills)
            and (not include_skill_names or skill.name in include_skill_names)
            and skill.name not in exclude_skill_names
        )

    selected_names = {skill.name for skill in selected_skills}
    # With no repo selected, another error already says why; a "not found"
    # on top of it only misleads.
    missing_includes = include_skill_names - selected_names if selected else set()
    if missing_includes:
        if skipped_missing_repo_names and not selected_skills:
            notices.append(
                "SKIP selected skill lookup because repo sync was skipped: "
                + ", ".join(sorted(missing_includes))
            )
            missing_includes = set()
        elif report_missing_includes:
            errors.append(missing_include_error(missing_includes))
    if exclude_skill_names:
        notices.append(
            "SKIP migration denylist: " + ", ".join(sorted(exclude_skill_names))
        )

    duplicate_skills = duplicate_skill_names(tuple(selected_skills))
    errors.extend(duplicate_destination_root_errors(config, destinations))
    for dest_name in destinations:
        dest_root = config.ai_skill_paths[dest_name]
        conflict = destination_root_conflict(dest_root)
        if conflict is not None:
            errors.append(f"destination {dest_name}: {conflict}")
        if dest_name in config.sync.copy_destinations or is_windows_destination(dest_root):
            dest_path = _canonical_path(dest_root)
            for discovery in discoveries:
                source_root = _canonical_path(discovery.bridge.path)
                if dest_path == source_root or dest_path in source_root.parents or source_root in dest_path.parents:
                    errors.append(f"copy destination {dest_root} overlaps source repo {discovery.bridge.path}")

    actions: list[SyncAction] = []
    if destinations:
        for dest_name in destinations:
            dest_root = config.ai_skill_paths[dest_name]
            copy_destination = dest_name in config.sync.copy_destinations or is_windows_destination(dest_root)
            for skill in selected_skills:
                status = classify_destination(dest_root, skill)
                if copy_destination:
                    try:
                        actions.append(_plan_copy(config.path, dest_name, dest_root, skill, status, profile_name))
                    except (OSError, ValueError) as exc:
                        errors.append(f"copy {dest_name}:{skill.name}: {exc}")
                    continue
                if managed_copies.record_path(config.path, status.path).exists():
                    errors.append(f"managed copy at {status.path}; remove it and its ownership record explicitly before changing projection mode")
                    continue
                managed_root = (
                    _managed_link_root(status.path, managed_link_roots)
                    if status.key == "unexpected-symlink"
                    else None
                )
                if status.key == "already-linked":
                    action = "skip"
                elif status.key in MUTABLE_STATUSES:
                    action = "link"
                elif managed_root is not None:
                    action = "repoint"
                    status = DestinationStatus(
                        key=status.key, label="link into the outgoing lane", path=status.path, detail=status.detail
                    )
                elif status.key in CONFLICT_STATUSES and adopt:
                    action = "adopt"
                elif status.key in CONFLICT_STATUSES:
                    action = "conflict"
                else:
                    action = "conflict"
                actions.append(
                    SyncAction(
                        destination=dest_name,
                        destination_root=dest_root,
                        skill=skill,
                        status=status,
                        action=action,
                        profile_name=profile_name,
                        managed_source_root=managed_root,
                    )
                )
            if not include_skill_names and not exclude_skill_names:
                actions.extend(_stale_managed_symlink_actions(dest_name, dest_root, selected, profile_name))
                if copy_destination:
                    try:
                        actions.extend(_stale_copy_actions(config.path, dest_name, dest_root, selected, selected_skills, profile_name))
                    except (OSError, ValueError) as exc:
                        errors.append(f"copy prune {dest_name}: {exc}")

    return SyncPlan(
        dry_run=dry_run,
        adopt=adopt,
        destinations=destinations,
        selected_discoveries=selected,
        actions=tuple(actions),
        notices=tuple(notices),
        errors=tuple(errors),
        backup_root=backup_root,
        duplicate_skills=duplicate_skills,
        profile_name=profile_name,
        missing_include_skills=tuple(sorted(missing_includes)),
    )


def _replace_symlink(path: Path, target: Path) -> None:
    """Repoint a symlink atomically: build a sibling link, then rename it over.

    The entry never disappears, so a reader sees the old target or the new one.
    """
    temporary = Path(tempfile.mktemp(prefix=f".{path.name}.", dir=path.parent))
    try:
        temporary.symlink_to(target, target_is_directory=True)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _managed_link_root(path: Path, roots: tuple[Path, ...]) -> Path | None:
    if not path.is_symlink():
        return None
    target = _canonical_path(path)
    for root in roots:
        if _is_relative_to(target, _canonical_path(root)):
            return root
    return None


def missing_include_error(names: set[str] | frozenset[str]) -> str:
    return "selected skill names not found in selected repos: " + ", ".join(sorted(names))


def _plan_copy(config_path: Path, dest_name: str, root: Path, skill: Skill,
               status: DestinationStatus, profile_name: str | None) -> SyncAction:
    source = skill.path.resolve(strict=False)
    destination = root.resolve(strict=False) / skill.name
    if source == destination or source in destination.parents or destination in source.parents:
        raise ValueError(f"source and destination overlap: {source} and {destination}")
    record_file = managed_copies.record_path(config_path, status.path)
    record = managed_copies.load_record(record_file)
    source_snapshot = managed_copies.snapshot(source, source_repo=skill.bridge.path)
    if record is not None:
        if (record["destination"] != str(destination) or record["source"] != str(source)
            or record["profile"] != profile_name):
            raise ValueError(f"managed copy ownership differs at {status.path}; inspect record {record_file}")
        if status.key != "directory-copy" or managed_copies.snapshot(status.path) != record["snapshot"]:
            raise ValueError(f"managed copy locally modified or missing: {status.path}; preserve and resolve manually")
        action = "skip" if source_snapshot == record.get("source_snapshot", record["snapshot"]) else "copy-refresh"
        status = DestinationStatus("managed-copy", "managed copy", status.path, status.detail)
    elif status.key == "missing":
        action = "copy-create"
    elif status.key == "already-linked":
        action = "copy-migrate"
    else:
        raise ValueError(f"unmanaged destination at {status.path}; move or back it up manually before copying")
    return SyncAction(dest_name, root, skill, status, action, profile_name,
                      copy_record_path=record_file, copy_record=record, copy_snapshot=source_snapshot)


def _stale_copy_actions(config_path: Path, dest_name: str, root: Path,
                        discoveries: tuple[BridgeDiscovery, ...], selected_skills: list[Skill],
                        profile_name: str | None) -> tuple[SyncAction, ...]:
    valid = {str(_canonical_path(d.skills_dir)): d for d in discoveries
             if d.bridge.enabled and d.root_exists and d.root_is_dir and d.exists and not d.missing_skill_md}
    all_names = {skill.name for d in discoveries for skill in d.skills}
    desired = {skill.name for skill in selected_skills}
    result = []
    for record_file, record in managed_copies.records(config_path):
        path = Path(record["destination"])
        if path.parent != _canonical_path(root) or record["profile"] != profile_name:
            continue
        discovery = valid.get(record["source_root"])
        if discovery is None or path.name in desired:
            continue
        if profile_name is None and path.name in all_names:
            continue
        if path.is_symlink() or not path.is_dir() or managed_copies.snapshot(path) != record["snapshot"]:
            raise ValueError(f"stale managed copy locally modified or missing: {path}; preserve and resolve manually")
        source = Path(record["source"])
        skill = Skill(path.name, discovery.bridge, source, source / "SKILL.md")
        status = DestinationStatus("stale-managed-copy", "stale managed copy", path, str(path))
        result.append(SyncAction(dest_name, root, skill, status, "copy-prune", profile_name,
                                 copy_record_path=record_file, copy_record=record))
    return tuple(result)


def select_bridges(
    discoveries: tuple[BridgeDiscovery, ...], selectors: tuple[str, ...]
) -> tuple[tuple[BridgeDiscovery, ...], tuple[str, ...]]:
    if not selectors:
        return (), ("sync requires at least one repo selector",)
    if "all" in selectors:
        if len(selectors) > 1:
            return (), ("selector 'all' cannot be combined with repo names or indexes",)
        return discoveries, ()

    selected: list[BridgeDiscovery] = []
    errors: list[str] = []
    for selector in selectors:
        if selector.isdigit():
            index = int(selector)
            if index < 1 or index > len(discoveries):
                errors.append(f"repo index out of range: {selector}")
                continue
            candidate = discoveries[index - 1]
        else:
            matches = [
                item
                for item in discoveries
                if _bridge_matches_selector(item.bridge, selector)
            ]
            if not matches:
                errors.append(f"unknown repo selector: {selector}")
                continue
            if len(matches) > 1:
                errors.append(f"ambiguous repo selector: {selector}")
                continue
            candidate = matches[0]
        if candidate not in selected:
            selected.append(candidate)
    return tuple(selected), tuple(errors)


def select_bridge_configs(
    bridges: tuple[BridgeConfig, ...], selectors: tuple[str, ...]
) -> tuple[tuple[BridgeConfig, ...], tuple[str, ...]]:
    if not selectors:
        return (), ("sync requires at least one repo selector",)
    if "all" in selectors:
        if len(selectors) > 1:
            return (), ("selector 'all' cannot be combined with repo names or indexes",)
        return bridges, ()

    selected: list[BridgeConfig] = []
    errors: list[str] = []
    for selector in selectors:
        if selector.isdigit():
            index = int(selector)
            if index < 1 or index > len(bridges):
                errors.append(f"repo index out of range: {selector}")
                continue
            candidate = bridges[index - 1]
        else:
            matches = [item for item in bridges if _bridge_matches_selector(item, selector)]
            if not matches:
                errors.append(f"unknown repo selector: {selector}")
                continue
            if len(matches) > 1:
                errors.append(f"ambiguous repo selector: {selector}")
                continue
            candidate = matches[0]
        if candidate not in selected:
            selected.append(candidate)
    return tuple(selected), tuple(errors)


def select_destinations(
    config: Config, destination_names: tuple[str, ...]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    requested = destination_names or config.sync.default_destinations
    selected: list[str] = []
    errors: list[str] = []
    for name in requested:
        destination = _resolve_destination_alias(config, name)
        if destination not in config.ai_skill_paths:
            errors.append(f"unknown destination: {name}")
            continue
        if destination not in selected:
            selected.append(destination)
    if not selected and not errors:
        errors.append("no destinations selected")
    return tuple(selected), tuple(errors)


def _resolve_destination_alias(config: Config, name: str) -> str:
    if name == "openclaw" and "ghost" in config.ai_skill_paths:
        return "ghost"
    if name == "ghost" and "ghost" not in config.ai_skill_paths and "openclaw" in config.ai_skill_paths:
        return "openclaw"
    return name


def _bridge_matches_selector(bridge: BridgeConfig, selector: str) -> bool:
    if bridge.name == selector:
        return True
    if bridge.repo is None:
        return False
    return _normalize_repo_url(bridge.repo) == _normalize_repo_url(selector)


def _normalize_repo_url(value: str) -> str:
    return value.strip().rstrip("/")


def apply_sync_plan(plan: SyncPlan) -> ApplyResult:
    """Create missing symlinks, prune stale managed symlinks, and adopt when requested."""

    if plan.has_blockers:
        raise ValueError("cannot apply a sync plan with blockers")
    if plan.adoptions and plan.backup_root is None:
        raise ValueError("adoption requires a backup root")

    created: list[str] = []
    pruned: list[str] = []
    seen_action_paths: dict[Path, SyncAction] = {}
    for action in (*plan.links, *plan.adoptions, *plan.repoints, *plan.prunes, *plan.copies):
        action_path = _destination_action_path(action.status.path)
        previous = seen_action_paths.get(action_path)
        if previous is not None:
            raise ValueError(
                "duplicate destination action path: "
                f"{previous.destination}:{previous.skill.name} and "
                f"{action.destination}:{action.skill.name} -> {action_path}"
            )
        seen_action_paths[action_path] = action
    for dest_root in {
        action.destination_root
        for action in (*plan.links, *plan.adoptions, *plan.repoints, *plan.prunes, *plan.copies)
    }:
        conflict = destination_root_conflict(dest_root)
        if conflict is not None:
            raise ValueError(conflict)
    for action in plan.links:
        current = classify_destination(action.destination_root, action.skill)
        if current.key != "missing":
            raise ValueError(
                f"destination changed before apply: {action.destination}:{action.skill.name} "
                f"is now {current.label}"
            )
    for action in plan.adoptions:
        current = classify_destination(action.destination_root, action.skill)
        if current.key not in CONFLICT_STATUSES:
            raise ValueError(
                f"destination changed before adoption: {action.destination}:{action.skill.name} "
                f"is now {current.label}"
            )
    for action in plan.prunes:
        if not _is_stale_managed_symlink(action):
            raise ValueError(
                f"destination changed before prune: {action.destination}:{action.skill.name} "
                f"is no longer a stale managed symlink"
            )
    for action in plan.repoints:
        assert action.managed_source_root is not None
        if _managed_link_root(action.status.path, (action.managed_source_root,)) is None:
            raise ValueError(
                f"destination changed before repoint: {action.destination}:{action.skill.name} "
                f"no longer links into {action.managed_source_root}"
            )
    # The receipt goes first: if a later step fails, it still says what was
    # about to move and where its backup belongs.
    if plan.adoptions:
        write_adoption_receipt(plan)
    # Retire legacy link ownership before a copy may supersede or remove it.
    # A failed manifest write must block the corresponding filesystem mutation.
    for action in plan.actions:
        if action.copy_record_path is not None and action.status.key == "managed-copy" and action.action == "skip":
            _forget_copy_profile_links(action)
    for action in plan.copies:
        _forget_copy_profile_links(action)
        managed_copies.apply_copy(action)
        (pruned if action.action == "copy-prune" else created).append(f"{action.destination}:{action.skill.name}")
    for action in plan.adoptions:
        backup_path = _backup_path(plan.backup_root, action)
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(action.status.path), str(backup_path))
    for action in plan.prunes:
        action.status.path.unlink()
        pruned.append(f"{action.destination}:{action.skill.name}")
    for action in plan.repoints:
        _replace_symlink(action.status.path, action.skill.path)
        created.append(f"{action.destination}:{action.skill.name}")
    for action in plan.links:
        action.destination_root.mkdir(parents=True, exist_ok=True)
        action.status.path.symlink_to(action.skill.path, target_is_directory=True)
        created.append(f"{action.destination}:{action.skill.name}")
    for action in plan.adoptions:
        action.destination_root.mkdir(parents=True, exist_ok=True)
        action.status.path.symlink_to(action.skill.path, target_is_directory=True)
        created.append(f"{action.destination}:{action.skill.name}")
    return ApplyResult(created=tuple(created), pruned=tuple(pruned))


def projection_manifest_path(config_path: Path) -> Path:
    """Return the per-user projection state kept beside the selected config."""

    return config_path.parent / "profile-projections.json"


def _forget_copy_profile_links(action: SyncAction) -> None:
    """Retire all profile link claims at an entry before copy ownership takes over."""
    assert action.copy_record_path is not None
    path = action.copy_record_path.parent.parent / "profile-projections.json"
    if not path.exists():
        return
    manifest = _load_projection_manifest(path)
    key = (_canonical_path(action.destination_root), action.skill.name)
    changed = False
    for profile, records in manifest["profiles"].items():
        retained = [record for record in records
                    if (Path(record["destination_root"]), record["entry"]) != key]
        if retained != records:
            manifest["profiles"][profile] = retained
            changed = True
    if changed:
        atomic_write_text(path, json.dumps(manifest, indent=2, sort_keys=True) + "\n")


def add_profile_manifest_prunes(plan: SyncPlan, config_path: Path) -> SyncPlan:
    """Add safe stale-entry prunes for a profile's previously recorded projection."""

    if plan.profile_name is None:
        return plan
    manifest = _load_projection_manifest(projection_manifest_path(config_path))
    desired = {
        (_canonical_path(action.destination_root), action.skill.name)
        for action in plan.actions
        if action.action in {"link", "skip", "adopt", "repoint", "copy-create", "copy-refresh", "copy-migrate"}
    }
    existing_paths = {_destination_action_path(action.status.path) for action in plan.prunes}
    stale_actions: list[SyncAction] = []
    for record in manifest.get("profiles", {}).get(plan.profile_name, []):
        destination_root = Path(record["destination_root"])
        entry = record["entry"]
        target = Path(record["target"])
        source_root = Path(record["source_root"])
        if (_canonical_path(destination_root), entry) in desired:
            continue
        entry_path = destination_root / entry
        if _destination_action_path(entry_path) in existing_paths:
            continue
        if not entry_path.is_symlink() or _canonical_path(entry_path) != target:
            continue
        if not _is_relative_to(target, source_root):
            continue
        bridge = BridgeConfig(name=plan.profile_name, repo=None, path=source_root, skills_path=".")
        stale_actions.append(
            SyncAction(
                destination=plan.profile_name,
                destination_root=destination_root,
                skill=Skill(name=entry, bridge=bridge, path=target, skill_md=target / "SKILL.md"),
                status=DestinationStatus(
                    key="profile-stale-managed-symlink",
                    label="profile stale managed symlink",
                    path=entry_path,
                    detail=f"{entry_path} -> {entry_path.readlink()}",
                ),
                action="prune",
                profile_name=plan.profile_name,
                managed_source_root=source_root,
            )
        )
    return SyncPlan(
        dry_run=plan.dry_run,
        adopt=plan.adopt,
        destinations=plan.destinations,
        selected_discoveries=plan.selected_discoveries,
        actions=(*plan.actions, *stale_actions),
        notices=plan.notices,
        errors=plan.errors,
        backup_root=plan.backup_root,
        duplicate_skills=plan.duplicate_skills,
        profile_name=plan.profile_name,
    )


def remove_pruned_profile_manifest_records(plan: SyncPlan, config_path: Path) -> None:
    """Forget only manifest entries whose recorded symlink was actually removed."""

    pruned_by_profile: dict[str, set[tuple[Path, str]]] = {}
    for action in plan.prunes:
        if action.profile_name is not None:
            pruned_by_profile.setdefault(action.profile_name, set()).add(
                (_canonical_path(action.destination_root), action.skill.name)
            )
    if not pruned_by_profile:
        return
    path = projection_manifest_path(config_path)
    manifest = _load_projection_manifest(path)
    for profile_name, pruned in pruned_by_profile.items():
        records = manifest["profiles"].get(profile_name, [])
        manifest["profiles"][profile_name] = [
            record for record in records
            if (Path(record["destination_root"]), record["entry"]) not in pruned
        ]
    atomic_write_text(path, json.dumps(manifest, indent=2, sort_keys=True) + "\n")

def update_profile_projection_manifest(plan: SyncPlan, config_path: Path) -> None:
    """Persist a profile's successful projection after all destination actions succeed."""

    if plan.profile_name is None:
        for profile_name in {action.profile_name for action in plan.actions if action.profile_name is not None}:
            update_profile_projection_manifest(
                SyncPlan(
                    dry_run=plan.dry_run,
                    adopt=plan.adopt,
                    destinations=plan.destinations,
                    selected_discoveries=plan.selected_discoveries,
                    actions=tuple(action for action in plan.actions if action.profile_name == profile_name),
                    profile_name=profile_name,
                ),
                config_path,
            )
        return
    path = projection_manifest_path(config_path)
    manifest = _load_projection_manifest(path)
    profiles = manifest.setdefault("profiles", {})
    records = profiles.setdefault(plan.profile_name, [])
    pruned = {(_canonical_path(action.destination_root), action.skill.name) for action in plan.prunes}
    desired = [
        {
            "destination_root": str(_canonical_path(action.destination_root)),
            "entry": action.skill.name,
            "target": str(_canonical_path(action.skill.path)),
            "source_root": str(_canonical_path(action.skill.bridge.skills_dir)),
        }
        for action in plan.actions
        if action.action in {"link", "skip", "adopt", "repoint"} and action.status.key != "managed-copy"
    ]
    desired_keys = {(Path(record["destination_root"]), record["entry"]) for record in desired}
    retained = [
        record for record in records
        if (Path(record["destination_root"]), record["entry"]) not in pruned
        and (Path(record["destination_root"]), record["entry"]) not in desired_keys
    ]
    updated = [*retained, *desired]
    if records != updated:
        profiles[plan.profile_name] = updated
        atomic_write_text(path, json.dumps(manifest, indent=2, sort_keys=True) + "\n")


def _load_projection_manifest(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": 1, "profiles": {}}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not read profile projection manifest {path}: {exc}") from exc
    if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("profiles"), dict):
        raise ValueError(f"invalid profile projection manifest: {path}")
    for records in value["profiles"].values():
        if not isinstance(records, list) or any(
            not isinstance(record, dict)
            or not all(isinstance(record.get(key), str) and record[key] for key in ("destination_root", "entry", "target", "source_root"))
            for record in records
        ):
            raise ValueError(f"invalid profile projection manifest: {path}")
    return value


def apply_prune_actions(plan: SyncPlan) -> tuple[str, ...]:
    """Remove stale managed symlinks even when unrelated sync blockers exist."""

    pruned: list[str] = []
    seen_action_paths: dict[Path, SyncAction] = {}
    for action in plan.prunes:
        action_path = _destination_action_path(action.status.path)
        previous = seen_action_paths.get(action_path)
        if previous is not None:
            raise ValueError(
                "duplicate prune action path: "
                f"{previous.destination}:{previous.skill.name} and "
                f"{action.destination}:{action.skill.name} -> {action_path}"
            )
        seen_action_paths[action_path] = action
    for dest_root in {action.destination_root for action in plan.prunes}:
        conflict = destination_root_conflict(dest_root)
        if conflict is not None:
            raise ValueError(conflict)
    for action in plan.prunes:
        if not _is_stale_managed_symlink(action):
            raise ValueError(
                f"destination changed before prune: {action.destination}:{action.skill.name} "
                f"is no longer a stale managed symlink"
            )
    for action in plan.prunes:
        action.status.path.unlink()
        pruned.append(f"{action.destination}:{action.skill.name}")
    return tuple(pruned)


def _stale_managed_symlink_actions(
    dest_name: str, dest_root: Path, discoveries: tuple[BridgeDiscovery, ...], profile_name: str | None = None
) -> tuple[SyncAction, ...]:
    if not dest_root.is_dir():
        return ()

    managed_roots: dict[Path, BridgeDiscovery] = {}
    current_names_by_root: dict[Path, frozenset[str]] = {}
    for discovery in discoveries:
        if (
            not discovery.bridge.enabled
            or not discovery.root_exists
            or not discovery.root_is_dir
            or not discovery.exists
            or discovery.missing_skill_md
        ):
            continue
        root = _canonical_path(discovery.skills_dir)
        managed_roots[root] = discovery
        current_names_by_root[root] = frozenset(skill.name for skill in discovery.skills)

    if not managed_roots:
        return ()

    all_current_names = frozenset(
        name for names in current_names_by_root.values() for name in names
    )
    actions: list[SyncAction] = []
    for entry in sorted(dest_root.iterdir(), key=lambda item: item.name):
        if not entry.is_symlink():
            continue
        if entry.name in all_current_names:
            continue
        target = _canonical_path(entry)
        for root, discovery in managed_roots.items():
            if not _is_relative_to(target, root):
                continue
            if entry.name in current_names_by_root[root]:
                break
            skill = Skill(
                name=entry.name,
                bridge=discovery.bridge,
                path=target,
                skill_md=target / "SKILL.md",
            )
            actions.append(
                SyncAction(
                    destination=dest_name,
                    destination_root=dest_root,
                    skill=skill,
                    status=DestinationStatus(
                        key="stale-managed-symlink",
                        label="stale managed symlink",
                        path=entry,
                        detail=f"{entry} -> {entry.readlink()}",
                    ),
                    action="prune",
                    profile_name=profile_name,
                )
            )
            break
    return tuple(actions)


def _is_stale_managed_symlink(action: SyncAction) -> bool:
    path = action.status.path
    if not path.is_symlink():
        return False
    if action.managed_source_root is not None:
        return _canonical_path(path) == _canonical_path(action.skill.path) and _is_relative_to(
            _canonical_path(action.skill.path), _canonical_path(action.managed_source_root)
        )
    target = _canonical_path(path)
    skills_root = _canonical_path(action.skill.bridge.skills_dir)
    current_source = skills_root / path.name / "SKILL.md"
    return _is_relative_to(target, skills_root) and not current_source.is_file()


def _destination_action_path(path: Path) -> Path:
    expanded = path.expanduser()
    if expanded.is_absolute():
        return expanded
    return Path.cwd() / expanded


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def make_backup_root() -> Path:
    """A fresh backup directory in durable per-user state, not a cache."""

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return Path.home() / ".local" / "state" / "aiskillsync" / "backups" / timestamp


ADOPTION_RECEIPT_NAME = "receipt.json"


def tree_digest(path: Path, unreadable: list[str] | None = None) -> str:
    """sha256 over a tree's relative names, entry kinds, and file bytes.

    Symlinks are recorded by their link text and never followed, so a copy
    and its source digest equally only when their contents match. A file or
    directory that cannot be read is hashed as a marker and its relative path
    ("." for the root) appended to ``unreadable`` instead of raising: a backup
    can still move it, so the digest must not block the adoption.
    """

    digest = hashlib.sha256()

    def mark_unreadable(name: bytes, relative: str) -> None:
        digest.update(b"U " + name + b"\n")
        if unreadable is not None:
            unreadable.append(relative or ".")

    def add(entry: Path, relative: str) -> None:
        name = relative.encode("utf-8", "surrogateescape")
        if entry.is_symlink():
            digest.update(b"L " + name + b" " + os.fsencode(os.readlink(entry)) + b"\n")
        elif entry.is_dir():
            try:
                children = sorted(entry.iterdir(), key=lambda item: item.name)
            except OSError:
                mark_unreadable(name, relative)
                return
            digest.update(b"D " + name + b"\n")
            for child in children:
                add(child, f"{relative}/{child.name}" if relative else child.name)
        elif entry.is_file():
            file_digest = hashlib.sha256()
            try:
                with entry.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1 << 20), b""):
                        file_digest.update(chunk)
            except OSError:
                mark_unreadable(name, relative)
                return
            digest.update(b"F " + name + b" " + file_digest.hexdigest().encode() + b"\n")
        else:
            # Sockets and FIFOs: record presence only; reading could block.
            digest.update(b"O " + name + b"\n")

    add(path, "")
    return digest.hexdigest()


def _adoption_receipt_entry(plan: SyncPlan, action: SyncAction) -> dict[str, Any]:
    former = action.status.path
    source_unreadable: list[str] = []
    source_digest = tree_digest(action.skill.path, source_unreadable)
    entry: dict[str, Any] = {
        "destination": action.destination,
        "skill": action.skill.name,
        "former_path": str(former),
        "backup_path": str(_backup_path(plan.backup_root, action)),
        "source_bridge": action.skill.bridge.name,
        "source_path": str(action.skill.path),
        "source_sha256": source_digest,
        "profile": action.profile_name,
    }
    if former.is_symlink():
        entry.update(kind="symlink", symlink_target=os.readlink(former), sha256=None,
                     unreadable=[], identical_to_source=False)
    else:
        unreadable: list[str] = []
        former_digest = tree_digest(former, unreadable)
        entry.update(
            kind="directory" if former.is_dir() else "file",
            symlink_target=None,
            sha256=former_digest,
            # Paths the digest could not read; the copy is still backed up whole.
            unreadable=unreadable,
            # Identity is only claimed when both sides were read in full.
            identical_to_source=(former.is_dir() and former_digest == source_digest
                                 and not unreadable and not source_unreadable),
        )
    return entry


def write_adoption_receipt(plan: SyncPlan) -> Path:
    """Record what each adoption will move, written before anything is moved."""

    assert plan.backup_root is not None
    receipt = {
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "aiskillsync_version": __version__,
        "backup_root": str(plan.backup_root),
        "entries": [_adoption_receipt_entry(plan, action) for action in plan.adoptions],
    }
    path = plan.backup_root / ADOPTION_RECEIPT_NAME
    if path.exists() or path.is_symlink():
        raise ValueError(f"adoption receipt already exists: {path}")
    atomic_write_text(path, json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    return path


def _backup_path(backup_root: Path | None, action: SyncAction) -> Path:
    if backup_root is None:
        raise ValueError("backup root is required")
    return backup_root / action.destination / action.skill.name


def duplicate_destination_root_errors(
    config: Config, destinations: tuple[str, ...]
) -> tuple[str, ...]:
    by_root: dict[Path, list[str]] = {}
    for name in destinations:
        root = config.ai_skill_paths[name]
        by_root.setdefault(_canonical_path(root), []).append(name)
    return tuple(
        "selected destinations share root path "
        f"{root}: {', '.join(names)}"
        for root, names in sorted(by_root.items(), key=lambda item: str(item[0]))
        if len(names) > 1
    )


def destination_root_conflict(path: Path) -> str | None:
    for ancestor in _paths_to_check(path):
        if (ancestor.exists() or ancestor.is_symlink()) and not ancestor.is_dir():
            if ancestor == path:
                return f"root path is not a directory: {path}"
            return f"root path has non-directory ancestor: {ancestor}"
    return None


def _paths_to_check(path: Path) -> tuple[Path, ...]:
    return (*path.parents, path)


def _canonical_path(path: Path) -> Path:
    try:
        return path.resolve(strict=False)
    except OSError:
        return path.absolute()


def configured_branch_error(bridge: BridgeConfig) -> str | None:
    """Return an error when a branch-pinned bridge is not on its configured branch."""
    if bridge.branch is None:
        return None
    if not _is_git_repo_root(bridge.path):
        return f"repo {bridge.name}: configured branch {bridge.branch!r} requires a git checkout: {bridge.path}"
    result = subprocess.run(
        ["git", "-C", str(bridge.path), "symbolic-ref", "--quiet", "--short", "HEAD"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        return f"repo {bridge.name}: configured branch {bridge.branch!r} but checkout is detached"
    actual = result.stdout.strip()
    if actual != bridge.branch:
        return f"repo {bridge.name}: configured branch {bridge.branch!r} but checked out {actual!r}"
    return None


def _clone_bridge(bridge: BridgeConfig) -> str | None:
    command = ["git", "clone"]
    if bridge.branch:
        command.extend(["--branch", bridge.branch])
    command.extend([bridge.repo or "", str(bridge.path)])
    try:
        bridge.path.parent.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            command,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        return f"repo {bridge.name}: git clone failed to start: {exc}"
    if result.returncode != 0:
        return (
            f"repo {bridge.name}: git clone failed with exit {result.returncode}: "
            f"{_command_output(result)}"
        )
    return None


def _pull_bridge(bridge: BridgeConfig) -> PullResult:
    command = ["git", "-C", str(bridge.path), "pull", "--ff-only"]
    try:
        result = subprocess.run(
            command,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        return PullResult(error=f"repo {bridge.name}: git pull --ff-only failed to start: {exc}")
    if result.returncode != 0:
        return PullResult(
            error=(
                f"repo {bridge.name}: git pull --ff-only failed with exit "
                f"{result.returncode}: {_command_output(result)}"
            )
        )
    return PullResult(updated=_pull_output_indicates_update(result))


def _force_refresh_bridge(bridge: BridgeConfig) -> PullResult:
    fetch_command = ["git", "-C", str(bridge.path), "fetch", "--prune"]
    reset_target = _reset_target(bridge)
    reset_command = ["git", "-C", str(bridge.path), "reset", "--hard", reset_target]
    clean_command = ["git", "-C", str(bridge.path), "clean", "-fd"]
    outputs: list[str] = []
    for command, label in (
        (fetch_command, "git fetch --prune"),
        (reset_command, f"git reset --hard {reset_target}"),
        (clean_command, "git clean -fd"),
    ):
        try:
            result = subprocess.run(
                command,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        except OSError as exc:
            return PullResult(error=f"repo {bridge.name}: {label} failed to start: {exc}")
        outputs.append(f"{result.stdout}\n{result.stderr}")
        if result.returncode != 0:
            return PullResult(
                error=(
                    f"repo {bridge.name}: {label} failed with exit "
                    f"{result.returncode}: {_command_output(result)}"
                )
            )
    return PullResult(updated=_force_refresh_output_indicates_update(tuple(outputs)))


def _reset_target(bridge: BridgeConfig) -> str:
    if bridge.branch:
        return f"origin/{bridge.branch}"
    return "@{upstream}"


def _pull_output_indicates_update(result: subprocess.CompletedProcess[str]) -> bool:
    output = f"{result.stdout}\n{result.stderr}".lower()
    unchanged_markers = (
        "already up to date",
        "already up-to-date",
        "up to date.",
        "up-to-date.",
    )
    if any(marker in output for marker in unchanged_markers):
        return False
    return bool(output.strip())


def _force_refresh_output_indicates_update(outputs: tuple[str, ...]) -> bool:
    output = "\n".join(outputs).lower()
    unchanged_markers = (
        "already up to date",
        "already up-to-date",
        "head is now at",
    )
    if any(marker in output for marker in unchanged_markers):
        return False
    return bool(output.strip())


def _skill_change_notices(bridge: BridgeConfig, changes: GitSkillChanges) -> tuple[str, ...]:
    notices: list[str] = []
    if changes.added:
        notices.append(f"ADDED skills in repo {bridge.name}: {', '.join(changes.added)}")
    if changes.updated:
        notices.append(f"UPDATED skills in repo {bridge.name}: {', '.join(changes.updated)}")
    if changes.removed:
        notices.append(f"REMOVED skills in repo {bridge.name}: {', '.join(changes.removed)}")
    return tuple(notices)


def git_changed_skill_names(bridge: BridgeConfig, before: str, after: str) -> GitSkillChanges:
    """Classify top-level skill changes from Git paths without recursively hashing content."""
    result = subprocess.run(
        ["git", "-C", str(bridge.path), "diff", "--name-status", before, after, "--", bridge.skills_path],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        return GitSkillChanges()
    added: set[str] = set()
    updated: set[str] = set()
    removed: set[str] = set()
    prefix = f"{Path(bridge.skills_path).as_posix().rstrip('/')}/"
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) < 2:
            continue
        status, paths = fields[0], fields[1:]
        for path in paths:
            if not path.startswith(prefix):
                continue
            name = path[len(prefix):].split("/", 1)[0]
            if not name:
                continue
            if status.startswith("A"):
                added.add(name)
            elif status.startswith("D"):
                removed.add(name)
            else:
                updated.add(name)
    updated.difference_update(added | removed)
    return GitSkillChanges(tuple(sorted(added)), tuple(sorted(updated)), tuple(sorted(removed)))


def _git_revision(path: Path) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        return None
    revision = result.stdout.strip()
    return revision or None


@dataclass(frozen=True)
class GitCheckoutState:
    branch: str | None
    dirty_paths: int
    upstream: str | None = None
    ahead: int = 0
    behind: int = 0
    error: str | None = None


def _git_run(path: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            # Read-only: never take the index lock in a checkout others may use.
            ["git", "--no-optional-locks", "-C", str(path), *args],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError:
        return None


def _git_failure(args: str, result: subprocess.CompletedProcess[str] | None) -> GitCheckoutState:
    detail = "could not run git" if result is None else (result.stderr.strip().splitlines() or [f"exit {result.returncode}"])[0]
    return GitCheckoutState(branch=None, dirty_paths=0, error=f"git {args} failed: {detail}")


def git_checkout_state(path: Path) -> GitCheckoutState | None:
    """Local-only git state of a source checkout; never fetches.

    Ahead/behind compare against the upstream tracking ref as of the last
    fetch. None when ``path`` is not a git checkout root. A git failure is
    returned in ``error`` so it is never mistaken for a clean tree or a
    detached HEAD.
    """

    if not _is_git_repo_root(path):
        return None
    status = _git_run(path, "status", "--porcelain")
    if status is None or status.returncode != 0:
        return _git_failure("status", status)
    head = _git_run(path, "symbolic-ref", "--quiet", "--short", "HEAD")
    if head is None or head.returncode not in (0, 1):
        # With --quiet, exit 1 means only "HEAD is detached".
        return _git_failure("symbolic-ref", head)
    branch = head.stdout.strip() if head.returncode == 0 else None
    # Fails with no upstream (or a detached HEAD), which is not an error here.
    upstream_run = _git_run(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    upstream = upstream_run.stdout.strip() if upstream_run and upstream_run.returncode == 0 else None
    ahead = behind = 0
    if upstream:
        counts = _git_run(path, "rev-list", "--left-right", "--count", "HEAD...@{upstream}")
        if counts is None or counts.returncode != 0:
            return _git_failure("rev-list", counts)
        ahead, behind = (int(value) for value in counts.stdout.split())
    return GitCheckoutState(
        branch=branch,
        dirty_paths=len(status.stdout.splitlines()),
        upstream=upstream,
        ahead=ahead,
        behind=behind,
    )


def _is_git_repo_root(path: Path) -> bool:
    if not (path / ".git").exists():
        return False
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError:
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def _clone_notice(bridge: BridgeConfig, *, dry_run: bool) -> str:
    verb = "PLAN" if dry_run else "CLONE"
    branch = f" --branch {bridge.branch}" if bridge.branch else ""
    return (
        f"{verb} repo {bridge.name}: git clone{branch} "
        f"{_redact_repo_url(bridge.repo or '')} {bridge.path}"
    )


def _pull_notice(bridge: BridgeConfig, *, dry_run: bool) -> str:
    verb = "PLAN" if dry_run else "PULL"
    return f"{verb} repo {bridge.name}: git -C {bridge.path} pull --ff-only"


def _force_refresh_notice(bridge: BridgeConfig, *, dry_run: bool) -> str:
    verb = "PLAN" if dry_run else "FORCE"
    reset_target = _reset_target(bridge)
    return (
        f"{verb} repo {bridge.name}: git -C {bridge.path} fetch --prune && "
        f"git -C {bridge.path} reset --hard {reset_target} && "
        f"git -C {bridge.path} clean -fd"
    )


def _command_output(result: subprocess.CompletedProcess[str]) -> str:
    text = (result.stderr or result.stdout or "").strip()
    if not text:
        return "no output"
    return _redact_url_credentials(text.splitlines()[0])


def _redact_repo_url(value: str) -> str:
    parsed = urlparse(value)
    if not parsed.scheme or not parsed.netloc:
        return value
    if parsed.username is None and parsed.password is None:
        return value

    hostname = parsed.hostname or ""
    netloc = hostname
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return parsed._replace(netloc=netloc).geturl()


def _redact_url_credentials(text: str) -> str:
    return re.sub(r"([a-z][a-z0-9+.-]*://)[^/\s@]+@", r"\1", text, flags=re.IGNORECASE)
