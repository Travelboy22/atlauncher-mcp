"""Dedicated servers in ATLauncher's format (ATL_DIR/servers/<name>: server.json + LaunchServer.bat), built from an
instance or from a version/loader. They show up in ATLauncher's Servers tab and can be run from there or from here."""
import json
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from . import core, instances, modrinth as mr
from .core import ATL_DIR, inst_target, load_instance, mod_entries, read_json

_running = {}  # server folder name -> Popen


def servers_dir():
    d = ATL_DIR / "servers"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _server(name):
    root = servers_dir()
    cand = root / name
    if not (cand / "server.json").exists():
        cand = next((d for d in root.iterdir() if (d / "server.json").exists() and
                     read_json(d / "server.json").get("name", "").lower() == name.lower()), None)
    if cand is None:
        raise LookupError(f"no server '{name}' in {root}")
    return cand


def list_servers(a):
    out = []
    for d in sorted(servers_dir().iterdir()):
        f = d / "server.json"
        if f.exists():
            s = read_json(f)
            p = _running.get(d.name)
            out.append({"folder": d.name, "name": s.get("name"), "minecraft": s.get("minecraftVersion"),
                        "loader": (s.get("loaderVersion") or {}).get("type"), "mods": len(s.get("mods", [])),
                        "eulaAccepted": "eula=true" in ((d / "eula.txt").read_text() if (d / "eula.txt").exists() else ""),
                        "runningHere": bool(p and p.poll() is None)})
    return out


def _client_only(e, path):
    """Best guess whether a mod is client-only (skip it on servers)."""
    p = e.get("modrinthProject") or {}
    if p.get("server_side") == "unsupported":
        return True
    meta = mr.jar_metadata(str(path)) if path.exists() else None
    if meta and meta.get("loader") in ("fabric", "quilt"):
        try:
            import zipfile
            with zipfile.ZipFile(path) as z:
                fj = json.loads(z.read("fabric.mod.json").decode("utf-8", "replace"), strict=False)
            return fj.get("environment") == "client"
        except Exception:
            return False
    return False


def create_server(a):
    """Create a server for an instance (its loader + server-side mods + configs) or for minecraft/loader."""
    data, folder_inst = None, None
    if a.get("instance"):
        folder_inst, data = load_instance(a["instance"])
        mc, loader, lver = inst_target(data)
        name = a.get("name") or data["launcher"]["name"] + " Server"
    else:
        mc, loader, lver = a["minecraft"], a.get("loader", "vanilla").lower(), a.get("loader_version")
        name = a.get("name") or f"{mc} {loader} server"
    if loader != "vanilla" and not lver:
        lver = instances.latest_loader_version(mc, loader)
    folder = servers_dir() / (re.sub(r"[^A-Za-z0-9]", "", name) or "Server")
    if folder.exists():
        raise FileExistsError(folder)
    folder.mkdir(parents=True)
    vanilla = instances.vanilla_json(mc)
    java = instances.java_for(int((vanilla.get("javaVersion") or {}).get("majorVersion", 17)))
    java = java.with_name("java.exe") if java.with_name("java.exe").exists() else java
    steps = []
    if loader in ("vanilla", "fabric", "quilt"):
        srv = (vanilla.get("downloads") or {}).get("server")
        if not srv:
            raise LookupError(f"Minecraft {mc} has no official server jar")
        core.download(srv["url"], folder / "server.jar", srv.get("sha1"))
        jar = "server.jar"
        if loader == "fabric":
            inst_v = core.http("https://meta.fabricmc.net/v2/versions/installer")[0]["version"]
            core.download(f"https://meta.fabricmc.net/v2/versions/loader/{mc}/{lver}/{inst_v}/server/jar", folder / "fabric-server-launch.jar")
            jar = "fabric-server-launch.jar"
        elif loader == "quilt":
            inst = folder / "quilt-installer.jar"
            core.download("https://maven.quiltmc.org/repository/release/org/quiltmc/quilt-installer/latest/quilt-installer-latest.jar", inst)
            r = subprocess.run([str(java), "-jar", str(inst), "install", "server", mc, lver, "--install-dir=.", "--download-server"],
                               cwd=folder, capture_output=True, text=True, timeout=900)
            steps.append(("quilt installer", r.returncode, (r.stdout + r.stderr)[-400:]))
            jar = "quilt-server-launch.jar"
        (folder / "LaunchServer.bat").write_text(f'@echo off\r\ncd /d "%~dp0"\r\n"{java}" -Xmx{int(a.get("memory_mb", 4096))}M -jar {jar} nogui\r\npause\r\n',
                                                 encoding="utf-8")
    else:
        url = (f"https://maven.neoforged.net/releases/net/neoforged/neoforge/{lver}/neoforge-{lver}-installer.jar"
               if loader == "neoforge" else
               f"https://maven.minecraftforge.net/net/minecraftforge/forge/{mc}-{lver}/forge-{mc}-{lver}-installer.jar")
        inst = folder / "installer.jar"
        core.download(url, inst)
        r = subprocess.run([str(java), "-jar", str(inst), "--installServer", str(folder)], cwd=folder,
                           capture_output=True, text=True, timeout=1800)
        steps.append(("installer", r.returncode, (r.stdout + r.stderr)[-400:]))
        if r.returncode != 0:
            raise RuntimeError(f"{loader} server installer failed: " + (r.stdout + r.stderr)[-1200:])
        inst.unlink(missing_ok=True)
        (folder / "user_jvm_args.txt").write_text(f"-Xmx{int(a.get('memory_mb', 4096))}M\n", encoding="utf-8")
        run = folder / "run.bat"
        if run.exists():
            text = run.read_text(encoding="utf-8", errors="replace").replace("java @", f'"{java}" @')
            run.write_text(text.replace("pause", "").rstrip() + " nogui\r\n", encoding="utf-8")
            # full paths: some Windows setups don't run scripts from the current folder by bare name
            (folder / "LaunchServer.bat").write_text('@echo off\r\ncd /d "%~dp0"\r\ncall "%~dp0run.bat"\r\npause\r\n', encoding="utf-8")
        else:  # old Forge: universal jar
            uj = next(iter(folder.glob("forge-*.jar")), None)
            (folder / "LaunchServer.bat").write_text(f'@echo off\r\ncd /d "%~dp0"\r\n"{java}" -Xmx{int(a.get("memory_mb", 4096))}M -jar {uj.name if uj else "forge.jar"} nogui\r\npause\r\n',
                                                     encoding="utf-8")
    # mods and configs from the instance
    copied, skipped_client = [], []
    server_mods = []
    if data is not None:
        (folder / "mods").mkdir(exist_ok=True)
        for e in mod_entries(data):
            if e.get("type", "mods") != "mods" or e.get("disabled"):
                continue
            src = core.entry_path(folder_inst, e)
            if not src.exists():
                continue
            if _client_only(e, src):
                skipped_client.append(e.get("name"))
                continue
            shutil.copy2(src, folder / "mods" / src.name)
            copied.append(src.name)
            server_mods.append(e)
        for sub in a.get("copy", ["config", "defaultconfigs", "kubejs", "scripts"]):
            if (folder_inst / sub).exists():
                shutil.copytree(folder_inst / sub, folder / sub, dirs_exist_ok=True)
    props = folder / "server.properties"
    if not props.exists():
        props.write_text("motd=%s\nonline-mode=%s\nserver-port=%d\n" % (name, str(a.get("online_mode", True)).lower(),
                                                                       int(a.get("port", 25565))), encoding="utf-8")
    eula = None
    if a.get("accept_eula"):
        (folder / "eula.txt").write_text(f"# Accepted by the user ({time.strftime('%Y-%m-%d')}, https://aka.ms/MinecraftEULA)\neula=true\n",
                                         encoding="utf-8")
        eula = "accepted (the user agreed to the Minecraft EULA)"
    lv = None if loader == "vanilla" else {"version": lver, "rawVersion": lver, "recommended": False,
                                          "type": instances.LOADER_TYPE_NAMES[loader], "downloadables": {}}
    server_json = {"name": name, "description": (data or {}).get("launcher", {}).get("description") or "",
                   "pack": (data or {}).get("launcher", {}).get("pack") or "Minecraft",
                   "vanillaInstance": data is None or bool(data["launcher"].get("vanillaInstance")),
                   "packId": 0, "externalPackId": 0, "minecraftVersion": mc, "version": mc, "loaderVersion": lv,
                   "javaVersion": vanilla.get("javaVersion"), "isDev": False, "mods": server_mods, "ignoredUpdates": []}
    (folder / "server.json").write_text(json.dumps(server_json, indent=2), encoding="utf-8")
    (folder / core.MARKER).write_text(json.dumps({"createdBy": "claude-modpack-tool", "fromInstance": str(folder_inst) if folder_inst else None,
                                                  "created": time.strftime("%Y-%m-%d %H:%M:%S")}), encoding="utf-8")
    return {"created": str(folder), "minecraft": mc, "loader": loader, "loaderVersion": lver, "modsCopied": len(copied),
            "skippedClientOnly": skipped_client, "eula": eula or "not accepted: the server won't start until the user agrees "
            "to the Minecraft EULA (https://aka.ms/MinecraftEULA); call atl_server_eula when they do",
            "installer": [{"step": s, "exit": c, "tail": t} for s, c, t in steps]}


def server_eula(a):
    """Record the user's acceptance of the Minecraft EULA for a server. Only when the user explicitly agreed."""
    folder = _server(a["server"])
    if not a.get("user_agreed"):
        return {"accepted": False, "note": "only set this when the user has explicitly agreed to https://aka.ms/MinecraftEULA"}
    (folder / "eula.txt").write_text(f"# Accepted by the user ({time.strftime('%Y-%m-%d')}, https://aka.ms/MinecraftEULA)\neula=true\n",
                                     encoding="utf-8")
    return {"accepted": True, "server": folder.name}


def start_server(a):
    folder = _server(a["server"])
    p = _running.get(folder.name)
    if p and p.poll() is None:
        return {"alreadyRunning": True, "pid": p.pid}
    if "eula=true" not in ((folder / "eula.txt").read_text() if (folder / "eula.txt").exists() else ""):
        return {"started": False, "note": "the Minecraft EULA hasn't been accepted for this server (atl_server_eula)"}
    log = open(folder / "claude-server-console.log", "w", encoding="utf-8", errors="replace")
    p = subprocess.Popen(["cmd", "/c", str(folder / "LaunchServer.bat")], cwd=folder, stdin=subprocess.PIPE, stdout=log,
                         stderr=subprocess.STDOUT, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _running[folder.name] = p
    t0 = time.time()
    lf = folder / "logs" / "latest.log"
    while time.time() - t0 < float(a.get("timeout", 300)):
        if p.poll() is not None:
            return {"started": False, "exit": p.returncode,
                    "console": (folder / "claude-server-console.log").read_text(encoding="utf-8", errors="replace")[-2500:]}
        if lf.exists() and lf.stat().st_mtime >= t0 - 2 and re.search(r"Done \([\d.]+s\)!", lf.read_text(encoding="utf-8", errors="replace")):
            return {"started": True, "pid": p.pid, "seconds": round(time.time() - t0),
                    "port": next((l.split("=", 1)[1] for l in (folder / "server.properties").read_text().splitlines()
                                  if l.startswith("server-port=")), "25565")}
        time.sleep(2)
    return {"started": "still starting", "pid": p.pid}


def server_command(a):
    folder = _server(a["server"])
    p = _running.get(folder.name)
    if not p or p.poll() is not None:
        raise RuntimeError("that server isn't running from this tool (start it with atl_start_server)")
    lf = folder / "logs" / "latest.log"
    before = lf.stat().st_size if lf.exists() else 0
    p.stdin.write(a["command"].lstrip("/") + "\n")
    p.stdin.flush()
    time.sleep(float(a.get("wait", 1.5)))
    out = ""
    if lf.exists():
        with open(lf, encoding="utf-8", errors="replace") as f:
            f.seek(before)
            out = f.read()
    return {"sent": a["command"], "output": out[-3000:]}


def stop_server(a):
    folder = _server(a["server"])
    p = _running.get(folder.name)
    if not p or p.poll() is not None:
        return {"stopped": False, "note": "not running from this tool"}
    p.stdin.write("stop\n")
    p.stdin.flush()
    how = None
    for _ in range(40):  # the script ends with "pause", which waits for a key once the server has exited
        try:
            p.wait(timeout=3)
            how = "stopped normally"
            break
        except subprocess.TimeoutExpired:
            try:
                p.stdin.write("\n")
                p.stdin.flush()
            except OSError:
                pass
    if how is None:
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
        how = "forced"
    _running.pop(folder.name, None)
    return {"stopped": True, "how": how}


def server_files(a):
    """List, read or write files of a server (server.properties, configs, logs)."""
    folder = _server(a["server"])
    if a.get("write") is not None:
        p = core.safe_path(folder, a["path"])
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(a["write"], encoding="utf-8")
        return {"written": a["path"]}
    p = core.safe_path(folder, a.get("path", "."), allow_instance_json=True)
    if p.is_dir():
        return sorted(str(x.relative_to(folder)).replace("\\", "/") + ("/" if x.is_dir() else "") for x in p.iterdir())
    text = p.read_text(encoding="utf-8", errors="replace")
    return text[-int(a.get("tail_chars", 20000)):]
