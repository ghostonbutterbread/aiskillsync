"""Bridge, skill, and destination discovery."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .config import BridgeConfig, Config


@dataclass(frozen=True)
class Skill:
    name: str
    bridge: BridgeConfig
    path: Path
    skill_md: Path
    category: str = ""


@dataclass(frozen=True)
class BridgeDiscovery:
    bridge: BridgeConfig
    exists: bool
    skills_dir: Path
    root_exists: bool
    root_is_dir: bool
    skills: tuple[Skill, ...] = ()
    missing_skill_md: tuple[Path, ...] = ()


@dataclass(frozen=True)
class DestinationStatus:
    key: str
    label: str
    path: Path
    detail: str


@dataclass(frozen=True)
class DoctorReport:
    bridge_discoveries: tuple[BridgeDiscovery, ...]
    duplicate_bridge_names: tuple[str, ...] = ()
    duplicate_skill_names: dict[str, tuple[Skill, ...]] = field(default_factory=dict)
    missing_default_destinations: tuple[str, ...] = ()
    profile_selector_errors: tuple[str, ...] = ()

    @property
    def has_errors(self) -> bool:
        if self.duplicate_bridge_names or self.duplicate_skill_names:
            return True
        if self.missing_default_destinations or self.profile_selector_errors:
            return True
        for discovery in self.bridge_discoveries:
            if discovery.bridge.enabled:
                if not discovery.bridge.skills_path:
                    return True
                if discovery.root_exists and not discovery.root_is_dir:
                    return True
                if discovery.exists and discovery.missing_skill_md:
                    return True
                if not discovery.root_exists and not discovery.bridge.repo:
                    return True
        return False



def _is_reserved(path: Path, skills_dir: Path) -> bool:
    """True when any path component under the skills root starts with "_".

    Underscore-prefixed directories are a repository convention for material
    that is kept but is not a skill: archives, retained history, batch and run
    folders. Scanning them as skills reports a missing SKILL.md and blocks the
    whole sync, and in a categorized layout it projects retired skills as live
    ones under an "_archive" category.
    """
    try:
        parts = path.relative_to(skills_dir).parts
    except ValueError:
        return False
    return any(part.startswith("_") for part in parts)

def discover_bridges(config: Config) -> tuple[BridgeDiscovery, ...]:
    discoveries: list[BridgeDiscovery] = []
    for bridge in config.bridges:
        skills_dir = bridge.skills_dir
        root_exists = bridge.path.exists()
        root_is_dir = bridge.path.is_dir()
        if not skills_dir.is_dir():
            discoveries.append(
                BridgeDiscovery(
                    bridge=bridge,
                    exists=False,
                    skills_dir=skills_dir,
                    root_exists=root_exists,
                    root_is_dir=root_is_dir,
                )
            )
            continue

        skills: list[Skill] = []
        missing_skill_md: list[Path] = []
        if bridge.skill_layout == "categorized":
            candidates = (
                skill_md
                for skill_md in skills_dir.rglob("SKILL.md")
                if not _is_reserved(skill_md.parent, skills_dir)
            )
        else:
            candidates = (
                child / "SKILL.md"
                for child in skills_dir.iterdir()
                if child.is_dir() and not child.name.startswith("_")
            )
        for skill_md in sorted(candidates, key=lambda item: str(item)):
            child = skill_md.parent
            if skill_md.is_file():
                skills.append(
                    Skill(
                        name=child.name,
                        bridge=bridge,
                        path=child.resolve(),
                        skill_md=skill_md.resolve(),
                        category=str(child.relative_to(skills_dir).parent) if bridge.skill_layout == "categorized" else "",
                    )
                )
            else:
                missing_skill_md.append(child)
        discoveries.append(
            BridgeDiscovery(
                bridge=bridge,
                exists=True,
                skills_dir=skills_dir,
                root_exists=root_exists,
                root_is_dir=root_is_dir,
                skills=tuple(skills),
                missing_skill_md=tuple(missing_skill_md),
            )
        )
    return tuple(discoveries)


def enabled_skills(discoveries: tuple[BridgeDiscovery, ...]) -> tuple[Skill, ...]:
    return tuple(
        skill
        for discovery in discoveries
        if discovery.bridge.enabled
        for skill in discovery.skills
    )


def duplicate_bridge_names(config: Config) -> tuple[str, ...]:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for bridge in config.bridges:
        if bridge.name in seen:
            duplicates.add(bridge.name)
        seen.add(bridge.name)
    return tuple(sorted(duplicates))


def duplicate_skill_names(skills: tuple[Skill, ...]) -> dict[str, tuple[Skill, ...]]:
    by_name: dict[str, list[Skill]] = {}
    for skill in skills:
        by_name.setdefault(skill.name, []).append(skill)
    return {
        name: tuple(candidates)
        for name, candidates in sorted(by_name.items())
        if len(candidates) > 1
    }


def classify_destination(destination_root: Path, skill: Skill) -> DestinationStatus:
    path = destination_root / skill.name
    if path.is_symlink():
        target = path.readlink()
        resolved = (path.parent / target).resolve()
        if resolved == skill.path:
            return DestinationStatus(
                key="already-linked",
                label="already linked to correct source",
                path=path,
                detail=f"{path} -> {target}",
            )
        return DestinationStatus(
            key="unexpected-symlink",
            label="symlink to unexpected target",
            path=path,
            detail=f"{path} -> {target}",
        )

    if not path.exists():
        return DestinationStatus(
            key="missing",
            label="missing",
            path=path,
            detail=str(path),
        )

    if path.is_dir():
        return DestinationStatus(
            key="directory-copy",
            label="regular directory/copy",
            path=path,
            detail=str(path),
        )

    return DestinationStatus(
        key="path-conflict",
        label="non-directory path conflict",
        path=path,
        detail=str(path),
    )


def destination_summary(
    destinations: dict[str, Path], skills: tuple[Skill, ...]
) -> dict[str, dict[str, int]]:
    summary: dict[str, dict[str, int]] = {}
    for dest_name, dest_path in destinations.items():
        counts: dict[str, int] = {}
        for skill in skills:
            status = classify_destination(dest_path, skill)
            counts[status.key] = counts.get(status.key, 0) + 1
        summary[dest_name] = counts
    return summary


def category_matches(category: str, selector: str) -> bool:
    """True when a skill category is the selected category or nested under it."""

    return category == selector or category.startswith(f"{selector}/")


def profile_selector_errors(
    config: Config, discoveries: tuple[BridgeDiscovery, ...]
) -> tuple[str, ...]:
    """Profile source selectors that sync would reject for the discovered skills.

    Bridges that are disabled, inactive lanes, or not yet on disk are skipped:
    there is nothing to compare against, and the bridge checks report them.
    """

    by_name = {discovery.bridge.name: discovery for discovery in discoveries}
    errors: list[str] = []
    for profile in config.profile_sets:
        for source in profile.sources:
            discovery = by_name.get(source.bridge)
            if discovery is None or not discovery.bridge.enabled or not discovery.exists:
                continue
            prefix = f"profile {profile.name} source {source.bridge}:"
            if (source.include_categories or source.exclude_categories) and (
                discovery.bridge.skill_layout != "categorized"
            ):
                errors.append(f"{prefix} categories can only be selected from a categorized bridge")
                continue
            included = () if source.include_categories == ("all",) else source.include_categories
            available = {skill.category for skill in discovery.skills}
            for selector in (*included, *source.exclude_categories):
                if not any(category_matches(category, selector) for category in available):
                    errors.append(f"{prefix} unknown category {selector!r}")
            missing_skills = sorted(set(source.include_skills) - {skill.name for skill in discovery.skills})
            if missing_skills:
                errors.append(f"{prefix} selected skills not found: " + ", ".join(missing_skills))
    return tuple(errors)


def build_doctor_report(config: Config) -> DoctorReport:
    discoveries = discover_bridges(config)
    skills = enabled_skills(discoveries)
    missing_default_destinations = tuple(
        dest for dest in config.sync.default_destinations if dest not in config.ai_skill_paths
    )
    return DoctorReport(
        bridge_discoveries=discoveries,
        duplicate_bridge_names=duplicate_bridge_names(config),
        duplicate_skill_names=duplicate_skill_names(skills),
        missing_default_destinations=missing_default_destinations,
        profile_selector_errors=profile_selector_errors(config, discoveries),
    )
