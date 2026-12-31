"""MCM core module: Crash & Log Analyzer (`latest.log`, `crash-reports/`, `hs_err_pid*.log`)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import config
from . import ui

_MAX_LOG_BYTES = 2 * 1024 * 1024  # Read up to trailing 2 MiB so huge logs stay fast.

_VIRTUAL_DEP_IDS = frozenset(
    {
        "minecraft",
        "java",
        "fabricloader",
        "fabric-loader",
        "quilt_loader",
        "quilt-loader",
        "forge",
        "neoforge",
        "fml",
        "lowcodefml",
        "javafml",
    }
)

_JAVA_CLASS_VERSIONS: dict[int, str] = {
    49: "Java 5",
    50: "Java 6",
    51: "Java 7",
    52: "Java 8",
    55: "Java 11",
    56: "Java 12",
    57: "Java 13",
    58: "Java 14",
    59: "Java 15",
    60: "Java 16",
    61: "Java 17",
    62: "Java 18",
    63: "Java 19",
    64: "Java 20",
    65: "Java 21",
    66: "Java 22",
    67: "Java 23",
    68: "Java 24",
    69: "Java 25",
}


def _read_log_tail(path: Path, max_bytes: int = _MAX_LOG_BYTES) -> str:
    """Read up to the last `max_bytes` of a text log safely as UTF-8."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                raw = fh.read()
                # Skip partial leading line when truncated.
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = fh.read()
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


def discover_log_files(minecraft_dir: Path, explicit_file: Path | None = None) -> list[tuple[str, Path]]:
    """Return available log files to inspect as `(label, path)` tuples."""
    if explicit_file is not None:
        return [(explicit_file.name, explicit_file)] if explicit_file.is_file() else []

    targets: list[tuple[str, Path]] = []
    latest_log = minecraft_dir / "logs" / "latest.log"
    if latest_log.is_file():
        targets.append(("logs/latest.log", latest_log))

    crash_dir = minecraft_dir / "crash-reports"
    if crash_dir.is_dir():
        try:
            crashes = sorted(
                (p for p in crash_dir.glob("crash-*.txt") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if crashes:
                targets.append((f"crash-reports/{crashes[0].name}", crashes[0]))
        except OSError:
            pass

    try:
        hs_errs = sorted(
            (p for p in minecraft_dir.glob("hs_err_pid*.log") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if hs_errs:
            targets.append((hs_errs[0].name, hs_errs[0]))
    except OSError:
        pass

    return targets


def _java_name_for_major(major: int) -> str:
    if major in _JAVA_CLASS_VERSIONS:
        return _JAVA_CLASS_VERSIONS[major]
    if major >= 49:
        return f"Java {major - 44}"
    return f"class version {major}"


def _detect_env_from_log(text: str) -> dict[str, str | None]:
    mc_ver: str | None = None
    loader: str | None = None
    loader_ver: str | None = None

    m = re.search(r"Loading Minecraft\s+([^\s]+)\s+with\s+(Fabric|Quilt)\s+Loader\s+([^\s]+)", text, re.IGNORECASE)
    if m:
        mc_ver, loader, loader_ver = m.group(1), m.group(2).lower(), m.group(3)
    else:
        m_nf = re.search(r"NeoForge\s+([0-9][^\s,;)]*)", text)
        m_fg = re.search(r"MinecraftForge\s+v?([0-9][^\s,;)]*)", text)
        if m_nf:
            loader, loader_ver = "neoforge", m_nf.group(1)
        elif m_fg:
            loader, loader_ver = "forge", m_fg.group(1)
        m_mc = re.search(r"Minecraft Version:\s*([^\s\r\n]+)", text)
        if m_mc:
            mc_ver = m_mc.group(1)

    m_java = re.search(r"Java Version:\s*([^\r\n]+)", text)
    java_ver = m_java.group(1).strip() if m_java else None
    return {
        "mc_version": mc_ver,
        "loader": loader,
        "loader_version": loader_ver,
        "java_version": java_ver,
    }


def _add_unique_finding(
    findings: list[dict[str, Any]],
    seen: set[tuple[str, str]],
    *,
    severity: str,
    code: str,
    title: str,
    detail: str,
    fix: str,
    source: str,
    evidence: str = "",
    suggested_mods: list[str] | None = None,
) -> None:
    dedup_key = (code, title.lower())
    if dedup_key in seen:
        return
    seen.add(dedup_key)
    cleaned_mods: list[str] = []
    for mod_id in suggested_mods or []:
        mid = mod_id.strip()
        if mid and mid.lower() not in _VIRTUAL_DEP_IDS and mid not in cleaned_mods:
            cleaned_mods.append(mid)
    findings.append(
        {
            "severity": severity,
            "code": code,
            "title": title,
            "detail": detail,
            "fix": fix,
            "source": source,
            "evidence": evidence.strip()[:260],
            "suggested_mods": cleaned_mods,
        }
    )


def parse_log_findings(text: str, source: str = "latest.log") -> tuple[list[dict[str, Any]], dict[str, str | None]]:
    """
    Parse Minecraft log / crash report text into plain-English diagnostic findings.
    Returns `(findings, detected_env)`.
    """
    findings: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    env = _detect_env_from_log(text)

    # 1. Fabric / Quilt missing required dependency
    fabric_missing_re = re.compile(
        r"Mod\s+'([^']+)'\s+\(([^)]+)\)\s+requires\s+(?:version\s+([^\s]+(?:\s+or\s+later)?)|any\s+version(?:\s+between\s+[^\n]+?)?)\s+of\s+(?:mod\s+)?(?:'([^']+)'\s+\(([^)]+)\)|([^\s,]+)),\s+which\s+is\s+missing",
        re.IGNORECASE,
    )
    for m in fabric_missing_re.finditer(text):
        mod_name, mod_id, req_ver, dep_name, dep_id, bare_dep = m.groups()
        target_dep_id = (dep_id or bare_dep or "").strip().strip("'\"")
        target_dep_name = (dep_name or target_dep_id).strip()
        ver_note = f" ({req_ver.strip()})" if req_ver else ""
        if target_dep_id.lower() in ("fabricloader", "fabric-loader", "quilt_loader", "quilt-loader"):
            fix = f"Update {target_dep_name} in your launcher to a newer version."
        elif target_dep_id.lower() == "java":
            fix = f"Install/select the required Java version{ver_note} in your launcher."
        else:
            fix = f"Install '{target_dep_name}' ({target_dep_id}) for this Minecraft version/loader."
        _add_unique_finding(
            findings,
            seen,
            severity="error",
            code="missing_dep",
            title=f"Missing dependency: {target_dep_name}",
            detail=f"'{mod_name}' ({mod_id}) requires '{target_dep_name}' ({target_dep_id}){ver_note}, which is not installed.",
            fix=fix,
            source=source,
            evidence=m.group(0),
            suggested_mods=[target_dep_id],
        )

    # 2. Fabric / Quilt wrong version present
    fabric_wrong_re = re.compile(
        r"Mod\s+'([^']+)'\s+\(([^)]+)\)\s+requires\s+([^\n]+?)\s+of\s+(?:'([^']+)'\s+\(([^)]+)\)|([^\s,]+)),\s+but\s+only\s+the\s+wrong\s+version\s+is\s+present:\s*([^\r\n!]+)",
        re.IGNORECASE,
    )
    for m in fabric_wrong_re.finditer(text):
        mod_name, mod_id, req_desc, dep_name, dep_id, bare_dep, present = m.groups()
        target_dep_id = (dep_id or bare_dep or "").strip().strip("'\"")
        target_dep_name = (dep_name or target_dep_id).strip()
        if target_dep_id.lower() == "minecraft":
            code = "wrong_mc_version"
            title = f"Wrong Minecraft version for {mod_name}"
            fix = f"Install a build of '{mod_name}' made for Minecraft {present.strip()} (or switch instance MC version)."
        elif target_dep_id.lower() == "java":
            code = "wrong_java"
            title = f"Wrong Java version for {mod_name}"
            fix = f"Change your launcher's Java runtime to match {req_desc.strip()}."
        elif target_dep_id.lower() in ("fabricloader", "fabric-loader", "quilt_loader", "quilt-loader"):
            code = "wrong_loader_version"
            title = f"Outdated loader for {mod_name}"
            fix = f"Update {target_dep_name} to satisfy {req_desc.strip()}."
        else:
            code = "incompatible_dep_version"
            title = f"Version mismatch: {mod_name} vs {target_dep_name}"
            fix = f"Update or downgrade '{target_dep_name}' (currently {present.strip()}) to match {req_desc.strip()}."
        _add_unique_finding(
            findings,
            seen,
            severity="error",
            code=code,
            title=title,
            detail=f"'{mod_name}' ({mod_id}) requires {req_desc.strip()} of '{target_dep_name}', found {present.strip()}.",
            fix=fix,
            source=source,
            evidence=m.group(0),
            suggested_mods=[target_dep_id] if code == "incompatible_dep_version" else [],
        )

    # 3. Fabric / Quilt explicit incompatibility / breaks clause
    fabric_incompat_re = re.compile(
        r"Mod\s+'([^']+)'\s+\(([^)]+)\)\s+is\s+incompatible\s+with\s+([^\r\n]+)",
        re.IGNORECASE,
    )
    for m in fabric_incompat_re.finditer(text):
        mod_name, mod_id, other = m.groups()
        _add_unique_finding(
            findings,
            seen,
            severity="error",
            code="mod_conflict",
            title=f"Mod conflict: {mod_name}",
            detail=f"'{mod_name}' ({mod_id}) declares incompatibility with {other.strip()}.",
            fix=f"Disable or remove one of the conflicting mods (or check for a compatibility update).",
            source=source,
            evidence=m.group(0),
        )

    # 4. Forge / NeoForge missing or unsupported mandatory dependencies
    forge_missing_re = re.compile(
        r"Mod\s+([A-Za-z0-9_.-]+)\s+requires\s+([A-Za-z0-9_.-]+)\s+([^\r\n]+?)(?:;\s*currently,\s*([A-Za-z0-9_.-]+)\s+is\s+([^\r\n]+))?(?:\r?\n|$)",
        re.IGNORECASE,
    )
    for m in forge_missing_re.finditer(text):
        mod_id, dep_id, req_ver, _cur_dep, cur_state = m.groups()
        if dep_id.lower() == "java":
            _add_unique_finding(
                findings,
                seen,
                severity="error",
                code="wrong_java",
                title=f"Wrong Java version for {mod_id}",
                detail=f"Mod '{mod_id}' requires Java {req_ver.strip()}",
                fix="Switch your launcher's Java executable to the required Java version.",
                source=source,
                evidence=m.group(0),
            )
            continue
        is_missing = not cur_state or "not installed" in cur_state.lower()
        code = "missing_dep" if is_missing else "incompatible_dep_version"
        title = (
            f"Missing dependency: {dep_id}"
            if is_missing
            else f"Incompatible dependency: {dep_id} (for {mod_id})"
        )
        detail = f"Mod '{mod_id}' requires '{dep_id}' {req_ver.strip()}."
        if cur_state:
            detail += f" Currently: {cur_state.strip()}."
        _add_unique_finding(
            findings,
            seen,
            severity="error",
            code=code,
            title=title,
            detail=detail,
            fix=f"Install or update '{dep_id}' to a version matching {req_ver.strip()}.",
            source=source,
            evidence=m.group(0),
            suggested_mods=[dep_id] if dep_id.lower() not in _VIRTUAL_DEP_IDS else [],
        )

    # 5. Duplicate mod IDs
    dup_re = re.compile(
        r"(?:Duplicate mods? found|Found duplicate mod[s]?)(?:[^\r\n]*?Mod ID:\s*['\"]?([A-Za-z0-9_.-]+)['\"]?|:\s*['\"]?([A-Za-z0-9_.-]+)['\"]?)?",
        re.IGNORECASE,
    )
    for m in dup_re.finditer(text):
        dup_id = (m.group(1) or m.group(2) or "").strip()
        label = f": {dup_id}" if dup_id else ""
        _add_unique_finding(
            findings,
            seen,
            severity="error",
            code="duplicate_mod",
            title=f"Duplicate mod ID detected{label}",
            detail="Two or more JAR files in `mods/` declare the same mod ID.",
            fix="Run `mcm doctor` to locate the duplicate JARs and remove the older copy.",
            source=source,
            evidence=m.group(0),
        )

    # 6. Wrong Java runtime (UnsupportedClassVersionError)
    java_err_re = re.compile(
        r"UnsupportedClassVersionError:[^\r\n]*?class file version\s+(\d+)(?:\.\d+)?",
        re.IGNORECASE,
    )
    for m in java_err_re.finditer(text):
        req_major = int(m.group(1))
        needed_java = _java_name_for_major(req_major)
        cur_note = f" (current: {env['java_version']})" if env.get("java_version") else ""
        _add_unique_finding(
            findings,
            seen,
            severity="error",
            code="wrong_java",
            title=f"Java version too old — requires {needed_java}",
            detail=f"A mod was compiled for {needed_java} (class version {req_major}){cur_note}.",
            fix=f"Install {needed_java} (or newer) and configure your Minecraft launcher to use it.",
            source=source,
            evidence=m.group(0),
        )

    # 7. Mixin injection / apply errors
    mixin_re = re.compile(
        r"(MixinApplyError|InvalidInjectionException|MixinTransformerError)[^\r\n]*",
    )
    for m in mixin_re.finditer(text):
        line = m.group(0)
        mod_hint = ""
        m_mod = re.search(r"from mod\s+([A-Za-z0-9_.-]+)|([A-Za-z0-9_.-]+\.mixins\.json)", line, re.IGNORECASE)
        if m_mod:
            mod_hint = m_mod.group(1) or m_mod.group(2) or ""
        title = f"Mixin conflict ({mod_hint})" if mod_hint else "Mixin injection failure"
        _add_unique_finding(
            findings,
            seen,
            severity="error",
            code="mixin_error",
            title=title,
            detail=(
                "A mod failed to patch Minecraft code at startup. This usually means a mod is "
                "built for a different Minecraft/loader patch version or conflicts with another mod."
            ),
            fix=(
                f"Check '{mod_hint}' and its related performance/library mods for updates or disable them to isolate."
                if mod_hint
                else "Update mods recently changed or check which mod owns the failing mixin in the stack trace."
            ),
            source=source,
            evidence=line,
        )

    # 8. Binary linkage / outdated API errors
    linkage_re = re.compile(
        r"(java\.lang\.(?:NoClassDefFoundError|NoSuchMethodError|NoSuchFieldError|IncompatibleClassChangeError)):\s*([^\r\n]+)"
    )
    for m in linkage_re.finditer(text):
        exc_type, target = m.groups()
        short_exc = exc_type.rsplit(".", 1)[-1]
        _add_unique_finding(
            findings,
            seen,
            severity="error",
            code="api_mismatch",
            title=f"API/Library mismatch ({short_exc})",
            detail=f"Missing or incompatible class/method referenced at runtime: {target.strip()[:120]}",
            fix="An addon or library mod is likely outdated for your current setup. Update related mods/APIs together.",
            source=source,
            evidence=m.group(0),
        )

    # 9. Out of Memory errors
    oom_re = re.compile(r"java\.lang\.OutOfMemoryError(?::\s*([^\r\n]+))?")
    for m in oom_re.finditer(text):
        reason = (m.group(1) or "heap exhausted").strip()
        _add_unique_finding(
            findings,
            seen,
            severity="error",
            code="out_of_memory",
            title=f"Out of memory ({reason})",
            detail="Minecraft ran out of allocated JVM memory while loading or running.",
            fix="Increase allocated RAM in your launcher (e.g. `-Xmx6G` for large modpacks, or check for leaking mods).",
            source=source,
            evidence=m.group(0),
        )

    # 10. GPU / OpenGL / native driver crash
    if re.search(r"GLFW error|Pixel format not accelerated|WGL:\s*The driver does not appear to support OpenGL", text, re.IGNORECASE):
        _add_unique_finding(
            findings,
            seen,
            severity="error",
            code="gpu_driver",
            title="Graphics / OpenGL initialization failure",
            detail="Minecraft could not create an OpenGL rendering context with your current GPU driver.",
            fix="Update GPU drivers, ensure Minecraft uses your dedicated GPU, and disable shader mods to test.",
            source=source,
        )
    if re.search(r"EXCEPTION_ACCESS_VIOLATION.*(?:nvoglv|atio6axx|ig\d+icd|amdvlk)", text, re.IGNORECASE):
        _add_unique_finding(
            findings,
            seen,
            severity="error",
            code="gpu_native_crash",
            title="Native GPU driver crash",
            detail="The JVM crashed inside your graphics driver DLL (common with unstable drivers or shader packs).",
            fix="Update or roll back your GPU driver and test with shaders disabled.",
            source=source,
        )

    # 11. Corrupt JAR / ZIP referenced in logs
    if re.search(r"ZipException:\s*(?:error in opening zip file|zip END header not found|invalid END header)|InvalidJarException", text, re.IGNORECASE):
        _add_unique_finding(
            findings,
            seen,
            severity="error",
            code="corrupt_archive",
            title="Corrupt or truncated JAR/ZIP detected",
            detail="Minecraft failed to read a mod or pack archive (incomplete download or corrupted file).",
            fix="Run `mcm doctor` to pinpoint the bad archive, delete it, and re-download cleanly.",
            source=source,
        )

    # 12. Missing language provider (Forge / NeoForge)
    lp_re = re.compile(r"needs language provider\s+([^\r\n]+)", re.IGNORECASE)
    for m in lp_re.finditer(text):
        prov = m.group(1).strip()
        _add_unique_finding(
            findings,
            seen,
            severity="error",
            code="missing_language_provider",
            title=f"Missing language provider: {prov}",
            detail=f"A mod requires the '{prov}' language provider (e.g. Kotlin for Forge or a newer loader).",
            fix=f"Install the matching language provider mod or update your loader to satisfy '{prov}'.",
            source=source,
            evidence=m.group(0),
            suggested_mods=["kotlin-for-forge"] if "kotlin" in prov.lower() else [],
        )

    return findings, env


def analyze_logs(
    minecraft_dir: Path,
    explicit_file: Path | None = None,
) -> dict[str, Any]:
    """Scan `latest.log`, newest `crash-reports/crash-*.txt`, and `hs_err_pid*.log`."""
    targets = discover_log_files(minecraft_dir, explicit_file=explicit_file)
    all_findings: list[dict[str, Any]] = []
    seen_global: set[tuple[str, str]] = set()
    env: dict[str, str | None] = {
        "mc_version": None,
        "loader": None,
        "loader_version": None,
        "java_version": None,
    }
    sources_scanned: list[str] = []

    for label, path in targets:
        text = _read_log_tail(path)
        if not text:
            continue
        sources_scanned.append(label)
        found, file_env = parse_log_findings(text, source=label)
        for k, v in file_env.items():
            if v and not env.get(k):
                env[k] = v
        for item in found:
            _add_unique_finding(
                all_findings,
                seen_global,
                severity=item["severity"],
                code=item["code"],
                title=item["title"],
                detail=item["detail"],
                fix=item["fix"],
                source=item["source"],
                evidence=item.get("evidence", ""),
                suggested_mods=item.get("suggested_mods", []),
            )

    suggested: list[str] = []
    for f in all_findings:
        for dep in f.get("suggested_mods", []):
            if dep not in suggested:
                suggested.append(dep)

    return {
        "minecraft_dir": str(minecraft_dir),
        "sources": sources_scanned,
        "environment": env,
        "findings": all_findings,
        "suggested_mods": suggested,
        "error_count": sum(1 for f in all_findings if f["severity"] == "error"),
        "warning_count": sum(1 for f in all_findings if f["severity"] == "warning"),
    }


def print_log_report(report: dict[str, Any]) -> None:
    """Render a colored, plain-English crash/log diagnosis report."""
    print("\n" + ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    ui.print_breadcrumb("Main", "Doctor", "Crash & Log Analyzer")
    print(ui.c("  CRASH & LOG ANALYZER", config.Color.CYAN, config.Color.BOLD))
    print(ui.c(ui.rule(heavy=True), config.Color.CYAN, config.Color.BOLD))
    sources = report.get("sources") or []
    if not sources:
        print(ui.c("  No logs found (checked logs/latest.log, crash-reports/, hs_err_pid*.log).", config.Color.GRAY))
        return

    print(ui.c(f"  Inspected: {', '.join(sources)}", config.Color.GRAY))
    env = report.get("environment") or {}
    env_parts = []
    if env.get("mc_version"):
        env_parts.append(f"MC {env['mc_version']}")
    if env.get("loader"):
        lv = f" {env['loader_version']}" if env.get("loader_version") else ""
        env_parts.append(f"{env['loader'].capitalize()}{lv}")
    if env.get("java_version"):
        env_parts.append(f"Java {env['java_version']}")
    if env_parts:
        print(ui.c(f"  Detected : {' • '.join(env_parts)}", config.Color.GRAY))
    print()

    findings = report.get("findings") or []
    if not findings:
        print(ui.c(f"  {ui.g('✓', '+')} No known crash signatures detected in your latest logs.", config.Color.GREEN, config.Color.BOLD))
        return

    for idx, f in enumerate(findings, 1):
        sev = f["severity"]
        tag_color = config.Color.RED if sev == "error" else config.Color.YELLOW
        dot = ui.g("✖", "x") if sev == "error" else ui.g("▲", "!")
        print(ui.c(f"  [{idx}] {dot} {f['title']}", tag_color, config.Color.BOLD) + ui.c(f"  ({f['source']})", config.Color.GRAY))
        print(f"      Why: {f['detail']}")
        print(ui.c(f"      Fix: {f['fix']}", config.Color.CYAN))
        if f.get("evidence"):
            print(ui.c(f"      Log: {ui.truncate(f['evidence'], max(40, ui.term_width() - 14))}", config.Color.GRAY))
        print()

    suggested = report.get("suggested_mods") or []
    if suggested:
        print(ui.c(f"  Suggested mod IDs to check/install: {', '.join(suggested)}", config.Color.YELLOW, config.Color.BOLD))


def logs_menu(
    settings: config.AppSettings,
    states: dict[str, dict[str, Any]],
    ensure_loaded_fn: Any = None,
) -> None:
    """Interactive Crash & Log Analyzer screen with optional missing-dep install shortcut."""
    from . import installer

    report = analyze_logs(settings.minecraft_dir)
    print_log_report(report)
    suggested = report.get("suggested_mods") or []
    if not suggested:
        input(ui.c("\n  Press Enter to return... ", config.Color.GRAY))
        return

    print()
    print(ui.c("  [i] Search & install a suggested missing mod   [b] Back", config.Color.BOLD))
    choice = input(ui.c("  Choice: ", config.Color.CYAN)).strip().lower()
    if choice != "i":
        return

    if len(suggested) == 1:
        query = suggested[0]
    else:
        for idx, dep_id in enumerate(suggested, 1):
            print(f"    [{idx}] {dep_id}")
        raw = input(ui.c("  Pick # (or Enter to cancel): ", config.Color.CYAN)).strip()
        num = ui.parse_positive_int(raw)
        if num is None or num > len(suggested):
            return
        query = suggested[num - 1]

    mods_cfg = next((c for c in settings.content_types if c.key == "mods"), None)
    if mods_cfg is None:
        return
    mods_state = states.get("mods")
    if mods_state is None:
        mods_state = {"items": [], "loaded": False, "checked": False, "mr_checked": False, "cf_checked": False, "mr_error": None, "cf_error": None}
    if ensure_loaded_fn is not None:
        ensure_loaded_fn(mods_cfg, mods_state)
    results, mr_count, cf_count = installer.run_catalog_search(
        query, mods_cfg, ignore_version=False, page=0
    )
    if not results:
        print(ui.c(f"\n  No catalog matches found for '{query}' (MR:{mr_count} CF:{cf_count}).", config.Color.YELLOW))
        input(ui.c("  Press Enter to return... ", config.Color.GRAY))
        return

    print()
    for idx, res in enumerate(results[:8], 1):
        plat = "MR" if res["platform"] == "modrinth" else "CF"
        desc = res.get("description") or res.get("author") or ""
        print(f"    [{idx}] [{plat}] {res['name']} — {ui.truncate(str(desc), 48)}")
    pick = input(ui.c("\n  Install # (or Enter to cancel): ", config.Color.CYAN)).strip()
    pnum = ui.parse_positive_int(pick)
    if pnum is None or pnum > min(8, len(results)):
        return
    installer.install_search_result(
        results[pnum - 1],
        mods_state["items"],
        mods_cfg,
        cat_state=mods_state,
        cfg_data=settings.config_data,
    )
    mods_state["checked"] = False
