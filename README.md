# atlauncher-mcp

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant (Claude Code, Claude Desktop or any MCP
client) build, edit, test and maintain **[ATLauncher](https://atlauncher.com) instances**: create modpacks, add mods
from Modrinth with their dependencies, edit configs, check packs for problems, test-launch them, and install or export
Modrinth modpacks.

It uses only the Python standard library and works on ATLauncher's own on-disk format, from the outside.

> Windows only for now (paths, process handling and the certificate fallback assume Windows).

## How it stays out of ATLauncher's way

ATLauncher has no plugin system, so this behaves like a well-mannered plugin instead:

- **Data only:** it never touches ATLauncher's program files or `configs\accounts.json`. It only reads and writes
  instance folders and the shared `libraries`/`assets` caches, in ATLauncher's format.
- **Keeps what it doesn't know:** when it edits `instance.json` it changes only the fields involved, so fields added
  by newer ATLauncher versions survive.
- **Matches your ATLauncher:** new instances copy their launch data from an instance your ATLauncher already made
  with the same Minecraft version and loader. When none exists, the data is built from Mojang, Fabric or Quilt
  metadata or the official Forge/NeoForge installer, in ATLauncher's layout.
- **Waits for ATLauncher to close:** it won't write while ATLauncher is running, because ATLauncher keeps instances in
  memory and would overwrite the changes.
- **Leaves your packs alone by default:** it only changes instances it created (marker file `.claude-modpack.json`)
  unless a call passes `allow_unmanaged=true`. Deleting moves things to `claude-trash\`.
- **Validates with ATLauncher's own code:** the optional validator compiles ATLauncher's source and loads
  `instance.json` exactly the way ATLauncher does. After an ATLauncher update, `atl_compat refresh=true` re-checks
  everything against the new code.

## Requirements

- **Python 3.10+** (standard library only).
- **ATLauncher** installed.
- **Optional, for the validator:** Git and a JDK 17+.
- **Optional, for driving test launches:** a Minecraft "test bridge" client mod plus its MCP client, set with
  `MC_TESTBRIDGE_DIR`. Without it, test launches still run and are checked through the game log.

## Setup

1. Clone this repository anywhere.
2. Check what it finds:
   ```powershell
   $env:ATL_DIR = "C:\Games\ATLauncher"   # your ATLauncher folder (the one containing instances\)
   python atl_modpack_mcp.py --check
   ```
3. Optional: build the validator (clones ATLauncher into `vendor\` and compiles it; takes a few minutes):
   ```powershell
   python atl_modpack_mcp.py --setup-validator
   ```
4. Register it with your MCP client. For Claude Code, add to `.mcp.json` (see `examples/mcp.json`):
   ```json
   {
     "mcpServers": {
       "atlauncher-modpack": {
         "command": "python",
         "args": ["-I", "C:/path/to/atlauncher-mcp/atl_modpack_mcp.py"],
         "env": { "ATL_DIR": "C:/Games/ATLauncher" }
       }
     }
   }
   ```

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `ATL_DIR` | `%APPDATA%\ATLauncher` | ATLauncher folder (contains `instances\`, `libraries\`, `configs\`) |
| `ATL_TEMPLATES` | `ATL_DIR\instances` | `;`-separated instance folders whose launch data may be copied |
| `ATL_EXE` | `ATL_DIR\ATLauncher.exe` | ATLauncher executable, for `atl_launch_atlauncher` |
| `ATL_SOURCE` | `vendor\ATLauncher` | ATLauncher source checkout used by the validator |
| `ATL_JDK` | `JAVA_HOME` | JDK for building the validator (Java for launching is found automatically) |
| `MC_TESTBRIDGE_DIR` | unset | Optional test bridge: `dist\` with bridge jars, `mcp\minecraft_mcp.py` |
| `MODRINTH_API` | `https://api.modrinth.com/v2` | Modrinth API base URL |

## Tools (47)

**Instances**
- `atl_list_instances`, `atl_instance_info`, `atl_templates`.
- `atl_create_instance`: any Minecraft version with vanilla, Fabric, Quilt, Forge or NeoForge.
- `atl_clone_instance`.
- `atl_set_instance`: memory, Java, name, quick play and more.
- `atl_set_icon`.
- `atl_delete_instance` (to trash), `atl_backup_instance`, `atl_restore_backup`.
- `atl_change_loader_version`, `atl_repair_files`.

**Modrinth**
- `mr_search`: mods, resource packs, shaders, datapacks and modpacks.
- `mr_project`, `mr_versions`.

**Mods**
- `atl_add_mods`: version matching for the instance, required dependencies, incompatibility checks and SHA-1
  verified downloads.
- `atl_add_files`: local jars or URLs.
- `atl_add_datapack`, `atl_remove_mod`, `atl_set_mod_enabled`, `atl_mod_info`.
- `atl_identify`: Modrinth details by file hash.
- `atl_updates`: update check and apply, for any mod Modrinth knows.
- `atl_check`: missing files, wrong loader or version, missing required mod ids read from every jar (jar-in-jar,
  multi-loader jars and Sinytra Connector aware), conflicts and duplicates.

**Files and configs**
- `atl_list_files`, `atl_read_file`, `atl_write_file`, `atl_replace_in_file`, `atl_search_files`, `atl_copy_in`,
  `atl_delete_files`.
- `atl_set_config_value`: changes one key in TOML, JSON, properties, `.cfg` or `options.txt` and keeps comments.

**Game data**
- `atl_servers`: `servers.dat`.
- `atl_worlds`, `atl_world`: backup, copy, delete or import.
- `atl_logs`: tail, grep or errors only.
- `atl_crash_report`: summarized.

**Launching**
- `atl_launch_offline`: offline test launch, with no account.
- `atl_test_run`: launch, title screen, create and load a world, screenshot, errors, clean stop.
- `atl_launch_status`, `atl_stop`.
- `atl_launch_atlauncher`: the real ATLauncher with its selected account.

**Packs and the launcher**
- `atl_install_mrpack`, `atl_export_mrpack`.
- `atl_launcher_settings`: account and identity fields are never shown or changed.
- `atl_validate`, `atl_compat`.

## Notes

- **CurseForge downloads aren't supported:** they need an API key. CurseForge packs that are already installed can
  still be inspected, edited, checked, cloned, and updated through Modrinth by file hash.
- **Offline test launches** use a dummy player name and no account. They are for testing only.
- **Certificate fallback:** when Python's OpenSSL rejects a certificate chain that Windows accepts, the download is
  retried with Windows' `curl.exe`. That still verifies the certificate against the Windows store.
- **The validator** compiles [ATLauncher](https://github.com/ATLauncher/ATLauncher) (GPL-3.0) locally. ATLauncher's
  code is not included in this repository.

## License

MIT, see [LICENSE](LICENSE). The optional validator builds ATLauncher (GPL-3.0) locally; none of its code is in this repository.
