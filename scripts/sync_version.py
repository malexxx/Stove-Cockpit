"""Synchronise et vérifie la version produit unique depuis le fichier racine VERSION."""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_VERSION_RE = re.compile(r"^\d+(?:\.\d+)+$")


@dataclass(frozen=True)
class VersionRule:
    """Règle de correspondance et de remplacement d'une version dans un fichier."""

    rel_path: str
    pattern: re.Pattern[str]
    template: str
    min_matches: int = 1
    max_matches: int = 1


VERSION_RULES: tuple[VersionRule, ...] = (
    VersionRule(
        rel_path="backend/Dockerfile",
        pattern=re.compile(r'(org\.opencontainers\.image\.version=")([^"]+)(")'),
        template=r"\g<1>{version}\g<3>",
    ),
    VersionRule(
        rel_path="backend/Dockerfile",
        pattern=re.compile(r"^(ARG APP_VERSION=)([^\r\n]+)$", re.MULTILINE),
        template=r"\g<1>{version}",
    ),
    VersionRule(
        rel_path="backend/Dockerfile",
        pattern=re.compile(r"^(ARG DOCKER_VERSION=v?)([^\r\n]+)$", re.MULTILINE),
        template=r"ARG DOCKER_VERSION=v{version}",
    ),
    VersionRule(
        rel_path="backend/config.py",
        pattern=re.compile(r'^(APP_VERSION:\s*str\s*=\s*_resolve_app_version\(")([^"]+)("\))', re.MULTILINE),
        template=r"\g<1>{version}\g<3>",
    ),
    VersionRule(
        rel_path="backend/server.py",
        pattern=re.compile(r'^(IMAGE_CODE_VERSION\s*=\s*")([^"]+)(")', re.MULTILINE),
        template=r"\g<1>{version}\g<3>",
    ),
    VersionRule(
        rel_path="frontend/package.json",
        pattern=re.compile(r'^(\s*"version":\s*")([^"]+)(")', re.MULTILINE),
        template=r"\g<1>{version}\g<3>",
    ),
    VersionRule(
        rel_path="frontend/package-lock.json",
        pattern=re.compile(r'^(\s{2,6}"version":\s*")([^"]+)(")', re.MULTILINE),
        template=r"\g<1>{version}\g<3>",
        min_matches=2,
        max_matches=2,
    ),
    VersionRule(
        rel_path="frontend/public/manifest.json",
        pattern=re.compile(r'^(\s*"version":\s*")([^"]+)(")', re.MULTILINE),
        template=r"\g<1>{version}\g<3>",
    ),
    VersionRule(
        rel_path="frontend/src/version.js",
        pattern=re.compile(r'(^\s*:\s*")([^"]+)(";)', re.MULTILINE),
        template=r"\g<1>{version}\g<3>",
    ),
    VersionRule(
        rel_path="frontend/vite.config.js",
        pattern=re.compile(r'(pkg\.version\s*\|\|\s*")([^"]+)(")'),
        template=r"\g<1>{version}\g<3>",
    ),
    VersionRule(
        rel_path="frontend/android/app/build.gradle",
        pattern=re.compile(r'^(\s*versionName\s+")([^"]+)(")', re.MULTILINE),
        template=r"\g<1>{version}\g<3>",
    ),
    VersionRule(
        rel_path="frontend/ios/App/App.xcodeproj/project.pbxproj",
        pattern=re.compile(r"^(\s*MARKETING_VERSION\s*=\s*)([^;]+)(;)", re.MULTILINE),
        template=r"\g<1>{version}\g<3>",
        min_matches=2,
        max_matches=8,
    ),
)


def normalize_version(raw: str) -> str:
    """Normalise une version (retire un éventuel préfixe 'v') et valide son format."""
    cleaned = str(raw or "").strip()
    if cleaned.lower().startswith("v"):
        cleaned = cleaned[1:].strip()
    if not _VERSION_RE.fullmatch(cleaned):
        raise ValueError(f"Version invalide : {raw!r} (attendu ex. 0.0.91 ou v0.0.91)")
    return cleaned


def read_root_version(repo_root: Path = REPO_ROOT) -> str:
    """Lit et valide la version racine depuis VERSION."""
    version_file = repo_root / "VERSION"
    if not version_file.is_file():
        raise FileNotFoundError(f"Fichier VERSION introuvable : {version_file}")
    return normalize_version(version_file.read_text(encoding="utf-8"))


def _read_preserve_newlines(path: Path) -> str:
    with path.open("r", encoding="utf-8", newline="") as fh:
        return fh.read()


def _write_preserve_newlines(path: Path, content: str) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        fh.write(content)


def _match_bounds(rule: VersionRule, text: str) -> list[re.Match[str]]:
    if rule.rel_path == "frontend/package-lock.json":
        head_lines = text.splitlines(keepends=True)[:15]
        head_text = "".join(head_lines)
        return list(rule.pattern.finditer(head_text))
    matches = list(rule.pattern.finditer(text))
    if rule.max_matches == 1 and matches:
        return matches[:1]
    return matches


def _check_rule(repo_root: Path, rule: VersionRule, expected: str) -> list[str]:
    target = repo_root / rule.rel_path
    if not target.is_file():
        return [f"{rule.rel_path}: fichier introuvable"]
    text = _read_preserve_newlines(target).replace("\r\n", "\n")
    matches = _match_bounds(rule, text)
    if len(matches) < rule.min_matches:
        return [
            f"{rule.rel_path}: motif introuvable ou incomplet ({len(matches)}/{rule.min_matches} occurrences)"
        ]
    errors: list[str] = []
    for match in matches[: rule.max_matches]:
        found = match.group(2).strip()
        if found != expected:
            errors.append(f"{rule.rel_path}: trouvé {found!r}, attendu {expected!r}")
    return errors


def _apply_rule(text: str, rule: VersionRule, version: str) -> tuple[str, bool]:
    matches = _match_bounds(rule, text)
    if len(matches) < rule.min_matches:
        raise ValueError(
            f"{rule.rel_path}: impossible d'appliquer la règle ({len(matches)}/{rule.min_matches} occurrences)"
        )
    replacement = rule.template.format(version=version)
    if rule.rel_path == "frontend/package-lock.json":
        head_lines = text.splitlines(keepends=True)[:15]
        head_len = sum(len(line) for line in head_lines)
        head, tail = text[:head_len], text[head_len:]
        updated_head, count = rule.pattern.subn(replacement, head, count=rule.max_matches)
        if count < rule.min_matches:
            raise ValueError(f"{rule.rel_path}: échec mise à jour package-lock.json ({count})")
        updated = updated_head + tail
    else:
        updated, count = rule.pattern.subn(replacement, text, count=rule.max_matches)
        if count < rule.min_matches:
            raise ValueError(f"{rule.rel_path}: échec mise à jour ({count})")
    return updated, updated != text


def check_versions(repo_root: Path = REPO_ROOT) -> list[str]:
    """Vérifie la cohérence de toutes les occurrences de version avec VERSION."""
    expected = read_root_version(repo_root)
    errors: list[str] = []
    for rule in VERSION_RULES:
        errors.extend(_check_rule(repo_root, rule, expected))
    return errors


def sync_versions(repo_root: Path = REPO_ROOT, version: str | None = None) -> list[str]:
    """Synchronise VERSION (si fourni) puis tous les fichiers cibles."""
    if version is not None:
        target_version = normalize_version(version)
        _write_preserve_newlines(repo_root / "VERSION", f"{target_version}\n")
    else:
        target_version = read_root_version(repo_root)

    rules_by_file: dict[str, list[VersionRule]] = {}
    for rule in VERSION_RULES:
        rules_by_file.setdefault(rule.rel_path, []).append(rule)

    modified_files: list[str] = []
    for rel_path, rules in rules_by_file.items():
        file_path = repo_root / rel_path
        if not file_path.is_file():
            raise FileNotFoundError(f"Fichier cible introuvable : {file_path}")
        raw_content = _read_preserve_newlines(file_path)
        has_crlf = "\r\n" in raw_content
        content = raw_content.replace("\r\n", "\n")
        changed = False
        for rule in rules:
            content, rule_changed = _apply_rule(content, rule, target_version)
            changed = changed or rule_changed
        if changed:
            out_content = content.replace("\n", "\r\n") if has_crlf else content
            _write_preserve_newlines(file_path, out_content)
            modified_files.append(rel_path)
    return modified_files


def main(argv: list[str] | None = None) -> int:
    """Point d'entrée CLI de vérification ou synchronisation de version."""
    parser = argparse.ArgumentParser(description="Synchronise ou vérifie la version Stove Cockpit.")
    parser.add_argument("version", nargs="?", help="Nouvelle version à appliquer (ex: 0.0.92 ou v0.0.92)")
    parser.add_argument("--check", action="store_true", help="Vérifie la cohérence sans modifier de fichier")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Racine du dépôt")
    args = parser.parse_args(argv)

    if args.check:
        if args.version is not None:
            parser.error("--check ne peut pas être combiné avec une nouvelle version")
        errors = check_versions(args.root)
        if errors:
            for err in errors:
                print(f"ERREUR: {err}", file=sys.stderr)
            return 1
        print(f"OK: toutes les versions sont alignées sur {read_root_version(args.root)}")
        return 0

    modified = sync_versions(args.root, args.version)
    ver = read_root_version(args.root)
    if modified:
        print(f"Synchronisé sur {ver} ({len(modified)} fichier(s) modifié(s)) : {', '.join(modified)}")
    else:
        print(f"Déjà synchronisé sur {ver}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
