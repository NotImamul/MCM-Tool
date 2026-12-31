# MCM — Minecraft Content Manager

![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-Standard%20Library%20Only-success)
![Platforms](https://img.shields.io/badge/Platforms-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)
![Sources](https://img.shields.io/badge/Sources-Modrinth%20%2B%20CurseForge-1BD96A)
![npm](https://img.shields.io/npm/v/mc-content-manager?color=CB3837&logo=npm&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)

> **AI Disclosure:** Developed with the assistance of Gemini 4 Neon (XHigh).
>
> **Developer's Note:** MCM aims to be fully standalone, distributed as a single executable (`.exe`, `.deb`, etc.), with no separate Python or Node.js installation required.
>
> **Warning:** MCM is still under active development. Recommended only for users familiar with software and troubleshooting.

A **zero-dependency Python 3.10+ command-line manager** for updating, searching, installing, and safely deleting your Minecraft content directly from **Modrinth** and **CurseForge**:

- **Mods** (`.jar`) — Fabric, NeoForge, Forge, and Quilt, with automatic recursive dependency resolution
- **Resource Packs** (`.zip` / folder) — with per-platform version fallback search & `pack_format` range info
- **Data Packs** (`.zip` / folder) — discovers worlds under `saves/<World>/datapacks` plus global pack folders
- **Shader Packs** (`.zip` / folder) — Iris, OptiFine, Canvas, and Vanilla shaders, with version fallback search

---

## Features

- **Zero External Dependencies** — Runs on the Python standard library alone (`pip install` not needed), cleanly split into `mcm_core/` behind the single `mcm.py` launcher.
- **Fast Thread-Local HTTP Keep-Alive** — Reuses TLS connections across parallel API worker threads for faster update and migration checks (with automatic proxy fallback and stale-socket recovery).
- **Dual-Platform Support** — Checks, searches, and downloads from **Modrinth** (no API key required) and **CurseForge** (optional free API key) in parallel with chunked batch requests, paginated relevance-ranked search, changelogs/details (`i #`), and version picking/downgrades (`v #`).
- **Exact File Matching** — Identifies installed files using streaming **SHA-512** hashes on Modrinth and **MurmurHash2** fingerprints (seed `1`, whitespace-stripped) on CurseForge, with size/hash disambiguation for fingerprint collisions.
- **Full Mod Metadata Support** — Reads `fabric.mod.json`, `quilt.mod.json`, `META-INF/neoforge.mods.toml`, `META-INF/mods.toml` (including multi-mod JARs and `${file.jarVersion}` from `MANIFEST.MF`), and `pack.mcmeta` (`pack_format`, `supported_formats`, `min_format`/`max_format`).
- **Automatic Dependency Resolution & Tree View** — Walks required dependencies breadth-first (including transitive chains through installed and planned mods), honors pinned versions, detects version conflicts, never trusts display-name-only matches, and renders a dependency tree before installing.
- **Transactional Downloads & Selective Updates** — Downloads into unique `.part` files with a live progress bar, checks `Content-Length`, hashes, and ZIP/JAR integrity, supports choosing/skipping updates (`1,3,5`, `2-4`, `-2`) and dry-run preview (`d`), aborts batches cleanly if any download fails, refuses to overwrite unrelated files, and rolls back automatically on swap failure or Ctrl+C.
- **Backups & Transactional Restore (`[b]`)** — Writes `mcm_manifest.json` inside `.minecraft/MCM_BACKUPS/<snapshot>/` recording replaced, added, and deleted files. List snapshot sizes/dates, restore full batches or individual files (with automatic `pre_restore_*` safety backups and rollback), and prune old snapshots.
- **Health Check / Doctor (`[d]`)** — Diagnoses corrupt ZIP/JARs, duplicate mod IDs, Fabric/Forge/NeoForge loader mismatches, missing cached required dependencies, disabled counts, and leftover `.part` temp files (with cleanup).
- **Crash & Log Analyzer (`[l]` / `logs` / `doctor --logs`)** — Reads `logs/latest.log`, newest `crash-reports/crash-*.txt`, and `hs_err_pid*.log`, translating missing dependencies (with an interactive install shortcut), duplicate mod IDs, wrong Java/MC/loader versions, mixin errors, API mismatches, OOMs, and GPU driver crashes into plain English.
- **MC Version Migration Checker (`[u]` / `migrate <mc>`)** — Checks your instance against a target Minecraft version & loader, clearly separating **Ready**, **Pre-release only (beta/alpha)**, **Blocking**, **Unknown**, and **API errors**.
- **Instance / Profile Manager & Diff (`[i]` / `instances` / `diff`)** — Create new MCM-managed instances, clone existing setups (with optional worlds/backups), rename profiles/folders, remove bookmarks or permanently delete folders (with `DELETE` confirmation and protected-path guards), auto-detect Vanilla/Prism/MultiMC/Modrinth App/CurseForge instances, and compare any two instances side-by-side (`[v] Diff`).
- **Modpacks, Lockfiles & Server Export (`[m]`)** — Export/import Modrinth `.mrpack` v1 archives transactionally, snapshot/verify/restore reproducible `mcm.lock.json` lockfiles with SHA-512 verification, and export server packs (`export --server`) that exclude client-only mods using Modrinth side metadata.
- **Persistent Settings, Pins & Ignores (`mcm_config.json`)** — Remembers instance path, MC version, loader, release channel, selected world datapacks folder, pinned versions, and ignored items *(without saving plaintext API keys)*. Shows a one-line quick-switcher on each launch (`Enter` to continue, `v`/`l`/`c`/`i` to switch version/loader/channel/instance), and includes `[s] Settings` on the Main Menu.
- **Enable / Disable Toggle (`[t]`)** — Toggles `.jar`, `.zip`, and folder packs using `.disabled` suffixes and keeps `options.txt` `resourcePacks` synced for resource packs.
- **Direct CLI Commands & CI** — Use `mcm.py` interactively or pass subcommands (`scan`, `update`, `search`, `doctor`, `logs`, `migrate`, `diff`, `lock`, `backup`, `export`, `import`, `instances`) with `--json` and `--dry-run` flags. Verified automatically via GitHub Actions CI across Python 3.10–3.14 + Node.js.
- **Polish & Cross-Platform Safety** — Compact ASCII banner + status strip, threaded API spinners, ANSI-aware boxed status tables, breadcrumbs (`Main › Mods › Search`), consistent `b`/`q`/`r` keys, `NO_COLOR`/non-TTY detection, and ASCII fallback when Unicode isn't supported.

---

## Requirements

- **Python 3.10 or newer**
- Internet connection (for Modrinth and CurseForge API requests and downloads)
- *(Optional)* A free **CurseForge API key** from [console.curseforge.com](https://console.curseforge.com/) — Modrinth works out of the box without any key
- *(Optional)* **Node.js 18+** if you want to install/run via `npm` or `npx`

---

## Quick Start

### Option A: Clone & Run (Direct Python)

1. **Clone or download** this repository:
   ```bash
   git clone https://github.com/NotImamul/MCM-Tool.git
   cd MCM-Tool
   ```

2. **Run the script:**
   ```bash
   python mcm.py
   ```
   *(On some macOS/Linux setups, use `python3 mcm.py`.)*

### Option B: Install or Run via npm / npx *(requires Node.js 18+ & Python 3.10+)*

Install globally from [npm](https://www.npmjs.com/package/mc-content-manager):

```bash
npm install -g mc-content-manager

# Then run from anywhere
mcm
```

Or run without installing globally:

```bash
npx mc-content-manager
```

*(Note: the npm wrapper launches `mcm.py` and its bundled `mcm_core/` modules with your installed Python 3.10+ — no JavaScript dependencies are downloaded.)*

### First-Time Setup

Follow the first-time setup prompt (unless pre-configured inside `mcm_core/config.py`):
   - Enter your target Minecraft version (e.g., `1.21.4`, `1.20.1`).
   - Select your mod loader (`Fabric`, `NeoForge`, `Forge`, or `Quilt`).
   - If your `.minecraft` folder isn't found in a standard location, paste its path when prompted.

> **Tip:** Close Minecraft before updating or deleting files so the game doesn't hold file locks.

---

## Enabling CurseForge (Optional)

Modrinth works automatically with no setup. To also check, search, and download from CurseForge:

1. Create a free API key at [https://console.curseforge.com/](https://console.curseforge.com/).
2. Set the `CURSEFORGE_API_KEY` environment variable *(recommended over pasting it into `mcm.py`, especially if you fork or commit changes)*:

   **Windows (PowerShell)** — use single quotes because CurseForge keys contain `$`:
   ```powershell
   $env:CURSEFORGE_API_KEY='your_api_key_here'
   python mcm.py
   ```

   **Windows (Command Prompt)**:
   ```cmd
   set CURSEFORGE_API_KEY=your_api_key_here
   python mcm.py
   ```

   **macOS / Linux (Bash / Zsh)**:
   ```bash
   export CURSEFORGE_API_KEY='your_api_key_here'
   python3 mcm.py
   ```

> **Security Warning:** Never commit your personal CurseForge API key to GitHub or any public repository.

---

## Configuration (Optional)

To skip startup prompts or point MCM at a custom launcher instance / specific world's datapacks folder, edit [`mcm_core/config.py`](mcm_core/config.py):

| Setting | Default | Description |
| :--- | :--- | :--- |
| `TARGET_MC_VERSION` | `None` | Target Minecraft version string (e.g., `"1.21.4"`). `None` prompts on launch. |
| `MODRINTH_LOADER` | `None` | Mod loader: `"fabric"`, `"neoforge"`, `"forge"`, or `"quilt"`. `None` prompts on launch (or press Enter to skip for packs/shaders only). |
| `CURSEFORGE_LOADER_ID` | `None` | CurseForge loader ID (`1` Forge, `4` Fabric, `5` Quilt, `6` NeoForge). Auto-matched from `MODRINTH_LOADER`; conflicting pairs are rejected. |
| `RELEASE_CHANNEL` | `"release"` | Preferred update channel: `"release"`, `"beta"`, `"alpha"`, or `"latest"` (newest build regardless of type). |
| `CURSEFORGE_API_KEY` | `os.environ.get("CURSEFORGE_API_KEY", "").strip()` | Reads from the environment variable by default. |
| `CUSTOM_MINECRAFT_DIR` | `None` | Override the auto-detected `.minecraft` path (useful for custom launcher instances). |
| `CUSTOM_DATAPACKS_DIR` | `None` | Override the datapacks folder (e.g., `r"C:\...\saves\MyWorld\datapacks"`). |
| `BACKUP_FOLDER_NAME` | `"MCM_BACKUPS"` | Backup folder created inside your Minecraft directory. |
| `SCAN_WORKERS` | `4` | Parallel threads for local scanning and hashing. |
| `NET_WORKERS` | `8` | Parallel threads for API metadata and file lookups. |
| `DOWNLOAD_WORKERS` | `6` | Parallel threads for downloading files. |

---

## Usage Overview

### Main Menu

```text
════════════════════════════════════════════════════════════════════
  __  __  ____ __  __
 |  \/  |/ ___|  \/  |
 | |\/| | |   | |\/| |
 | |  | | |___| |  | |
 |_|  |_|\____|_|  |_|  Minecraft Content Manager
  .minecraft • MC 1.21.4 • Fabric • 24 mods • CF: ON • release
════════════════════════════════════════════════════════════════════
  [1] Mods            (24 local)  mods\
  [2] Resource Packs  ( 8 local)  resourcepacks\
  [3] Data Packs      ( 3 local)  datapacks\
  [4] Shader Packs    ( 5 local)  shaderpacks\

  [b] Backups & Restore   [d] Doctor   [l] Logs   [u] Migrate
  [i] Instances   [m] Modpacks / Lock / Server   [s] Settings   [q] Quit
```

### Category Workspace Menu

Each category opens its own workspace:

```text
────────────────────────────────────────────────────────────────────
  Main › Mods
  MODS MANAGER  (MC 1.21.4 • mods\ • release)
────────────────────────────────────────────────────────────────────
  [1] Check for Updates                  (Modrinth + CurseForge)
  [2] Update with Modrinth               (checks updates first)
  [3] Update with CurseForge             (checks updates first)
  [4] Search Local Mods                  (24 installed)
  [5] Download New Mods                  (Mods only • 1.21.4)
  [6] Delete Local Mods                  (24 installed)
  [t] Enable / Disable   [p] Pin / Ignore   [r] Refresh
  [b] Back to Main Menu   [q] Quit
```

| Option | What It Does |
| :--- | :--- |
| **[1] / [r] Check for Updates** | Hashes local files, queries Modrinth & CurseForge in parallel (with a live spinner), and prints the color-coded readiness report. |
| **[2] Update with Modrinth** | Preview updates & dependencies, pick all (`y`), subset (`1,3` / `2-4`), exclusions (`-2`), or dry-run (`d`), then apply atomically with progress bar, manifest, and rollback. |
| **[3] Update with CurseForge** | Same flow using CurseForge (requires API key). |
| **[4] Search Local** | Filter installed items by name, ID, filename, version, or pack format; type `all` for a boxed status table with quick version picking/downgrading. |
| **[5] Download New** | Paginated (`n`/`p`) search across Modrinth & CurseForge with details/changelogs (`i #`), version picker (`v #`), and dependency tree preview. |
| **[6] Delete Local** | Filter and delete items with Safe Delete (`b`, recorded in `mcm_manifest.json`) or Permanent Delete (`p`). |
| **[t] Enable / Disable** | Toggle `.jar`/`.zip`/folder packs via `.disabled` suffixes (syncs `options.txt` for resource packs). |
| **[p] Pin / Ignore** | Pin/hold current versions or ignore items during updates (saved in `mcm_config.json`). |
| **[w] Switch World** | *(Data Packs only)* Switch between discovered worlds under `saves/<World>/datapacks` and global pack folders. |
| **[b] / [q]** | Go back to the Main Menu or quit cleanly. |

### Direct CLI Commands

Run MCM non-interactively for scripts or quick checks:

```bash
python mcm.py scan --category mods --json
python mcm.py update --category mods --platform modrinth --dry-run
python mcm.py update --category mods --platform modrinth --all
python mcm.py search sodium --category mods
python mcm.py doctor --logs --json
python mcm.py logs --json
python mcm.py migrate 1.21.8 --json
python mcm.py diff "Survival 1.21.4" "Testing Copy"
python mcm.py lock export
python mcm.py lock check --json
python mcm.py lock apply --dry-run
python mcm.py backup list
python mcm.py backup restore <snapshot_name>
python mcm.py backup prune --keep 5
python mcm.py export mypack.mrpack --include-local
python mcm.py export server-pack.zip --server
python mcm.py import mypack.mrpack --dry-run
python mcm.py instances --json
python mcm.py instances create "Survival 1.21.4" --mc 1.21.4 --loader fabric
python mcm.py instances clone "Survival 1.21.4" "Testing Copy" --include-saves
python mcm.py instances rename "Testing Copy" "Lab Pack" --rename-folder
python mcm.py instances add "C:\path\to\instance" --name "Custom"
python mcm.py instances delete "Lab Pack"                  # bookmark only (safe)
python mcm.py instances delete "Lab Pack" --delete-files --yes
```

---

## Folder Detection & Backups

### Auto-Detected Minecraft Directories
- **Windows:** `%APPDATA%\.minecraft`, `~/AppData/Roaming/.minecraft`, `~/.minecraft`
- **macOS:** `~/Library/Application Support/minecraft`, `~/.minecraft`
- **Linux:** `~/.minecraft`, `~/.var/app/com.mojang.Minecraft/.minecraft` (Flatpak)

### Category Subfolders
- **Mods:** `<minecraft_dir>/mods`
- **Resource Packs:** `<minecraft_dir>/resourcepacks`
- **Data Packs:** Uses `CUSTOM_DATAPACKS_DIR` if set; otherwise discovers `global_packs`, `all_datapacks`, `datapacks`, and all Minecraft worlds under `saves/<WorldName>/datapacks` (switch anytime with `[w]` inside the Data Packs menu).
- **Shader Packs:** `<minecraft_dir>/shaderpacks`

### Backup Layout
Inside `<minecraft_dir>/MCM_BACKUPS/`, MCM creates timestamped folders with a `mcm_manifest.json` file tracking replaced, added, and deleted entries so snapshots can be cleanly restored or pruned from `[b] Backups & Restore`:
- `<category>_modrinth_<YYYY-MM-DD_HH-MM-SS-us>/` — Modrinth updates (replaced + added files)
- `<category>_curseforge_<YYYY-MM-DD_HH-MM-SS-us>/` — CurseForge updates (replaced + added files)
- `<category>_install_overwrite_<YYYY-MM-DD_HH-MM-SS-us>/` — installs (replaced + added files)
- `<category>_deleted_<YYYY-MM-DD_HH-MM-SS-us>/` — files removed via Safe Delete
- `mrpack_import_<YYYY-MM-DD_HH-MM-SS-us>/` — files replaced/added during `.mrpack` imports
- `pre_restore_<YYYY-MM-DD_HH-MM-SS-us>/` — automatic safety copy created before restoring any snapshot

---

## Notes & Limitations

- Mods must be top-level `.jar` files; resource packs, data packs, and shader packs support both `.zip` archives and unzipped pack folders (folder packs are local-only and cannot be hash-matched online).
- Some CurseForge authors disable third-party API downloads. MCM detects this and provides direct browser links instead.

---

## Running Tests

```bash
python -m unittest discover -p "test_*.py" -v
```

---

## Contributing

Contributions, bug reports, and feature ideas are welcome! Feel free to open an issue or submit a pull request.

When editing `mcm.py` or modules inside `mcm_core/`, please keep the project **zero-dependency** (Python 3.10+ standard library only) so anyone can run it effortlessly without installing packages.

---

## License

This project is licensed under the [MIT License](LICENSE) — free to use, modify, and distribute.
