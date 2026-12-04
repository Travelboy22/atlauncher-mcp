"""Launching instances: offline test launches (optionally with the Claude test bridge) and launches through ATLauncher."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import zipfile
from pathlib import Path

from . import core, files, instances
from .core import ATL_DIR, inst_target, load_instance, read_json

IGNORED = {"--clientId", "${clientid}", "--xuid", "${auth_xuid}"}
STATE = ATL_DIR / "temp" / "claude-launches.json"
# The optional Minecraft test bridge (MC_TESTBRIDGE_DIR): dist/ holds the bridge jars, mcp/ the minecraft_mcp client.
BRIDGE_DIST = core.TESTBRIDGE_DIR / "dist" if core.TESTBRIDGE_DIR else None
# production (not dev) bridge jars, by (Minecraft version, loader)
BRIDGE_JARS = {("1.21.1", "neoforge"): "testbridge-neoforge-1.21.1.jar",
               ("1.20.1", "forge"): "testbridge-forge-1.20.1.jar"}
BRIDGE_NAME = "zz-claude-testbridge.jar"
# Bridge connection file for games this process launches. Per process, so a client started by one Claude session
# is never driven or stopped by another (the bridge mod writes wherever TESTBRIDGE_STATE_FILE points).
BRIDGE_STATE = Path.home() / ".mc-testbridge" / ("atl-%d.json" % os.getpid())


def _state():
    try:
        return read_json(STATE)
    except Exception:
        return {}


def _save_state(s):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s, indent=1), encoding="utf-8")


def _alive(pid):
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    return str(pid) in out


# ------------------------------------------------------------------ command line

def _rules_ok(rules, features=None):
    if not rules:
        return True
    ok = False
    for r in rules:
        osr = r.get("os") or {}
        if osr.get("name") and osr["name"] != "windows":
            continue
        if osr.get("arch") and osr["arch"] not in ("x86_64", "x64", "amd64"):
            continue
        if "features" in r:
            continue  # like ATLauncher's Rule.applies(): rules with features (demo, quick play, ...) never apply
        ok = r["action"] == "allow"
    return ok


def _arg_list(items):
    out = []
    for it in items or []:
        if isinstance(it, str):
            out.append(it)
        elif _rules_ok(it.get("rules")):
            v = it.get("value")
            out += v if isinstance(v, list) else [v]
    return out


def _java(data):
    l = data["launcher"]
    if l.get("javaPath"):
        for name in ("javaw.exe", "java.exe"):
            p = Path(l["javaPath"]) / "bin" / name
            if p.exists():
                return p
    comp = l.get("javaRuntimeOverride") or (data.get("javaVersion") or {}).get("component")
    if comp:
        base = ATL_DIR / "runtimes" / "minecraft" / comp / "windows-x64" / comp / "bin"
        for name in ("javaw.exe", "java.exe"):
            if (base / name).exists():
                return base / name
    j = instances.java_for(int((data.get("javaVersion") or {}).get("majorVersion", 8)))
    return j.with_name("javaw.exe") if j.with_name("javaw.exe").exists() else j


def _natives(folder, data):
    """Extract old-style native libraries (pre-1.19) into bin/natives."""
    nd = folder / "bin" / "natives"
    for lib in data.get("libraries", []):
        nat = (lib.get("natives") or {}).get("windows")
        if not nat or not instances.library_allowed(lib):
            continue
        cls = (lib.get("downloads") or {}).get("classifiers", {}).get(nat.replace("${arch}", "64"))
        if not cls:
            continue
        jar = ATL_DIR / "libraries" / cls["path"]
        if not jar.exists() and cls.get("url"):
            core.download(cls["url"], jar, cls.get("sha1"))
        nd.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(jar) as z:
            for n in z.namelist():
                if n.startswith("META-INF") or n.endswith("/"):
                    continue
                t = nd / Path(n).name
                if not t.exists():
                    t.write_bytes(z.read(n))
    return nd


def build_command(folder, data, username="Player", width=1280, height=720, memory=None, extra_jvm=None):
    libs_dir = ATL_DIR / "libraries"
    mc = data["id"]
    cp, seen = [], {}
    jm = folder / "jarmods"
    if jm.exists():
        cp += [str(p) for p in sorted(jm.iterdir()) if p.is_file()]
    for lib in data.get("libraries", []):
        if not instances.library_allowed(lib) or (lib.get("natives") and not (lib.get("downloads") or {}).get("artifact")):
            continue
        art = (lib.get("downloads") or {}).get("artifact")
        if not art or not art.get("path"):
            continue
        parts = lib.get("name", "").split(":")
        key = ":".join(parts[:2] + parts[3:4])
        if key in seen:
            continue
        seen[key] = True
        cp.append(str(libs_dir / art["path"]))
    client = folder / "bin" / "minecraft.jar"
    cp.append(str(client if client.exists() else libs_dir / f"net/minecraft/client/{mc}/client-{mc}.jar"))
    missing = [p for p in cp if not Path(p).exists()]
    classpath = os.pathsep.join(cp)
    nd = _natives(folder, data)
    l = data["launcher"]
    mem = memory or l.get("maximumMemory") or max(int(l.get("requiredMemory") or 0), 4096)
    assets_root = ATL_DIR / "assets"
    game_assets = folder / "resources" if l.get("assetsMapToResources") else assets_root / "virtual" / data.get("assets", "legacy")
    offline_uuid = str(uuid.UUID(bytes=bytes((b & 0x0f | 0x30) if i == 6 else (b & 0x3f | 0x80) if i == 8 else b
                                             for i, b in enumerate(hashlib.md5(f"OfflinePlayer:{username}".encode()).digest()))))
    subs = {"${auth_player_name}": username, "${profile_name}": l["name"], "${user_properties}": "{}",
            "${version_name}": mc, "${game_directory}": str(folder), "${game_assets}": str(game_assets),
            "${assets_root}": str(assets_root), "${assets_index_name}": data.get("assets", ""),
            "${auth_uuid}": offline_uuid.replace("-", ""), "${auth_access_token}": "0", "${version_type}": data.get("type", "release"),
            "${launcher_name}": "ATLauncher", "${launcher_version}": "claude-test", "${natives_directory}": str(nd),
            "${user_type}": "legacy", "${auth_session}": "0", "${library_directory}": str(libs_dir),
            "${classpath}": classpath, "${classpath_separator}": os.pathsep}

    def sub(s):
        for k, v in subs.items():
            s = s.replace(k, v)
        return s

    args = [str(_java(data)), f"-Xmx{mem}M", "-Duser.language=en", "-Duser.country=US"]
    log = ((data.get("logging") or {}).get("client") or {})
    if log.get("file") and (assets_root / "log_configs" / log["file"]["id"]).exists():
        args.append(log["argument"].replace("${path}", str(assets_root / "log_configs" / log["file"]["id"])))
    for x in (l.get("javaArguments") or "").split():
        args.append(x)
    args += extra_jvm or []
    jvm = data.get("arguments", {}).get("jvm") if data.get("arguments") else None
    for x in _arg_list(jvm):
        if x not in IGNORED:
            args.append(sub(x))
    if not any(x.startswith("-Djava.library.path=") for x in args):
        args.append(f"-Djava.library.path={nd}")
    if "-cp" not in args:
        args += ["-cp", classpath]
    args.append(data["mainClass"])
    if data.get("arguments", {}).get("game") is not None:
        game = _arg_list(data["arguments"]["game"])
    else:
        game = (data.get("minecraftArguments") or "").split()
    skip = False
    for x in game:
        if skip:
            skip = False
            continue
        if x in ("--clientId", "--xuid"):
            skip = True
            continue
        if x in IGNORED:
            continue
        args.append(sub(x))
    args += [f"--width={width}", f"--height={height}"]
    return args, missing


# ------------------------------------------------------------------ bridge

def _bridge_jar(data):
    mc, loader, _ = inst_target(data)
    name = BRIDGE_JARS.get((mc, loader))
    if not name or BRIDGE_DIST is None or not (BRIDGE_DIST / name).exists():
        return None
    return BRIDGE_DIST / name


def _remove_bridge(folder):
    p = Path(folder) / "mods" / BRIDGE_NAME
    if p.exists():
        try:
            p.unlink()
        except OSError:
            return False
    return True


def _bridge_client():
    if not core.TESTBRIDGE_DIR:
        raise LookupError("MC_TESTBRIDGE_DIR is not set")
    sys.path.insert(0, str(core.TESTBRIDGE_DIR / "mcp"))
    import minecraft_mcp as mm
    mm.STATE_FILE = BRIDGE_STATE  # only ever talk to the game this process launched
    return mm


def _bridge_call(path, body=None, timeout=40):
    return _bridge_client().call(path, body, timeout=timeout)


# ------------------------------------------------------------------ tools

def launch_offline(a):
    """Start an instance offline (no account), optionally with the Claude test bridge so the minecraft MCP can drive it."""
    folder, data = load_instance(a["instance"])
    if not core.is_managed(folder) and not a.get("allow_unmanaged"):
        raise PermissionError(f"'{folder.name}' was not created by this tool; pass allow_unmanaged=true to test-launch it "
                              "(the game writes logs/options/worlds into the instance as usual)")
    st = _state()
    prev = st.get(folder.name)
    if prev and _alive(prev["pid"]):
        return {"alreadyRunning": True, "pid": prev["pid"]}
    if a.get("repair", True):
        got = instances.ensure_game_files(data, assets=True)
        if got.get("missingNoUrl"):
            return {"started": False, "missingFiles": got["missingNoUrl"][:20],
                    "note": "these loader files are made by the loader's installer and are missing; run "
                            "atl_change_loader_version (it re-runs the installer) or launch once from ATLauncher"}
    bridge = a.get("bridge", True)
    bj = _bridge_jar(data) if bridge else None
    if bridge and bj is None:
        bridge = False
    _remove_bridge(folder)
    if bridge:
        (folder / "mods").mkdir(exist_ok=True)
        shutil.copy2(bj, folder / "mods" / BRIDGE_NAME)
        BRIDGE_STATE.parent.mkdir(exist_ok=True)
        BRIDGE_STATE.unlink(missing_ok=True)
    cmd, missing = build_command(folder, data, a.get("username", "Player"), memory=a.get("memory_mb"))
    if missing:
        _remove_bridge(folder)
        return {"started": False, "missingFiles": missing[:20],
                "note": "libraries are missing; run atl_repair_files, or launch once from ATLauncher"}
    (folder / "logs").mkdir(parents=True, exist_ok=True)
    logf = open(folder / "logs" / "claude-launch.log", "w", encoding="utf-8", errors="replace")
    started_at = time.time()
    proc = subprocess.Popen(cmd, cwd=folder, stdout=logf, stderr=subprocess.STDOUT,
                            env={**os.environ, "TESTBRIDGE_STATE_FILE": str(BRIDGE_STATE)},
                            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    st[folder.name] = {"pid": proc.pid, "bridge": bridge, "started": started_at}
    _save_state(st)
    result = {"started": True, "startedAt": started_at, "pid": proc.pid, "bridge": bridge, "java": cmd[0],
              "note": None if bridge or not a.get("bridge", True) else "no test bridge for this Minecraft/loader; launched without it"}
    if a.get("wait", True):
        result["wait"] = wait_ready(folder, proc.pid, bridge, float(a.get("timeout", 600)))
    return result


def wait_ready(folder, pid, bridge, timeout):
    """Wait for the title screen (via the bridge, or the log), a crash, or the timeout."""
    t0 = time.time()
    log = folder / "logs" / "latest.log"
    start_mtime = time.time() - 5
    while time.time() - t0 < timeout:
        if not _alive(pid):
            return {"ready": False, "exited": True, "seconds": round(time.time() - t0), **_failure_info(folder, start_mtime)}
        if bridge and BRIDGE_STATE.exists():
            try:
                s = _bridge_call("/state")
                if not s.get("loading") and s.get("screen"):
                    return {"ready": True, "seconds": round(time.time() - t0), "screen": s.get("screen")}
            except Exception:
                pass
        elif not bridge and log.exists() and log.stat().st_mtime > start_mtime:
            txt = log.read_text(encoding="utf-8", errors="replace")
            if re.search(r"Sound engine started|OpenAL initialized|Created: \d+x\d+x\d+ minecraft:textures/atlas/blocks", txt):
                time.sleep(5)
                return {"ready": True, "seconds": round(time.time() - t0), "by": "log"}
        time.sleep(3)
    return {"ready": False, "timeout": True, "seconds": round(time.time() - t0)}


def _failure_info(folder, since):
    out = {}
    cr = folder / "crash-reports"
    new = [p for p in cr.glob("*.txt") if p.stat().st_mtime >= since] if cr.exists() else []
    if new:
        p = max(new, key=lambda x: x.stat().st_mtime)
        text = p.read_text(encoding="utf-8", errors="replace")
        d = re.search(r"^Description: (.*)$", text, re.M)
        fml = files.fml_failures(text)
        if fml:
            out["fmlFailures"] = fml
        out["crashReport"] = p.name
        out["description"] = d.group(1) if d else None
        out["excerpt"] = text[:2500]
    log = folder / "logs" / "latest.log"
    if log.exists():
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        deps = files.log_dependency_failures(lines)
        if deps:
            out = {"missingDependencies": deps, **out}
        errs = [l for l in lines if re.search(r"/ERROR\]|/FATAL\]|Exception|Missing or unsupported", l)]
        out["logErrors"] = errs[-25:]
    cl = folder / "logs" / "claude-launch.log"
    if cl.exists():
        out["consoleTail"] = cl.read_text(encoding="utf-8", errors="replace")[-2000:]
    return out


def status(a):
    st = _state()
    out = []
    for name, info in st.items():
        out.append({"instance": name, "pid": info["pid"], "running": _alive(info["pid"]), "bridge": info.get("bridge"),
                    "minutes": round((time.time() - info.get("started", time.time())) / 60, 1)})
    return out


def stop(a):
    folder, _ = load_instance(a["instance"])
    st = _state()
    info = st.pop(folder.name, None)
    how = None
    if info and _alive(info["pid"]):
        pid = info["pid"]
        # 1) close the game the normal way, so it saves and crash watchers (e.g. Crash Assistant) see a clean exit
        if info.get("bridge"):
            try:
                if _bridge_call("/state").get("inWorld"):
                    _bridge_call("/world/leave")
                    time.sleep(5)
            except Exception:
                pass
        subprocess.run(["taskkill", "/PID", str(pid), "/T"], capture_output=True)  # WM_CLOSE: like clicking the X
        for _ in range(60):
            if not _alive(pid):
                how = "closed normally"
                break
            time.sleep(0.5)
        # 2) only if it hangs: force it
        if how is None:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
            how = "forced (did not close within 30 s)"
    helpers = _stop_helpers(folder)
    removed = _remove_bridge(folder)
    _save_state(st)
    return {"stopped": how is not None, "how": how, "helperProcessesClosed": helpers, "bridgeRemoved": removed}


def _stop_helpers(folder):
    """Close leftover processes the game started from this instance (e.g. Crash Assistant's watcher)."""
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^javaw?\\.exe$' -and $_.CommandLine -and $_.CommandLine.Contains('"
                              + str(folder).replace("'", "''") + "') } | Select-Object -ExpandProperty ProcessId"],
                             capture_output=True, text=True, timeout=30).stdout.split()
    except Exception:
        return []
    closed = []
    for pid in out:
        if pid.isdigit() and int(pid) != os.getpid():
            subprocess.run(["taskkill", "/PID", pid, "/T"], capture_output=True)
            time.sleep(2)
            if _alive(int(pid)):
                subprocess.run(["taskkill", "/PID", pid, "/T", "/F"], capture_output=True)
            closed.append(int(pid))
    return closed


def test_run(a):
    """Smoke test: offline launch -> title screen -> (optional) create a world and load in -> errors -> stop."""
    folder, data = load_instance(a["instance"])
    r = launch_offline({**a, "wait": True})
    report = {"launch": r}
    try:
        w = r.get("wait") or {}
        if r.get("started") and w.get("ready") and r.get("bridge") and a.get("world", True):
            try:
                time.sleep(float(a.get("settle", 10)))  # big packs keep the game busy right after the title screen
                try:
                    _bridge_call("/click", {"text": "Continue"})
                except Exception:
                    pass
                # flat=False makes the bridge use the Create World screen's default type (e.g. TFC's tfc:overworld)
                body = {"name": "claude-smoke-test", "flat": False}
                if a.get("preset"):
                    body["preset"] = a["preset"]
                res = _patient("/world/create", body, tries=3, timeout=180)
                t0 = time.time()
                in_world = False
                while time.time() - t0 < float(a.get("world_timeout", 300)):
                    if not _alive(r["pid"]):
                        break
                    try:
                        s = _bridge_call("/state")
                    except Exception:
                        time.sleep(3)  # the game is busy (loading/generating); the bridge answers again shortly
                        continue
                    if s.get("inWorld") and not s.get("loading"):
                        in_world = True
                        break
                    time.sleep(3)
                report["world"] = {"loaded": in_world, "seconds": round(time.time() - t0),
                                   "preset": (res or {}).get("preset"), "presetSource": (res or {}).get("presetSource")}
                if in_world:
                    time.sleep(10)
                    report["world"]["state"] = _patient("/state")
                    if a.get("screenshot", True):
                        shot = core.ATL_DIR / "temp" / f"claude-{folder.name}-smoke.png"
                        shot.write_bytes(_bridge_call_raw("/screenshot"))
                        report["world"]["screenshot"] = str(shot)
                    if not a.get("keep_world"):
                        _patient("/world/leave")
                        time.sleep(5)
            except Exception as e:
                report["worldError"] = f"{type(e).__name__}: {e}"
        report["errors"] = _failure_info(folder, r.get("startedAt", time.time() - 3600)).get("logErrors", [])
    finally:
        if not a.get("keep_running"):
            report["stop"] = stop({"instance": a["instance"]})
            if not a.get("keep_world"):
                wd = folder / "saves" / "claude-smoke-test"
                if wd.exists():
                    shutil.rmtree(wd, ignore_errors=True)
    ok = bool(r.get("started") and (r.get("wait") or {}).get("ready") and not report.get("worldError") and
              (not report.get("world") or report["world"]["loaded"]))
    report["ok"] = ok
    return report


def _patient(path, body=None, tries=10, timeout=40):
    """Call the bridge, retrying while the game is too busy to answer (TimeoutException from the render thread)."""
    last = None
    for _ in range(tries):
        try:
            return _bridge_call(path, body, timeout=timeout)
        except Exception as e:
            last = e
            if "Timeout" not in str(e):
                raise
            time.sleep(5)
    raise last


def _bridge_call_raw(path):
    return _bridge_client().call(path, query={"maxWidth": 960}, raw=True)


def launch_atlauncher(a):
    """Start the real ATLauncher and have it launch an instance with the account selected there."""
    exe = core.ATL_EXE
    if not exe.exists():
        raise LookupError(f"ATLauncher.exe not found at {exe} (set ATL_EXE)")
    args = [str(exe)]
    if a.get("instance"):
        folder, data = load_instance(a["instance"])
        args += ["--launch", folder.name]
    if a.get("close_launcher"):
        args.append("--close-launcher")
    subprocess.Popen(args, cwd=exe.parent, creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    return {"started": " ".join(args[1:]) or "ATLauncher",
            "note": "ATLauncher uses its own selected account; instance files must not be edited while it runs"}
