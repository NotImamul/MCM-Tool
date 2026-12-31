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


class TestSecondAuditRegressions(unittest.TestCase):
    def test_planned_dependency_pin_validation_and_transitive_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            root = {
                "platform": "modrinth",
                "project_id": "projA",
                "version_id": "verA2",
                "page_url": "https://modrinth.com/mod/a",
                "raw_deps": [{"project_id": "projB", "version_id": "verB1"}],
            }
            planned_mismatch = {
                "projB": {
                    "version_id": "verB2",
                    "name": "Lib B",
                    "version_label": "2.0.0",
                    "url": "https://modrinth.com/mod/b",
                    "raw_deps": [],
                }
            }
            _, _, unavail = mcm.resolve_required_dependencies(
                root, [], cfg, planned_versions=planned_mismatch
            )
            self.assertEqual(len(unavail), 1)
            self.assertIn("verB1", unavail[0]["reason"])

            # Passing only project ID without version metadata must also fail pinned verification.
            _, _, unavail_unknown = mcm.resolve_required_dependencies(
                root, [], cfg, planned_project_ids={"projB"}
            )
            self.assertEqual(len(unavail_unknown), 1)
            self.assertIn("Cannot verify", unavail_unknown[0]["reason"])

            # Matching pin passes and traverses transitive dep C from planned B.
            planned_match = {
                "projB": {
                    "version_id": "verB1",
                    "name": "Lib B",
                    "version_label": "1.0.0",
                    "url": "https://modrinth.com/mod/b",
                    "raw_deps": [{"project_id": "projC", "version_id": None}],
                }
            }

            def fake_http(url: str, **kwargs: object) -> object:
                if "/v2/projects?" in url:
                    return [{"id": "projC", "slug": "libc", "title": "Lib C"}]
                if "/v2/project/projC/version?" in url:
                    return [
                        {
                            "id": "verC1",
                            "project_id": "projC",
                            "version_number": "1.0",
                            "version_type": "release",
                            "date_published": "2026-01-01T00:00:00Z",
                            "game_versions": ["1.21.4"],
                            "loaders": ["fabric"],
                            "files": [{"primary": True, "filename": "libc.jar", "url": "https://x/libc.jar", "hashes": {}}],
                        }
                    ]
                raise AssertionError(url)

            with mock.patch.object(mcm, "http_json", side_effect=fake_http):
                _, missing, unavail_ok = mcm.resolve_required_dependencies(
                    root, [], cfg, planned_versions=planned_match
                )
            self.assertEqual(unavail_ok, [])
            self.assertEqual([d["project_id"] for d in missing], ["projC"])

    def test_failed_dep_lookups_are_unresolved_not_silent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            jar = cfg.directory / "libb.jar"
            jar.write_bytes(_make_zip_bytes({"fabric.mod.json": json.dumps({"id": "libb", "version": "1.0"})}))
            local_b = mcm.build_item_entry(jar, cfg, compute_hashes=False)

            # Pinned compatibility lookup failure returns (None, reason), not (True, None).
            with mock.patch.object(mcm, "http_json", side_effect=RuntimeError("API down")):
                ok_pin, reason_pin = mcm._check_local_dep_compatibility(local_b, "modrinth", "pin123", cfg)
            self.assertIsNone(ok_pin)
            self.assertIn("failed to verify pinned", reason_pin or "")

            # Unpinned compatibility lookup failure also returns (None, reason).
            with mock.patch.object(mcm, "http_json", side_effect=RuntimeError("timeout")):
                ok_unpin, reason_unpin = mcm._check_local_dep_compatibility(local_b, "modrinth", None, cfg)
            self.assertIsNone(ok_unpin)
            self.assertIn("failed to verify", reason_unpin or "")

            # Transitive dep lookup failure returns an error string instead of silent [].
            with mock.patch.object(mcm, "http_json", side_effect=RuntimeError("503")):
                deps, err = mcm._fetch_local_item_deps(local_b, "modrinth", cfg)
            self.assertEqual(deps, [])
            self.assertIsNotNone(err)

            # CurseForge local item without file metadata reports unresolved error.
            cf_deps, cf_err = mcm._fetch_local_item_deps(local_b, "curseforge", cfg)
            self.assertEqual(cf_deps, [])
            self.assertIsNotNone(cf_err)

            # resolve_required_dependencies surfaces lookup errors in unavailable_deps.
            root = {
                "platform": "modrinth",
                "project_id": "projA",
                "version_id": "verA",
                "page_url": "https://modrinth.com/mod/a",
                "raw_deps": [{"project_id": "projB", "version_id": "pin123"}],
            }

            def fake_projects(url: str, **kwargs: object) -> object:
                if "/v2/projects?" in url:
                    return [{"id": "projB", "slug": "libb", "title": "Lib B"}]
                raise RuntimeError("API down")

            with mock.patch.object(mcm, "http_json", side_effect=fake_projects):
                installed, missing, unavail = mcm.resolve_required_dependencies(root, [local_b], cfg)
            self.assertEqual(installed, [])
            self.assertEqual(missing, [])
            self.assertEqual(len(unavail), 1)

    def test_update_transaction_aborts_and_rolls_back_across_deps_and_mods(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            old_jar = cfg.directory / "mod-a-1.0.jar"
            old_jar.write_bytes(_make_zip_bytes({"fabric.mod.json": json.dumps({"id": "moda", "version": "1.0"})}))
            new_mod_bytes = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "moda", "version": "2.0"})})
            dep_bytes = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "libdep", "version": "1.0"})})

            def _make_state() -> dict:
                item = mcm.build_item_entry(old_jar, cfg, compute_hashes=False)
                item["modrinth"] = {
                    "project_id": "projA",
                    "version_id": "verA2",
                    "status": "update_available",
                    "installed_compat": False,
                    "latest_version": "2.0",
                    "release_type": "release",
                    "game_versions": ["1.21.4"],
                    "url": "https://modrinth.com/mod/moda",
                    "download_url": "https://example.com/mod-a-2.0.jar",
                    "download_filename": "mod-a-2.0.jar",
                    "hash_value": None,
                    "hash_algo": None,
                    "raw_deps": [{"project_id": "projDep", "version_id": None}],
                }
                item["curseforge"] = {"mod_id": 10, "status": "up_to_date"}
                return {
                    "loaded": True,
                    "checked": True,
                    "mr_checked": True,
                    "cf_checked": True,
                    "mr_error": None,
                    "cf_error": None,
                    "items": [item],
                }

            def fake_dep_http(url: str, **kwargs: object) -> object:
                if "/v2/projects?" in url:
                    return [{"id": "projDep", "slug": "libdep", "title": "Lib Dep"}]
                if "/v2/project/projDep/version?" in url:
                    return [
                        {
                            "id": "verDep1",
                            "project_id": "projDep",
                            "version_number": "1.0",
                            "version_type": "release",
                            "date_published": "2026-01-01T00:00:00Z",
                            "game_versions": ["1.21.4"],
                            "loaders": ["fabric"],
                            "files": [{"primary": True, "filename": "libdep-1.0.jar", "url": "https://example.com/libdep-1.0.jar", "hashes": {}}],
                        }
                    ]
                raise AssertionError(url)

            # Case 1: Dep succeeds downloading, mod fails downloading -> nothing written to disk.
            st1 = _make_state()

            def dl_fail_mod(url: str, tp: Path, **kwargs: object) -> None:
                if "mod-a-2.0" in url:
                    raise RuntimeError("CDN timeout")
                tp.write_bytes(dep_bytes)

            with (
                mock.patch.object(mcm, "http_json", side_effect=fake_dep_http),
                mock.patch.object(mcm, "download_file", side_effect=dl_fail_mod),
                mock.patch("builtins.input", return_value="y"),
            ):
                mcm.update_items_from_platform(cfg, st1, "modrinth")

            self.assertEqual([p.name for p in cfg.directory.iterdir()], ["mod-a-1.0.jar"])
            self.assertTrue(st1["cf_checked"])
            self.assertEqual(len(st1["items"]), 1)

            # Case 2: Both download, swap fails on the 2nd file (mod-a-2.0) -> dep rolled back too!
            st2 = _make_state()
            real_replace = os.replace
            calls = {"n": 0}

            def flaky_replace(src: str, dst: str) -> None:
                calls["n"] += 1
                if str(dst).endswith("mod-a-2.0.jar"):
                    raise OSError("file locked")
                real_replace(src, dst)

            def dl_ok(url: str, tp: Path, **kwargs: object) -> None:
                tp.write_bytes(dep_bytes if "libdep" in url else new_mod_bytes)

            with (
                mock.patch.object(mcm, "http_json", side_effect=fake_dep_http),
                mock.patch.object(mcm, "download_file", side_effect=dl_ok),
                mock.patch.object(os, "replace", side_effect=flaky_replace),
                mock.patch("builtins.input", return_value="y"),
            ):
                mcm.update_items_from_platform(cfg, st2, "modrinth")

            self.assertEqual([p.name for p in cfg.directory.iterdir()], ["mod-a-1.0.jar"])
            self.assertTrue(st2["cf_checked"])
            self.assertEqual(len(st2["items"]), 1)
            self.assertIsNotNone(st2["items"][0]["curseforge"])

            # Case 3: Both commit cleanly -> other platform record & checked flag invalidated!
            st3 = _make_state()
            with (
                mock.patch.object(mcm, "http_json", side_effect=fake_dep_http),
                mock.patch.object(mcm, "download_file", side_effect=dl_ok),
                mock.patch("builtins.input", return_value="y"),
            ):
                mcm.update_items_from_platform(cfg, st3, "modrinth")

            self.assertEqual(sorted(p.name for p in cfg.directory.iterdir()), ["libdep-1.0.jar", "mod-a-2.0.jar"])
            self.assertFalse(st3["cf_checked"])
            self.assertFalse(st3["checked"])
            updated_mod = next(i for i in st3["items"] if i["item_id"] == "moda")
            self.assertIsNone(updated_mod["curseforge"])

    def test_nested_unpacked_pack_changes_detected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), key="resourcepacks")
            pack_dir = cfg.directory / "my-pack"
            nested = pack_dir / "assets" / "minecraft" / "textures"
            nested.mkdir(parents=True)
            (pack_dir / "pack.mcmeta").write_text(json.dumps({"pack": {"pack_format": 42}}), encoding="utf-8")
            tex = nested / "stone.png"
            tex.write_bytes(b"v1")

            st = mcm._new_category_state()
            mcm.sync_category_items(cfg, st)
            st["checked"] = True
            st["mr_checked"] = True
            st["cf_checked"] = True

            # Edit nested file with distinct size so signature changes reliably across filesystems.
            tex.write_bytes(b"version-2-much-longer")
            changed = mcm.sync_category_items(cfg, st)
            self.assertTrue(changed)
            self.assertFalse(st["checked"])
            self.assertFalse(st["mr_checked"])
            self.assertFalse(st["cf_checked"])

    def test_non_dict_metadata_json_sets_meta_error_without_crashing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mods_cfg = _make_cfg(Path(td), key="mods")
            mods_cfg.directory.mkdir(parents=True, exist_ok=True)
            for fname, entry, payload in (
                ("null_fabric.jar", "fabric.mod.json", "null"),
                ("list_quilt.jar", "quilt.mod.json", "[]"),
            ):
                p = mods_cfg.directory / fname
                p.write_bytes(_make_zip_bytes({entry: payload}))
                meta = mcm.read_item_metadata(p, mods_cfg)
                self.assertIsNotNone(meta["meta_error"])

            rp_cfg = _make_cfg(Path(td), key="resourcepacks")
            rp_cfg.directory.mkdir(parents=True, exist_ok=True)
            rp_zip = rp_cfg.directory / "null_pack.zip"
            rp_zip.write_bytes(_make_zip_bytes({"pack.mcmeta": "null"}))
            self.assertIsNotNone(mcm.read_item_metadata(rp_zip, rp_cfg)["meta_error"])

            rp_dir = rp_cfg.directory / "bad_pack_field"
            rp_dir.mkdir()
            (rp_dir / "pack.mcmeta").write_text('{"pack": 123}', encoding="utf-8")
            self.assertIsNotNone(mcm.read_item_metadata(rp_dir, rp_cfg)["meta_error"])

    def test_curseforge_does_not_fallback_to_incompatible_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            jar = cfg.directory / "mod.jar"
            jar.write_bytes(b"cf-incompat")
            item = mcm.build_item_entry(jar, cfg, compute_hashes=True, compute_cf_fingerprint=True)
            fp = item["cf_fingerprint"]

            def fake_http(url: str, **kwargs: object) -> object:
                if "fingerprints/432" in url:
                    return {
                        "data": {
                            "exactMatches": [
                                {
                                    "file": {
                                        "id": 100,
                                        "modId": 55,
                                        "fileFingerprint": fp,
                                        "fileName": "mod-1.0.jar",
                                        "fileDate": "2026-01-01T00:00:00Z",
                                        "gameVersions": ["1.20.1", "Forge"],
                                    }
                                }
                            ]
                        }
                    }
                if url.endswith("/v1/mods"):
                    return {"data": [{"id": 55, "name": "ForgeOnly", "links": {"websiteUrl": "https://cf/55"}}]}
                if "/v1/mods/55/files?" in url:
                    return {
                        "data": [
                            {
                                "id": 101,
                                "displayName": "mod-2.0-forge.jar",
                                "fileName": "mod-2.0-forge.jar",
                                "fileDate": "2026-05-01T00:00:00Z",
                                "releaseType": 1,
                                "gameVersions": ["1.21.4", "Forge"],
                            }
                        ]
                    }
                raise AssertionError(url)

            with mock.patch.object(mcm, "http_json", side_effect=fake_http):
                ok, _, res = mcm.check_curseforge([item], cfg, "fake-key")
                spec = mcm.fetch_latest_install_file(
                    "curseforge", 55, "ForgeOnly", "https://cf/55", cfg, ignore_version=False
                )

            self.assertTrue(ok)
            self.assertEqual(res[id(item)]["status"], "no_update")
            self.assertIsNone(spec)

    def test_system_exit_propagates_and_cleans_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            batch = [
                {
                    "platform": "modrinth",
                    "project_id": "p1",
                    "version_id": "v1",
                    "name": "ExitMod",
                    "version_label": "1.0",
                    "release_type": "release",
                    "game_versions": ["1.21.4"],
                    "loaders": ["fabric"],
                    "filename": "exit.jar",
                    "download_url": "https://example.com/exit.jar",
                    "page_url": "https://modrinth.com/mod/exit",
                }
            ]

            def write_temp_then_exit(url: str, tp: Path, **kwargs: object) -> None:
                tp.write_bytes(b"partial")

            with (
                mock.patch.object(mcm, "download_file", side_effect=write_temp_then_exit),
                mock.patch.object(mcm, "format_downloads", side_effect=lambda x: str(x)),
                mock.patch("builtins.print", side_effect=[None, SystemExit(42)]),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    mcm.install_files_batch(batch, [], cfg, require_all=True)

            self.assertEqual(ctx.exception.code, 42)
            self.assertEqual(list(cfg.directory.iterdir()), [])

    def test_title_only_match_does_not_auto_replace_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            other_jar = cfg.directory / "other.jar"
            other_jar.write_bytes(
                _make_zip_bytes(
                    {"fabric.mod.json": json.dumps({"id": "other_id", "name": "Same Name", "version": "1.0"})}
                )
            )
            existing = mcm.build_item_entry(other_jar, cfg, compute_hashes=False)
            captured: dict = {}

            fake_file_info = {
                "platform": "modrinth",
                "project_id": "new_proj",
                "version_id": "v1",
                "file_id": None,
                "name": "Same Name",
                "version_label": "1.0",
                "release_type": "release",
                "game_versions": ["1.21.4"],
                "loaders": ["fabric"],
                "filename": "newmod.jar",
                "download_url": "https://example.com/newmod.jar",
                "page_url": "https://modrinth.com/mod/newmod",
                "hash_value": None,
                "hash_algo": None,
                "raw_deps": [],
                "unstable_fallback": False,
            }

            def capture_batch(
                batch: list[dict],
                items: list[dict],
                c: mcm.ContentConfig,
                require_all: bool = True,
                cat_state: dict | None = None,
            ) -> bool:
                captured["batch"] = batch
                return True

            res = {
                "platform": "modrinth",
                "id": "new_proj",
                "slug": "completely-different-slug",
                "name": "Same Name",
                "author": "alice",
                "url": "https://modrinth.com/mod/completely-different-slug",
                "ignore_version": False,
            }

            with (
                mock.patch.object(mcm, "fetch_latest_install_file", return_value=fake_file_info),
                mock.patch.object(mcm, "resolve_required_dependencies", return_value=([], [], [])),
                mock.patch.object(mcm, "install_files_batch", side_effect=capture_batch),
                mock.patch("builtins.input", return_value="y"),
            ):
                mcm.install_search_result(res, [existing], cfg)

            self.assertIn("batch", captured)
            self.assertIsNone(captured["batch"][0].get("replaces_path"))


class TestThirdAuditRegressions(unittest.TestCase):
    def test_installed_version_id_not_confused_with_latest_update_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            jar = cfg.directory / "libb-1.0.jar"
            jar.write_bytes(b"libb-v1")
            item = mcm.build_item_entry(jar, cfg, compute_hashes=True, compute_cf_fingerprint=False)
            h = item["sha512"]

            def fake_mr(url: str, method: str = "GET", payload: object = None, **kwargs: object) -> object:
                if url.endswith("/version_files"):
                    return {
                        h: {
                            "id": "ver_installed_1",
                            "project_id": "projB",
                            "version_number": "1.0.0",
                            "date_published": "2026-01-01T00:00:00Z",
                            "game_versions": ["1.21.4"],
                            "loaders": ["fabric"],
                        }
                    }
                if url.endswith("/version_files/update"):
                    return {
                        h: {
                            "id": "ver_latest_2",
                            "project_id": "projB",
                            "version_number": "2.0.0",
                            "version_type": "release",
                            "date_published": "2026-05-01T00:00:00Z",
                            "game_versions": ["1.21.4"],
                            "files": [{"primary": True, "hashes": {"sha512": "other"}, "url": "https://x/2.jar", "filename": "libb-2.0.jar"}],
                        }
                    }
                raise AssertionError(url)

            with mock.patch.object(mcm, "http_json", side_effect=fake_mr):
                ok, _, res = mcm.check_modrinth([item], cfg)

            self.assertTrue(ok)
            item["modrinth"] = res[id(item)]
            self.assertEqual(item["modrinth"]["version_id"], "ver_latest_2")
            self.assertEqual(item["modrinth"]["installed_version_id"], "ver_installed_1")

            # Pinning the candidate latest ID must report INCOMPATIBLE because v1 is installed!
            compat, reason = mcm._check_local_dep_compatibility(item, "modrinth", "ver_latest_2", cfg)
            self.assertFalse(compat)
            self.assertIn("pinned", reason or "")

            # Pinning the actual installed ID must succeed.
            compat_ok, _ = mcm._check_local_dep_compatibility(item, "modrinth", "ver_installed_1", cfg)
            self.assertTrue(compat_ok)

            # Even without installed_version_id field, update status must not trust version_id.
            legacy_rec = {"project_id": "projB", "version_id": "ver_latest_2", "status": "compatible_needs_update"}
            self.assertIsNone(mcm._get_installed_version_id(legacy_rec))
            legacy_cf = {"mod_id": 10, "file_id": 999, "status": "update_available"}
            self.assertIsNone(mcm._get_installed_file_id(legacy_cf))

    def test_install_batch_refuses_to_overwrite_unrelated_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            unrelated = cfg.directory / "shared.jar"
            unrelated.write_bytes(b"unrelated-existing-mod")
            new_bytes = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "depmod", "version": "1.0"})})

            spec = {
                "platform": "modrinth",
                "project_id": "dep1",
                "version_id": "v1",
                "name": "DepMod",
                "version_label": "1.0",
                "release_type": "release",
                "game_versions": ["1.21.4"],
                "loaders": ["fabric"],
                "filename": "shared.jar",
                "download_url": "https://example.com/shared.jar",
                "page_url": "https://modrinth.com/mod/dep1",
            }
            with mock.patch.object(mcm, "download_file") as mocked_dl:
                ok = mcm.install_files_batch([spec], [], cfg, require_all=True)

            self.assertFalse(ok)
            mocked_dl.assert_not_called()
            self.assertEqual(unrelated.read_bytes(), b"unrelated-existing-mod")

            # Explicit same-project replacement (replaces_path set) still succeeds.
            spec_replace = dict(spec, replaces_path=unrelated)
            with mock.patch.object(
                mcm, "download_file", side_effect=lambda url, tp, **kw: tp.write_bytes(new_bytes)
            ):
                ok2 = mcm.install_files_batch([spec_replace], [], cfg, require_all=True)

            self.assertTrue(ok2)
            self.assertEqual(unrelated.read_bytes(), new_bytes)

    def test_ctrl_c_during_swap_rolls_back_and_reraises(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            old_mod = cfg.directory / "mod-a-1.0.jar"
            temp_new = cfg.directory / "tmp.part"
            bkp = mcm.create_unique_backup_dir(cfg.backup_root, "mods")
            old_mod.write_bytes(b"old-a")
            temp_new.write_bytes(b"new-a")

            with mock.patch.object(os, "replace", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    mcm.atomic_replace_with_backup(
                        old_mod, temp_new, cfg.directory / "mod-a-2.0.jar", bkp, allow_overwrite_dest=False
                    )
            self.assertTrue(old_mod.exists())
            self.assertEqual(old_mod.read_bytes(), b"old-a")

            # Batch swap rollback on Ctrl+C during second file.
            valid_zip = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "m", "version": "1.0"})})
            batch = [
                {
                    "platform": "modrinth",
                    "project_id": "p1",
                    "version_id": "v1",
                    "name": "First",
                    "version_label": "1.0",
                    "release_type": "release",
                    "game_versions": ["1.21.4"],
                    "loaders": ["fabric"],
                    "filename": "first.jar",
                    "download_url": "https://example.com/first.jar",
                    "page_url": "",
                },
                {
                    "platform": "modrinth",
                    "project_id": "p2",
                    "version_id": "v2",
                    "name": "Second",
                    "version_label": "1.0",
                    "release_type": "release",
                    "game_versions": ["1.21.4"],
                    "loaders": ["fabric"],
                    "filename": "second.jar",
                    "download_url": "https://example.com/second.jar",
                    "page_url": "",
                },
            ]
            real_replace = os.replace

            def interrupt_second(src: str, dst: str) -> None:
                if str(dst).endswith("second.jar"):
                    raise KeyboardInterrupt
                real_replace(src, dst)

            with (
                mock.patch.object(mcm, "download_file", side_effect=lambda url, tp, **kw: tp.write_bytes(valid_zip)),
                mock.patch.object(os, "replace", side_effect=interrupt_second),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    mcm.install_files_batch(batch, [], cfg, require_all=True)

            self.assertFalse((cfg.directory / "first.jar").exists())
            self.assertFalse((cfg.directory / "second.jar").exists())

    def test_version_only_planned_dep_still_traverses_transitive_deps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            root = {
                "platform": "modrinth",
                "project_id": "projA",
                "version_id": "verA",
                "page_url": "https://modrinth.com/mod/a",
                "raw_deps": [{"project_id": None, "version_id": "verB1"}],
            }
            planned = {
                "projB": {
                    "version_id": "verB1",
                    "name": "Lib B",
                    "version_label": "1.0",
                    "url": "https://modrinth.com/mod/b",
                    "raw_deps": [{"project_id": "projC", "version_id": None}],
                }
            }

            def fake_http(url: str, **kwargs: object) -> object:
                if "/v2/versions?" in url:
                    return [{"id": "verB1", "project_id": "projB"}]
                if "/v2/projects?" in url:
                    return [{"id": "projC", "slug": "libc", "title": "Lib C"}]
                if "/v2/project/projC/version?" in url:
                    return [
                        {
                            "id": "verC1",
                            "project_id": "projC",
                            "version_number": "1.0",
                            "version_type": "release",
                            "date_published": "2026-01-01T00:00:00Z",
                            "game_versions": ["1.21.4"],
                            "loaders": ["fabric"],
                            "files": [{"primary": True, "filename": "libc.jar", "url": "https://x/libc.jar", "hashes": {}}],
                        }
                    ]
                raise AssertionError(url)

            with mock.patch.object(mcm, "http_json", side_effect=fake_http):
                _, missing, unavail = mcm.resolve_required_dependencies(
                    root, [], cfg, planned_versions=planned
                )

            self.assertEqual(unavail, [])
            self.assertEqual([d["project_id"] for d in missing], ["projC"])

    def test_modrinth_does_not_offer_older_release_over_newer_compatible_beta(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            jar = cfg.directory / "mod-2.0-beta.1.jar"
            jar.write_bytes(b"beta-bytes")
            item = mcm.build_item_entry(jar, cfg, compute_hashes=True, compute_cf_fingerprint=False)
            h = item["sha512"]

            def fake_http(url: str, method: str = "GET", payload: object = None, **kwargs: object) -> object:
                if url.endswith("/version_files"):
                    return {
                        h: {
                            "id": "v_beta_2",
                            "project_id": "projM",
                            "version_number": "2.0.0-beta.1",
                            "version_type": "beta",
                            "date_published": "2026-06-01T00:00:00Z",
                            "game_versions": ["1.21.4"],
                            "loaders": ["fabric"],
                        }
                    }
                if url.endswith("/version_files/update"):
                    return {
                        h: {
                            "id": "v_rel_1",
                            "project_id": "projM",
                            "version_number": "1.5.0",
                            "version_type": "release",
                            "date_published": "2026-04-01T00:00:00Z",
                            "game_versions": ["1.21.4"],
                            "files": [{"primary": True, "hashes": {"sha512": "other"}, "url": "https://x/1.5.jar", "filename": "mod-1.5.jar"}],
                        }
                    }
                raise AssertionError(url)

            with mock.patch.object(mcm, "http_json", side_effect=fake_http):
                ok, _, res = mcm.check_modrinth([item], cfg)

            self.assertTrue(ok)
            self.assertEqual(res[id(item)]["status"], "up_to_date")

    def test_install_files_batch_invalidates_other_platform_checked_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            valid_zip = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "newmod", "version": "1.0"})})
            cat_state = {
                "items": [],
                "loaded": True,
                "checked": True,
                "mr_checked": True,
                "cf_checked": True,
                "mr_error": None,
                "cf_error": None,
            }
            spec = {
                "platform": "modrinth",
                "project_id": "p_new",
                "version_id": "v1",
                "name": "NewMod",
                "version_label": "1.0",
                "release_type": "release",
                "game_versions": ["1.21.4"],
                "loaders": ["fabric"],
                "filename": "newmod.jar",
                "download_url": "https://example.com/newmod.jar",
                "page_url": "https://modrinth.com/mod/newmod",
            }
            with mock.patch.object(
                mcm, "download_file", side_effect=lambda url, tp, **kw: tp.write_bytes(valid_zip)
            ):
                ok = mcm.install_files_batch(
                    [spec], cat_state["items"], cfg, require_all=True, cat_state=cat_state
                )

            self.assertTrue(ok)
            self.assertFalse(cat_state["cf_checked"])
            self.assertFalse(cat_state["checked"])
            self.assertTrue(cat_state["mr_checked"])

    def test_dependency_resolution_ignores_title_only_match(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            unrelated = cfg.directory / "unrelated.jar"
            unrelated.write_bytes(
                _make_zip_bytes(
                    {"fabric.mod.json": json.dumps({"id": "different_mod", "name": "Shared Lib", "version": "1.0"})}
                )
            )
            local_unrelated = mcm.build_item_entry(unrelated, cfg, compute_hashes=False)
            root = {
                "platform": "modrinth",
                "project_id": "projA",
                "version_id": "verA",
                "page_url": "https://modrinth.com/mod/a",
                "raw_deps": [{"project_id": "projLib", "version_id": None}],
            }

            def fake_http(url: str, **kwargs: object) -> object:
                if "/v2/projects?" in url:
                    return [{"id": "projLib", "slug": "shared-lib", "title": "Shared Lib"}]
                if "/v2/project/projLib/version?" in url:
                    return [
                        {
                            "id": "verLib1",
                            "project_id": "projLib",
                            "version_number": "1.0",
                            "version_type": "release",
                            "date_published": "2026-01-01T00:00:00Z",
                            "game_versions": ["1.21.4"],
                            "loaders": ["fabric"],
                            "files": [{"primary": True, "filename": "shared-lib.jar", "url": "https://x/shared-lib.jar", "hashes": {}}],
                        }
                    ]
                raise AssertionError(url)

            with mock.patch.object(mcm, "http_json", side_effect=fake_http):
                installed, missing, unavail = mcm.resolve_required_dependencies(root, [local_unrelated], cfg)

            self.assertEqual(installed, [])
            self.assertEqual(unavail, [])
            self.assertEqual(len(missing), 1)
            self.assertIsNone(missing[0].get("replaces_path"))

    def test_matching_pinned_dep_still_checks_mc_and_loader_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            jar = cfg.directory / "lib-pin.jar"
            jar.write_bytes(b"pinned-wrong-mc")
            local_dep = mcm.build_item_entry(jar, cfg, compute_hashes=False)
            local_dep["modrinth"] = {
                "project_id": "projB",
                "installed_version_id": "pin123",
                "version_id": "pin123",
                "installed_compat": False,
                "status": "no_update",
            }
            ok_cached, reason_cached = mcm._check_local_dep_compatibility(local_dep, "modrinth", "pin123", cfg)
            self.assertFalse(ok_cached)
            self.assertIn("incompatible", reason_cached or "")

            # Hash-lookup path also checks MC/loader compatibility when ID matches.
            local_unchecked = mcm.build_item_entry(jar, cfg, compute_hashes=False)
            incompat_ver = {
                "id": "pin123",
                "version_number": "1.0",
                "game_versions": ["1.20.1"],
                "loaders": ["forge"],
            }
            with mock.patch.object(mcm, "http_json", return_value=incompat_ver):
                ok_hash, reason_hash = mcm._check_local_dep_compatibility(local_unchecked, "modrinth", "pin123", cfg)
            self.assertFalse(ok_hash)
            self.assertIn("not tagged", reason_hash or "")

    def test_installing_pinned_dep_invalidates_its_own_platform_checked_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            valid_zip = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "pinnedlib", "version": "1.0"})})
            cat_state = {
                "items": [],
                "loaded": True,
                "checked": True,
                "mr_checked": True,
                "cf_checked": True,
                "mr_error": None,
                "cf_error": None,
            }
            spec = {
                "platform": "modrinth",
                "project_id": "p_lib",
                "version_id": "v_old_pin",
                "name": "PinnedLib",
                "version_label": "1.0",
                "release_type": "release",
                "game_versions": ["1.21.4"],
                "loaders": ["fabric"],
                "filename": "pinnedlib-1.0.jar",
                "download_url": "https://example.com/pinnedlib-1.0.jar",
                "page_url": "https://modrinth.com/mod/pinnedlib",
                "is_pinned": True,
            }
            with mock.patch.object(
                mcm, "download_file", side_effect=lambda url, tp, **kw: tp.write_bytes(valid_zip)
            ):
                ok = mcm.install_files_batch(
                    [spec], cat_state["items"], cfg, require_all=True, cat_state=cat_state
                )

            self.assertTrue(ok)
            self.assertFalse(cat_state["mr_checked"])
            self.assertFalse(cat_state["cf_checked"])
            self.assertFalse(cat_state["checked"])


class TestV1Features(unittest.TestCase):
    def test_persistent_config_pins_and_ignores_never_store_api_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            cfg_data = mcm.load_instance_config(mc_dir)
            cfg_data["mc_version"] = "1.21.4"
            cfg_data["modrinth_loader"] = "fabric"
            cfg_data["pinned_versions"]["modrinth:projA"] = "ver1"
            cfg_data["ignored_items"].append("local-mod.jar")
            mcm.save_instance_config(mc_dir, cfg_data)

            raw_text = (mc_dir / mcm.MCM_CONFIG_FILENAME).read_text(encoding="utf-8")
            self.assertNotIn("CURSEFORGE_API_KEY", raw_text)
            loaded = mcm.load_instance_config(mc_dir)
            self.assertEqual(loaded["mc_version"], "1.21.4")

            item = {
                "filename": "local-mod.jar",
                "item_id": "localmod",
                "modrinth": {"project_id": "projA"},
                "curseforge": None,
            }
            self.assertTrue(mcm.is_item_ignored(item, loaded))
            self.assertEqual(mcm.get_item_pin(item, "modrinth", loaded), "ver1")

    def test_backup_manifest_restore_and_rollback_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            mods = mc_dir / "mods"
            mods.mkdir(parents=True)
            bkp_root = mc_dir / "MCM_BACKUPS"
            snap_dir = mcm.create_unique_backup_dir(bkp_root, "mods_modrinth")

            # Simulate an update that replaced mod-a-1.0 -> mod-a-2.0 and added libdep-1.0.
            (snap_dir / "mod-a-1.0.jar").write_bytes(b"v1")
            (mods / "mod-a-2.0.jar").write_bytes(b"v2")
            (mods / "libdep-1.0.jar").write_bytes(b"dep1")
            mcm.write_backup_manifest(
                snap_dir,
                "mods",
                "update_modrinth",
                mods,
                [
                    {
                        "action": "replaced",
                        "original_path": str(mods / "mod-a-1.0.jar"),
                        "installed_path": str(mods / "mod-a-2.0.jar"),
                        "backup_file": "mod-a-1.0.jar",
                    },
                    {
                        "action": "added",
                        "original_path": None,
                        "installed_path": str(mods / "libdep-1.0.jar"),
                        "backup_file": None,
                    },
                ],
            )
            snaps = mcm.list_backup_snapshots(bkp_root)
            self.assertEqual(len(snaps), 1)
            ok, msg, warns = mcm.restore_backup_snapshot(snaps[0], bkp_root)
            self.assertTrue(ok, msg)
            self.assertEqual(warns, [])
            self.assertEqual((mods / "mod-a-1.0.jar").read_bytes(), b"v1")
            self.assertFalse((mods / "mod-a-2.0.jar").exists())
            self.assertFalse((mods / "libdep-1.0.jar").exists())

            # Rollback test: 2nd entry references missing backup file -> 1st entry change is undone!
            bad_snap = mcm.create_unique_backup_dir(bkp_root, "mods_bad")
            (bad_snap / "real.jar").write_bytes(b"orig")
            (mods / "current.jar").write_bytes(b"curr")
            mcm.write_backup_manifest(
                bad_snap,
                "mods",
                "bad_op",
                mods,
                [
                    {
                        "action": "replaced",
                        "original_path": str(mods / "real.jar"),
                        "installed_path": str(mods / "current.jar"),
                        "backup_file": "real.jar",
                    },
                    {
                        "action": "replaced",
                        "original_path": str(mods / "missing.jar"),
                        "installed_path": None,
                        "backup_file": "does-not-exist.jar",
                    },
                ],
            )
            bad_meta = next(s for s in mcm.list_backup_snapshots(bkp_root) if s["path"] == bad_snap)
            ok_bad, _, _ = mcm.restore_backup_snapshot(bad_meta, bkp_root)
            self.assertFalse(ok_bad)
            self.assertEqual((mods / "current.jar").read_bytes(), b"curr")
            self.assertFalse((mods / "real.jar").exists())

            # Traversal protection in manifest backup_file.
            trav_snap = mcm.create_unique_backup_dir(bkp_root, "mods_trav")
            mcm.write_backup_manifest(
                trav_snap,
                "mods",
                "evil",
                mods,
                [
                    {
                        "action": "replaced",
                        "original_path": str(mods / "x.jar"),
                        "installed_path": None,
                        "backup_file": "../../escape.jar",
                    }
                ],
            )
            trav_meta = next(s for s in mcm.list_backup_snapshots(bkp_root) if s["path"] == trav_snap)
            ok_trav, msg_trav, _ = mcm.restore_backup_snapshot(trav_meta, bkp_root)
            self.assertFalse(ok_trav)
            self.assertIn("Unsafe", msg_trav)

            # Prune keeps newest 1 snapshot.
            removed, _ = mcm.prune_backup_snapshots(bkp_root, keep_newest=1)
            self.assertEqual(removed, 2)
            self.assertEqual(len(mcm.list_backup_snapshots(bkp_root)), 1)

    def test_doctor_detects_duplicates_loader_mismatch_corrupt_and_part(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            mods = mc_dir / "mods"
            mods.mkdir(parents=True)
            (mods / "dup1.jar").write_bytes(
                _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "sameid", "version": "1.0"})})
            )
            (mods / "dup2.jar").write_bytes(
                _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "sameid", "version": "1.1"})})
            )
            (mods / "forgeonly.jar").write_bytes(
                _make_zip_bytes({"META-INF/mods.toml": '[[mods]]\nmodId="fmod"\nversion="1.0"\n'})
            )
            (mods / "corrupt.jar").write_bytes(b"broken")
            (mods / ".mcm_tmp_123.part").write_bytes(b"partial")
            (mods / "ignored.jar.disabled").write_bytes(b"disabled")

            settings = mcm.resolve_startup_settings(
                minecraft_dir_override=mc_dir,
                mc_version_override="1.21.4",
                loader_override="fabric",
                noninteractive=True,
            )
            rep = mcm.run_doctor(settings)
            msgs = " | ".join(i["message"] for i in rep["issues"])
            self.assertIn("Duplicate mod ID", msgs)
            self.assertIn("Loader mismatch", msgs)
            self.assertIn(".part", msgs)
            self.assertGreaterEqual(rep["errors"], 3)
            self.assertEqual(rep["disabled_count"], 1)

    def test_toggle_item_enabled_and_options_txt_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), key="resourcepacks")
            mc_dir = cfg.directory.parent
            cfg.directory.mkdir(parents=True, exist_ok=True)
            pack = cfg.directory / "CoolPack.zip"
            pack.write_bytes(_make_zip_bytes({"pack.mcmeta": json.dumps({"pack": {"pack_format": 42}})}))
            opts = mc_dir / "options.txt"
            opts.write_text('resourcePacks:["vanilla","file/CoolPack.zip"]\n', encoding="utf-8")

            item = mcm.build_item_entry(pack, cfg, compute_hashes=False)
            ok, _ = mcm.toggle_item_enabled(item, cfg, mc_dir)
            self.assertTrue(ok)
            self.assertTrue(item["disabled"])
            self.assertEqual(item["filename"], "CoolPack.zip.disabled")
            self.assertNotIn("file/CoolPack.zip", opts.read_text(encoding="utf-8"))

            ok2, _ = mcm.toggle_item_enabled(item, cfg, mc_dir)
            self.assertTrue(ok2)
            self.assertFalse(item["disabled"])
            self.assertEqual(item["filename"], "CoolPack.zip")
            self.assertIn("file/CoolPack.zip", opts.read_text(encoding="utf-8"))

    def test_parse_update_selection_supports_include_and_exclude(self) -> None:
        self.assertEqual(mcm.parse_update_selection("1,3", 4), [1, 3])
        self.assertEqual(mcm.parse_update_selection("2-4", 5), [2, 3, 4])
        self.assertEqual(mcm.parse_update_selection("-2", 4), [1, 3, 4])
        self.assertEqual(mcm.parse_update_selection("-1,-3", 3), [2])
        self.assertIsNone(mcm.parse_update_selection("-1,-2", 2))
        self.assertIsNone(mcm.parse_update_selection("9", 3))

    def test_mrpack_export_import_and_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            mods = mc_dir / "mods"
            mods.mkdir(parents=True)
            jar_bytes = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "demo", "version": "1.0"})})
            jar = mods / "demo-1.0.jar"
            jar.write_bytes(jar_bytes)
            sha512 = hashlib.sha512(jar_bytes).hexdigest()
            sha1 = hashlib.sha1(jar_bytes).hexdigest()

            settings = mcm.resolve_startup_settings(
                minecraft_dir_override=mc_dir,
                mc_version_override="1.21.4",
                loader_override="fabric",
                noninteractive=True,
            )
            out_pack = Path(td) / "export.mrpack"

            def fake_mr(url: str, method: str = "GET", payload: object = None, **kw: object) -> object:
                if url.endswith("/version_files"):
                    return {
                        sha512: {
                            "files": [
                                {
                                    "hashes": {"sha512": sha512, "sha1": sha1},
                                    "url": "https://cdn.example.com/demo-1.0.jar",
                                    "size": len(jar_bytes),
                                }
                            ]
                        }
                    }
                raise AssertionError(url)

            with mock.patch.object(mcm, "http_json", side_effect=fake_mr):
                ok_exp, _, summary = mcm.export_mrpack(settings, out_pack)
            self.assertTrue(ok_exp)
            self.assertEqual(summary["indexed"], 1)
            self.assertTrue(out_pack.is_file())

            # Import into a fresh instance and confirm undo snapshot works.
            mc_dir2 = Path(td) / ".minecraft2"
            settings2 = mcm.resolve_startup_settings(
                minecraft_dir_override=mc_dir2,
                mc_version_override="1.21.4",
                loader_override="fabric",
                noninteractive=True,
            )
            with mock.patch.object(
                mcm, "download_file", side_effect=lambda url, tp, **kw: tp.write_bytes(jar_bytes)
            ):
                ok_imp, _ = mcm.import_mrpack(out_pack, settings2)
            self.assertTrue(ok_imp)
            self.assertTrue((mc_dir2 / "mods" / "demo-1.0.jar").is_file())
            self.assertEqual(len(mcm.list_backup_snapshots(settings2.backup_root)), 1)

            # Reject path traversal inside .mrpack.
            evil_pack = Path(td) / "evil.mrpack"
            evil_index = {
                "formatVersion": 1,
                "game": "minecraft",
                "files": [{"path": "../../evil.jar", "downloads": ["https://x/e.jar"], "hashes": {}}],
                "dependencies": {"minecraft": "1.21.4"},
            }
            evil_pack.write_bytes(_make_zip_bytes({"modrinth.index.json": json.dumps(evil_index)}))
            ok_evil, msg_evil = mcm.import_mrpack(evil_pack, settings2)
            self.assertFalse(ok_evil)
            self.assertIn("unsafe", msg_evil.lower())

    def test_ui_helpers_tree_progress_banner_and_cli_parser(self) -> None:
        tree = {
            "label": "Sodium 0.6.13",
            "children": [
                {"label": "Fabric API 0.115.0", "status": "[installed]", "children": []},
                {
                    "label": "Indium 1.0.35",
                    "status": "[+ will install]",
                    "children": [{"label": "Fabric Rendering", "status": "[installed]", "children": []}],
                },
            ],
        }
        lines = mcm.format_dependency_tree(tree)
        self.assertEqual(len(lines), 4)
        self.assertIn("Sodium 0.6.13", lines[0])

        tracker = mcm.DownloadProgressTracker(4)
        tracker.register_total("f1", 1000)
        tracker.add_bytes(500)
        tracker.mark_file_done()
        bar_line = tracker.format_line(elapsed=1.0)
        self.assertIn("50%", bar_line)
        self.assertIn("1/4 files", bar_line)

        self.assertEqual(mcm._strip_html_basic("<b>Hi</b><br/>World &amp; MC"), "Hi\nWorld & MC")
        self.assertEqual(mcm.format_bytes(1536), "1.5 KB")

        parser = mcm.build_cli_parser()
        args = parser.parse_args(["update", "--category", "mods", "--platform", "modrinth", "--dry-run"])
        self.assertEqual((args.command, args.dry_run), ("update", True))

        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            mc_dir.mkdir()
            reg = Path(td) / "instances.json"
            mcm.save_saved_instances([{"name": "MyPack", "path": str(mc_dir), "source": "Saved"}], reg)
            found = mcm.discover_minecraft_instances(reg)
            self.assertTrue(any(i["name"] == "MyPack" for i in found))

            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = mcm.run_cli_command(parser.parse_args(["doctor", "--dir", str(mc_dir), "--mc", "1.21.4", "--json"]))
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["errors"], 0)

    def test_launch_quick_switcher_and_apply_settings_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            mc_dir.mkdir()
            settings = mcm.resolve_startup_settings(
                minecraft_dir_override=mc_dir,
                mc_version_override="1.21.4",
                loader_override="fabric",
                noninteractive=True,
            )
            states = {ct.key: mcm._new_category_state() for ct in settings.content_types}
            states["mods"]["checked"] = True
            states["mods"]["mr_checked"] = True
            states["mods"]["cf_checked"] = True

            # Switching version/loader/channel updates content_types, saves config, and clears checked flags.
            ok = mcm.apply_settings_change(
                settings,
                states,
                mc_version="1.20.1",
                modrinth_loader="forge",
                curseforge_loader_id=1,
                update_loader=True,
                release_channel="beta",
            )
            self.assertTrue(ok)
            self.assertEqual(settings.mc_version, "1.20.1")
            self.assertEqual(settings.modrinth_loader, "forge")
            self.assertEqual(settings.release_channel, "beta")
            mods_cfg = next(ct for ct in settings.content_types if ct.key == "mods")
            self.assertEqual(mods_cfg.mc_version, "1.20.1")
            self.assertEqual(mods_cfg.curseforge_loader_id, 1)
            self.assertFalse(states["mods"]["checked"])
            self.assertFalse(states["mods"]["mr_checked"])

            saved = mcm.load_instance_config(mc_dir)
            self.assertEqual(saved["mc_version"], "1.20.1")
            self.assertEqual(saved["modrinth_loader"], "forge")
            self.assertTrue(saved["prompt_on_launch"])

            # Launch quick-switcher lets user switch version then press Enter to continue.
            with mock.patch("builtins.input", side_effect=["v", "1.21.5", ""]):
                updated = mcm.confirm_or_customize_launch(settings)
            self.assertEqual(updated.mc_version, "1.21.5")

            # When prompt_on_launch is False, confirm_or_customize_launch returns immediately without calling input.
            mcm.apply_settings_change(updated, prompt_on_launch=False)
            with mock.patch("builtins.input", side_effect=AssertionError("should not prompt")):
                skipped = mcm.confirm_or_customize_launch(updated)
            self.assertEqual(skipped.mc_version, "1.21.5")

    def test_latest_release_channel_picks_newest_of_any_type(self) -> None:
        self.assertEqual(mcm.resolve_release_channel("latest"), "latest")
        self.assertEqual(
            set(mcm.get_allowed_release_types("latest")),
            {"release", "beta", "alpha"},
        )
        versions = [
            {"id": "r1", "version_type": "release", "date_published": "2026-01-01T00:00:00Z"},
            {"id": "b1", "version_type": "beta", "date_published": "2026-03-01T00:00:00Z"},
            {"id": "a1", "version_type": "alpha", "date_published": "2026-05-01T00:00:00Z"},
        ]
        chosen, used_fb = mcm._select_best_version(
            versions, "date_published", lambda v: v["version_type"], "latest"
        )
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen["id"], "a1")
        self.assertFalse(used_fb)

        with mock.patch("builtins.input", return_value="4"):
            self.assertEqual(mcm.prompt_for_release_channel("release"), "latest")

    def test_lenient_metadata_json_handles_newlines_comments_and_trailing_commas(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), key="mods")
            cfg.directory.mkdir(parents=True, exist_ok=True)
            quirky_fabric = (
                '{\n'
                '  // comment like Gson\n'
                '  "id": "entity_model_features",\n'
                '  "name": "Entity Model Features",\n'
                '  "version": "3.3.17",\n'
                '  "description": "Line 1\nLine 2 with https://example.com",\n'
                '  "provides": ["emf",],\n'
                '}\n'
            )
            jar = cfg.directory / "emf.jar"
            jar.write_bytes(_make_zip_bytes({"fabric.mod.json": quirky_fabric}))
            meta = mcm.read_item_metadata(jar, cfg)
            self.assertIsNone(meta["meta_error"])
            self.assertEqual(meta["item_id"], "entity_model_features")
            self.assertEqual(meta["version"], "3.3.17")
            self.assertEqual(meta["provides"], ["emf"])


class TestFourthAuditRegressions(unittest.TestCase):
    def test_selective_update_reresolves_deps_when_dependency_deselected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            jar_a = cfg.directory / "mod-a-1.0.jar"
            jar_b = cfg.directory / "lib-b-1.0.jar"
            jar_a.write_bytes(_make_zip_bytes({"fabric.mod.json": json.dumps({"id": "moda", "version": "1.0"})}))
            jar_b.write_bytes(_make_zip_bytes({"fabric.mod.json": json.dumps({"id": "libb", "version": "1.0"})}))

            item_a = mcm.build_item_entry(jar_a, cfg, compute_hashes=False)
            item_b = mcm.build_item_entry(jar_b, cfg, compute_hashes=False)
            item_a["modrinth"] = {
                "project_id": "projA",
                "version_id": "verA2",
                "installed_version_id": "verA1",
                "status": "update_available",
                "installed_compat": False,
                "latest_version": "2.0",
                "release_type": "release",
                "game_versions": ["1.21.4"],
                "url": "https://modrinth.com/mod/moda",
                "download_url": "https://example.com/mod-a-2.0.jar",
                "download_filename": "mod-a-2.0.jar",
                "hash_value": None,
                "hash_algo": None,
                "raw_deps": [{"project_id": "projB", "version_id": "verB2"}],
            }
            item_b["modrinth"] = {
                "project_id": "projB",
                "version_id": "verB2",
                "installed_version_id": "verB1",
                "status": "update_available",
                "installed_compat": False,
                "latest_version": "2.0",
                "release_type": "release",
                "game_versions": ["1.21.4"],
                "url": "https://modrinth.com/mod/libb",
                "download_url": "https://example.com/lib-b-2.0.jar",
                "download_filename": "lib-b-2.0.jar",
                "hash_value": None,
                "hash_algo": None,
                "raw_deps": [],
            }
            cat_state = {
                "loaded": True,
                "checked": True,
                "mr_checked": True,
                "cf_checked": False,
                "mr_error": None,
                "cf_error": None,
                "items": [item_a, item_b],
            }

            def fake_http(url: str, **kwargs: object) -> object:
                if "/v2/projects?" in url:
                    return [{"id": "projB", "slug": "libb", "title": "Lib B"}]
                if url.endswith("/v2/version/verB2"):
                    return {
                        "id": "verB2",
                        "project_id": "projB",
                        "version_number": "2.0",
                        "version_type": "release",
                        "game_versions": ["1.21.4"],
                        "loaders": ["fabric"],
                        "files": [
                            {
                                "primary": True,
                                "filename": "lib-b-2.0.jar",
                                "url": "https://example.com/lib-b-2.0.jar",
                                "hashes": {},
                            }
                        ],
                    }
                raise AssertionError(url)

            # Sorted order: [1] Lib B, [2] Mod A. User picks "2" (deselecting Lib B) and cancels re-prompt!
            with (
                mock.patch.object(mcm, "http_json", side_effect=fake_http),
                mock.patch("builtins.input", side_effect=["2", "n"]),
            ):
                summary = mcm.update_items_from_platform(cfg, cat_state, "modrinth")

            self.assertEqual(summary["status"], "cancelled")
            self.assertEqual([d["name"] for d in summary["planned_deps"]], ["Lib B"])
            self.assertTrue(jar_a.exists())
            self.assertTrue(jar_b.exists())

    def test_dep_resolution_blocks_replacing_pinned_or_ignored_mod(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg.directory.mkdir(parents=True, exist_ok=True)
            jar_b = cfg.directory / "lib-b-1.0.jar"
            jar_b.write_bytes(_make_zip_bytes({"fabric.mod.json": json.dumps({"id": "libb", "version": "1.0"})}))
            local_b = mcm.build_item_entry(jar_b, cfg, compute_hashes=False)
            local_b["modrinth"] = {
                "project_id": "projB",
                "installed_version_id": "verB1",
                "version_id": "verB1",
                "installed_compat": False,
                "status": "no_update",
            }
            root = {
                "platform": "modrinth",
                "project_id": "projA",
                "version_id": "verA1",
                "page_url": "https://modrinth.com/mod/a",
                "raw_deps": [{"project_id": "projB", "version_id": None}],
            }

            def fake_projects(url: str, **kwargs: object) -> object:
                if "/v2/projects?" in url:
                    return [{"id": "projB", "slug": "libb", "title": "Lib B"}]
                raise AssertionError(f"Should not fetch replacement version when blocked: {url}")

            pinned_cfg = {"pinned_versions": {"modrinth:projB": "verB1"}, "ignored_items": []}
            with mock.patch.object(mcm, "http_json", side_effect=fake_projects):
                _, missing_p, unavail_p = mcm.resolve_required_dependencies(
                    root, [local_b], cfg, cfg_data=pinned_cfg
                )
            self.assertEqual(missing_p, [])
            self.assertEqual(len(unavail_p), 1)
            self.assertIn("pinned", unavail_p[0]["reason"].lower())

            ignored_cfg = {"pinned_versions": {}, "ignored_items": ["lib-b-1.0.jar"]}
            with mock.patch.object(mcm, "http_json", side_effect=fake_projects):
                _, missing_i, unavail_i = mcm.resolve_required_dependencies(
                    root, [local_b], cfg, cfg_data=ignored_cfg
                )
            self.assertEqual(missing_i, [])
            self.assertEqual(len(unavail_i), 1)
            self.assertIn("ignored", unavail_i[0]["reason"].lower())

    def test_mrpack_import_checks_mc_and_loader_and_dedups_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            settings = mcm.resolve_startup_settings(
                minecraft_dir_override=mc_dir,
                mc_version_override="1.21.4",
                loader_override="fabric",
                noninteractive=True,
            )
            pack_path = Path(td) / "mismatch.mrpack"
            index = {
                "formatVersion": 1,
                "game": "minecraft",
                "name": "WrongPack",
                "files": [
                    {
                        "path": "mods/shared.jar",
                        "downloads": ["https://example.com/shared.jar"],
                        "hashes": {},
                    }
                ],
                "dependencies": {"minecraft": "1.20.1", "forge": "*"},
            }
            ov_bytes = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "shared", "version": "9.9"})})
            pack_path.write_bytes(
                _make_zip_bytes(
                    {
                        "modrinth.index.json": json.dumps(index),
                        "overrides/mods/shared.jar": ov_bytes,
                    }
                )
            )

            ok_dry, msg_dry = mcm.import_mrpack(pack_path, settings, dry_run=True)
            self.assertTrue(ok_dry)
            self.assertIn("MISMATCH", msg_dry)
            self.assertIn("0 download(s)", msg_dry)  # override deduplicated download!

            ok_rej, msg_rej = mcm.import_mrpack(pack_path, settings, allow_mismatch=False)
            self.assertFalse(ok_rej)
            self.assertIn("Incompatible", msg_rej)

            with mock.patch.object(mcm, "download_file") as mocked_dl:
                ok_force, _ = mcm.import_mrpack(pack_path, settings, allow_mismatch=True)
            self.assertTrue(ok_force)
            mocked_dl.assert_not_called()
            self.assertEqual((mc_dir / "mods" / "shared.jar").read_bytes(), ov_bytes)

    def test_cli_update_returns_nonzero_on_failure_and_outputs_pure_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            mods = mc_dir / "mods"
            mods.mkdir(parents=True)
            jar = mods / "mod-a-1.0.jar"
            jar_bytes = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "moda", "version": "1.0"})})
            jar.write_bytes(jar_bytes)
            h = hashlib.sha512(jar_bytes).hexdigest()

            def fake_mr(url: str, method: str = "GET", payload: object = None, **kwargs: object) -> object:
                if url.endswith("/version_files"):
                    return {
                        h: {
                            "id": "v1",
                            "project_id": "projA",
                            "version_number": "1.0",
                            "date_published": "2026-01-01T00:00:00Z",
                            "game_versions": ["1.21.4"],
                            "loaders": ["fabric"],
                        }
                    }
                if url.endswith("/version_files/update"):
                    return {
                        h: {
                            "id": "v2",
                            "project_id": "projA",
                            "version_number": "2.0",
                            "version_type": "release",
                            "date_published": "2026-05-01T00:00:00Z",
                            "game_versions": ["1.21.4"],
                            "files": [
                                {
                                    "primary": True,
                                    "filename": "mod-a-2.0.jar",
                                    "url": "https://example.com/mod-a-2.0.jar",
                                    "hashes": {},
                                }
                            ],
                        }
                    }
                raise AssertionError(url)

            parser = mcm.build_cli_parser()
            args = parser.parse_args(
                ["update", "--dir", str(mc_dir), "--mc", "1.21.4", "--loader", "fabric", "--all", "--json"]
            )
            buf = io.StringIO()
            with (
                mock.patch.object(mcm, "http_json", side_effect=fake_mr),
                mock.patch.object(mcm, "download_file", side_effect=RuntimeError("boom")),
                mock.patch("sys.stdout", buf),
            ):
                rc = mcm.run_cli_command(args)

            self.assertEqual(rc, 1)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["status"], "failed")
            self.assertTrue(data["failed"])

    def test_legacy_snapshot_ignores_corrupt_manifest_and_doctor_checks_ready_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            bkp_root = mc_dir / "MCM_BACKUPS"
            snap = mcm.create_unique_backup_dir(bkp_root, "mods_old")
            (snap / "mod.jar").write_bytes(b"ok")
            (snap / mcm.BACKUP_MANIFEST_FILENAME).write_text("{broken json", encoding="utf-8")

            snaps = mcm.list_backup_snapshots(bkp_root)
            self.assertEqual(len(snaps), 1)
            self.assertEqual([e["backup_file"] for e in snaps[0]["entries"]], ["mod.jar"])

            # Doctor should NOT emit cached missing-dep warnings when mr_checked is False.
            settings = mcm.resolve_startup_settings(
                minecraft_dir_override=mc_dir,
                mc_version_override="1.21.4",
                loader_override="fabric",
                noninteractive=True,
            )
            mods = mc_dir / "mods"
            mods.mkdir(parents=True)
            jar = mods / "a.jar"
            jar.write_bytes(_make_zip_bytes({"fabric.mod.json": json.dumps({"id": "a", "version": "1.0"})}))
            cfg = next(ct for ct in settings.content_types if ct.key == "mods")
            item = mcm.build_item_entry(jar, cfg, compute_hashes=False)
            item["modrinth"] = {"project_id": "pA", "installed_deps": [{"project_id": "pMissing"}]}
            states = {ct.key: mcm._new_category_state() for ct in settings.content_types}
            states["mods"].update(loaded=True, mr_checked=False, cf_checked=False, items=[item])

            rep = mcm.run_doctor(settings, states)
            self.assertEqual(rep["warnings"], 0)


class TestInstanceManagementAndAuditFixes(unittest.TestCase):
    def test_slugify_and_protected_paths(self) -> None:
        self.assertEqual(mcm._slugify_instance_name("My Fabric 1.21.4!"), "my-fabric-1.21.4")
        self.assertEqual(mcm._slugify_instance_name("CON"), "instance")
        self.assertEqual(mcm._slugify_instance_name("../../../"), "instance")
        self.assertTrue(mcm.is_protected_instance_path(Path.home()))
        self.assertTrue(mcm.is_protected_instance_path(Path.cwd()))
        with tempfile.TemporaryDirectory() as td:
            child = Path(td) / "safe-inst"
            self.assertFalse(mcm.is_protected_instance_path(child))

    def test_create_rename_clone_delete_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "instances"
            reg = Path(td) / "instances.json"

            # Create
            ok, msg, entry = mcm.create_instance(
                "Fabric Test",
                mc_version="1.21.4",
                loader="fabric",
                release_channel="beta",
                instances_root=root,
                registry_path=reg,
            )
            self.assertTrue(ok, msg)
            assert entry is not None
            inst_dir = Path(entry["path"])
            for sub in ("mods", "resourcepacks", "datapacks", "shaderpacks", "saves"):
                self.assertTrue((inst_dir / sub).is_dir())
            cfg = mcm.load_instance_config(inst_dir)
            self.assertEqual(cfg["mc_version"], "1.21.4")
            self.assertEqual(cfg["modrinth_loader"], "fabric")
            self.assertEqual(cfg["curseforge_loader_id"], 4)
            self.assertEqual(cfg["release_channel"], "beta")

            # Duplicate name rejected
            ok_dup, _, _ = mcm.create_instance("fabric test", instances_root=root, registry_path=reg)
            self.assertFalse(ok_dup)

            # Invalid version/loader/channel rejected
            self.assertFalse(mcm.create_instance("BadVer", mc_version="not-a-ver", instances_root=root, registry_path=reg)[0])
            self.assertFalse(mcm.create_instance("BadLdr", loader="liteloader", instances_root=root, registry_path=reg)[0])
            self.assertFalse(mcm.create_instance("BadCh", release_channel="nightly", instances_root=root, registry_path=reg)[0])

            # Add sample mod + temp part file + world save
            (inst_dir / "mods" / "sample.jar").write_bytes(b"jar-bytes")
            (inst_dir / "mods" / ".mcm_tmp.part").write_bytes(b"partial")
            (inst_dir / "saves" / "World1").mkdir(parents=True)
            (inst_dir / "saves" / "World1" / "level.dat").write_bytes(b"world")

            # Clone without saves (default) — skips temp .part files and saves
            ok_cl, msg_cl, cl_entry = mcm.clone_instance(
                inst_dir,
                "Fabric Clone",
                instances_root=root,
                registry_path=reg,
                include_saves=False,
            )
            self.assertTrue(ok_cl, msg_cl)
            assert cl_entry is not None
            cl_dir = Path(cl_entry["path"])
            self.assertTrue((cl_dir / "mods" / "sample.jar").is_file())
            self.assertFalse((cl_dir / "mods" / ".mcm_tmp.part").exists())
            self.assertFalse((cl_dir / "saves" / "World1").exists())

            # Clone into itself rejected
            self.assertFalse(mcm.clone_instance(inst_dir, "BadNested", target_dir=inst_dir / "nested", registry_path=reg)[0])

            # Rename profile + folder on disk
            ok_rn, msg_rn, rn_entry = mcm.rename_instance(
                cl_dir,
                "Renamed Pack",
                registry_path=reg,
                rename_folder=True,
            )
            self.assertTrue(ok_rn, msg_rn)
            assert rn_entry is not None
            rn_dir = Path(rn_entry["path"])
            self.assertTrue(rn_dir.is_dir())
            self.assertEqual(rn_entry["name"], "Renamed Pack")
            self.assertFalse(cl_dir.exists())

            # Rename to existing name rejected
            self.assertFalse(mcm.rename_instance(rn_dir, "Fabric Test", registry_path=reg)[0])

            # Delete bookmark only keeps files on disk
            ok_unreg, _ = mcm.delete_instance(rn_dir, registry_path=reg, delete_files=False)
            self.assertTrue(ok_unreg)
            self.assertTrue(rn_dir.is_dir())

            # Re-add rejects duplicates once added
            ok_add, _, _ = mcm.add_saved_instance("Renamed Again", rn_dir, registry_path=reg)
            self.assertTrue(ok_add)
            self.assertFalse(mcm.add_saved_instance("DupPath", rn_dir, registry_path=reg)[0])

            # Permanent delete removes folder + registry entry
            ok_del, _ = mcm.delete_instance(rn_dir, registry_path=reg, delete_files=True)
            self.assertTrue(ok_del)
            self.assertFalse(rn_dir.exists())

            # Refuses to delete protected home directory
            self.assertFalse(mcm.delete_instance(Path.home(), registry_path=reg, delete_files=True)[0])

    def test_missing_saved_instances_detected_and_cleaned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = Path(td) / "instances.json"
            ghost = Path(td) / "gone-folder"
            mcm.save_saved_instances([{"name": "Ghost", "path": str(ghost), "source": "MCM"}], reg)
            missing = mcm.list_missing_saved_instances(reg)
            self.assertEqual(len(missing), 1)
            self.assertEqual(missing[0]["name"], "Ghost")
            ok, _ = mcm.delete_instance(ghost, registry_path=reg, delete_files=False)
            self.assertTrue(ok)
            self.assertEqual(mcm.list_missing_saved_instances(reg), [])

    def test_cli_instances_flags_and_audit_fixes(self) -> None:
        parser = mcm.build_cli_parser()

        # Backward compatibility: `instances --json`, `instances list --json`, `instances --json list`
        a1 = parser.parse_args(["instances", "--json"])
        self.assertTrue(a1.as_json)
        a2 = parser.parse_args(["instances", "list", "--json"])
        self.assertTrue(a2.as_json)
        a3 = parser.parse_args(["instances", "--json", "list"])
        self.assertTrue(a3.as_json)

        # CLI `backup prune --keep -1` rejected safely
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            mc_dir.mkdir()
            args_bad = parser.parse_args(["backup", "prune", "--dir", str(mc_dir), "--keep", "-1"])
            self.assertEqual(mcm.run_cli_command(args_bad), 1)

            # Invalid --loader returns non-zero instead of silently ignoring
            args_ldr = parser.parse_args(["doctor", "--dir", str(mc_dir), "--loader", "invalid_loader"])
            self.assertEqual(mcm.run_cli_command(args_ldr), 1)

            # Conflicting MODRINTH_LOADER vs CURSEFORGE_LOADER_ID rejected in noninteractive mode
            with mock.patch.object(mcm, "MODRINTH_LOADER", "fabric"), mock.patch.object(mcm, "CURSEFORGE_LOADER_ID", 1):
                with self.assertRaises(ValueError):
                    mcm.resolve_startup_settings(minecraft_dir_override=mc_dir, noninteractive=True)

            # Delete with --delete-files requires --yes in CLI
            with mock.patch.object(mcm, "_default_registry_path", return_value=Path(td) / "reg.json"), \
                 mock.patch.object(mcm, "_default_instances_root", return_value=Path(td) / "insts"):
                c_args = parser.parse_args(["instances", "create", "CliPack", "--mc", "1.21.4", "--loader", "fabric", "--json"])
                self.assertEqual(mcm.run_cli_command(c_args), 0)
                d_no_yes = parser.parse_args(["instances", "delete", "CliPack", "--delete-files", "--json"])
                self.assertEqual(mcm.run_cli_command(d_no_yes), 1)
                d_yes = parser.parse_args(["instances", "delete", "CliPack", "--delete-files", "--yes", "--json"])
                self.assertEqual(mcm.run_cli_command(d_yes), 0)

    def test_resolve_startup_settings_uses_saved_instance_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / "raw-dir-name"
            mc_dir.mkdir()
            reg = Path(td) / "instances.json"
            mcm.save_saved_instances([{"name": "Pretty Profile Name", "path": str(mc_dir), "source": "MCM"}], reg)
            with mock.patch.object(mcm, "_default_registry_path", return_value=reg):
                settings = mcm.resolve_startup_settings(
                    minecraft_dir_override=mc_dir,
                    mc_version_override="1.21.4",
                    loader_override="fabric",
                    noninteractive=True,
                )
            self.assertEqual(settings.instance_name, "Pretty Profile Name")


class TestV2Features(unittest.TestCase):
    def test_keepalive_pool_reuses_connection_and_handles_redirects(self) -> None:
        import http.server
        import threading

        hit_count = 0
        seen_client_ports: set[int] = set()

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                nonlocal hit_count
                hit_count += 1
                seen_client_ports.add(self.client_address[1])
                if self.path == "/redir":
                    self.send_response(302)
                    self.send_header("Location", "/data")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = json.dumps({"ok": True, "hit": hit_count}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            r1 = mcm.http_json(f"http://127.0.0.1:{port}/data")
            r2 = mcm.http_json(f"http://127.0.0.1:{port}/data")
            r3 = mcm.http_json(f"http://127.0.0.1:{port}/redir")
            self.assertTrue(r1["ok"] and r2["ok"] and r3["ok"])
            self.assertEqual(r1["hit"], 1)
            self.assertEqual(r2["hit"], 2)
            self.assertEqual(r3["hit"], 4)
            # All 4 HTTP/1.1 requests on the same thread reused 1 TCP connection!
            self.assertEqual(len(seen_client_ports), 1)
            # Non-http(s) schemes rejected cleanly.
            with self.assertRaises(RuntimeError):
                mcm.http_json("file:///etc/passwd")
        finally:
            mcm.close_keepalive_connections()
            server.shutdown()
            server.server_close()

    def test_crash_log_analyzer_detects_common_failures(self) -> None:
        sample_log = """
[12:00:00] [main/INFO]: Loading Minecraft 1.21.4 with Fabric Loader 0.16.9
Java Version: 17.0.10
Mod 'Sodium Extra' (sodium-extra) requires version 0.6.0 or later of mod 'Sodium' (sodium), which is missing!
Mod 'Iris' (iris) requires version 1.21.4 of 'minecraft', but only the wrong version is present: 1.21.1!
java.lang.UnsupportedClassVersionError: net/example/Mod has been compiled by a more recent version of the Java Runtime (class file version 65.0)
org.spongepowered.asm.mixin.transformer.throwables.MixinApplyError: Mixin from mod brokenmod failed
java.lang.OutOfMemoryError: Java heap space
Duplicate mods found: Mod ID: 'fabric-api'
"""
        findings, env = mcm.parse_log_findings(sample_log, source="logs/latest.log")
        codes = {f["code"] for f in findings}
        self.assertEqual(env["mc_version"], "1.21.4")
        self.assertEqual(env["loader"], "fabric")
        self.assertIn("missing_dep", codes)
        self.assertIn("wrong_mc_version", codes)
        self.assertIn("wrong_java", codes)
        self.assertIn("mixin_error", codes)
        self.assertIn("out_of_memory", codes)
        self.assertIn("duplicate_mod", codes)
        java_f = next(f for f in findings if f["code"] == "wrong_java")
        self.assertIn("Java 21", java_f["title"])
        dup_f = next(f for f in findings if f["code"] == "duplicate_mod")
        self.assertEqual(dup_f["title"], "Duplicate mod ID detected: fabric-api")
        dep_f = next(f for f in findings if f["code"] == "missing_dep")
        self.assertIn("sodium", dep_f["suggested_mods"])

        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            (mc_dir / "logs").mkdir(parents=True)
            (mc_dir / "logs" / "latest.log").write_text(sample_log, encoding="utf-8")
            rep = mcm.analyze_logs(mc_dir)
            self.assertGreaterEqual(rep["error_count"], 5)
            self.assertIn("sodium", rep["suggested_mods"])
            parser = mcm.build_cli_parser()
            self.assertEqual(
                mcm.run_cli_command(parser.parse_args(["logs", "--dir", str(mc_dir), "--mc", "1.21.4", "--loader", "fabric", "--json"])),
                1,
            )

    def test_migration_checker_classifies_ready_prerelease_blocking_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            mods_dir = mc_dir / "mods"
            mods_dir.mkdir(parents=True)
            for fname, mid in (
                ("ready.jar", "ready_mod"),
                ("pre.jar", "pre_mod"),
                ("block.jar", "block_mod"),
                ("local.jar", "local_mod"),
            ):
                (mods_dir / fname).write_bytes(_make_zip_bytes({"fabric.mod.json": json.dumps({"id": mid, "version": "1.0"})}))

            settings = mcm.resolve_startup_settings(
                minecraft_dir_override=mc_dir,
                mc_version_override="1.21.4",
                loader_override="fabric",
                noninteractive=True,
            )

            def fake_mr(items: list[dict], cfg: mcm.ContentConfig) -> tuple[bool, list[str], dict[int, dict]]:
                res: dict[int, dict] = {}
                for it in items:
                    fn = it["filename"]
                    if fn == "ready.jar":
                        res[id(it)] = {"project_id": "p1", "status": "update_available", "installed_compat": False, "latest_version": "2.0", "release_type": "release", "url": "https://modrinth.com/mod/ready"}
                    elif fn == "pre.jar":
                        if cfg.release_channel == "release":
                            res[id(it)] = {"project_id": "p2", "status": "no_update", "installed_compat": False, "url": "https://modrinth.com/mod/pre"}
                        else:
                            res[id(it)] = {"project_id": "p2", "status": "update_available", "installed_compat": False, "latest_version": "2.0-beta.1", "release_type": "beta", "url": "https://modrinth.com/mod/pre"}
                    elif fn == "block.jar":
                        res[id(it)] = {"project_id": "p3", "status": "no_update", "installed_compat": False, "url": "https://modrinth.com/mod/block"}
                return True, [], res

            with mock.patch.object(mcm, "check_modrinth", side_effect=fake_mr), \
                 mock.patch.object(mcm, "CURSEFORGE_API_KEY", ""):
                rep = mcm.check_migration(settings, "1.21.8")

            by_file = {e["filename"]: e["status"] for e in rep["items"]}
            self.assertEqual(by_file["ready.jar"], "ready")
            self.assertEqual(by_file["pre.jar"], "pre_release")
            self.assertEqual(by_file["block.jar"], "blocking")
            self.assertEqual(by_file["local.jar"], "unknown")
            self.assertEqual(rep["verdict"], "blocked")

    def test_lockfile_export_check_and_apply_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            mods_dir = mc_dir / "mods"
            mods_dir.mkdir(parents=True)
            jar_bytes = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "demo", "version": "1.0"})})
            jar_sha512 = hashlib.sha512(jar_bytes).hexdigest()
            jar_path = mods_dir / "demo-1.0.jar"
            jar_path.write_bytes(jar_bytes)

            settings = mcm.resolve_startup_settings(
                minecraft_dir_override=mc_dir,
                mc_version_override="1.21.4",
                loader_override="fabric",
                noninteractive=True,
            )

            def fake_http(url: str, **kwargs: object) -> object:
                if "version_files" in url:
                    return {
                        jar_sha512: {
                            "id": "v1",
                            "project_id": "proj1",
                            "files": [{"url": "https://cdn.example.com/demo-1.0.jar", "hashes": {"sha512": jar_sha512}}],
                            "dependencies": [],
                        }
                    }
                return {}

            with mock.patch.object(mcm, "http_json", side_effect=fake_http), \
                 mock.patch.object(mcm, "CURSEFORGE_API_KEY", ""):
                ok, msg, info = mcm.export_lockfile(settings)
            self.assertTrue(ok, msg)
            self.assertEqual(info["downloadable"], 1)

            st_ok = mcm.check_lockfile(settings)
            self.assertTrue(st_ok["in_sync"])

            # Delete file, verify missing, add extra file, check extra category is accurate.
            jar_path.unlink()
            extra_path = mods_dir / "extra.jar"
            extra_path.write_bytes(_make_zip_bytes({"fabric.mod.json": json.dumps({"id": "extra", "version": "1.0"})}))
            st_drift = mcm.check_lockfile(settings)
            self.assertFalse(st_drift["in_sync"])
            self.assertEqual(len(st_drift["missing"]), 1)
            self.assertEqual(st_drift["extra"][0]["category"], "mods")

            # Restore via apply_lockfile + verify backup manifest matches restore_backup_snapshot schema.
            def fake_dl(url: str, temp_path: Path, **kwargs: object) -> None:
                temp_path.write_bytes(jar_bytes)

            with mock.patch.object(mcm, "download_file", side_effect=fake_dl):
                ok_dry, _, dry_info = mcm.apply_lockfile(settings, dry_run=True)
                self.assertTrue(ok_dry)
                self.assertEqual(dry_info["would_restore"], ["demo-1.0.jar"])
                ok_app, msg_app, app_info = mcm.apply_lockfile(settings, dry_run=False)
            self.assertTrue(ok_app, msg_app)
            self.assertTrue(jar_path.is_file())
            manifest = json.loads((Path(app_info["backup_dir"]) / mcm.BACKUP_MANIFEST_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(manifest["entries"][0]["action"], "added")
            self.assertEqual(manifest["entries"][0]["installed_path"], str(jar_path))

    def test_instance_diff_detects_missing_extra_version_and_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            a = Path(td) / "instA"
            b = Path(td) / "instB"
            (a / "mods").mkdir(parents=True)
            (b / "mods").mkdir(parents=True)
            mcm.save_instance_config(a, {"mc_version": "1.21.4", "modrinth_loader": "fabric"})
            mcm.save_instance_config(b, {"mc_version": "1.21.8", "modrinth_loader": "neoforge"})

            same_jar = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "same", "version": "1.0"})})
            only_a = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "onlya", "version": "1.0"})})
            only_b = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "onlyb", "version": "1.0"})})
            ver_1 = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "diffmod", "version": "1.0"})})
            ver_2 = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "diffmod", "version": "2.0"})})

            (a / "mods" / "same.jar").write_bytes(same_jar)
            (b / "mods" / "same.jar.disabled").write_bytes(same_jar)
            (a / "mods" / "onlya.jar").write_bytes(only_a)
            (b / "mods" / "onlyb.jar").write_bytes(only_b)
            (a / "mods" / "diff-1.0.jar").write_bytes(ver_1)
            (b / "mods" / "diff-2.0.jar").write_bytes(ver_2)

            res = mcm.diff_instances(a, b, categories=["mods"])
            self.assertEqual(res["instance_a"]["loader"], "fabric")
            self.assertEqual(res["instance_b"]["loader"], "neoforge")
            self.assertEqual(res["totals"]["only_a"], 1)
            self.assertEqual(res["totals"]["only_b"], 1)
            self.assertEqual(res["totals"]["version_diff"], 1)
            self.assertEqual(res["totals"]["disabled_diff"], 1)

    def test_server_pack_export_excludes_client_only_mods(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            mods_dir = mc_dir / "mods"
            mods_dir.mkdir(parents=True)
            srv_bytes = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "lithium", "version": "1.0"})})
            cli_bytes = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "sodium", "version": "1.0"})})
            unk_bytes = _make_zip_bytes({"fabric.mod.json": json.dumps({"id": "mystery_addon", "version": "1.0"})})
            (mods_dir / "lithium.jar").write_bytes(srv_bytes)
            (mods_dir / "sodium.jar").write_bytes(cli_bytes)
            (mods_dir / "mystery.jar").write_bytes(unk_bytes)

            h_srv = hashlib.sha512(srv_bytes).hexdigest()
            h_cli = hashlib.sha512(cli_bytes).hexdigest()

            settings = mcm.resolve_startup_settings(
                minecraft_dir_override=mc_dir,
                mc_version_override="1.21.4",
                loader_override="fabric",
                noninteractive=True,
            )

            def fake_http(url: str, **kwargs: object) -> object:
                if "version_files" in url:
                    return {h_srv: {"project_id": "p_srv"}, h_cli: {"project_id": "p_cli"}}
                if "/v2/projects?ids=" in url:
                    return [
                        {"id": "p_srv", "slug": "lithium", "client_side": "optional", "server_side": "required"},
                        {"id": "p_cli", "slug": "sodium", "client_side": "required", "server_side": "unsupported"},
                    ]
                return []

            out_zip = Path(td) / "server.zip"
            with mock.patch.object(mcm, "http_json", side_effect=fake_http):
                ok, msg, summary = mcm.export_server_pack(settings, out_zip, include_review=False)
            self.assertTrue(ok, msg)
            self.assertEqual(summary["server_ok"], 1)
            self.assertEqual(summary["client_only_excluded"], 1)
            self.assertEqual(summary["review_count"], 1)
            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
            self.assertIn("mods/lithium.jar", names)
            self.assertIn("server_export_report.txt", names)
            self.assertNotIn("mods/sodium.jar", names)
            self.assertNotIn("mods/mystery.jar", names)

    def test_switch_instance_menu_does_not_shadow_instances_module(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mc_dir = Path(td) / ".minecraft"
            mc_dir.mkdir()
            settings = mcm.resolve_startup_settings(
                minecraft_dir_override=mc_dir,
                mc_version_override="1.21.4",
                loader_override="fabric",
                noninteractive=True,
            )
            with mock.patch("builtins.input", return_value="b"):
                res = mcm.switch_instance_menu(settings)
            self.assertIsNone(res)

    def test_v2_report_printers_and_cli_flags(self) -> None:
        import contextlib
        parser = mcm.build_cli_parser()
        with tempfile.TemporaryDirectory() as td:
            mc_a = Path(td) / "instA"
            mc_b = Path(td) / "instB"
            (mc_a / "logs").mkdir(parents=True)
            (mc_a / "mods").mkdir(parents=True)
            (mc_b / "mods").mkdir(parents=True)
            (mc_a / "logs" / "latest.log").write_text("[main/INFO]: Loading Minecraft 1.21.4 with Fabric Loader 0.16.9\n", encoding="utf-8")
            settings = mcm.resolve_startup_settings(
                minecraft_dir_override=mc_a,
                mc_version_override="1.21.4",
                loader_override="fabric",
                noninteractive=True,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                mcm.print_log_report(mcm.analyze_logs(mc_a))
                mcm.print_migration_report(
                    {
                        "from_mc": "1.21.4",
                        "target_mc": "1.21.8",
                        "loader": "fabric",
                        "channel": "release",
                        "categories": ["mods"],
                        "counts": {"ready": 1, "pre_release": 0, "blocking": 0, "api_error": 0, "unknown": 0, "ignored": 0, "disabled_skipped": 0},
                        "ready_percent": 100.0,
                        "verdict": "ready",
                        "warnings": [],
                        "items": [{"name": "Sodium", "status": "ready", "platform": "modrinth", "target_version": "0.6.13", "release_type": "release", "url": ""}],
                    }
                )
                mcm.print_instance_diff(mcm.diff_instances(mc_a, mc_b))
                mcm.print_server_export_report(
                    {"warnings": [], "server_ok": [], "client_only": [{"filename": "sodium.jar", "source": "modrinth_api"}], "review": []}
                )
                rc_doc = mcm.run_cli_command(parser.parse_args(["doctor", "--dir", str(mc_a), "--mc", "1.21.4", "--loader", "fabric", "--logs", "--json"]))
                rc_diff = mcm.run_cli_command(parser.parse_args(["diff", str(mc_a), str(mc_b), "--json"]))
                rc_lock = mcm.run_cli_command(parser.parse_args(["lock", "export", "--dir", str(mc_a), "--mc", "1.21.4", "--loader", "fabric", "--no-lookup", "--json"]))
                rc_chk = mcm.run_cli_command(parser.parse_args(["lock", "check", "--dir", str(mc_a), "--mc", "1.21.4", "--loader", "fabric", "--json"]))
                mcm.print_lock_check(mcm.check_lockfile(settings))
                rc_srv = mcm.run_cli_command(parser.parse_args(["export", str(Path(td) / "srv.zip"), "--server", "--dir", str(mc_a), "--mc", "1.21.4", "--loader", "fabric", "--json"]))

            self.assertEqual(rc_doc, 0)
            self.assertEqual(rc_diff, 0)
            self.assertEqual(rc_lock, 0)
            self.assertEqual(rc_chk, 0)
            self.assertEqual(rc_srv, 0)
            self.assertTrue((Path(td) / "srv.zip").is_file())


if __name__ == "__main__":
    unittest.main()
