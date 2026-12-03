"""Launcher-level tools: Mojang Java runtimes (as ATLauncher stores them), open folders, clear logs, network check."""
import os
import subprocess
import time
from pathlib import Path

from . import core, instances
from .core import ATL_DIR

RUNTIME_INDEX = ("https://launchermeta.mojang.com/v1/products/java-runtime/"
                 "2ec0cc96c44e5a76b9c8b7c39df7210883d12871/all.json")
PLATFORM = "windows-x64"


def runtimes(a):
    """List Mojang Java runtimes (installed in ATLauncher and available), or install one (component=...)."""
    root = ATL_DIR / "runtimes" / "minecraft"
    installed = {}
    if root.exists():
        for comp in root.iterdir():
            exe = comp / PLATFORM / comp.name / "bin" / "java.exe"
            if exe.exists():
                installed[comp.name] = instances.java_major(exe)
    index = core.http(RUNTIME_INDEX)[PLATFORM]
    available = {k: v[0]["version"]["name"] for k, v in index.items() if v}
    comp = a.get("install")
    if not comp:
        return {"installed": installed, "available": available,
                "note": "instances name the runtime they need in javaVersion.component; install=<component> downloads one"}
    core.guard_closed(a)
    entry = index[comp][0]
    manifest = core.http(entry["manifest"]["url"])
    base = root / comp / PLATFORM / comp
    items = []
    for rel, f in manifest["files"].items():
        dest = base / rel
        if f["type"] == "directory":
            dest.mkdir(parents=True, exist_ok=True)
        elif f["type"] == "file":
            raw = f["downloads"]["raw"]
            items.append({"url": raw["url"], "dest": dest, "sha1": raw["sha1"]})
    failed = core.download_many(items)
    (root / comp / PLATFORM / f".{comp}.sha1").write_text("", encoding="utf-8")
    return {"installed": comp, "version": entry["version"]["name"], "files": len(items), "failed": failed[:10],
            "java": str(base / "bin" / "java.exe")}


def open_folder(a):
    """Open a folder in Windows Explorer for the user: an instance, a server, or ATLauncher's own folders."""
    what = a.get("instance") or a.get("server")
    if a.get("instance"):
        p, _ = core.load_instance(a["instance"])
    elif a.get("server"):
        from . import servers
        p = servers._server(a["server"])
    else:
        p = ATL_DIR / a.get("path", "")
    p = Path(p) / a.get("sub", "") if a.get("sub") else Path(p)
    if not p.exists():
        raise LookupError(f"{p} does not exist")
    subprocess.Popen(["explorer", str(p)])
    return {"opened": str(p)}


def clear_logs(a):
    """Remove old log files (keeps latest.log): ATLauncher's own logs and/or an instance's logs and crash reports."""
    days = float(a.get("older_than_days", 7))
    cutoff = time.time() - days * 86400
    roots = []
    if a.get("instance"):
        folder, _ = core.load_instance(a["instance"])
        core.guard_write(folder, a, need_closed=False)
        roots += [folder / "logs"] + ([folder / "crash-reports"] if a.get("crash_reports") else [])
    else:
        roots.append(ATL_DIR / "logs")
    removed, freed = 0, 0
    for r in roots:
        for f in (r.rglob("*") if r.exists() else []):
            if f.is_file() and f.name != "latest.log" and f.stat().st_mtime < cutoff:
                freed += f.stat().st_size
                f.unlink()
                removed += 1
    return {"removed": removed, "freed": core.human(freed)}


HOSTS = {"Modrinth": "https://api.modrinth.com/v2/", "CurseForge API": "https://api.curseforge.com/",
         "FTB": "https://api.feed-the-beast.com/v1/modpacks/public/modpack/popular/installs/1",
         "Technic": "https://api.technicpack.net/search?q=a&build=999",
         "ATLauncher CDN": "https://download.nodecdn.net/containers/atl/launcher/json/version.json",
         "Mojang meta": "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json",
         "Mojang libraries": "https://libraries.minecraft.net/", "Fabric meta": "https://meta.fabricmc.net/v2/versions/game",
         "NeoForge maven": "https://maven.neoforged.net/releases/net/neoforged/neoforge/maven-metadata.xml",
         "Forge maven": "https://maven.minecraftforge.net/net/minecraftforge/forge/maven-metadata.xml"}


def network_check(a):
    """Check every service the launcher and this tool use (like ATLauncher's network checker)."""
    out = {}
    for name, url in HOSTS.items():
        t0 = time.time()
        try:
            core.http(url, raw=True, retries=1, timeout=15)
            out[name] = f"ok ({(time.time() - t0) * 1000:.0f} ms)"
        except LookupError:
            out[name] = f"reachable ({(time.time() - t0) * 1000:.0f} ms)"
        except Exception as e:
            msg = str(e)
            out[name] = "reachable (needs a key)" if "403" in msg or "401" in msg else f"FAILED: {msg[:120]}"
    return out
