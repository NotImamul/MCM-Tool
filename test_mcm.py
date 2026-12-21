"""Automated unit tests for MCM (Minecraft Content Manager)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

import mcm


def _make_zip_bytes(entries: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_cfg(tmp: Path, key: str = "mods", **overrides: object) -> mcm.ContentConfig:
    mc_dir = tmp / ".minecraft"
    backup_root = mc_dir / "MCM_BACKUPS"
    cts = mcm.build_content_types(mc_dir, backup_root, "1.21.4", "fabric", 4, "release")
    base = next(c for c in cts if c.key == key)
    if overrides:
        from dataclasses import replace
        base = replace(base, **overrides)
    return base


class FakeResponse:
    """Minimal urlopen response stub."""

    def __init__(self, body: bytes, content_length: int | None = None) -> None:
        self._buf = io.BytesIO(body)
        self.headers = {}
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        pass


class TestHelpersAndValidation(unittest.TestCase):
    def test_normalize_id_preserves_separator_distinction(self) -> None:
        self.assertEqual(mcm.normalize_id("fabric_api"), mcm.normalize_id("fabric-api"))
        self.assertNotEqual(mcm.normalize_id("abc-def"), mcm.normalize_id("abcdef"))

    def test_parse_selection_indices_rejects_unicode_and_overflow(self) -> None:
        self.assertEqual(mcm.parse_selection_indices("1,3-5 2", 6), [1, 3, 4, 5, 2])
        self.assertIsNone(mcm.parse_selection_indices("²", 5))
        self.assertIsNone(mcm.parse_selection_indices("٣", 5))
        self.assertIsNone(mcm.parse_selection_indices("9" * 5000, 5))
        self.assertIsNone(mcm.parse_selection_indices("4-2", 5))
        self.assertIsNone(mcm.parse_selection_indices("0", 5))

    def test_safe_url_preserves_percent_escapes(self) -> None:
        self.assertEqual(
            mcm.safe_url("https://cdn.example.com/a%2Fb/my mod%2B1.jar"),
            "https://cdn.example.com/a%2Fb/my%20mod%2B1.jar",
        )
        self.assertEqual(
            mcm.safe_url("https://cdn.example.com/100%real.jar"),
            "https://cdn.example.com/100%25real.jar",
        )

    def test_sanitize_filename_strips_traversal(self) -> None:
        self.assertEqual(mcm.sanitize_filename("../../evil.jar"), "evil.jar")
        self.assertEqual(mcm.sanitize_filename(r"C:\tmp\bad:name?.zip"), "bad_name_.zip")
        self.assertEqual(mcm.sanitize_filename("..", "fallback.jar"), "fallback.jar")

    def test_is_plausible_mc_version(self) -> None:
        for valid in ("1.21.4", "1.20", "26.3", "24w14a", "1.21-pre1", "1.21-rc2"):
            self.assertTrue(mcm.is_plausible_mc_version(valid), valid)
        for bad in ("", "abc", "1.21..4", "fabric"):
            self.assertFalse(mcm.is_plausible_mc_version(bad), bad)

    def test_conflicting_loader_config_rejected(self) -> None:
        with mock.patch.object(mcm, "prompt_for_loader", return_value=("fabric", 4)) as mocked:
            loader, cf_id, prompted = mcm.resolve_loader_config("fabric", 1)
        mocked.assert_called_once()
        self.assertTrue(prompted)
        self.assertEqual((loader, cf_id), ("fabric", 4))

    def test_color_disabled_strips_ansi(self) -> None:
        old = mcm._USE_COLOR
        try:
            mcm._USE_COLOR = False
            self.assertEqual(mcm.c("hello", mcm.Color.RED, mcm.Color.BOLD), "hello")
        finally:
            mcm._USE_COLOR = old

    def test_murmur2_streaming_matches_reference(self) -> None:
        samples = [
            b"",
            b"a",
            b"ab",
            b"abc",
            b"abcd",
            b"abcde",
            b" \t\r\n ",
            b"hello \nworld\t\r\n1234567890" * 50,
        ]
        for data in samples:
            expected = mcm.compute_curseforge_fingerprint(data)
            filtered = data.translate(None, b"\t\n\r ")
            for chunk_sz in (1, 2, 3, 4, 5, 7, 13):
                chunks = [filtered[i : i + chunk_sz] for i in range(0, len(filtered), chunk_sz)]
                actual = mcm._murmur2_mix_bytes(len(filtered), chunks)
                self.assertEqual(actual, expected, f"mismatch for len={len(data)} chunk={chunk_sz}")

    def test_hash_local_file_skips_cf_when_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sample.jar"
            p.write_bytes(b"hello minecraft world")
            sha512, cf_fp = mcm.hash_local_file(p, compute_sha512=True, compute_cf_fingerprint=False)
            self.assertEqual(sha512, hashlib.sha512(b"hello minecraft world").hexdigest())
            self.assertIsNone(cf_fp)


class TestBackupsAndTransactions(unittest.TestCase):
    def test_unique_backup_dirs_and_filenames_never_collide(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "MCM_BACKUPS"
            d1 = mcm.create_unique_backup_dir(root, "mods_modrinth")
            d2 = mcm.create_unique_backup_dir(root, "mods_modrinth")
            self.assertNotEqual(d1, d2)

            p1 = mcm.unique_backup_path(d1, "mod.jar")
            p1.write_bytes(b"first")
            p2 = mcm.unique_backup_path(d1, "mod.jar")
            self.assertNotEqual(p1, p2)
            self.assertEqual(p1.read_bytes(), b"first")

    def test_atomic_replace_refuses_to_clobber_other_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            old_mod = base / "mod-a-1.0.jar"
            other_mod = base / "mod-b.jar"
            temp_new = base / "tmp.part"
            bkp = mcm.create_unique_backup_dir(base / "MCM_BACKUPS", "mods")

            old_mod.write_bytes(b"old-a")
            other_mod.write_bytes(b"other-b")
            temp_new.write_bytes(b"new-a")

            with self.assertRaises(FileExistsError):
                mcm.atomic_replace_with_backup(
                    old_mod, temp_new, other_mod, bkp, allow_overwrite_dest=False
                )
            self.assertEqual(old_mod.read_bytes(), b"old-a")
            self.assertEqual(other_mod.read_bytes(), b"other-b")

    def test_atomic_replace_rolls_back_on_os_replace_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            old_mod = base / "mod-a-1.0.jar"
            dest_mod = base / "mod-a-2.0.jar"
            temp_new = base / "tmp.part"
            bkp = mcm.create_unique_backup_dir(base / "MCM_BACKUPS", "mods")

            old_mod.write_bytes(b"old-a")
            temp_new.write_bytes(b"new-a")

            with mock.patch.object(os, "replace", side_effect=OSError("locked")):
                with self.assertRaises(OSError):
                    mcm.atomic_replace_with_backup(
                        old_mod, temp_new, dest_mod, bkp, allow_overwrite_dest=False
                    )
            self.assertTrue(old_mod.exists())
            self.assertEqual(old_mod.read_bytes(), b"old-a")
            self.assertFalse(temp_new.exists())

    def test_install_batch_aborts_if_any_download_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            valid_zip = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "good", "version": "1.0"})})
            items: list[dict] = []

            def fake_download(url: str, temp_path: Path, **kwargs: object) -> None:
                if "bad" in url:
                    raise RuntimeError("network error")
                temp_path.write_bytes(valid_zip)

            batch = [
                {
                    "platform": "modrinth",
                    "project_id": "p1",
                    "version_id": "v1",
                    "name": "GoodMod",
                    "version_label": "1.0",
                    "release_type": "release",
                    "game_versions": ["1.21.4"],
                    "loaders": ["fabric"],
                    "filename": "good.jar",
                    "download_url": "https://example.com/good.jar",
                    "page_url": "https://modrinth.com/mod/good",
                },
                {
                    "platform": "modrinth",
                    "project_id": "p2",
                    "version_id": "v2",
                    "name": "BadDep",
                    "version_label": "1.0",
                    "release_type": "release",
                    "game_versions": ["1.21.4"],
                    "loaders": ["fabric"],
                    "filename": "bad.jar",
                    "download_url": "https://example.com/bad.jar",
                    "page_url": "https://modrinth.com/mod/bad",
                },
            ]

            with mock.patch.object(mcm, "download_file", side_effect=fake_download):
                ok = mcm.install_files_batch(batch, items, cfg, require_all=True)

            self.assertFalse(ok)
            self.assertEqual(list(cfg.directory.iterdir()), [])
            self.assertEqual(items, [])

    def test_install_batch_rejects_duplicate_destination_filenames(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            batch = [
                {
                    "platform": "modrinth",
                    "project_id": "p1",
                    "name": "ModA",
                    "filename": "shared.jar",
                    "download_url": "https://example.com/a.jar",
                    "page_url": "",
                },
                {
                    "platform": "modrinth",
                    "project_id": "p2",
                    "name": "ModB",
                    "filename": "shared.jar",
                    "download_url": "https://example.com/b.jar",
                    "page_url": "",
                },
            ]
            ok = mcm.install_files_batch(batch, [], cfg, require_all=True)
            self.assertFalse(ok)


class TestMetadataAndScanner(unittest.TestCase):
    def test_forge_neoforge_multi_mod_and_manifest_version(self) -> None:
        toml_text = '''
modLoader="javafml"
[[mods]]
modId="mainmod"
version="${file.jarVersion}"
displayName="Main Mod"

[[mods]]
modId="addonmod"
version="2.0.0"
displayName="Addon Mod"

[[dependencies.mainmod]]
modId="minecraft"
mandatory=true
'''
        # Test Python 3.10 fallback parser directly too.
        parsed_fallback = mcm._parse_simple_mods_toml(toml_text)
        self.assertEqual([m["modId"] for m in parsed_fallback], ["mainmod", "addonmod"])

        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            jar = cfg.directory / "multi.jar"
            jar.write_bytes(
                _make_zip_bytes(
                    {
                        "META-INF/neoforge.mods.toml": toml_text,
                        "META-INF/MANIFEST.MF": "Manifest-Version: 1.0\r\nImplementation-Version:\r\n 1.2.3\r\n",
                    }
                )
            )
            meta = mcm.read_item_metadata(jar, cfg)
            self.assertEqual(meta["item_id"], "mainmod")
            self.assertEqual(meta["version"], "1.2.3")
            self.assertEqual(meta["provides"], ["mainmod", "addonmod"])
            self.assertIn("+1 more", meta["name"])

    def test_pack_format_ranges_and_folder_packs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), key="resourcepacks")
            cfg.directory.mkdir(parents=True, exist_ok=True)

            # Zip pack with supported_formats dict.
            zip_pack = cfg.directory / "cool-pack.zip"
            zip_pack.write_bytes(
                _make_zip_bytes(
                    {
                        "pack.mcmeta": json.dumps(
                            {
                                "pack": {
                                    "pack_format": 34,
                                    "supported_formats": {"min_inclusive": 32, "max_inclusive": 46},
                                }
                            }
                        )
                    }
                )
            )
            # Unzipped directory pack.
            dir_pack = cfg.directory / "local-dir-pack"
            dir_pack.mkdir()
            (dir_pack / "pack.mcmeta").write_text(
                json.dumps({"pack": {"pack_format": 42}}), encoding="utf-8"
            )

            items = mcm.scan_local_items(cfg, compute_hashes=False)
            self.assertEqual(len(items), 2)
            by_name = {i["filename"]: i for i in items}
            self.assertEqual(by_name["cool-pack.zip"]["installed_version"], "zip")
            self.assertEqual(by_name["cool-pack.zip"]["pack_formats"], "32-46")
            self.assertTrue(by_name["local-dir-pack"]["is_dir"])
            self.assertEqual(by_name["local-dir-pack"]["pack_formats"], "42")

    def test_corrupt_archive_sets_meta_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            bad = cfg.directory / "broken.jar"
            bad.write_bytes(b"not a zip at all")
            meta = mcm.read_item_metadata(bad, cfg)
            self.assertIsNotNone(meta["meta_error"])

    def test_datapack_discovery_prefers_global_and_lists_worlds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            (mc_dir / "datapacks").mkdir(parents=True)
            (mc_dir / "global_packs").mkdir(parents=True)
            w1 = mc_dir / "saves" / "Survival"
            (w1 / "datapacks").mkdir(parents=True)
            (w1 / "level.dat").write_bytes(b"lvl")

            targets = mcm.discover_datapack_targets(mc_dir)
            self.assertEqual(targets[0][1], mc_dir / "global_packs")
            self.assertTrue(any(label == "World: Survival" for label, _ in targets))

    def test_sync_category_items_detects_external_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            st = mcm._new_category_state()
            mcm.sync_category_items(cfg, st)
            st["checked"] = True
            self.assertEqual(len(st["items"]), 0)

            (cfg.directory / "added.jar").write_bytes(
                _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "added", "version": "1.0"})})
            )
            changed = mcm.sync_category_items(cfg, st)
            self.assertTrue(changed)
            self.assertFalse(st["checked"])
            self.assertEqual(len(st["items"]), 1)

            (cfg.directory / "added.jar").unlink()
            changed2 = mcm.sync_category_items(cfg, st)
            self.assertTrue(changed2)
            self.assertEqual(len(st["items"]), 0)


class TestApiDownloadAndDeps(unittest.TestCase):
    def test_http_json_wraps_timeout_and_bad_json(self) -> None:
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaises(RuntimeError):
                mcm.http_json("https://example.com/api")
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(b"{bad json")):
            with self.assertRaises(RuntimeError):
                mcm.http_json("https://example.com/api")

    def test_download_file_rejects_truncated_and_corrupt_zip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td) / "file.part"
            with mock.patch("urllib.request.urlopen", return_value=FakeResponse(b"abc", content_length=10)):
                with self.assertRaises(RuntimeError):
                    mcm.download_file("https://example.com/a.zip", tp)
            self.assertFalse(tp.exists())

            with mock.patch("urllib.request.urlopen", return_value=FakeResponse(b"not a zip")):
                with self.assertRaises(RuntimeError):
                    mcm.download_file("https://example.com/a.zip", tp, validate_zip=True)
            self.assertFalse(tp.exists())

    def test_modrinth_secondary_file_and_partial_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            jar = cfg.directory / "secondary.jar"
            jar.write_bytes(b"secondary-bytes")
            item = mcm.build_item_entry(jar, cfg, compute_hashes=True, compute_cf_fingerprint=False)
            h = item["sha512"]
            captured_payloads = []

            def fake_http(url: str, method: str = "GET", payload: object = None, **kwargs: object) -> object:
                captured_payloads.append((url, payload))
                if url.endswith("/version_files"):
                    return {
                        h: {
                            "id": "v_latest",
                            "project_id": "proj1",
                            "version_number": "1.0.0",
                            "game_versions": ["1.21.4"],
                            "loaders": ["fabric"],
                        }
                    }
                if url.endswith("/version_files/update"):
                    return {
                        h: {
                            "id": "v_latest",
                            "project_id": "proj1",
                            "version_number": "1.0.0",
                            "version_type": "release",
                            "game_versions": ["1.21.4"],
                            "files": [
                                {"primary": True, "hashes": {"sha512": "other"}, "url": "https://x/p.jar", "filename": "p.jar"},
                                {"primary": False, "hashes": {"sha512": h}, "url": "https://x/s.jar", "filename": "s.jar"},
                            ],
                        }
                    }
                raise AssertionError(url)

            with mock.patch.object(mcm, "http_json", side_effect=fake_http):
                ok, warns, res = mcm.check_modrinth([item], cfg)

            self.assertTrue(ok)
            self.assertEqual(warns, [])
            self.assertEqual(res[id(item)]["status"], "up_to_date")
            upd_payload = next(p for u, p in captured_payloads if u.endswith("/version_files/update"))
            self.assertEqual(upd_payload["version_types"], ["release"])

            # Partial failure: update fails, known still preserved.
            def partial_fail(url: str, method: str = "GET", payload: object = None, **kwargs: object) -> object:
                if url.endswith("/version_files"):
                    return {
                        h: {
                            "id": "v1",
                            "project_id": "proj1",
                            "version_number": "1.0.0",
                            "game_versions": ["1.21.4"],
                            "loaders": ["fabric"],
                        }
                    }
                raise RuntimeError("503")

            with mock.patch.object(mcm, "http_json", side_effect=partial_fail):
                ok2, warns2, res2 = mcm.check_modrinth([item], cfg)

            self.assertFalse(ok2)
            self.assertTrue(warns2)
            self.assertIn(id(item), res2)
            self.assertEqual(res2[id(item)]["matched_version"], "1.0.0")
            self.assertEqual(res2[id(item)]["status"], "lookup_failed")

    def test_curseforge_does_not_downgrade_older_file_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            jar = cfg.directory / "mod.jar"
            jar.write_bytes(b"cf-mod")
            item = mcm.build_item_entry(jar, cfg, compute_hashes=True, compute_cf_fingerprint=True)
            fp = item["cf_fingerprint"]

            def fake_http(url: str, **kwargs: object) -> object:
                if "fingerprints/432" in url:
                    return {
                        "data": {
                            "exactMatches": [
                                {
                                    "file": {
                                        "id": 200,
                                        "modId": 10,
                                        "fileFingerprint": fp,
                                        "fileName": "mod-2.0.jar",
                                        "fileDate": "2026-05-01T00:00:00Z",
                                        "gameVersions": ["1.21.4", "Fabric"],
                                    }
                                }
                            ]
                        }
                    }
                if url.endswith("/v1/mods"):
                    return {"data": [{"id": 10, "name": "MyCFMod", "links": {"websiteUrl": "https://cf/10"}}]}
                if "/v1/mods/10/files?" in url:
                    return {
                        "data": [
                            {
                                "id": 150,
                                "displayName": "mod-1.5.jar",
                                "fileName": "mod-1.5.jar",
                                "fileDate": "2026-04-01T00:00:00Z",
                                "releaseType": 1,
                                "gameVersions": ["1.21.4", "Fabric"],
                            }
                        ]
                    }
                raise AssertionError(url)

            with mock.patch.object(mcm, "http_json", side_effect=fake_http):
                ok, _, res = mcm.check_curseforge([item], cfg, "fake-key")

            self.assertTrue(ok)
            self.assertEqual(res[id(item)]["status"], "up_to_date")

    def test_pinned_dependency_fetched_first_and_validated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))

            def fake_http(url: str, **kwargs: object) -> object:
                if url.endswith("/v2/version/pin123"):
                    return {
                        "id": "pin123",
                        "project_id": "depA",
                        "version_number": "1.0-pinned",
                        "version_type": "release",
                        "game_versions": ["1.21.4"],
                        "loaders": ["fabric"],
                        "files": [{"primary": True, "filename": "depA-1.0.jar", "url": "https://x/depA.jar", "hashes": {}}],
                    }
                raise AssertionError(f"Should not fetch project version list first: {url}")

            with mock.patch.object(mcm, "http_json", side_effect=fake_http):
                spec = mcm.fetch_latest_install_file(
                    "modrinth", "depA", "DepA", "https://modrinth.com/mod/depA", cfg, pinned_version_id="pin123"
                )
            self.assertIsNotNone(spec)
            assert spec is not None
            self.assertEqual(spec["version_id"], "pin123")

            # Incompatible pinned version must raise error instead of silently ignoring incompatibility.
            def fake_incompat(url: str, **kwargs: object) -> object:
                return {
                    "id": "pinBad",
                    "project_id": "depA",
                    "version_number": "0.9",
                    "game_versions": ["1.19.2"],
                    "loaders": ["forge"],
                    "files": [],
                }

            with mock.patch.object(mcm, "http_json", side_effect=fake_incompat):
                with self.assertRaises(RuntimeError):
                    mcm.fetch_latest_install_file(
                        "modrinth", "depA", "DepA", "https://modrinth.com/mod/depA", cfg, pinned_version_id="pinBad"
                    )

    def test_transitive_deps_through_installed_mod_and_missing_id_surfaced(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            b_jar = cfg.directory / "modb.jar"
            b_jar.write_bytes(_make_zip_bytes({"fabric.mod.json": json.dumps({"id": "modb", "version": "1.0"})}))
            mod_b = mcm.build_item_entry(b_jar, cfg, compute_hashes=False)
            mod_b["modrinth"] = {
                "project_id": "projB",
                "version_id": "verB",
                "installed_compat": True,
                "installed_deps": [{"project_id": "projC", "version_id": None}],
            }

            root = {
                "platform": "modrinth",
                "project_id": "projA",
                "version_id": "verA",
                "page_url": "https://modrinth.com/mod/a",
                "raw_deps": [
                    {"project_id": "projB", "version_id": None},
                    {"project_id": None, "version_id": None},
                ],
            }

            def fake_http(url: str, **kwargs: object) -> object:
                if "/v2/projects?" in url:
                    return [
                        {"id": "projB", "slug": "modb", "title": "Mod B"},
                        {"id": "projC", "slug": "modc", "title": "Mod C"},
                    ]
                if "/v2/project/projC/version?" in url:
                    return [
                        {
                            "id": "verC",
                            "project_id": "projC",
                            "version_number": "2.0",
                            "version_type": "release",
                            "date_published": "2026-01-01T00:00:00Z",
                            "game_versions": ["1.21.4"],
                            "loaders": ["fabric"],
                            "files": [{"primary": True, "filename": "modc.jar", "url": "https://x/modc.jar", "hashes": {}}],
                        }
                    ]
                raise AssertionError(url)

            with mock.patch.object(mcm, "http_json", side_effect=fake_http):
                installed, missing, unavail = mcm.resolve_required_dependencies(root, [mod_b], cfg)

            self.assertEqual([d["name"] for d in installed], ["Mod B"])
            self.assertEqual([d["name"] for d in missing], ["Mod C"])
            self.assertEqual(len(unavail), 1)  # missing project_id+version_id surfaced!

    def test_fallback_record_marks_incompatible(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), key="shaderpacks")
            spec = {
                "platform": "modrinth",
                "project_id": "sh1",
                "version_id": "sv1",
                "file_id": None,
                "version_label": "1.0",
                "release_type": "release",
                "game_versions": ["1.20.1"],
                "loaders": ["iris"],
                "page_url": "https://modrinth.com/shader/sh1",
                "hash_value": None,
                "hash_algo": None,
                "raw_deps": [],
            }
            rec = mcm._build_platform_record_from_spec(spec, cfg)
            self.assertFalse(rec["installed_compat"])
            self.assertEqual(rec["status"], "no_update")


class TestReportAndRanking(unittest.TestCase):
    def test_search_ranking_prefers_exact_match_across_platforms(self) -> None:
        results = [
            {"platform": "modrinth", "name": "Sodium Extra", "slug": "sodium-extra", "downloads": 9_000_000},
            {"platform": "curseforge", "name": "Sodium", "slug": "sodium", "downloads": 5_000_000},
        ]
        ranked = mcm._sort_search_results(results, "sodium")
        self.assertEqual(ranked[0]["platform"], "curseforge")

    def test_lookup_failed_distinct_from_unknown(self) -> None:
        item = {"is_dir": False, "modrinth": None, "curseforge": None, "scan_error": None}
        self.assertEqual(mcm.get_item_bucket(item, {"mr_error": None, "cf_error": None}), "unknown")
        self.assertEqual(mcm.get_item_bucket(item, {"mr_error": "boom", "cf_error": None}), "lookup_failed")


if __name__ == "__main__":
    unittest.main()
