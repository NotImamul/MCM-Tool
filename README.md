# MCM — Minecraft Content Manager

![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-Standard%20Library%20Only-success)
![Platforms](https://img.shields.io/badge/Platforms-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)
![Sources](https://img.shields.io/badge/Sources-Modrinth%20%2B%20CurseForge-1BD96A)

> **Note:** Let me clear it up, This tool is made with the help of AI. Specifically Gemini 4 Neon xhigh. 

A **zero-dependency Python 3.10+ command-line manager** for updating, searching, installing, and safely deleting your Minecraft content directly from **Modrinth** and **CurseForge**:

- **Mods** (`.jar`) — Fabric, NeoForge, Forge, and Quilt, with automatic recursive dependency resolution
- **Resource Packs** (`.zip`) — with optional all-version fallback search
- **Data Packs** (`.zip`) — supports global datapack folders or a specific world's `datapacks` directory
- **Shader Packs** (`.zip`) — Iris, OptiFine, and Vanilla shaders, with optional all-version fallback search

---

## Features

- **Zero External Dependencies** — Runs on the Python standard library alone (`pip install` not needed).
- **Dual-Platform Support** — Checks, searches, and downloads from **Modrinth** (no API key required) and **CurseForge** (optional free API key) in parallel.
- **Exact File Matching** — Identifies installed files using **SHA-512** hashes on Modrinth and **MurmurHash2** fingerprints (seed `1`, whitespace-stripped) on CurseForge.
- **Automatic Dependency Resolution (Mods)** — Walks required dependencies breadth-first (including transitive dependencies), skips libraries already installed locally, and lets you install everything together or just the mod itself.
- **Checksum-Verified Parallel Downloads** — Streams downloads concurrently into temporary `.part` files, verifies SHA-512 (Modrinth) or SHA-1/MD5 (CurseForge), and swaps files in atomically.
- **Automatic Timestamped Backups** — Moves replaced files, install overwrites, and safe-deleted items into `.minecraft/MCM_BACKUPS/<category>_<action>_<timestamp>/` so nothing is lost accidentally.
- **Isolated Category Workspaces** — Dedicated menus for Mods, Resource Packs, Data Packs, and Shader Packs keep searches scoped to the right project type so pack and mod names never collide.
- **Readiness Report Dashboard** — Displays a color-coded progress bar and groups every item into:
  - **Green** — Updates available for your target Minecraft version
  - **Yellow** — Current file is already compatible, newer update available
  - **Cyan** — Already up to date
  - **Red** — No update released yet for your target version
  - **Gray** — Not found on Modrinth or CurseForge (local/custom/external files)
- **Cross-Platform Detection & Colors** — Auto-detects `.minecraft` on Windows, macOS, and Linux (including Flatpak) with native ANSI colors enabled automatically on Windows.
- **Smart Cross-Platform Tracking** — Keeps state synced in memory so chaining **Modrinth → CurseForge** updates avoids duplicates, and catalog search flags projects you already have installed across platforms.

---

## Requirements

- **Python 3.10 or newer**
- Internet connection (for Modrinth and CurseForge API requests and downloads)
- *(Optional)* A free **CurseForge API key** from [console.curseforge.com](https://console.curseforge.com/) — Modrinth works out of the box without any key

---

## Quick Start

1. **Clone or download** this repository:
   ```bash
   git clone https://github.com/YOUR_USERNAME/MCM-Tool.git
   cd MCM-Tool
   ```

2. **Run the script:**
   ```bash
   python mcm.py
   ```
   *(On some macOS/Linux setups, use `python3 mcm.py`.)*

3. **Follow the first-time setup prompt** (unless pre-configured inside `mcm.py`):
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

To skip startup prompts or point MCM at a custom launcher instance / specific world's datapacks folder, edit the `CONFIGURATION` section near the top of [`mcm.py`](mcm.py):

| Setting | Default | Description |
| :--- | :--- | :--- |
| `TARGET_MC_VERSION` | `None` | Target Minecraft version string (e.g., `"1.21.4"`). `None` prompts on launch. |
| `MODRINTH_LOADER` | `None` | Mod loader: `"fabric"`, `"neoforge"`, `"forge"`, or `"quilt"`. `None` prompts on launch. |
| `CURSEFORGE_LOADER_ID` | `None` | CurseForge loader ID (`1` Forge, `4` Fabric, `5` Quilt, `6` NeoForge). Auto-matched from `MODRINTH_LOADER` when left as `None`. |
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
  MINECRAFT 1.21.4 (FABRIC) CONTENT MANAGER
  Root: C:\Users\YourName\AppData\Roaming\.minecraft
  Backups: MCM_BACKUPS\
════════════════════════════════════════════════════════════════════
  [1] Mods            (24 local)  mods\
  [2] Resource Packs  ( 8 local)  resourcepacks\
  [3] Data Packs      ( 3 local)  datapacks\
  [4] Shader Packs    ( 5 local)  shaderpacks\
  [5] Exit

  Select a category (1-5):
```

### Category Workspace Menu

Each category opens its own workspace:

```text
────────────────────────────────────────────────────────────────────
  MODS MANAGER  (MC 1.21.4 • mods\)
────────────────────────────────────────────────────────────────────
  [1] Check for Updates                  (Modrinth + CurseForge)
  [2] Update with Modrinth               (checks updates first)
  [3] Update with CurseForge             (checks updates first)
  [4] Search Local Mods                  (24 installed)
  [5] Download New Mods                  (Mods only • 1.21.4)
  [6] Delete Local Mods                  (24 installed)
  [7] Back to Main Menu

  Select an option (1-7):
```

| Option | What It Does |
| :--- | :--- |
| **[1] Check for Updates** | Hashes local files, queries Modrinth & CurseForge in parallel, and prints the color-coded readiness report with release badges (`[RELEASE]`, `[BETA]`, `[ALPHA]`). |
| **[2] Update with Modrinth** | Downloads all available updates from Modrinth (runs an update check first if needed) and backs up old files. |
| **[3] Update with CurseForge** | Downloads all available updates from CurseForge (requires API key) and backs up old files. Flags projects where authors disabled third-party API downloads with a browser link. |
| **[4] Search Local** | Filter installed items by name, ID, filename, or version. Type `all` to list everything. |
| **[5] Download New** | Search Modrinth & CurseForge strictly within the active category. For mods, checks and offers to install missing required dependencies automatically. Resource packs and shaders offer an all-version fallback search if no exact version match is found. |
| **[6] Delete Local** | Filter installed files and select single items (`2`), lists (`1,3,5` or `1 3 5`), or ranges (`2-4`). Choose **Safe delete** (`b`, moves to `MCM_BACKUPS`), **Permanent delete** (`p`), or **Cancel** (`n`). |
| **[7] Back to Main Menu** | Return to the category hub. |

---

## Folder Detection & Backups

### Auto-Detected Minecraft Directories
- **Windows:** `%APPDATA%\.minecraft`, `~/AppData/Roaming/.minecraft`, `~/.minecraft`
- **macOS:** `~/Library/Application Support/minecraft`, `~/.minecraft`
- **Linux:** `~/.minecraft`, `~/.var/app/com.mojang.Minecraft/.minecraft` (Flatpak)

### Category Subfolders
- **Mods:** `<minecraft_dir>/mods`
- **Resource Packs:** `<minecraft_dir>/resourcepacks`
- **Data Packs:** First existing folder among `datapacks`, `all_datapacks`, or `global_packs` inside `<minecraft_dir>` (defaults to `datapacks`, or use `CUSTOM_DATAPACKS_DIR` for a specific world save)
- **Shader Packs:** `<minecraft_dir>/shaderpacks`

### Backup Layout
Inside `<minecraft_dir>/MCM_BACKUPS/`, MCM creates timestamped folders only when files are actually moved:
- `<category>_modrinth_<YYYY-MM-DD_HH-MM-SS>/` — old files replaced by Modrinth updates
- `<category>_curseforge_<YYYY-MM-DD_HH-MM-SS>/` — old files replaced by CurseForge updates
- `<category>_install_overwrite_<YYYY-MM-DD_HH-MM-SS>/` — existing files replaced during a new install
- `<category>_deleted_<YYYY-MM-DD_HH-MM-SS>/` — files removed via Safe Delete

---

## Notes & Limitations

- Only archive files in the top level of each category folder are scanned (`.jar` for mods, `.zip` for resource packs, data packs, and shader packs). Unzipped/folder-based packs are ignored.
- For local metadata, MCM reads `fabric.mod.json`, `quilt.mod.json`, and `pack.mcmeta`. Forge/NeoForge mods initially display their filename stem until matched via hash lookup during an update check.
- Data packs live in a single configured folder rather than automatically scanning every world in `saves/`. Set `CUSTOM_DATAPACKS_DIR` to manage a specific world's datapacks.
- Some CurseForge authors disable third-party API downloads. MCM detects this and provides direct browser links instead.

---

## Contributing

Contributions, bug reports, and feature ideas are welcome! Feel free to open an issue or submit a pull request.

When editing `mcm.py`, please try to keep it **zero-dependency** (Python 3.10+ standard library only) so anyone can run it effortlessly without installing packages.

---

## License

License TBD — add a `LICENSE` file (for example, the [MIT License](https://choosealicense.com/licenses/mit/)) to this repository and update this section before publishing.
