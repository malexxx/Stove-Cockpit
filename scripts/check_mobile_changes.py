"""Détermine si un build mobile CI (Android/iOS) est nécessaire depuis le dernier tag v*."""
from __future__ import annotations

import argparse
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

VERSION_ONLY_LINE_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "frontend/package.json": (re.compile(r'^\s*"version":\s*"[^"]+",?\s*$'),),
    "frontend/package-lock.json": (re.compile(r'^\s*"version":\s*"[^"]+",?\s*$'),),
    "frontend/public/manifest.json": (re.compile(r'^\s*"version":\s*"[^"]+",?\s*$'),),
    "frontend/src/version.js": (re.compile(r'^\s*:\s*"[^"]+";\s*$'),),
    "frontend/vite.config.js": (
        re.compile(r'^\s*__FRONTEND_VERSION__:\s*JSON\.stringify\(pkg\.version\s*\|\|\s*"[^"]+"\),\s*$'),
    ),
    "frontend/android/app/build.gradle": (re.compile(r'^\s*versionName\s+"[^"]+"\s*$'),),
    "frontend/ios/App/App.xcodeproj/project.pbxproj": (
        re.compile(r"^\s*MARKETING_VERSION\s*=\s*[^;]+;\s*$"),
    ),
}


def is_relevant_file(rel_path: str, platform: str) -> bool:
    """Indique si un chemin modifié concerne la plateforme mobile ciblée."""
    norm = rel_path.replace("\\", "/").lstrip("./")
    if norm.startswith("shared/"):
        return True
    if platform == "android":
        if norm == ".github/workflows/android-release.yml":
            return True
        return norm.startswith("frontend/") and not norm.startswith("frontend/ios/")
    if platform == "ios":
        if norm == ".github/workflows/ios-release.yml":
            return True
        return norm.startswith("frontend/") and not norm.startswith("frontend/android/")
    raise ValueError(f"Plateforme inconnue : {platform!r}")


def extract_changed_lines(diff_text: str) -> list[str]:
    """Extrait les lignes ajoutées ou supprimées d'un diff unifié hors en-têtes."""
    lines: list[str] = []
    for raw_line in diff_text.splitlines():
        if raw_line.startswith(("+++", "---", "@@", "diff ", "index ")):
            continue
        if raw_line.startswith(("+", "-")):
            lines.append(raw_line[1:])
    return lines


def is_cosmetic_version_bump(rel_path: str, diff_text: str) -> bool:
    """Retourne True uniquement si toutes les lignes modifiées du fichier sont un bump de version."""
    norm = rel_path.replace("\\", "/").lstrip("./")
    patterns = VERSION_ONLY_LINE_PATTERNS.get(norm)
    if not patterns:
        return False
    changed = extract_changed_lines(diff_text)
    if not changed:
        return False
    return all(any(pat.fullmatch(line) for pat in patterns) for line in changed)


def decide_mobile_build(
    *,
    platform: str,
    event_name: str,
    commit_message: str,
    base_ref: str | None,
    changed_files: list[str],
    diff_provider: Callable[[str], str],
) -> tuple[bool, str]:
    """Décide purement si le build mobile doit s'exécuter, avec explication."""
    if event_name == "workflow_dispatch":
        return True, "Déclenchement manuel (workflow_dispatch)."
    if "[build-mobile]" in commit_message.lower():
        return True, "Marqueur [build-mobile] présent dans le message de commit."
    if not base_ref:
        return True, "Aucun tag précédent trouvé — build complet requis."

    relevant = [path for path in changed_files if is_relevant_file(path, platform)]
    if not relevant:
        return False, f"Aucun fichier {platform}/frontend/shared modifié depuis {base_ref}."

    meaningful: list[str] = []
    for rel_path in relevant:
        if rel_path.replace("\\", "/").lstrip("./") in VERSION_ONLY_LINE_PATTERNS:
            diff_text = diff_provider(rel_path)
            if is_cosmetic_version_bump(rel_path, diff_text):
                continue
        meaningful.append(rel_path)

    if meaningful:
        preview = ", ".join(meaningful[:5])
        suffix = f" (+{len(meaningful) - 5})" if len(meaningful) > 5 else ""
        return True, f"Modifications détectées depuis {base_ref} : {preview}{suffix}"
    return False, f"Seuls des bumps de version ont été détectés depuis {base_ref}."


def _run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _resolve_base_tag(repo_root: Path, head_ref: str) -> str | None:
    proc = _run_git(repo_root, "describe", "--tags", "--abbrev=0", "--match", "v*", f"{head_ref}^")
    if proc.returncode != 0:
        return None
    tag = proc.stdout.strip()
    return tag or None


def _normalize_base_ref(base_ref: str | None) -> str | None:
    cleaned = (base_ref or "").strip()
    if not cleaned or not cleaned.strip("0"):
        return None
    return cleaned


def _commit_exists(repo_root: Path, rev: str) -> bool:
    proc = _run_git(repo_root, "cat-file", "-e", f"{rev}^{{commit}}")
    return proc.returncode == 0


def _select_base_ref(
    repo_root: Path,
    head_ref: str,
    base_ref: str | None,
    *,
    is_branch_push: bool,
) -> str | None:
    norm_base = _normalize_base_ref(base_ref)
    if is_branch_push:
        if norm_base is None:
            return None
        if _commit_exists(repo_root, norm_base):
            return norm_base
        return _resolve_base_tag(repo_root, head_ref)
    if norm_base and _commit_exists(repo_root, norm_base):
        return norm_base
    return _resolve_base_tag(repo_root, head_ref)


def _collect_commit_messages(repo_root: Path, head_ref: str, resolved_base: str | None) -> str:
    if resolved_base:
        proc = _run_git(repo_root, "log", "--pretty=%B", f"{resolved_base}..{head_ref}")
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    msg_proc = _run_git(repo_root, "log", "-1", "--pretty=%B", head_ref)
    return msg_proc.stdout if msg_proc.returncode == 0 else ""


def evaluate_repo(
    *,
    repo_root: Path,
    platform: str,
    event_name: str,
    head_ref: str,
    base_ref: str | None = None,
    git_ref: str = "",
) -> tuple[bool, str]:
    """Évalue la nécessité du build mobile sur un dépôt Git réel."""
    is_branch_push = event_name == "push" and git_ref.startswith("refs/heads/")
    resolved_base = _select_base_ref(repo_root, head_ref, base_ref, is_branch_push=is_branch_push)
    commit_message = _collect_commit_messages(repo_root, head_ref, resolved_base)

    if resolved_base:
        diff_proc = _run_git(repo_root, "diff", "--name-only", f"{resolved_base}..{head_ref}")
        if diff_proc.returncode != 0:
            return True, f"Impossible de calculer git diff contre {resolved_base}."
        changed_files = [line.strip() for line in diff_proc.stdout.splitlines() if line.strip()]
    else:
        changed_files = []

    def _get_file_diff(rel_path: str) -> str:
        if not resolved_base:
            return ""
        proc = _run_git(repo_root, "diff", "-U0", f"{resolved_base}..{head_ref}", "--", rel_path)
        return proc.stdout if proc.returncode == 0 else ""

    return decide_mobile_build(
        platform=platform,
        event_name=event_name,
        commit_message=commit_message,
        base_ref=resolved_base,
        changed_files=changed_files,
        diff_provider=_get_file_diff,
    )


def _write_github_output(output_path: Path, should_build: bool, reason: str) -> None:
    clean_reason = reason.replace("\r", " ").replace("\n", " ").strip()
    with output_path.open("a", encoding="utf-8") as fh:
        fh.write(f"should_build={'true' if should_build else 'false'}\n")
        fh.write(f"reason={clean_reason}\n")


def main(argv: list[str] | None = None) -> int:
    """Point d'entrée CLI pour les workflows GitHub Actions mobiles."""
    parser = argparse.ArgumentParser(description="Vérifie si un build mobile CI est nécessaire.")
    parser.add_argument("--platform", required=True, choices=("android", "ios"))
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", "push"))
    parser.add_argument("--base", default=None)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--ref", default=os.environ.get("GITHUB_REF", ""))
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    parser.add_argument("--github-output", type=Path, default=None)
    args = parser.parse_args(argv)

    should_build, reason = evaluate_repo(
        repo_root=args.root,
        platform=args.platform,
        event_name=args.event,
        head_ref=args.head,
        base_ref=args.base,
        git_ref=args.ref,
    )
    print(f"[{args.platform}] should_build={'true' if should_build else 'false'} — {reason}")

    out_file = args.github_output
    if out_file is None and os.environ.get("GITHUB_OUTPUT"):
        out_file = Path(os.environ["GITHUB_OUTPUT"])
    if out_file is not None:
        _write_github_output(out_file, should_build, reason)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
