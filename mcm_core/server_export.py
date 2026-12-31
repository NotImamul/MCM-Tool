"""MCM core module: Server Pack Export (`mcm export --server`)."""

from __future__ import annotations

import json
import shutil
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any

from . import config
from . import http_api
from . import scanner
from . import ui

# Unambiguously client-only mods used only as a fallback heuristic when API metadata is missing.
_KNOWN_CLIENT_ONLY_IDS = frozenset(
    {
        "sodium",
        "embeddium",
        "rubidium",
        "iris",
        "oculus",
        "indium",
        "modmenu",
        "mod_menu",
        "entityculling",
        "entity_culling",
        "entity_model_features",
        "entity_texture_features",
        "immediatelyfast",
        "continuity",
        "zoomify",
        "ok_zoomer",
        "okzoomer",
        "lambdynamiclights",
        "lambdynlights",
        "replaymod",
        "appleskin_client",
        "betterf3",
        "dynamic_fps",
        "dynamicfps",
        "moreculling",
        "cullleaves",
        "blur",
        "chat_heads",
        "visuality",
        "waveycapes",
        "3dskinlayers",
        "eatinganimation",
        "sound_physics_remastered",
        "ambientsounds",
        "drippyloadingscreen",
        "fancymenu",
        "citresewn",
        "polytone",
        "respackopts",
        "controlify",
        "mousetweaks",
        "itemscroller",
        "litematica",
        "tweakeroo",
        "minihud",
        "xaerominimap",
        "xaeroworldmap",
        "journeymap_client",
    }
)


def classify_server_items(settings: config.AppSettings) -> dict[str, Any]:
    """
    Classify active mods in the instance as `server_ok`, `client_only`, or `review`
    using Modrinth project `server_side` metadata with a transparent heuristic fallback.
    """
    mods_cfg = next(c for c in settings.content_types if c.key == "mods")
    items = scanner.scan_local_items(mods_cfg, compute_hashes=True, compute_cf_fingerprint=False)
    active = [it for it in items if not it.get("disabled") and not it.get("is_dir")]

    hashes = list({str(it["sha512"]).lower() for it in active if it.get("sha512")})
    hash_to_project: dict[str, str] = {}
    warnings: list[str] = []

    for h_chunk in ui.chunked(hashes, config.MODRINTH_HASH_CHUNK):
        try:
            resp = http_api.http_json(
                "https://api.modrinth.com/v2/version_files",
                method="POST",
                payload={"hashes": h_chunk, "algorithm": "sha512"},
            )
            if isinstance(resp, dict):
                for h_val, v_obj in resp.items():
                    if isinstance(v_obj, dict) and v_obj.get("project_id"):
                        hash_to_project[h_val.lower()] = str(v_obj["project_id"])
        except Exception as err:
            warnings.append(f"Modrinth version lookup failed: {err}")

    project_ids = list(set(hash_to_project.values()))
    project_sides: dict[str, dict[str, str]] = {}
    for id_chunk in ui.chunked(project_ids, config.MODRINTH_ID_CHUNK):
        try:
            encoded = urllib.parse.quote(json.dumps(id_chunk))
            projs = http_api.http_json(f"https://api.modrinth.com/v2/projects?ids={encoded}")
            if isinstance(projs, list):
                for proj in projs:
                    if isinstance(proj, dict) and proj.get("id"):
                        project_sides[str(proj["id"])] = {
                            "client_side": str(proj.get("client_side") or "unknown").lower(),
                            "server_side": str(proj.get("server_side") or "unknown").lower(),
                            "slug": str(proj.get("slug") or "").lower(),
                        }
        except Exception as err:
            warnings.append(f"Modrinth project side lookup failed: {err}")

    server_ok: list[dict[str, Any]] = []
    client_only: list[dict[str, Any]] = []
    review: list[dict[str, Any]] = []

    for it in active:
        h = str(it.get("sha512") or "").lower()
        pid = hash_to_project.get(h)
        side_info = project_sides.get(pid) if pid else None
        mod_id_norm = ui.normalize_id(str(it.get("item_id") or "")).replace("-", "_")
        stem_norm = ui.normalize_id(Path(it["filename"]).stem).replace("-", "_")

        rec = {
            "name": it.get("name") or it["filename"],
            "filename": it["filename"],
            "path": it["path"],
            "version": it.get("installed_version") or "unknown",
            "project_id": pid,
            "client_side": side_info["client_side"] if side_info else "unknown",
            "server_side": side_info["server_side"] if side_info else "unknown",
            "source": "modrinth_api" if side_info else "heuristic",
        }

        if side_info:
            ss = side_info["server_side"]
            if ss == "unsupported":
                rec["reason"] = "Modrinth marks server_side=unsupported"
                client_only.append(rec)
            elif ss in ("required", "optional"):
                rec["reason"] = f"Modrinth marks server_side={ss}"
                server_ok.append(rec)
            else:
                slug_check = side_info["slug"].replace("-", "_")
                if mod_id_norm in _KNOWN_CLIENT_ONLY_IDS or slug_check in _KNOWN_CLIENT_ONLY_IDS:
                    rec["source"] = "heuristic"
                    rec["reason"] = "Known client-only mod (API side unknown; review recommended)"
                    client_only.append(rec)
                else:
                    rec["reason"] = "Server compatibility unknown; review manually"
                    review.append(rec)
        else:
            matched_client = mod_id_norm in _KNOWN_CLIENT_ONLY_IDS or any(
                stem_norm == cid or stem_norm.startswith(cid + "_")
                for cid in _KNOWN_CLIENT_ONLY_IDS
            )
            if matched_client:
                rec["reason"] = "Known client-only mod (heuristic — not verified by API)"
                client_only.append(rec)
            else:
                rec["reason"] = "No Modrinth side metadata available; review manually"
                review.append(rec)

    return {
        "mc_version": settings.mc_version,
        "loader": settings.modrinth_loader,
        "server_ok": server_ok,
        "client_only": client_only,
        "review": review,
        "warnings": warnings,
    }


def _format_report_text(classification: dict[str, Any], include_review: bool) -> str:
    lines = [
        f"MCM Server Pack Export Report (MCM {config.MCM_VERSION})",
        f"Minecraft: {classification['mc_version']} | Loader: {classification.get('loader') or 'unknown'}",
        f"Included review mods: {'yes' if include_review else 'no'}",
        "",
        f"SERVER-COMPATIBLE MODS ({len(classification['server_ok'])}):",
    ]
    for r in classification["server_ok"]:
        lines.append(f"  [OK] {r['filename']} — {r['reason']}")
    lines.append("")
    lines.append(f"CLIENT-ONLY EXCLUDED ({len(classification['client_only'])}):")
    for r in classification["client_only"]:
        lines.append(f"  [CLIENT] {r['filename']} — {r['reason']}")
    lines.append("")
    lines.append(f"NEEDS MANUAL REVIEW ({len(classification['review'])}):")
    for r in classification["review"]:
        tag = "INCLUDED" if include_review else "SKIPPED"
        lines.append(f"  [{tag}] {r['filename']} — {r['reason']}")
    return "\n".join(lines) + "\n"


def export_server_pack(
    settings: config.AppSettings,
    output_path: Path,
    *,
    include_review: bool = True,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Export server-compatible mods to a `.zip` archive or target folder without modifying
    the original client instance. Always writes `server_export_report.txt` alongside mods.
    """
    classification = classify_server_items(settings)
    to_export = list(classification["server_ok"])
    if include_review:
        to_export.extend(classification["review"])

    target = output_path.expanduser()
    report_text = _format_report_text(classification, include_review=include_review)

    try:
        if target.suffix.lower() == ".zip":
            target.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for rec in to_export:
                    zf.write(rec["path"], f"mods/{rec['filename']}")
                zf.writestr("server_export_report.txt", report_text)
        else:
            mods_out = target / "mods"
            mods_out.mkdir(parents=True, exist_ok=True)
            for rec in to_export:
                shutil.copy2(rec["path"], mods_out / rec["filename"])
            (target / "server_export_report.txt").write_text(report_text, encoding="utf-8")
    except OSError as err:
        return False, f"Failed to export server pack: {err}", {}

    summary = {
        "path": str(target),
        "exported": len(to_export),
        "server_ok": len(classification["server_ok"]),
        "client_only_excluded": len(classification["client_only"]),
        "review_count": len(classification["review"]),
        "include_review": include_review,
        "warnings": classification["warnings"],
        "client_only": [r["filename"] for r in classification["client_only"]],
        "review": [r["filename"] for r in classification["review"]],
    }
    return True, f"Exported {len(to_export)} mod(s) to {target} ({len(classification['client_only'])} client-only excluded).", summary


def print_server_export_report(classification: dict[str, Any]) -> None:
    print("\n" + ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    ui.print_breadcrumb("Main", "Modpacks", "Server Export")
    print(ui.c("  SERVER PACK CLASSIFICATION", config.Color.CYAN, config.Color.BOLD))
    print(ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    for w in classification.get("warnings") or []:
        print(ui.c(f"  [!] {w}", config.Color.YELLOW))
    print(
        "  "
        + ui.c(f"{ui.g('●', '*')} Server OK: {len(classification['server_ok'])}", config.Color.GREEN, config.Color.BOLD)
        + "   "
        + ui.c(f"{ui.g('✖', 'x')} Client-only: {len(classification['client_only'])}", config.Color.RED, config.Color.BOLD)
        + "   "
        + ui.c(f"? Review: {len(classification['review'])}", config.Color.YELLOW, config.Color.BOLD)
    )
    if classification["client_only"]:
        print(ui.c(f"\n  {ui.g('──', '--')} Client-Only (excluded)", config.Color.RED, config.Color.BOLD))
        for r in classification["client_only"]:
            print(f"    - {r['filename']}  {ui.c('[' + r['source'] + ']', config.Color.GRAY)}")
    if classification["review"]:
        print(ui.c(f"\n  {ui.g('──', '--')} Needs Manual Review", config.Color.YELLOW, config.Color.BOLD))
        for r in classification["review"]:
            print(f"    ? {r['filename']}  {ui.c(r['reason'], config.Color.GRAY)}")


def server_export_menu(settings: config.AppSettings) -> None:
    with ui.Spinner("Classifying client vs server mods..."):
        classification = classify_server_items(settings)
    print_server_export_report(classification)
    default_out = settings.minecraft_dir.parent / f"{settings.minecraft_dir.name}-server-pack.zip"
    raw = input(ui.c(f"\n  Output path (.zip or folder) [{default_out}] (or 'c' to cancel): ", config.Color.CYAN)).strip().strip('"')
    if raw.lower() in ("c", "cancel", "b"):
        return
    out_path = Path(raw) if raw else default_out
    inc = input(ui.c("  Include 'review' mods in export? (Y/n): ", config.Color.CYAN)).strip().lower()
    include_review = inc != "n"
    ok, msg, _ = export_server_pack(settings, out_path, include_review=include_review)
    print(ui.c(f"\n  {msg}", config.Color.GREEN if ok else config.Color.RED))
    input(ui.c("  Press Enter to continue... ", config.Color.GRAY))
