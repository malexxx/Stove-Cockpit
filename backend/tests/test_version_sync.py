"""Tests de synchronisation de version (VERSION) et de détection CI mobile."""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import config

REPO_ROOT = Path(config.BASE_DIR).parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_mobile_changes  # noqa: E402
import sync_version  # noqa: E402

VERSION_FILES = (
    "VERSION",
    "backend/Dockerfile",
    "backend/config.py",
    "backend/server.py",
    "frontend/package.json",
    "frontend/package-lock.json",
    "frontend/public/manifest.json",
    "frontend/src/version.js",
    "frontend/vite.config.js",
    "frontend/android/app/build.gradle",
    "frontend/ios/App/App.xcodeproj/project.pbxproj",
)


class VersionSyncTests(unittest.TestCase):
    """Vérifie la source de vérité VERSION et le script sync_version.py."""

    def test_repo_versions_are_consistent(self) -> None:
        version = sync_version.read_root_version(REPO_ROOT)
        self.assertRegex(version, r"^\d+(?:\.\d+)+$")
        self.assertEqual(sync_version.check_versions(REPO_ROOT), [])

    def test_sync_and_detect_drift_in_temp_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            for rel_path in VERSION_FILES:
                src = REPO_ROOT / rel_path
                dst = tmp_root / rel_path
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

            modified = sync_version.sync_versions(tmp_root, "v0.0.92")
            self.assertEqual(sync_version.read_root_version(tmp_root), "0.0.92")
            self.assertEqual(sync_version.check_versions(tmp_root), [])
            self.assertEqual(len(modified), 10)

            server_py = tmp_root / "backend/server.py"
            server_py.write_text(
                server_py.read_text(encoding="utf-8").replace('IMAGE_CODE_VERSION = "0.0.92"', 'IMAGE_CODE_VERSION = "0.0.90"'),
                encoding="utf-8",
            )
            errors = sync_version.check_versions(tmp_root)
            self.assertEqual(len(errors), 1)
            self.assertIn("backend/server.py", errors[0])

    def test_sync_and_check_crlf_line_endings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            for rel_path in VERSION_FILES:
                src = REPO_ROOT / rel_path
                dst = tmp_root / rel_path
                dst.parent.mkdir(parents=True, exist_ok=True)
                lf_text = src.read_text(encoding="utf-8").replace("\r\n", "\n")
                with dst.open("w", encoding="utf-8", newline="") as fh:
                    fh.write(lf_text.replace("\n", "\r\n"))

            modified = sync_version.sync_versions(tmp_root, "9.9.9")
            self.assertEqual(len(modified), 10)
            self.assertEqual(sync_version.check_versions(tmp_root), [])
            dockerfile_bytes = (tmp_root / "backend/Dockerfile").read_bytes()
            self.assertIn(b"\r\n", dockerfile_bytes)


class MobileChangesDetectionTests(unittest.TestCase):
    """Vérifie la logique de déclenchement conditionnel Android / iOS."""

    @staticmethod
    def _bump_diffs() -> dict[str, str]:
        return {
            "frontend/package.json": '-  "version": "0.0.91",\n+  "version": "0.0.92",\n',
            "frontend/package-lock.json": (
                '-  "version": "0.0.91",\n+  "version": "0.0.92",\n'
                '-      "version": "0.0.91",\n+      "version": "0.0.92",\n'
            ),
            "frontend/public/manifest.json": '-  "version": "0.0.91",\n+  "version": "0.0.92",\n',
            "frontend/src/version.js": '-    : "0.0.91";\n+    : "0.0.92";\n',
            "frontend/vite.config.js": (
                '-    __FRONTEND_VERSION__: JSON.stringify(pkg.version || "0.0.91"),\n'
                '+    __FRONTEND_VERSION__: JSON.stringify(pkg.version || "0.0.92"),\n'
            ),
            "frontend/android/app/build.gradle": '-        versionName "0.0.91"\n+        versionName "0.0.92"\n',
            "frontend/ios/App/App.xcodeproj/project.pbxproj": (
                '-\t\t\t\tMARKETING_VERSION = 0.0.91;\n+\t\t\t\tMARKETING_VERSION = 0.0.92;\n'
                '-\t\t\t\tMARKETING_VERSION = 0.0.91;\n+\t\t\t\tMARKETING_VERSION = 0.0.92;\n'
            ),
        }

    def test_backend_only_release_with_version_bump_skips_mobile_builds(self) -> None:
        diffs = self._bump_diffs()
        changed = ["VERSION", "backend/routers/dashboard.py", "backend/config.py", *diffs.keys()]
        for platform in ("android", "ios"):
            should_build, _reason = check_mobile_changes.decide_mobile_build(
                platform=platform,
                event_name="push",
                commit_message="chore(release): v0.0.92",
                base_ref="v0.0.91",
                changed_files=changed,
                diff_provider=lambda p: diffs.get(p, ""),
            )
            self.assertFalse(should_build, f"{platform} ne doit pas être rebuildé pour une release backend")

    def test_frontend_code_or_shared_change_triggers_both_platforms(self) -> None:
        diffs = self._bump_diffs()
        for extra in ("frontend/public/js/core/ui_core.js", "shared/micronova_schema.json"):
            changed = [*diffs.keys(), extra]
            for platform in ("android", "ios"):
                should_build, _reason = check_mobile_changes.decide_mobile_build(
                    platform=platform,
                    event_name="push",
                    commit_message="feat: update UI",
                    base_ref="v0.0.91",
                    changed_files=changed,
                    diff_provider=lambda p: diffs.get(p, ""),
                )
                self.assertTrue(should_build, f"{platform} doit être rebuildé si {extra} change")

    def test_platform_specific_native_change_targets_only_that_platform(self) -> None:
        android_res = check_mobile_changes.decide_mobile_build(
            platform="android",
            event_name="push",
            commit_message="fix(android): permissions",
            base_ref="v0.0.91",
            changed_files=["frontend/android/app/src/main/AndroidManifest.xml"],
            diff_provider=lambda _p: "",
        )
        ios_for_android_change = check_mobile_changes.decide_mobile_build(
            platform="ios",
            event_name="push",
            commit_message="fix(android): permissions",
            base_ref="v0.0.91",
            changed_files=["frontend/android/app/src/main/AndroidManifest.xml"],
            diff_provider=lambda _p: "",
        )
        self.assertTrue(android_res[0])
        self.assertFalse(ios_for_android_change[0])

        ios_res = check_mobile_changes.decide_mobile_build(
            platform="ios",
            event_name="push",
            commit_message="fix(ios): plist",
            base_ref="v0.0.91",
            changed_files=["frontend/ios/App/App/Info.plist"],
            diff_provider=lambda _p: "",
        )
        android_for_ios_change = check_mobile_changes.decide_mobile_build(
            platform="android",
            event_name="push",
            commit_message="fix(ios): plist",
            base_ref="v0.0.91",
            changed_files=["frontend/ios/App/App/Info.plist"],
            diff_provider=lambda _p: "",
        )
        self.assertTrue(ios_res[0])
        self.assertFalse(android_for_ios_change[0])

    def test_package_json_dependency_change_triggers_mobile_build(self) -> None:
        diffs = self._bump_diffs()
        diffs["frontend/package.json"] = (
            '-  "version": "0.0.91",\n'
            '+  "version": "0.0.92",\n'
            '+    "@capacitor/core": "^8.7.0",\n'
        )
        should_build, _reason = check_mobile_changes.decide_mobile_build(
            platform="android",
            event_name="push",
            commit_message="chore: bump capacitor",
            base_ref="v0.0.91",
            changed_files=list(diffs.keys()),
            diff_provider=lambda p: diffs.get(p, ""),
        )
        self.assertTrue(should_build)

    def test_manual_dispatch_or_marker_always_triggers(self) -> None:
        dispatch = check_mobile_changes.decide_mobile_build(
            platform="ios",
            event_name="workflow_dispatch",
            commit_message="chore: release",
            base_ref="v0.0.91",
            changed_files=["backend/main.py"],
            diff_provider=lambda _p: "",
        )
        marker = check_mobile_changes.decide_mobile_build(
            platform="ios",
            event_name="push",
            commit_message="chore: release [build-mobile]",
            base_ref="v0.0.91",
            changed_files=["backend/main.py"],
            diff_provider=lambda _p: "",
        )
        self.assertTrue(dispatch[0])
        self.assertTrue(marker[0])

    @staticmethod
    def _git(repo_root: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return proc.stdout.strip()

    def test_normalize_base_ref_treats_zero_sha_as_none(self) -> None:
        self.assertIsNone(check_mobile_changes._normalize_base_ref("0" * 40))
        self.assertIsNone(check_mobile_changes._normalize_base_ref("   "))
        self.assertEqual(check_mobile_changes._normalize_base_ref(" abc123 "), "abc123")

    def test_branch_push_initial_incremental_and_tag_eval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init")
            self._git(repo, "config", "user.name", "Test")
            self._git(repo, "config", "user.email", "test@example.com")

            (repo / "backend").mkdir()
            (repo / "frontend").mkdir()
            (repo / "backend" / "app.py").write_text("v1\n", encoding="utf-8")
            (repo / "frontend" / "app.js").write_text("v1\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "chore: base v0.1.0")
            self._git(repo, "tag", "v0.1.0")
            self._git(repo, "checkout", "-b", "next")

            # 1er commit sur next (modification frontend)
            (repo / "frontend" / "app.js").write_text("v2\n", encoding="utf-8")
            self._git(repo, "add", "frontend/app.js")
            self._git(repo, "commit", "-m", "feat: next ui")
            sha_fe = self._git(repo, "rev-parse", "HEAD")

            # Premier push d'une nouvelle branche (before = SHA nul) -> build initial requis
            first_push = check_mobile_changes.evaluate_repo(
                repo_root=repo,
                platform="android",
                event_name="push",
                head_ref=sha_fe,
                base_ref="0" * 40,
                git_ref="refs/heads/next",
            )
            self.assertTrue(first_push[0])

            # 2e commit sur next (backend uniquement) -> push incrémental ne doit pas rebuilder l'APK
            (repo / "backend" / "app.py").write_text("v2\n", encoding="utf-8")
            self._git(repo, "add", "backend/app.py")
            self._git(repo, "commit", "-m", "fix: backend only")
            sha_be = self._git(repo, "rev-parse", "HEAD")

            inc_be = check_mobile_changes.evaluate_repo(
                repo_root=repo,
                platform="android",
                event_name="push",
                head_ref=sha_be,
                base_ref=sha_fe,
                git_ref="refs/heads/next",
            )
            self.assertFalse(inc_be[0])

            # 3e commit sur next (frontend modifié) -> push incrémental doit rebuilder l'APK
            (repo / "frontend" / "app.js").write_text("v3\n", encoding="utf-8")
            self._git(repo, "add", "frontend/app.js")
            self._git(repo, "commit", "-m", "feat: ui v3")
            sha_fe2 = self._git(repo, "rev-parse", "HEAD")

            inc_fe = check_mobile_changes.evaluate_repo(
                repo_root=repo,
                platform="android",
                event_name="push",
                head_ref=sha_fe2,
                base_ref=sha_be,
                git_ref="refs/heads/next",
            )
            self.assertTrue(inc_fe[0])

            # Tag de pré-version -> compare depuis le tag précédent v0.1.0
            self._git(repo, "tag", "v0.2.0-beta.1")
            tag_eval = check_mobile_changes.evaluate_repo(
                repo_root=repo,
                platform="android",
                event_name="push",
                head_ref=sha_fe2,
                base_ref="0" * 40,
                git_ref="refs/tags/v0.2.0-beta.1",
            )
            self.assertTrue(tag_eval[0])
            self.assertIn("v0.1.0", tag_eval[1])
