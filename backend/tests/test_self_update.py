"""Tests unitaires et d'intégration pour le système de mise à jour interne au conteneur."""
import asyncio
from contextlib import asynccontextmanager
import io
import json
import os
import tarfile
import tempfile
from unittest.mock import patch

import config
import database
from services.update_bootstrap import (
    build_child_env,
    compare_versions,
    is_valid_release_dir,
    mark_active_release_healthy,
    parse_semver_tuple,
    read_update_state,
    resolve_boot_target,
    rollback_after_boot_failure,
    write_update_state,
)
from services.update_service import (
    _extract_tarball_safely,
    _fetch_latest_release_info,
    _flatten_monorepo_stage_if_needed,
    _stage_and_promote_release,
    _validate_github_url,
    _validate_staged_release,
    apply_internal_update,
    get_update_settings,
    rollback_internal_update,
)
import server as server_mod
from tests.helpers import BugBountyTestCase, temporary_settings


def _build_synthetic_release_tarball(app_version: str = "2.4.0", *, broken_syntax: bool = False) -> bytes:
    with open(os.path.join(config.BASE_DIR, "requirements.txt"), encoding="utf-8") as fh:
        req_txt = fh.read()
    with open(os.path.join(config.BASE_DIR, "matter_bridge", "package.json"), encoding="utf-8") as fh:
        pkg_json = fh.read()

    files: dict[str, str] = {
        "malexxx-Nobis.Supervisor-abcdef1/server.py": "def main():\n    pass\n",
        "malexxx-Nobis.Supervisor-abcdef1/main.py": "app = object()\n",
        "malexxx-Nobis.Supervisor-abcdef1/config.py": (
            'import os\n'
            f'APP_VERSION: str = os.environ.get("APP_VERSION", "{app_version}").strip() or "{app_version}"\n'
        ),
        "malexxx-Nobis.Supervisor-abcdef1/requirements.txt": req_txt,
        "malexxx-Nobis.Supervisor-abcdef1/routers/admin.py": "# router\n",
        "malexxx-Nobis.Supervisor-abcdef1/services/update_service.py": (
            "def broken(:\n" if broken_syntax else "# service\n"
        ),
        "malexxx-Nobis.Supervisor-abcdef1/static/index.html": "<html></html>\n",
        "malexxx-Nobis.Supervisor-abcdef1/static/css/tailwind.generated.css": "body{}\n",
        "malexxx-Nobis.Supervisor-abcdef1/matter_bridge/package.json": pkg_json,
    }

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for arc_name, text in files.items():
            raw = text.encode("utf-8")
            ti = tarfile.TarInfo(arc_name)
            ti.size = len(raw)
            tf.addfile(ti, io.BytesIO(raw))
    return buf.getvalue()


class _FakeResp:
    def __init__(self, status_code: int, json_data=None, text_data: str = "", headers=None):
        self.status_code = status_code
        self._json = json_data
        self.text = text_data
        self.headers = headers or {}

    def json(self):
        return self._json


class _FakeStreamResp:
    def __init__(self, status_code: int, body: bytes = b"", headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def aiter_bytes(self, chunk_size: int = 65536):
        for idx in range(0, len(self._body), chunk_size):
            yield self._body[idx : idx + chunk_size]


class _FakeGitHubClient:
    def __init__(self, remote_sha: str, tar_bytes: bytes):
        self.remote_sha = remote_sha
        self.tar_bytes = tar_bytes

    async def get(self, url: str, **_kwargs):
        if "/commits/main" in url or "/commits/v2" in url:
            return _FakeResp(
                200,
                json_data={
                    "sha": self.remote_sha,
                    "html_url": "https://github.com/malexxx/Stove-Cockpit/commit/" + self.remote_sha,
                    "commit": {
                        "message": "feat: version 2.5.0 test",
                        "committer": {"date": "2026-11-23T00:00:00Z"},
                    },
                },
            )
        if "raw.githubusercontent.com" in url:
            return _FakeResp(200, text_data='APP_VERSION = "2.5.0"\n')
        return _FakeResp(404, json_data={})

    def stream(self, _method: str, url: str, **_kwargs):
        if "api.github.com/repos/" in url:
            return _FakeStreamResp(
                302,
                headers={
                    "location": f"https://codeload.github.com/malexxx/Nobis.Supervisor/legacy.tar.gz/{self.remote_sha}"
                },
            )
        return _FakeStreamResp(200, body=self.tar_bytes)


def _make_fake_github_borrow(remote_sha: str, tar_bytes: bytes):
    client = _FakeGitHubClient(remote_sha, tar_bytes)

    @asynccontextmanager
    async def _fake_borrow(timeout: float = 15.0):
        yield client

    return _fake_borrow


class TestSelfUpdateSystem(BugBountyTestCase):
    def test_semver_and_boot_target_resolution_and_image_newer_guard(self):
        self.assertEqual(parse_semver_tuple("v2.2.0+abc1234"), (2, 2, 0))
        self.assertEqual(compare_versions("2.2.0", "2.1.9"), 1)
        self.assertEqual(compare_versions("v2.2.0", "2.2"), 0)
        self.assertEqual(compare_versions("2.2.0", "2.3.0"), -1)

        with tempfile.TemporaryDirectory() as data_dir, tempfile.TemporaryDirectory() as img_dir:
            self.assertIsNone(is_valid_release_dir(data_dir, "../escape"))
            self.assertIsNone(is_valid_release_dir(data_dir, "missing_rel"))

            rel_id = "v2.2.5-1111111"
            rel_dir = os.path.join(data_dir, "updates", "releases", rel_id)
            os.makedirs(rel_dir, exist_ok=True)
            for fname in ("server.py", "main.py"):
                with open(os.path.join(rel_dir, fname), "w", encoding="utf-8") as fh:
                    fh.write("# stub\n")

            self.assertIsNotNone(is_valid_release_dir(data_dir, rel_id))
            write_update_state(
                data_dir,
                {
                    "active_release": {
                        "id": rel_id,
                        "app_version": "2.2.5",
                        "display_version": "v2.2.5+1111111",
                        "sha": "1111111" + "0" * 33,
                        "pending_verify": False,
                    }
                },
            )

            target = resolve_boot_target(data_dir, img_dir, "2.2.0", "")
            self.assertTrue(target["is_override"])
            self.assertEqual(os.path.realpath(target["target_dir"]), os.path.realpath(rel_dir))
            self.assertTrue(server_mod._should_auto_rollback(data_dir, target, rc=1, uptime_s=1.0))
            self.assertFalse(server_mod._should_auto_rollback(data_dir, target, rc=1, uptime_s=60.0))

            # Garde-fou : une nouvelle image Docker (2.4.0 > 2.2.5) désactive la vieille release
            newer = resolve_boot_target(data_dir, img_dir, "2.4.0", "deadbeef")
            self.assertFalse(newer["is_override"])
            self.assertEqual(newer["target_dir"], img_dir)
            state_after = read_update_state(data_dir)
            self.assertIsNone(state_after["active_release"])
            self.assertEqual(state_after["last_rollback"]["reason"], "docker_image_newer")

    def test_auto_rollback_on_boot_failure_and_healthy_confirmation(self):
        with tempfile.TemporaryDirectory() as data_dir, tempfile.TemporaryDirectory() as img_dir:
            for rel_id in ("v2.2.1-aaaaaaa", "v2.2.2-bbbbbbb"):
                rdir = os.path.join(data_dir, "updates", "releases", rel_id)
                os.makedirs(rdir, exist_ok=True)
                for fn in ("server.py", "main.py"):
                    with open(os.path.join(rdir, fn), "w", encoding="utf-8") as fh:
                        fh.write("# ok\n")
            os.makedirs(os.path.join(data_dir, "updates", "releases", "v2.2.2-bbbbbbb", "pydeps"), exist_ok=True)

            prev_rel = {
                "id": "v2.2.1-aaaaaaa",
                "app_version": "2.2.1",
                "display_version": "v2.2.1+aaaaaaa",
                "sha": "a" * 40,
                "pending_verify": False,
            }
            new_rel = {
                "id": "v2.2.2-bbbbbbb",
                "app_version": "2.2.2",
                "display_version": "v2.2.2+bbbbbbb",
                "sha": "b" * 40,
                "pending_verify": True,
            }
            write_update_state(data_dir, {"active_release": dict(new_rel), "previous_release": prev_rel})

            target = resolve_boot_target(data_dir, img_dir, "2.2.0", "")
            env = build_child_env({"PATH": "/usr/bin"}, target, img_dir, "2.2.0", "0" * 40)
            self.assertEqual(env["APP_VERSION"], "2.2.2")
            self.assertEqual(env["DOCKER_VERSION"], "v2.2.2+bbbbbbb")
            self.assertEqual(env["NOBIS_ASSET_BUST"], "v2.2.2-bbbbbbb")
            self.assertIn("pydeps", env["PYTHONPATH"])

            # Simulation crash précoce au boot -> rollback auto vers v2.2.1
            rollback_after_boot_failure(data_dir, "v2.2.2-bbbbbbb", exit_code=1, uptime_s=1.2)
            st = read_update_state(data_dir)
            self.assertEqual(st["active_release"]["id"], "v2.2.1-aaaaaaa")
            self.assertIsNone(st["previous_release"])
            self.assertTrue(st["last_rollback"]["automatic"])

            # Si une release démarre correctement, mark_active_release_healthy confirme
            st["active_release"]["pending_verify"] = True
            write_update_state(data_dir, st)
            self.assertTrue(mark_active_release_healthy(data_dir, "v2.2.1-aaaaaaa"))
            st2 = read_update_state(data_dir)
            self.assertFalse(st2["active_release"]["pending_verify"])
            self.assertTrue(st2["active_release"].get("verified_at"))

            img_env = build_child_env(env, {"target_dir": img_dir, "is_override": False, "release": None}, img_dir, "2.2.0")
            self.assertEqual(img_env["APP_VERSION"], "2.2.0")
            self.assertNotIn("NOBIS_ACTIVE_RELEASE_ID", img_env)
            self.assertNotIn("NOBIS_ASSET_BUST", img_env)

    def test_tarball_security_rejects_traversal_symlinks_missing_files_and_syntax_errors(self):
        with self.assertRaises(ValueError):
            _validate_github_url("http://api.github.com/repos/malexxx/Nobis.Supervisor")
        with self.assertRaises(ValueError):
            _validate_github_url("https://169.254.169.254/latest/meta-data")
        self.assertTrue(_validate_github_url("https://codeload.github.com/malexxx/Nobis.Supervisor/tar.gz/v2").startswith("https://"))

        def _make_raw_tar(entries: list[tuple[str, bytes, int]]) -> bytes:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                for name, data, ttype in entries:
                    ti = tarfile.TarInfo(name)
                    ti.type = ttype
                    if ttype == tarfile.SYMTYPE:
                        ti.linkname = "/etc/passwd"
                    else:
                        ti.size = len(data)
                    tf.addfile(ti, io.BytesIO(data) if ttype == tarfile.REGTYPE else None)
            return buf.getvalue()

        with tempfile.TemporaryDirectory() as tmpdir:
            trav_tar = os.path.join(tmpdir, "trav.tar.gz")
            with open(trav_tar, "wb") as fh:
                fh.write(_make_raw_tar([("root/../escape.py", b"x=1", tarfile.REGTYPE)]))
            with self.assertRaises(ValueError):
                _extract_tarball_safely(trav_tar, os.path.join(tmpdir, "out1"))

            sym_tar = os.path.join(tmpdir, "sym.tar.gz")
            with open(sym_tar, "wb") as fh:
                fh.write(_make_raw_tar([("root/badlink", b"", tarfile.SYMTYPE)]))
            with self.assertRaises(ValueError):
                _extract_tarball_safely(sym_tar, os.path.join(tmpdir, "out2"))

            incomplete_tar = os.path.join(tmpdir, "incomplete.tar.gz")
            with open(incomplete_tar, "wb") as fh:
                fh.write(_make_raw_tar([("root/server.py", b"print(1)\n", tarfile.REGTYPE)]))
            inc_dir = os.path.join(tmpdir, "out_inc")
            _extract_tarball_safely(incomplete_tar, inc_dir)
            with self.assertRaises(ValueError):
                _validate_staged_release(inc_dir, config.BASE_DIR)

            syntax_tar = os.path.join(tmpdir, "syntax.tar.gz")
            with open(syntax_tar, "wb") as fh:
                fh.write(_build_synthetic_release_tarball("2.4.0", broken_syntax=True))
            syn_dir = os.path.join(tmpdir, "out_syn")
            _extract_tarball_safely(syntax_tar, syn_dir)
            with self.assertRaises(ValueError):
                _validate_staged_release(syn_dir, config.BASE_DIR)

    def test_default_update_channel_is_main_and_monorepo_tarball_flattens(self):
        with (
            patch.dict(os.environ, {"NOBIS_UPDATE_CHANNEL": "v2"}, clear=False),
            patch("services.update_service.get_settings_dict", return_value={"update_channel": "v2"}),
        ):
            self.assertEqual(get_update_settings()["channel"], "main")

        with (
            patch.dict(os.environ, {}, clear=False),
            patch("services.update_service.get_settings_dict", return_value={}),
        ):
            os.environ.pop("NOBIS_UPDATE_CHANNEL", None)
            self.assertEqual(get_update_settings()["channel"], "main")

        with open(os.path.join(config.BASE_DIR, "requirements.txt"), encoding="utf-8") as fh:
            req_txt = fh.read()
        with open(os.path.join(config.BASE_DIR, "matter_bridge", "package.json"), encoding="utf-8") as fh:
            pkg_json = fh.read()

        mono_files = {
            "malexxx-Stove-Cockpit-abcdef1/backend/server.py": "def main():\n    pass\n",
            "malexxx-Stove-Cockpit-abcdef1/backend/main.py": "app = object()\n",
            "malexxx-Stove-Cockpit-abcdef1/backend/config.py": 'APP_VERSION = "0.0.9"\n',
            "malexxx-Stove-Cockpit-abcdef1/backend/requirements.txt": req_txt,
            "malexxx-Stove-Cockpit-abcdef1/backend/routers/admin.py": "# router\n",
            "malexxx-Stove-Cockpit-abcdef1/backend/services/update_service.py": "# service\n",
            "malexxx-Stove-Cockpit-abcdef1/backend/matter_bridge/package.json": pkg_json,
            "malexxx-Stove-Cockpit-abcdef1/shared/brands.json": '{"brands":[]}\n',
            "malexxx-Stove-Cockpit-abcdef1/frontend/package.json": '{"name":"fe"}\n',
        }
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for arc_name, text in mono_files.items():
                raw = text.encode("utf-8")
                ti = tarfile.TarInfo(arc_name)
                ti.size = len(raw)
                tf.addfile(ti, io.BytesIO(raw))

        with tempfile.TemporaryDirectory() as tmpdir:
            tar_path = os.path.join(tmpdir, "mono.tar.gz")
            with open(tar_path, "wb") as fh:
                fh.write(buf.getvalue())
            stage_dir = os.path.join(tmpdir, "stage")
            _extract_tarball_safely(tar_path, stage_dir)
            _flatten_monorepo_stage_if_needed(stage_dir)
            meta = _validate_staged_release(stage_dir, config.BASE_DIR)
            self.assertEqual(meta["app_version"], "0.0.9")
            self.assertTrue(os.path.isfile(os.path.join(stage_dir, "shared", "brands.json")))
            self.assertFalse(os.path.exists(os.path.join(stage_dir, "backend")))
            self.assertFalse(os.path.exists(os.path.join(stage_dir, "frontend")))

    def test_end_to_end_apply_and_rollback_with_synthetic_tarball(self):
        remote_sha = "abcdef1234567890" + "0" * 24
        tar_bytes = _build_synthetic_release_tarball("2.5.0")
        fake_borrow = _make_fake_github_borrow(remote_sha, tar_bytes)

        with tempfile.TemporaryDirectory() as iso_dir:
            iso_sys = os.path.join(iso_dir, "nobis_a10_system.db")
            iso_modes = {
                "simulation": os.path.join(iso_dir, "nobis_a10_simulation.db"),
                "agua_cloud": os.path.join(iso_dir, "nobis_a10_agua_cloud.db"),
                "local_gateway": os.path.join(iso_dir, "nobis_a10_local_gateway.db"),
            }
            try:
                with (
                    patch.object(database, "DATA_DIR", iso_dir),
                    patch.object(database, "SYSTEM_DB_PATH", iso_sys),
                    patch.object(database, "MODE_DB_PATHS", iso_modes),
                    patch("services.update_service.borrow_http_client", fake_borrow),
                    patch.dict(os.environ, {"NOBIS_SUPERVISOR_ENABLED": "1"}, clear=False),
                ):
                    database.reset_secret_key_cache()
                    database.reset_db_caches()
                    database.init_all_databases()

                    res = asyncio.run(
                        apply_internal_update(
                            channel="main",
                            data_dir=iso_dir,
                            image_dir=config.BASE_DIR,
                            trigger_restart=False,
                        )
                    )
                    self.assertEqual(res["status"], "applying")
                    self.assertEqual(res["version"], "2.5.0")
                    self.assertTrue(res["backup_created"])
                    self.assertFalse(res["matter_deps_changed"])

                    backups_dir = os.path.join(iso_dir, "updates", "backups")
                    self.assertTrue(any(f.endswith(".zip") for f in os.listdir(backups_dir)))

                    target = resolve_boot_target(iso_dir, config.BASE_DIR, "2.4.0", "")
                    self.assertTrue(target["is_override"])
                    self.assertEqual(target["release"]["id"], res["release_id"])

                    rb = asyncio.run(rollback_internal_update(data_dir=iso_dir, trigger_restart=False))
                    self.assertEqual(rb["status"], "rolling_back")
                    target_after = resolve_boot_target(iso_dir, config.BASE_DIR, "2.4.0", "")
                    self.assertFalse(target_after["is_override"])
            finally:
                database.reset_secret_key_cache()
                database.reset_db_caches()

    def test_update_http_endpoints_validation_and_cache_busting(self):
        with tempfile.TemporaryDirectory() as iso_dir:
            iso_sys = os.path.join(iso_dir, "nobis_a10_system.db")
            iso_modes = {
                "simulation": os.path.join(iso_dir, "nobis_a10_simulation.db"),
                "agua_cloud": os.path.join(iso_dir, "nobis_a10_agua_cloud.db"),
                "local_gateway": os.path.join(iso_dir, "nobis_a10_local_gateway.db"),
            }
            try:
                with (
                    patch.object(database, "DATA_DIR", iso_dir),
                    patch.object(database, "SYSTEM_DB_PATH", iso_sys),
                    patch.object(database, "MODE_DB_PATHS", iso_modes),
                ):
                    database.reset_secret_key_cache()
                    database.reset_db_caches()
                    database.init_all_databases()
                    with temporary_settings({"comm_mode": "simulation", "agua_password": "upd-secret-pass"}):
                        r_stat = self.client.get("/api/system/update/status")
                        self.assertEqual(r_stat.status_code, 200)
                        self.assertIn("channel", r_stat.json())

                        self.assertEqual(
                            self.client.post("/api/system/update/config", json={"channel": "evil"}).status_code,
                            400,
                        )
                        self.assertEqual(
                            self.client.post("/api/system/update/check", json={"channel": "evil"}).status_code,
                            400,
                        )
                        self.assertEqual(
                            self.client.post("/api/system/update/rollback").status_code,
                            400,
                        )

                        r_cfg = self.client.post(
                            "/api/system/update/config",
                            json={"channel": "releases", "auto_check": False, "auto_apply": False},
                        )
                        self.assertEqual(r_cfg.status_code, 200)
                        self.assertEqual(r_cfg.json()["channel"], "releases")
                        self.assertFalse(r_cfg.json()["auto_check"])
            finally:
                database.reset_secret_key_cache()
                database.reset_db_caches()

        r_health = self.client.get("/health")
        self.assertEqual(r_health.status_code, 200)
        self.assertIn("active_release_id", r_health.json())
        self.assertIn("self_update_supported", r_health.json())

        with patch.dict(
            os.environ,
            {
                "NOBIS_ASSET_BUST": "v3.0.1-abcdef1",
                "NOBIS_ACTIVE_RELEASE_ID": "v3.0.1-abcdef1",
                "NOBIS_SUPERVISOR_ENABLED": "1",
            },
            clear=False,
        ):
            r_spa = self.client.get("/")
            self.assertEqual(r_spa.status_code, 200)

            r_health2 = self.client.get("/health")
            self.assertEqual(r_health2.status_code, 200)
            self.assertEqual(r_health2.json()["active_release_id"], "v3.0.1-abcdef1")
            self.assertTrue(r_health2.json()["self_update_supported"])

    def test_dockerfile_and_workflow_git_commit_arg(self):
        with open(os.path.join(config.BASE_DIR, "Dockerfile"), encoding="utf-8") as fh:
            df = fh.read()
        self.assertIn('ARG GIT_COMMIT=""', df)
        self.assertIn("NOBIS_IMAGE_COMMIT=${GIT_COMMIT}", df)

        repo_root = os.path.dirname(config.BASE_DIR)
        pub_path = os.path.join(repo_root, ".github", "workflows", "docker-publish.yml")
        if os.path.isfile(pub_path):
            with open(pub_path, encoding="utf-8") as fh:
                pub = fh.read()
            self.assertIn("GIT_COMMIT=${{ github.sha }}", pub)
            self.assertIn("frontend-dist-release", pub)
            self.assertIn("frontend-dist.tar.gz", pub)

    def test_docker_env_version_vars_and_stale_env_guard(self):
        from services.update_service import _APP_VERSION_RE

        repo_root = os.path.dirname(config.BASE_DIR)
        with open(os.path.join(repo_root, "VERSION"), encoding="utf-8") as fh:
            expected_version = fh.read().strip()

        with open(os.path.join(config.BASE_DIR, "Dockerfile"), encoding="utf-8") as fh:
            df = fh.read()
        self.assertIn(f"ARG APP_VERSION={expected_version}", df)
        self.assertIn(f"ARG DOCKER_VERSION=v{expected_version}", df)
        self.assertIn("APP_VERSION=${APP_VERSION}", df)
        self.assertIn("DOCKER_VERSION=${DOCKER_VERSION}", df)

        with open(os.path.join(config.BASE_DIR, "config.py"), encoding="utf-8") as fh:
            cfg_txt = fh.read()
        m_ver = _APP_VERSION_RE.search(cfg_txt)
        self.assertIsNotNone(m_ver)
        self.assertEqual(m_ver.group(1), expected_version)

        # Garde-fou anti-variable figée (ex: conteneur mis à jour ayant conservé APP_VERSION=2.2.0)
        with patch.dict(os.environ, {"APP_VERSION": "2.2.0", "DOCKER_VERSION": "2.2.0"}, clear=False):
            os.environ.pop("NOBIS_ACTIVE_RELEASE_ID", None)
            self.assertEqual(config._resolve_app_version("2.4.0"), "2.4.0")
            self.assertEqual(config._resolve_docker_version("2.4.0"), "v2.4.0")

        # Une variable >= code ou un override actif est respecté
        with patch.dict(os.environ, {"APP_VERSION": "2.5.0", "DOCKER_VERSION": "v2.5.0"}, clear=False):
            os.environ.pop("NOBIS_ACTIVE_RELEASE_ID", None)
            self.assertEqual(config._resolve_app_version("2.4.0"), "2.5.0")
            self.assertEqual(config._resolve_docker_version("2.5.0"), "v2.5.0")

        with patch.dict(
            os.environ,
            {"APP_VERSION": "2.2.0", "DOCKER_VERSION": "v2.2.0+abc", "NOBIS_ACTIVE_RELEASE_ID": "v2.2.0-abc"},
            clear=False,
        ):
            self.assertEqual(config._resolve_app_version("2.4.0"), "2.2.0")
            self.assertEqual(config._resolve_docker_version("2.2.0"), "v2.2.0+abc")

        # build_child_env corrige aussi DOCKER_VERSION obsolète au démarrage sur image Docker
        child_env = build_child_env(
            {"PATH": "/usr/bin", "APP_VERSION": "2.2.0", "DOCKER_VERSION": "2.2.0"},
            {"target_dir": config.BASE_DIR, "is_override": False, "release": None},
            config.BASE_DIR,
            "2.4.0",
        )
        self.assertEqual(child_env["APP_VERSION"], "2.4.0")
        self.assertEqual(child_env["DOCKER_VERSION"], "v2.4.0")

        # Aucun artefact v1.0 résiduel
        for rel_v1 in (
            "docs/screenshots/cockpit_triarc_v1.0.png",
            "docs/screenshots/cockpit_timeline_v1.0.png",
        ):
            self.assertFalse(os.path.exists(os.path.join(config.BASE_DIR, *rel_v1.split("/"))))
        index_html = os.path.join(config.FRONTEND_DIST_DIR, "index.html")
        if os.path.isfile(index_html):
            with open(index_html, encoding="utf-8") as fh:
                self.assertNotIn("v1.0", fh.read())
        with open(os.path.join(config.REPO_ROOT, "README.md"), encoding="utf-8") as fh:
            self.assertNotIn("v1.0", fh.read())

    def test_frontend_dist_asset_staging_and_env_wiring(self):
        with open(os.path.join(config.BASE_DIR, "requirements.txt"), encoding="utf-8") as fh:
            req_txt = fh.read()
        with open(os.path.join(config.BASE_DIR, "matter_bridge", "package.json"), encoding="utf-8") as fh:
            pkg_json = fh.read()

        repo_files = {
            "malexxx-Stove-Cockpit-1234567/backend/server.py": "def main():\n    pass\n",
            "malexxx-Stove-Cockpit-1234567/backend/main.py": "app = object()\n",
            "malexxx-Stove-Cockpit-1234567/backend/config.py": 'APP_VERSION = "0.0.10"\n',
            "malexxx-Stove-Cockpit-1234567/backend/requirements.txt": req_txt,
            "malexxx-Stove-Cockpit-1234567/backend/routers/admin.py": "# router\n",
            "malexxx-Stove-Cockpit-1234567/backend/services/update_service.py": "# service\n",
            "malexxx-Stove-Cockpit-1234567/backend/matter_bridge/package.json": pkg_json,
            "malexxx-Stove-Cockpit-1234567/frontend/index.html": "<html>old</html>\n",
        }
        fe_files = {
            "frontend_dist/index.html": '<html><script type="module" crossorigin src="./assets/index-NEW.js"></script></html>\n',
            "frontend_dist/assets/index-NEW.js": "console.log('new');\n",
            "frontend_dist/js/core/ui_core.js": "// new ui_core\n",
        }

        def _make_tar(entries: dict[str, str], path: str) -> None:
            with tarfile.open(path, "w:gz") as tf:
                for arc_name, text in entries.items():
                    raw = text.encode("utf-8")
                    ti = tarfile.TarInfo(arc_name)
                    ti.size = len(raw)
                    tf.addfile(ti, io.BytesIO(raw))

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "data")
            image_dir = os.path.join(tmp, "image")
            os.makedirs(os.path.join(image_dir, "matter_bridge"), exist_ok=True)
            with open(os.path.join(image_dir, "requirements.txt"), "w", encoding="utf-8") as fh:
                fh.write(req_txt)
            with open(os.path.join(image_dir, "matter_bridge", "package.json"), "w", encoding="utf-8") as fh:
                fh.write(pkg_json)

            src_tar = os.path.join(tmp, "src.tar.gz")
            fe_tar = os.path.join(tmp, "frontend-dist.tar.gz")
            _make_tar(repo_files, src_tar)
            _make_tar(fe_files, fe_tar)

            rel = _stage_and_promote_release(
                src_tar,
                data_dir,
                image_dir,
                sha="1234567890abcdef1234567890abcdef12345678",
                channel="releases",
                fallback_version="0.0.10",
                frontend_tar_path=fe_tar,
            )
            self.assertTrue(rel["frontend_updated"])

            target = resolve_boot_target(data_dir, image_dir, "0.0.9")
            self.assertTrue(target["is_override"])
            env_override = build_child_env({"PATH": "/usr/bin"}, target, image_dir, "0.0.9")
            expected_fe_dir = os.path.join(target["target_dir"], "frontend_dist")
            self.assertEqual(env_override["STOVE_FRONTEND_DIST"], expected_fe_dir)
            with open(os.path.join(expected_fe_dir, "index.html"), encoding="utf-8") as fh:
                self.assertIn("index-NEW.js", fh.read())

            env_image = build_child_env(
                env_override,
                {"target_dir": image_dir, "is_override": False, "release": None},
                image_dir,
                "0.0.10",
            )
            self.assertNotIn("STOVE_FRONTEND_DIST", env_image)

    def test_frontend_dist_fallback_assembly_without_asset(self):
        with open(os.path.join(config.BASE_DIR, "requirements.txt"), encoding="utf-8") as fh:
            req_txt = fh.read()
        with open(os.path.join(config.BASE_DIR, "matter_bridge", "package.json"), encoding="utf-8") as fh:
            pkg_json = fh.read()

        with tempfile.TemporaryDirectory() as tmp:
            stage_dir = os.path.join(tmp, "stage")
            image_dir = os.path.join(tmp, "image")
            os.makedirs(os.path.join(image_dir, "frontend_dist", "assets"), exist_ok=True)
            os.makedirs(os.path.join(image_dir, "frontend_dist", "css"), exist_ok=True)
            with open(os.path.join(image_dir, "frontend_dist", "index.html"), "w", encoding="utf-8") as fh:
                fh.write('<head><script type="module" crossorigin src="./assets/index-IMG.js"></script></head>')
            with open(os.path.join(image_dir, "frontend_dist", "assets", "index-IMG.js"), "w", encoding="utf-8") as fh:
                fh.write("console.log('img-bundle');")
            with open(os.path.join(image_dir, "frontend_dist", "css", "tailwind.generated.css"), "w", encoding="utf-8") as fh:
                fh.write(".flex{display:flex}.hidden{display:none}")

            os.makedirs(os.path.join(stage_dir, "backend", "routers"), exist_ok=True)
            os.makedirs(os.path.join(stage_dir, "backend", "services"), exist_ok=True)
            os.makedirs(os.path.join(stage_dir, "backend", "matter_bridge"), exist_ok=True)
            os.makedirs(os.path.join(stage_dir, "frontend", "partials"), exist_ok=True)
            os.makedirs(os.path.join(stage_dir, "frontend", "public", "js", "core"), exist_ok=True)
            with open(os.path.join(stage_dir, "backend", "server.py"), "w", encoding="utf-8") as fh:
                fh.write("pass\n")
            with open(os.path.join(stage_dir, "backend", "main.py"), "w", encoding="utf-8") as fh:
                fh.write("pass\n")
            with open(os.path.join(stage_dir, "backend", "config.py"), "w", encoding="utf-8") as fh:
                fh.write('APP_VERSION = "0.0.10"\n')
            with open(os.path.join(stage_dir, "backend", "requirements.txt"), "w", encoding="utf-8") as fh:
                fh.write(req_txt)
            with open(os.path.join(stage_dir, "backend", "matter_bridge", "package.json"), "w", encoding="utf-8") as fh:
                fh.write(pkg_json)
            with open(os.path.join(stage_dir, "frontend", "partials", "hdr.html"), "w", encoding="utf-8") as fh:
                fh.write('<span id="hdr-conn-phone"></span>')
            with open(os.path.join(stage_dir, "frontend", "public", "js", "core", "ui_core.js"), "w", encoding="utf-8") as fh:
                fh.write("// updated from main\n")
            with open(os.path.join(stage_dir, "frontend", "index.html"), "w", encoding="utf-8") as fh:
                fh.write('<head><script type="module" src="/src/main.js"></script></head><body><!-- @include partials/hdr.html --></body>')

            ok = _flatten_monorepo_stage_if_needed(stage_dir, image_dir=image_dir)
            self.assertTrue(ok)
            self.assertFalse(os.path.exists(os.path.join(stage_dir, "frontend")))
            with open(os.path.join(stage_dir, "frontend_dist", "index.html"), encoding="utf-8") as fh:
                html = fh.read()
            self.assertIn('<span id="hdr-conn-phone"></span>', html)
            self.assertIn('./assets/index-IMG.js', html)
            self.assertNotIn('/src/main.js', html)
            with open(os.path.join(stage_dir, "frontend_dist", "js", "core", "ui_core.js"), encoding="utf-8") as fh:
                self.assertIn("updated from main", fh.read())
            self.assertTrue(os.path.isfile(os.path.join(stage_dir, "frontend_dist", "css", "tailwind.generated.css")))

    def test_fetch_latest_release_info_extracts_frontend_dist_asset(self):
        class _FakeReleaseClient:
            async def get(self, url: str, **_kwargs):
                if url.endswith("/releases/latest"):
                    return _FakeResp(
                        200,
                        json_data={
                            "tag_name": "v0.0.10",
                            "target_commitish": "a" * 40,
                            "tarball_url": "https://api.github.com/repos/malexxx/Stove-Cockpit/tarball/v0.0.10",
                            "assets": [
                                {
                                    "name": "frontend-dist.tar.gz",
                                    "browser_download_url": "https://github.com/malexxx/Stove-Cockpit/releases/download/v0.0.10/frontend-dist.tar.gz",
                                }
                            ],
                        },
                    )
                return _FakeResp(404, json_data={})

        @asynccontextmanager
        async def _fake_borrow(timeout: float = 15.0):
            yield _FakeReleaseClient()

        with patch("services.update_service.borrow_http_client", _fake_borrow):
            info = asyncio.run(_fetch_latest_release_info("malexxx/Stove-Cockpit"))

        self.assertEqual(
            info["frontend_dist_url"],
            "https://github.com/malexxx/Stove-Cockpit/releases/download/v0.0.10/frontend-dist.tar.gz",
        )

    def test_resolve_boot_target_purges_same_version_when_same_commit_or_missing_frontend(self):
        with tempfile.TemporaryDirectory() as data_dir, tempfile.TemporaryDirectory() as img_dir:
            os.makedirs(os.path.join(img_dir, "frontend_dist"), exist_ok=True)
            with open(os.path.join(img_dir, "frontend_dist", "index.html"), "w", encoding="utf-8") as fh:
                fh.write("<html>img</html>")

            rel_id = "v0.0.91-1111111"
            rel_dir = os.path.join(data_dir, "updates", "releases", rel_id)
            os.makedirs(rel_dir, exist_ok=True)
            for fn in ("server.py", "main.py"):
                with open(os.path.join(rel_dir, fn), "w", encoding="utf-8") as fh:
                    fh.write("# stub\n")

            rel_payload = {
                "id": rel_id,
                "app_version": "0.0.91",
                "display_version": "v0.0.91+1111111",
                "sha": "1111111" + "0" * 33,
                "pending_verify": False,
            }

            # 1. Version égale mais override sans frontend_dist alors que l'image en a un -> purge
            write_update_state(data_dir, {"active_release": dict(rel_payload)})
            t1 = resolve_boot_target(data_dir, img_dir, "0.0.91", "2222222" + "0" * 33)
            self.assertFalse(t1["is_override"])
            self.assertEqual(t1["target_dir"], img_dir)
            self.assertEqual(read_update_state(data_dir)["last_rollback"]["reason"], "docker_image_frontend_complete")

            # 2. Override avec son propre frontend_dist et un commit différent -> conservé
            os.makedirs(os.path.join(rel_dir, "frontend_dist"), exist_ok=True)
            with open(os.path.join(rel_dir, "frontend_dist", "index.html"), "w", encoding="utf-8") as fh:
                fh.write("<html>rel</html>")
            write_update_state(data_dir, {"active_release": dict(rel_payload)})
            t2 = resolve_boot_target(data_dir, img_dir, "0.0.91", "2222222" + "0" * 33)
            self.assertTrue(t2["is_override"])
            self.assertEqual(os.path.realpath(t2["target_dir"]), os.path.realpath(rel_dir))

            # 3. Version égale et même commit que l'image -> purge
            t3 = resolve_boot_target(data_dir, img_dir, "0.0.91", "1111111" + "0" * 33)
            self.assertFalse(t3["is_override"])
            self.assertEqual(t3["target_dir"], img_dir)
            self.assertEqual(read_update_state(data_dir)["last_rollback"]["reason"], "docker_image_same_commit")

    def test_frontend_mismatch_detection_and_overlay_staging(self):
        from services.update_service import (
            _compute_update_available,
            _inspect_served_frontend,
            _stage_frontend_dist,
            get_update_status,
        )

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "data")
            fe_dir = os.path.join(tmp, "fe_dist")
            os.makedirs(fe_dir, exist_ok=True)
            with open(os.path.join(fe_dir, "index.html"), "w", encoding="utf-8") as fh:
                fh.write("<html></html>")
            with open(os.path.join(fe_dir, "manifest.json"), "w", encoding="utf-8") as fh:
                json.dump({"version": "0.0.6"}, fh)

            rel_id = "v0.0.91-aaaaaaa"
            rel_dir = os.path.join(data_dir, "updates", "releases", rel_id)
            os.makedirs(rel_dir, exist_ok=True)
            for fn in ("server.py", "main.py"):
                with open(os.path.join(rel_dir, fn), "w", encoding="utf-8") as fh:
                    fh.write("# stub\n")
            write_update_state(data_dir, {"active_release": {"id": rel_id, "app_version": "0.0.91", "sha": "a" * 40}})

            with (
                patch.object(config, "FRONTEND_DIST_DIR", fe_dir),
                patch.object(config, "APP_VERSION", "0.0.91"),
            ):
                fe_info = _inspect_served_frontend(data_dir, read_update_state(data_dir))
                self.assertTrue(fe_info["frontend_mismatch"])
                self.assertFalse(fe_info["frontend_synced"])
                self.assertEqual(fe_info["frontend_version"], "0.0.6")

                status = get_update_status(data_dir=data_dir)
                self.assertTrue(status["frontend_mismatch"])
                self.assertEqual(status["frontend_version"], "0.0.6")

                avail, note = _compute_update_available(
                    "main",
                    "a" * 40,
                    "0.0.91",
                    "0.0.91",
                    "a" * 40,
                    read_update_state(data_dir),
                    supervisor_active=True,
                    frontend_mismatch=True,
                )
                self.assertTrue(avail)
                self.assertIn("obsolète", note)

            # Overlay de sources main par-dessus frontend-dist.tar.gz sans erreur copytree sur soi-même
            stage_dir = os.path.join(tmp, "stage")
            os.makedirs(os.path.join(stage_dir, "frontend", "partials"), exist_ok=True)
            os.makedirs(os.path.join(stage_dir, "frontend", "public", "js", "core"), exist_ok=True)
            with open(os.path.join(stage_dir, "frontend", "partials", "hdr.html"), "w", encoding="utf-8") as fh:
                fh.write("<header>main-header</header>")
            with open(os.path.join(stage_dir, "frontend", "public", "js", "core", "ui_core.js"), "w", encoding="utf-8") as fh:
                fh.write("// main ui_core")
            with open(os.path.join(stage_dir, "frontend", "index.html"), "w", encoding="utf-8") as fh:
                fh.write('<head><script type="module" src="/src/main.js"></script></head><body><!-- @include partials/hdr.html --></body>')

            fe_tar = os.path.join(tmp, "fe.tar.gz")
            with tarfile.open(fe_tar, "w:gz") as tf:
                for arc_name, content in {
                    "frontend_dist/index.html": '<html><script type="module" crossorigin src="./assets/index-REL.js"></script></html>',
                    "frontend_dist/assets/index-REL.js": "console.log('rel');",
                    "frontend_dist/css/tailwind.generated.css": ".bg-sky-950\\/65{color:#fff}",
                }.items():
                    raw = content.encode("utf-8")
                    ti = tarfile.TarInfo(arc_name)
                    ti.size = len(raw)
                    tf.addfile(ti, io.BytesIO(raw))

            ok = _stage_frontend_dist(stage_dir, image_dir=tmp, frontend_tar_path=fe_tar, overlay_source=True)
            self.assertTrue(ok)
            with open(os.path.join(stage_dir, "frontend_dist", "index.html"), encoding="utf-8") as fh:
                html_out = fh.read()
            self.assertIn("<header>main-header</header>", html_out)
            self.assertIn("./assets/index-REL.js", html_out)
            self.assertTrue(os.path.isfile(os.path.join(stage_dir, "frontend_dist", "css", "tailwind.generated.css")))

    def test_render_spa_html_injects_asset_cache_bust_preserving_vite_hashed_assets(self):
        from routers import dashboard as dashboard_mod

        with tempfile.TemporaryDirectory() as fe_dir:
            sample_html = (
                '<html><head>'
                '<link rel="stylesheet" href="./css/tailwind.generated.css" />'
                '<link rel="stylesheet" href="/css/styles.css" />'
                '<script type="module" crossorigin src="./assets/index-DzJVUf1h.js"></script>'
                '<script defer src="/js/core/ui_core.js"></script>'
                '</head></html>'
            )
            with open(os.path.join(fe_dir, "index.html"), "w", encoding="utf-8") as fh:
                fh.write(sample_html)

            with (
                patch.object(dashboard_mod, "FRONTEND_DIST_DIR", fe_dir),
                patch.object(dashboard_mod, "STATIC_DIR", fe_dir),
                patch.dict(os.environ, {"NOBIS_ASSET_BUST": "v3.0.1-abcdef1"}, clear=False),
            ):
                rendered = dashboard_mod.render_spa_html()

            self.assertIn("./css/tailwind.generated.css?v=v3.0.1-abcdef1", rendered)
            self.assertIn("/css/styles.css?v=v3.0.1-abcdef1", rendered)
            self.assertIn("/js/core/ui_core.js?v=v3.0.1-abcdef1", rendered)
            self.assertIn("./assets/index-DzJVUf1h.js", rendered)
            self.assertNotIn("./assets/index-DzJVUf1h.js?v=", rendered)

    def test_next_channel_docker_version_and_no_releases_downgrade(self):
        from services.update_service import VALID_CHANNELS, _compute_update_available

        self.assertIn("next", VALID_CHANNELS)
        with patch.dict(os.environ, {"DOCKER_VERSION": "next", "NOBIS_ACTIVE_RELEASE_ID": ""}, clear=False):
            self.assertEqual(config._resolve_docker_version("2.0.2"), "v2.0.2-next")
            self.assertEqual(config._resolve_app_version("2.0.2"), "2.0.2")

        with (
            patch.dict(os.environ, {"NOBIS_UPDATE_CHANNEL": "", "DOCKER_VERSION": "v2.0.2-next"}, clear=False),
            patch("services.update_service.get_settings_dict", return_value={}),
        ):
            prefs = get_update_settings()
            self.assertEqual(prefs["channel"], "next")

        avail, note = _compute_update_available(
            "releases",
            "f" * 40,
            "0.1.0",
            "2.0.2",
            "a" * 40,
            {"active_release": None},
            supervisor_active=True,
        )
        self.assertFalse(avail)
        self.assertIn("antérieure", note)

        # Bascule bidirectionnelle main <-> next
        avail_to_next, _ = _compute_update_available(
            "next",
            "b" * 40,
            "2.0.2",
            "0.1.0",
            "a" * 40,
            {"active_release": None},
            supervisor_active=True,
        )
        self.assertTrue(avail_to_next)

        avail_back_to_main, _ = _compute_update_available(
            "main",
            "c" * 40,
            "2.0.1",
            "2.0.2",
            "b" * 40,
            {"active_release": {"id": "v2.0.2-bbbbbbb", "sha": "b" * 40}},
            supervisor_active=True,
        )
        self.assertTrue(avail_back_to_main)

    def test_frontend_dist_url_guards_stale_release_and_supports_branch_prerelease(self):
        from services.update_service import _fetch_latest_release_frontend_dist_url

        exp_sha = "b" * 40

        class _FakeFeClient:
            async def get(self, url: str, **_kwargs):
                if url.endswith("/releases/tags/next-prerelease"):
                    return _FakeResp(
                        200,
                        json_data={
                            "tag_name": "next-prerelease",
                            "target_commitish": exp_sha,
                            "assets": [
                                {
                                    "name": "frontend-dist.tar.gz",
                                    "browser_download_url": "https://github.com/malexxx/Stove-Cockpit/releases/download/next-prerelease/frontend-dist.tar.gz",
                                }
                            ],
                        },
                    )
                if url.endswith("/releases/latest"):
                    return _FakeResp(
                        200,
                        json_data={
                            "tag_name": "v0.1.0",
                            "assets": [
                                {
                                    "name": "frontend-dist.tar.gz",
                                    "browser_download_url": "https://github.com/malexxx/Stove-Cockpit/releases/download/v0.1.0/frontend-dist.tar.gz",
                                }
                            ],
                        },
                    )
                return _FakeResp(404, json_data={})

        @asynccontextmanager
        async def _fake_borrow(timeout: float = 15.0):
            yield _FakeFeClient()

        with patch("services.update_service.borrow_http_client", _fake_borrow):
            stale_url = asyncio.run(_fetch_latest_release_frontend_dist_url("malexxx/Stove-Cockpit", min_version="2.0.2"))
            self.assertEqual(stale_url, "")
            next_url = asyncio.run(
                _fetch_latest_release_frontend_dist_url(
                    "malexxx/Stove-Cockpit",
                    min_version="2.0.2",
                    branch="next",
                    expected_sha=exp_sha,
                )
            )
            self.assertIn("/next-prerelease/frontend-dist.tar.gz", next_url)

    def test_reload_flag_roundtrip_and_post_uvicorn_sigterm_exit_code(self):
        import signal
        from services import lifecycle as lc
        from services.update_bootstrap import EXIT_CODE_RELOAD, consume_reload_requested, mark_reload_requested

        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(consume_reload_requested(tmp))
            mark_reload_requested(tmp)
            self.assertTrue(consume_reload_requested(tmp))
            self.assertFalse(consume_reload_requested(tmp))

        def _fake_uvicorn_run(*_args, **_kwargs):
            lc.request_reload()
            sigterm_num = getattr(signal, "SIGTERM", None)
            if sigterm_num is not None and hasattr(signal, "raise_signal"):
                signal.raise_signal(sigterm_num)

        lc.reset_reload_requested()
        with (
            patch("uvicorn.run", _fake_uvicorn_run),
            patch("database.init_all_databases"),
            patch("services.api_token_service.get_or_create_api_token"),
        ):
            with self.assertRaises(SystemExit) as cm:
                server_mod._run_server(["--host", "127.0.0.1", "--port", "8080"])
            self.assertEqual(cm.exception.code, EXIT_CODE_RELOAD)
        lc.reset_reload_requested()

    def test_check_android_apk_release_prefers_signed_and_falls_back(self):
        from fastapi.testclient import TestClient
        import main as app_main
        from services.update_service import check_android_apk_release

        class _FakeApkClient:
            async def get(self, url: str, **_kwargs):
                if url.endswith("/releases/tags/next-prerelease"):
                    return _FakeResp(404, json_data={})
                if url.endswith("/releases/latest"):
                    return _FakeResp(
                        200,
                        json_data={
                            "tag_name": "v2.0.3",
                            "name": "Stove Cockpit v2.0.3",
                            "html_url": "https://github.com/malexxx/Stove-Cockpit/releases/tag/v2.0.3",
                            "published_at": "2026-11-29T21:00:00Z",
                            "assets": [
                                {
                                    "name": "StoveCockpit-v2.0.3-debug.apk",
                                    "size": 12000000,
                                    "browser_download_url": "https://github.com/malexxx/Stove-Cockpit/releases/download/v2.0.3/StoveCockpit-v2.0.3-debug.apk",
                                },
                                {
                                    "name": "StoveCockpit-v2.0.3.apk",
                                    "size": 10485760,
                                    "browser_download_url": "https://github.com/malexxx/Stove-Cockpit/releases/download/v2.0.3/StoveCockpit-v2.0.3.apk",
                                },
                            ],
                        },
                    )
                if url.endswith("/releases/tags/main-prerelease"):
                    return _FakeResp(
                        200,
                        json_data={
                            "tag_name": "main-prerelease",
                            "name": "Stove Cockpit v2.0.3 (main build)",
                            "html_url": "https://github.com/malexxx/Stove-Cockpit/releases/tag/main-prerelease",
                            "assets": [
                                {
                                    "name": "StoveCockpit-main.apk",
                                    "size": 9500000,
                                    "browser_download_url": "https://github.com/malexxx/Stove-Cockpit/releases/download/main-prerelease/StoveCockpit-main.apk",
                                }
                            ],
                        },
                    )
                return _FakeResp(404, json_data={})

        @asynccontextmanager
        async def _fake_borrow(timeout: float = 15.0):
            yield _FakeApkClient()

        with patch("services.update_service.borrow_http_client", _fake_borrow):
            res_next = asyncio.run(check_android_apk_release("next"))
            self.assertEqual(res_next["status"], "ok")
            self.assertTrue(res_next["fallback_used"])
            self.assertEqual(res_next["resolved_channel"], "releases")
            self.assertEqual(res_next["apk_version"], "2.0.3")
            self.assertEqual(res_next["asset_name"], "StoveCockpit-v2.0.3.apk")
            self.assertFalse(res_next["is_debug"])

            res_main = asyncio.run(check_android_apk_release("main"))
            self.assertEqual(res_main["apk_version"], "2.0.3")
            self.assertEqual(res_main["asset_name"], "StoveCockpit-main.apk")

            with TestClient(app_main.app) as client:
                r = client.get("/api/system/mobile-app/android?channel=main")
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["asset_name"], "StoveCockpit-main.apk")
                r_bad = client.get("/api/system/mobile-app/android?channel=invalid")
                self.assertEqual(r_bad.status_code, 400)
