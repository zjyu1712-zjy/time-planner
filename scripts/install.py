#!/usr/bin/env python3
"""Install the Time Planner skill and optional native app, preserving previous versions."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import plistlib
import shutil
import tempfile
import uuid


REQUIRED_SKILL_FILES = ("SKILL.md", "scripts/planner", "scripts/time_planner.py")
# List each distributable file explicitly so local data never enters the staging directory.
SKILL_FILES = (
    *REQUIRED_SKILL_FILES,
    "agents/openai.yaml",
    "references/advice-example.json",
    "references/calendar.md",
    "references/integrations.md",
    "references/personalization.md",
    "references/planning.md",
    "references/usage.md",
    "references/workspace.md",
    "scripts/planner_advice.py",
    "scripts/planner_calendar.py",
    "scripts/planner_core/__init__.py",
    "scripts/planner_memory.py",
    "scripts/planner_overview.py",
    "scripts/planner_patterns.py",
    "scripts/planner_sequence.py",
    "scripts/planner_workspace.py",
)


def stage_skill(source: Path, staging: Path) -> None:
    for relative in SKILL_FILES:
        path = source / relative
        if path.is_file():
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


def install(source: Path, skill_dest: Path, app_dest: Path, *, skill_only: bool = False) -> dict:
    source = Path(source).expanduser().absolute()
    skill_dest = Path(skill_dest).expanduser().absolute()
    if skill_dest.name != "time-planner":
        raise ValueError("Skill destination name must be time-planner")
    sources = [source / "skill"]
    destinations = [skill_dest]
    if not skill_only:
        app_dest = Path(app_dest).expanduser().absolute()
        if app_dest.name != "TimePlannerBridge.app":
            raise ValueError("App destination name must be TimePlannerBridge.app")
        sources.append(source / ".build/TimePlannerBridge.app")
        destinations.append(app_dest)
    for path in sources:
        if not path.is_dir() or path.is_symlink():
            raise ValueError(f"Missing or linked source directory: {path}")
        if any(p.is_symlink() for p in path.rglob("*")):
            raise ValueError(f"Symlinks are not supported in install source: {path}")
    for relative in REQUIRED_SKILL_FILES:
        if not (sources[0] / relative).is_file():
            raise ValueError(f"Missing skill file: {relative}")
    if not skill_only:
        with (sources[1] / "Contents/Info.plist").open("rb") as handle:
            info = plistlib.load(handle)
        executable = info.get("CFBundleExecutable", "")
        if info.get("CFBundleIdentifier") != "local.timeplanner.bridge" or not executable or "/" in executable:
            raise ValueError("Unexpected native app identity")
        if not (sources[1] / "Contents/MacOS" / executable).is_file():
            raise ValueError("Native bridge is not built")
    for dest in destinations:
        if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
            raise ValueError(f"Refusing to replace non-directory target: {dest}")
    if skill_dest.exists():
        try:
            receipt = json.loads((skill_dest / ".time-planner-install.json").read_text())
        except (OSError, ValueError) as exc:
            raise ValueError("Existing skill is not a recognized Time Planner installation") from exc
        if receipt.get("installer") != "local.timeplanner.bridge":
            raise ValueError("Existing skill has an unrelated installation receipt")
    if not skill_only and app_dest.exists():
        try:
            old_info = plistlib.loads((app_dest / "Contents/Info.plist").read_bytes())
        except (OSError, ValueError, plistlib.InvalidFileException) as exc:
            raise ValueError("Existing app is not a recognized Time Planner installation") from exc
        if old_info.get("CFBundleIdentifier") != "local.timeplanner.bridge":
            raise ValueError("Existing app belongs to another application")
    staged = []
    backups = []
    promoted = []
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    try:
        for src, dest in zip(sources, destinations):
            dest.parent.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix=f".{dest.name}-install-", dir=dest.parent))
            staged.append(staging)
            if dest == skill_dest:
                stage_skill(src, staging)
            else:
                shutil.copytree(src, staging, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
        (staged[0] / "scripts/planner").chmod(0o755)
        if not skill_only:
            (staged[1] / "Contents/MacOS" / executable).chmod(0o755)
        (staged[0] / ".time-planner-install.json").write_text(json.dumps({"installer":"local.timeplanner.bridge", "installed_at":stamp}) + "\n")
        for staging, dest in zip(staged, destinations):
            if dest.exists():
                backup_root = dest.parent.parent / ".time-planner-backups"
                backup_root.mkdir(parents=True, exist_ok=True)
                backup = backup_root / f"{dest.name}.{stamp}"
                backups.append((dest, backup))
                dest.rename(backup)
            promoted.append((dest, staging))
            staging.rename(dest)
    except (Exception, KeyboardInterrupt):
        for dest, staging in reversed(promoted):
            if not staging.exists() and dest.exists():
                shutil.rmtree(dest)
        for dest, backup in reversed(backups):
            if backup.exists() and not dest.exists():
                backup.rename(dest)
        raise
    finally:
        for staging in staged:
            if staging.exists():
                shutil.rmtree(staging)
    return {"skill": str(skill_dest), "app": None if skill_only else str(app_dest),
            "backups": [str(p) for _, p in backups]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--skill-dir", type=Path, default=Path.home() / ".codex/skills/time-planner")
    parser.add_argument("--app-dir", type=Path, default=Path.home() / "Applications/TimePlannerBridge.app")
    parser.add_argument("--skill-only", action="store_true", help="Install just the skill without building or touching the native app.")
    args = parser.parse_args()
    result = install(args.source, args.skill_dir, args.app_dir, skill_only=args.skill_only)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
