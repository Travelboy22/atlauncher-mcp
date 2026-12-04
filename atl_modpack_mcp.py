"""
ATLauncher modpack MCP server (stdio JSON-RPC, Python standard library only).

Works on ATLauncher's own on-disk format, from the outside, like a plugin: it never touches ATLauncher's program
files, keeps unknown fields when it edits instance.json, copies launch data from instances the installed ATLauncher
made, and can re-check its output against ATLauncher's current source (atl_compat).

Configuration is by environment variables (see README.md): ATL_DIR, ATL_TEMPLATES, ATL_EXE, ATL_SOURCE, ATL_JDK,
MC_TESTBRIDGE_DIR.

Command line:
  python atl_modpack_mcp.py                    run the MCP server (stdio)
  python atl_modpack_mcp.py --check            print the configuration and what it finds
  python atl_modpack_mcp.py --setup-validator  clone and build ATLauncher's source for atl_validate / atl_compat
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from atlmcp import core, files, instances, launch, launcher_tools, mods, packs, platforms, servers  # noqa: E402

PROTOCOL = "2024-11-05"


def S(props=None, required=None):
    return {"type": "object", "properties": props or {}, "required": required or []}


STR, INT, BOOL, NUM = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}, {"type": "number"}
ARR = {"type": "array", "items": {"type": "string"}}
OBJ = {"type": "object"}
ANY = {}
G = {"allow_unmanaged": {"type": "boolean", "description": "allow changing an instance this tool did not create"},
     "ignore_running": {"type": "boolean", "description": "skip the 'ATLauncher must be closed' check"}}
I = {"instance": {"type": "string", "description": "instance folder or display name"}}

TOOLS = [
    # ---- instances
    ("atl_list_instances", "List all ATLauncher instances: name, Minecraft version, loader, pack, mod count, managed flag.", S(), instances.list_instances),
    ("atl_instance_info", "Everything about one instance: versions, Java, launcher settings, worlds, mod list.",
     S({**I, "include_mods": BOOL, "size": BOOL}, ["instance"]), instances.instance_info),
    ("atl_templates", "Instances whose launch data can be copied for new instances.", S(), instances.templates),
    ("atl_create_instance", "Create a new instance for any Minecraft version + loader (vanilla, fabric, quilt, forge, neoforge). Copies launch data from an existing instance when one matches, otherwise builds it from Mojang/loader metadata or the official Forge/NeoForge installer and downloads the game files.",
     S({"name": STR, "minecraft": STR, "loader": STR, "loader_version": STR, "description": STR, "memory_mb": INT,
        "method": {"type": "string", "enum": ["auto", "template", "build"]}, "download_assets": BOOL, **G},
       ["name", "minecraft", "loader"]), instances.create_instance),
    ("atl_clone_instance", "Copy an instance (any instance, including CurseForge packs) to a new, tool-managed one. Saves are skipped unless include_saves=true.",
     S({**I, "name": STR, "include_saves": BOOL, "exclude": ARR, **G}, ["instance", "name"]), instances.clone_instance),
    ("atl_set_instance", "Change instance settings: name, description, requiredMemory/maximumMemory (MB), javaArguments, javaPath, javaRuntimeOverride, quickPlay, enableCommands, pre/post launch commands, update checks ... (null removes).",
     S({**I, "settings": OBJ, **G}, ["instance", "settings"]), instances.set_instance),
    ("atl_set_icon", "Set an instance's icon from a .png file.", S({**I, "image": STR, **G}, ["instance", "image"]), instances.set_icon),
    ("atl_delete_instance", "Move an instance to the trash folder (recoverable). Needs confirm=true.",
     S({**I, "confirm": BOOL, **G}, ["instance"]), instances.delete_instance),
    ("atl_backup_instance", "Zip an instance (default: configs, scripts, saves, mods, options) into ATL_DIR/backups.",
     S({**I, "parts": ARR}, ["instance"]), instances.backup_instance),
    ("atl_restore_backup", "Extract a backup zip back into an instance.", S({**I, "backup": STR, "restore_instance_json": BOOL, **G}, ["instance", "backup"]), instances.restore_backup),
    ("atl_change_loader_version", "Switch an instance to another loader version (latest if not given); mods and configs stay.",
     S({**I, "loader_version": STR, **G}, ["instance"]), instances.change_loader_version),
    ("atl_repair_files", "Download missing game files (client jar, libraries, assets) for an instance.",
     S({**I, "assets": BOOL}, ["instance"]), instances.repair_files),
    # ---- Modrinth
    ("mr_search", "Search Modrinth. type: mod, resourcepack, shader, datapack, modpack. Filter by minecraft, loader, categories; sort: relevance, downloads, follows, newest, updated.",
     S({"query": STR, "type": STR, "minecraft": STR, "loader": STR, "categories": ARR, "limit": INT, "offset": INT, "sort": STR}), mods.search),
    ("mr_project", "Details of a Modrinth project (description, sides, loaders, versions, links).", S({"project": STR, "body_chars": INT}, ["project"]), mods.project_info),
    ("mr_versions", "Versions of a Modrinth project for a Minecraft version + loader, newest first, with dependencies.",
     S({"project": STR, "minecraft": STR, "loader": STR, "limit": INT}, ["project", "minecraft"]), mods.versions),
    # ---- mods
    ("atl_add_mods", "Add Modrinth projects (mods, resource packs, shaders) by slug/id: picks versions for the instance, follows required dependencies, checks incompatibilities, verifies downloads. dry_run=true shows the plan; pinned maps project -> version id.",
     S({**I, "projects": ARR, "dry_run": BOOL, "allow_prerelease": BOOL, "include_optional": BOOL, "force": BOOL, "pinned": OBJ, **G},
       ["instance", "projects"]), mods.add_mods),
    ("atl_add_files", "Add local files or URLs (mod jars such as your own builds, resource packs, shader packs). Modrinth details are filled in by hash when known; warns about wrong-loader jars.",
     S({**I, "files": ARR, "type": STR, **G}, ["instance", "files"]), mods.add_files),
    ("atl_add_datapack", "Install Modrinth datapacks (or local zips) into a world.", S({**I, "world": STR, "projects": ARR, **G}, ["instance", "world", "projects"]), mods.add_datapack),
    ("atl_remove_mod", "Remove a mod/resource pack/shader (by name, file, slug or project id). Refuses if others require it unless force=true.",
     S({**I, "mod": STR, "force": BOOL, **G}, ["instance", "mod"]), mods.remove_mod),
    ("atl_set_mod_enabled", "Enable/disable mods the way ATLauncher does (mods/ <-> disabledmods/). Use mod or mods.",
     S({**I, "mod": STR, "mods": ARR, "enabled": BOOL, **G}, ["instance", "enabled"]), mods.set_enabled),
    ("atl_mod_info", "Details of one mod: entry, Modrinth/CurseForge ids, sides, and the mod ids and dependencies inside its jar.",
     S({**I, "mod": STR}, ["instance", "mod"]), mods.mod_info),
    ("atl_identify", "Find Modrinth details for unlisted or untracked files by hash (like ATLauncher's scan); apply=true writes them.",
     S({**I, "apply": BOOL, **G}, ["instance"]), mods.identify),
    ("atl_updates", "List newer compatible versions of the instance's mods (any mod Modrinth knows by hash); apply=true updates them. mods limits to some.",
     S({**I, "mods": ARR, "apply": BOOL, "allow_prerelease": BOOL, **G}, ["instance"]), mods.updates),
    ("atl_check", "Health check: missing files, wrong-version or wrong-loader jars, missing required mod ids (read from every jar), incompatible pairs, duplicates, unlisted files.",
     S({**I, "jars": BOOL}, ["instance"]), mods.check),
    # ---- files, configs, worlds, logs
    ("atl_list_files", "List files in an instance folder (path relative to the instance; pattern; recursive).",
     S({**I, "path": STR, "pattern": STR, "recursive": BOOL, "limit": INT}, ["instance"]), files.list_files),
    ("atl_read_file", "Read a text file in an instance (configs, scripts, options.txt, instance.json). lines=[start,end] for a range.",
     S({**I, "path": STR, "max_chars": INT, "lines": {"type": "array", "items": INT}}, ["instance", "path"]), files.read_file),
    ("atl_write_file", "Write (or append to) a text file in an instance: configs, KubeJS/CraftTweaker scripts, defaultconfigs, quests...",
     S({**I, "path": STR, "content": STR, "append": BOOL, **G}, ["instance", "path", "content"]), files.write_file),
    ("atl_replace_in_file", "Replace exact text in an instance file.", S({**I, "path": STR, "old": STR, "new": STR, "all": BOOL, **G}, ["instance", "path", "old", "new"]), files.replace_in_file),
    ("atl_set_config_value", "Change one setting in a .toml/.json/.properties/.cfg/options.txt file, keeping comments. key uses dots for sections (e.g. 'client.renderDistance').",
     S({**I, "path": STR, "key": STR, "value": ANY, "create": BOOL, **G}, ["instance", "path", "key", "value"]), files.set_config_value),
    ("atl_search_files", "Search text (regex) in instance files, default under config/.", S({**I, "pattern": STR, "path": STR, "limit": INT, "case_sensitive": BOOL}, ["instance", "pattern"]), files.search_files),
    ("atl_copy_in", "Copy a file/folder (or extract a zip with extract=true) from anywhere into the instance.",
     S({**I, "source": STR, "path": STR, "extract": BOOL, **G}, ["instance", "source", "path"]), files.copy_in),
    ("atl_delete_files", "Move files/folders inside an instance to the trash folder.", S({**I, "paths": ARR, **G}, ["instance", "paths"]), files.delete_files),
    ("atl_servers", "Multiplayer server list (servers.dat): action list | add (name, address, first) | remove (name or address).",
     S({**I, "action": STR, "name": STR, "address": STR, "first": BOOL, "accept_textures": BOOL, **G}, ["instance"]), files.servers),
    ("atl_worlds", "List worlds with level name, game mode, version, last played, datapacks (size=true for sizes).", S({**I, "size": BOOL}, ["instance"]), files.worlds),
    ("atl_world", "World actions: backup | copy (new_name) | delete (confirm, to trash) | import (source zip/folder).",
     S({**I, "action": STR, "world": STR, "new_name": STR, "source": STR, "confirm": BOOL, **G}, ["instance", "action"]), files.world_action),
    ("atl_logs", "Read game logs: tail (default), grep, or errors_only. file defaults to latest.log (also debug.log, claude-launch.log, *.log.gz).",
     S({**I, "file": STR, "tail": INT, "grep": STR, "errors_only": BOOL, "limit": INT}, ["instance"]), files.logs),
    ("atl_crash_report", "Latest (or a named) crash report summarized: description, exception, suspected mods, mixin configs. list=true lists them.",
     S({**I, "file": STR, "list": BOOL, "max_chars": INT}, ["instance"]), files.crash_reports),
    # ---- launching
    ("atl_launch_offline", "Launch an instance offline (no account) for testing, with the Claude test bridge when available (then the minecraft MCP's mc_* tools drive it). Waits for the title screen or a crash.",
     S({**I, "bridge": BOOL, "wait": BOOL, "timeout": NUM, "memory_mb": INT, "username": STR, "repair": BOOL, "allow_unmanaged": BOOL}, ["instance"]), launch.launch_offline),
    ("atl_test_run", "Smoke test an instance: offline launch -> title screen -> create and load a world -> screenshot -> collect errors -> stop. Cleans up the test world and bridge.",
     S({**I, "bridge": BOOL, "world": BOOL, "preset": STR, "timeout": NUM, "world_timeout": NUM, "keep_running": BOOL, "keep_world": BOOL,
        "screenshot": BOOL, "memory_mb": INT, "allow_unmanaged": BOOL}, ["instance"]), launch.test_run),
    ("atl_launch_status", "Instances started by atl_launch_offline and whether they are still running.", S(), launch.status),
    ("atl_stop", "Stop an offline-launched instance and remove the test bridge from it.", S(I, ["instance"]), launch.stop),
    ("atl_launch_atlauncher", "Open the real ATLauncher, optionally launching an instance with the account selected there.",
     S({"instance": STR, "close_launcher": BOOL}), launch.launch_atlauncher),
    # ---- packs, launcher, compatibility
    ("atl_install_mrpack", "Install a Modrinth modpack as a new instance: from a .mrpack file, a URL, or a Modrinth modpack slug (optionally version / minecraft).",
     S({"source": STR, "name": STR, "version": STR, "minecraft": STR, "include_optional": BOOL, "allow_prerelease": BOOL,
        "memory_mb": INT, "ignore_running": BOOL}, ["source"]), packs.install_mrpack),
    ("atl_export_mrpack", "Export an instance as a .mrpack (Modrinth mods as links, other jars and configs bundled) that ATLauncher and other launchers can import.",
     S({**I, "output": STR, "version": STR, "include": ARR, "include_options": BOOL}, ["instance"]), packs.export_mrpack),
    ("atl_launcher_settings", "Read ATLauncher's global settings (account/identity fields hidden); set={...} changes some (ATLauncher must be closed).",
     S({"keys": ARR, "set": OBJ, "allow_new": BOOL, "ignore_running": BOOL}), packs.launcher_settings),
    ("atl_validate", "Load an instance with ATLauncher's own code (compiled from its source) to prove ATLauncher accepts it.", S(I, ["instance"]), packs.validate),
    ("atl_compat", "Compatibility check after ATLauncher updates: installed version vs the source the validator uses, validation of instances; refresh=true pulls and rebuilds the ATLauncher source first. all_instances=true also checks instances this tool did not make.",
     S({"refresh": BOOL, "all_instances": BOOL}), packs.compat),
    # ---- every source ATLauncher uses (Modrinth, CurseForge, FTB, Technic, ATLauncher packs)
    ("atl_search", "Search every source ATLauncher uses at once: Modrinth, CurseForge (needs CURSEFORGE_API_KEY), FTB, Technic and ATLauncher's own packs. type: modpack (default), mod, resourcepack, shader. Filter by minecraft and loader; sources limits which.",
     S({"query": STR, "type": STR, "minecraft": STR, "loader": STR, "sources": ARR, "limit": INT, "sort": STR}), platforms.search),
    ("atl_pack_versions", "Versions of a pack (or mod) on a source: modrinth, curseforge, ftb, technic or atlauncher, with Minecraft and loader versions.",
     S({"source": STR, "id": STR, "limit": INT}, ["source", "id"]), platforms.pack_versions),
    ("atl_install_pack", "Install a modpack as a new instance from source modrinth (slug/id), ftb (pack id), atlauncher (pack id or name; optional_mods), curseforge (project id; needs the key), or file (a .mrpack, CurseForge zip, or MultiMC/Prism zip path). version optional (latest release).",
     S({"source": STR, "id": STR, "version": STR, "name": STR, "optional_mods": ARR, "memory_mb": INT, "ignore_running": BOOL}, ["source", "id"]), platforms.install_pack),
    ("atl_add_curseforge_mods", "Add CurseForge mods by project id (needs CURSEFORGE_API_KEY): picks files for the instance's Minecraft/loader and follows required dependencies. dry_run shows the plan.",
     S({**I, "projects": ARR, "dry_run": BOOL, **G}, ["instance", "projects"]), platforms.add_cf_mods),
    ("atl_check_pack_update", "Is a newer version of this instance's modpack available (Modrinth, FTB, ATLauncher or CurseForge packs)?", S(I, ["instance"]), packs.check_pack_update),
    ("atl_update_pack", "Update a modpack instance to the latest (or a given) version, keeping worlds, options, servers list, maps and user-added mods; the old version goes to the trash folder.",
     S({**I, "version": STR, "keep": ARR, **G}, ["instance"]), packs.update_pack),
    ("atl_export_curseforge", "Export an instance as a CurseForge modpack zip (CurseForge mods as references, others bundled).",
     S({**I, "output": STR, "version": STR, "author": STR, "include": ARR}, ["instance"]), packs.export_curseforge),
    ("atl_export_multimc", "Export an instance as a MultiMC / Prism Launcher zip.", S({**I, "output": STR, "include_saves": BOOL, "exclude": ARR}, ["instance"]), packs.export_multimc),
    # ---- servers (ATLauncher's Servers tab)
    ("atl_list_servers", "List servers in ATLauncher's servers folder.", S(), servers.list_servers),
    ("atl_create_server", "Create a dedicated server (shows in ATLauncher's Servers tab) from an instance (its loader, server-side mods and configs) or from minecraft/loader. accept_eula only when the user explicitly agreed to the Minecraft EULA.",
     S({"instance": STR, "name": STR, "minecraft": STR, "loader": STR, "loader_version": STR, "memory_mb": INT, "port": INT,
        "online_mode": BOOL, "copy": ARR, "accept_eula": BOOL}), servers.create_server),
    ("atl_server_eula", "Record that the user agreed to the Minecraft EULA for a server (user_agreed=true only when they said so).",
     S({"server": STR, "user_agreed": BOOL}, ["server"]), servers.server_eula),
    ("atl_start_server", "Start a server and wait until it's ready.", S({"server": STR, "timeout": NUM}, ["server"]), servers.start_server),
    ("atl_server_command", "Send a console command to a running server (e.g. op, whitelist add, say) and return its output.",
     S({"server": STR, "command": STR, "wait": NUM}, ["server", "command"]), servers.server_command),
    ("atl_stop_server", "Stop a running server cleanly.", S({"server": STR}, ["server"]), servers.stop_server),
    ("atl_server_files", "List, read (tail) or write a server's files: server.properties, configs, logs/latest.log.",
     S({"server": STR, "path": STR, "write": STR, "tail_chars": INT}, ["server"]), servers.server_files),
    # ---- launcher tools
    ("atl_runtimes", "List Mojang Java runtimes installed in ATLauncher and available; install=<component> downloads one (e.g. java-runtime-delta).",
     S({"install": STR, "ignore_running": BOOL}), launcher_tools.runtimes),
    ("atl_open_folder", "Open an instance, server, or ATLauncher folder in Windows Explorer for the user.",
     S({"instance": STR, "server": STR, "path": STR, "sub": STR}), launcher_tools.open_folder),
    ("atl_clear_logs", "Delete old log files (default older than 7 days) for ATLauncher or an instance.",
     S({"instance": STR, "older_than_days": NUM, "crash_reports": BOOL, **G}), launcher_tools.clear_logs),
    ("atl_network_check", "Check every service the launcher and this tool use (Modrinth, CurseForge, FTB, Technic, ATLauncher CDN, Mojang, loader mavens).", S(), launcher_tools.network_check),
]
TOOL_MAP = {t[0]: t for t in TOOLS}


def handle(msg):
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        return {"protocolVersion": msg.get("params", {}).get("protocolVersion", PROTOCOL),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "atlauncher-modpack", "version": "0.4.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [{"name": n, "description": d, "inputSchema": s} for n, d, s, _ in TOOLS]}
    if method == "tools/call":
        params = msg.get("params", {})
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in TOOL_MAP:
            return {"content": [{"type": "text", "text": "Unknown tool " + str(name)}], "isError": True}
        try:
            result = TOOL_MAP[name][3](args)
            text = result if isinstance(result, str) else json.dumps(result, indent=1, default=str)
            return {"content": [{"type": "text", "text": text}]}
        except Exception as e:
            return {"content": [{"type": "text", "text": f"Error: {type(e).__name__}: {e}"}], "isError": True}
    if mid is None:
        return None
    raise KeyError(method)


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mid = msg.get("id")
        try:
            result = handle(msg)
            if mid is None:
                continue
            out = {"jsonrpc": "2.0", "id": mid, "result": result}
        except KeyError as e:
            out = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found: %s" % e}}
        except Exception as e:
            out = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}}
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()


def cli_check():
    from atlmcp import instances as inst
    info = {"ATL_DIR": str(core.ATL_DIR), "ATL_DIR exists": (core.ATL_DIR / "instances").exists(),
            "ATL_TEMPLATES": [str(p) for p in core.TEMPLATE_ROOTS], "ATL_EXE": str(core.ATL_EXE),
            "ATL_EXE exists": core.ATL_EXE.exists(), "ATL_SOURCE": str(core.ATL_SOURCE),
            "validator ready": (core.VALIDATOR_DIR / "classpath.txt").exists(),
            "MC_TESTBRIDGE_DIR": str(core.TESTBRIDGE_DIR) if core.TESTBRIDGE_DIR else None, "tools": len(TOOLS)}
    try:
        info["java 17+"] = str(inst.java_for(17))
    except LookupError as e:
        info["java 17+"] = str(e)
    try:
        info["instances"] = len(instances.list_instances({})["instances"])
    except Exception as e:
        info["instances"] = f"error: {e}"
    print(json.dumps(info, indent=1))


if __name__ == "__main__":
    if "--check" in sys.argv:
        cli_check()
    elif "--setup-validator" in sys.argv:
        print(json.dumps(packs.compat({"refresh": True}), indent=1, default=str))
    else:
        main()
