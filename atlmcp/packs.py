"""Whole modpacks (.mrpack install/export), launcher settings, and ATLauncher compatibility checks."""
import json
import re
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

from . import core, instances, modrinth as mr
from .core import ATL_DIR, TYPE_DIRS, inst_target, load_instance, mod_entries, save_instance, slim, guard_closed
from .mods import entry_from_modrinth

LOADER_FROM_ID = {"neoforge": "neoforge", "forge": "forge", "fabric-loader": "fabric", "quilt-loader": "quilt"}


# ------------------------------------------------------------------ .mrpack

def export_mrpack(a):
    folder, data = load_instance(a["instance"])
    mc, loader, lver = inst_target(data)
    out = Path(a.get("output") or (ATL_DIR / "exports" / f"{folder.name}-{a.get('version', '1.0.0')}.mrpack"))
    out.parent.mkdir(parents=True, exist_ok=True)
    files, bundled = [], []
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for e in mod_entries(data):
            if e.get("disabled"):
                continue
            v = e.get("modrinthVersion")
            local = core.entry_path(folder, e)
            rel = f"{TYPE_DIRS.get(e.get('type', 'mods'))}/{e['file']}"
            f = next((x for x in (v or {}).get("files", []) if x.get("filename") == e["file"]), None)
            if f:
                p = e.get("modrinthProject") or {}
                env = {"client": "required" if p.get("client_side") != "unsupported" else "unsupported",
                       "server": "required" if p.get("server_side") != "unsupported" else "unsupported"}
                files.append({"path": rel, "hashes": {"sha1": f["hashes"]["sha1"], "sha512": f["hashes"]["sha512"]},
                              "env": env, "downloads": [f["url"]], "fileSize": f["size"]})
            elif local.exists():
                z.write(local, "overrides/" + rel)
                bundled.append(rel)
        for sub in a.get("include", ["config", "defaultconfigs", "kubejs", "resourcepacks", "shaderpacks", "global_packs"]):
            base = folder / sub
            if not base.exists():
                continue
            for p in base.rglob("*"):
                rel = p.relative_to(folder).as_posix()
                if p.is_file() and not any(x["path"] == rel for x in files) and rel not in bundled:
                    z.write(p, "overrides/" + rel)
        if a.get("include_options") and (folder / "options.txt").exists():
            z.write(folder / "options.txt", "overrides/options.txt")
        index = {"formatVersion": 1, "game": "minecraft", "versionId": a.get("version", "1.0.0"),
                 "name": data["launcher"]["name"], "summary": data["launcher"].get("description") or "",
                 "files": files, "dependencies": {"minecraft": mc}}
        if loader in core.LOADER_IDS and lver:
            index["dependencies"][core.LOADER_IDS[loader]] = lver
        z.writestr("modrinth.index.json", json.dumps(index, indent=1))
    return {"output": str(out), "modrinthFiles": len(files), "bundledJars": bundled,
            "note": "bundled jars are included directly; only share packs whose mod licenses allow it"}


def install_mrpack(a):
    """Install a Modrinth modpack (.mrpack file, URL, or Modrinth modpack project) as a new instance."""
    guard_closed(a)
    src = a["source"]
    mp_project = mp_version = None
    tmp = ATL_DIR / "temp" / "claude-mrpack"
    tmp.mkdir(parents=True, exist_ok=True)
    if Path(src).exists():
        pack = Path(src)
    elif src.startswith(("http://", "https://")):
        pack = tmp / "pack.mrpack"
        core.download(src, pack)
    else:
        mp_project = mr.project(src)
        if mp_project["project_type"] != "modpack":
            raise ValueError(f"{src} is a {mp_project['project_type']}, not a modpack")
        vs = mr.get(f"/project/{mp_project['id']}/version",
                    game_versions=[a["minecraft"]] if a.get("minecraft") else None)
        mp_version = next((v for v in vs if v["id"] == a.get("version") or v["version_number"] == a.get("version")), None) \
            if a.get("version") else mr.pick_version(vs, a.get("allow_prerelease", False))
        if not mp_version:
            raise LookupError("no matching modpack version")
        f = mr.primary_file(mp_version)
        pack = tmp / f["filename"]
        core.download(f["url"], pack, f["hashes"]["sha1"])
    with zipfile.ZipFile(pack) as z:
        index = json.loads(z.read("modrinth.index.json"))
        deps = index["dependencies"]
        mc = deps["minecraft"]
        loader, lver = "vanilla", None
        for k, v in deps.items():
            if k in LOADER_FROM_ID:
                loader, lver = LOADER_FROM_ID[k], v
        name = a.get("name") or index.get("name") or pack.stem
        created = instances.create_instance({"name": name, "minecraft": mc, "loader": loader, "loader_version": lver,
                                             "description": index.get("summary"), "ignore_running": a.get("ignore_running"),
                                             "memory_mb": a.get("memory_mb"), "download_assets": True})
        folder = Path(created["created"])
        # files from the index
        skipped, by_hash = [], {}
        for f in index.get("files", []):
            env = (f.get("env") or {}).get("client", "required")
            if env == "unsupported" or (env == "optional" and not a.get("include_optional", True)):
                skipped.append(f["path"])
                continue
            dest = core.safe_path(folder, f["path"])
            core.download(f["downloads"][0], dest, f["hashes"].get("sha1"))
            by_hash[f["hashes"]["sha1"]] = f["path"]
        # overrides, then client-overrides on top
        for prefix in ("overrides/", "client-overrides/"):
            for n in z.namelist():
                if n.startswith(prefix) and not n.endswith("/"):
                    dest = core.safe_path(folder, n[len(prefix):])
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(n) as s, open(dest, "wb") as o:
                        shutil.copyfileobj(s, o)
    folder, data = load_instance(folder.name)
    known = mr.versions_by_hash(list(by_hash)) if by_hash else {}
    mr.projects([v["project_id"] for v in known.values()])
    types = {v: k for k, v in TYPE_DIRS.items()}
    for h, rel in by_hash.items():
        top, fname = rel.split("/", 1)[0], rel.split("/")[-1]
        t = types.get(top)
        if not t or "/" in rel[len(top) + 1:]:
            continue
        v = known.get(h)
        if v:
            f = next((x for x in v["files"] if x["hashes"]["sha1"] == h), mr.primary_file(v))
            e = entry_from_modrinth(mr.project(v["project_id"]), v, f, t)
            e["file"] = fname
            e["userAdded"] = False
        else:
            e = {"name": fname, "version": "Unknown", "optional": False, "file": fname, "type": t, "disabled": False,
                 "userAdded": False, "wasSelected": True, "skipped": False}
        mod_entries(data).append(e)
    l = data["launcher"]
    l["pack"] = index.get("name") or name
    l["version"] = index.get("versionId") or mc
    if mp_project:
        l["modrinthProject"] = slim(mp_project)
        l["modrinthVersion"] = slim(mp_version)
        l["modrinthManifest"] = index
        l["vanillaInstance"] = False
    save_instance(folder, data)
    if mp_project:
        core.update_marker(folder, pack={"source": "modrinth", "id": mp_project["id"], "version": mp_version["id"],
                                         "versionName": mp_version["version_number"]})
    return {"installed": l["name"], "folder": str(folder), "minecraft": mc, "loader": loader, "loaderVersion": lver,
            "files": len(by_hash), "skippedServerOnly": skipped[:20], "launchData": {k: created.get(k) for k in ("template", "builtFrom")}}


# ------------------------------------------------------------------ launcher settings

def launcher_settings(a):
    p = ATL_DIR / "configs" / "ATLauncher.json"
    data = core.read_json(p)
    changes = a.get("set") or {}
    if changes:
        guard_closed(a)
        for k, v in changes.items():
            if k in core.SECRET_SETTINGS or "account" in k.lower() or "token" in k.lower():
                raise PermissionError(f"setting {k} is not changed by this tool")
            if k not in data and not a.get("allow_new"):
                raise ValueError(f"unknown setting {k}")
            data[k] = v
        shutil.copy2(p, p.with_suffix(".json.claude-backup"))
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    keys = a.get("keys")
    return {k: v for k, v in data.items() if k not in core.SECRET_SETTINGS and (not keys or k in keys)}


# ------------------------------------------------------------------ compatibility with ATLauncher updates

CLONE = core.ATL_SOURCE
VALIDATOR = core.VALIDATOR_DIR


def _installed_version():
    logs = sorted((ATL_DIR / "logs").glob("*.log"), key=lambda p: p.stat().st_mtime) if (ATL_DIR / "logs").exists() else []
    for p in reversed(logs[-5:]):
        m = re.search(r"ATLauncher Version: ([0-9][^\s]*)", p.read_text(encoding="utf-8", errors="replace")[:20000])
        if m:
            return m.group(1)
    exe = ATL_DIR / "ATLauncher.exe"
    if exe.exists():
        r = subprocess.run(["powershell", "-NoProfile", "-Command", f"(Get-Item '{exe}').VersionInfo.ProductVersion"],
                           capture_output=True, text=True, timeout=20)
        return r.stdout.strip() or None
    return None


def _clone_version():
    f = CLONE / "src" / "main" / "resources" / "version"
    v = f.read_text().strip() if f.exists() else None
    r = subprocess.run(["git", "-C", str(CLONE), "log", "-1", "--format=%h %cs"], capture_output=True, text=True)
    return v, r.stdout.strip()


def validate(a):
    folder, _ = load_instance(a["instance"])
    return _run_validator([folder])


def _run_validator(folders):
    java = instances.java_for(17)
    if not (VALIDATOR / "classpath.txt").exists():
        raise LookupError("validator not set up yet: run `python atl_modpack_mcp.py --setup-validator` once")
    cp = (VALIDATOR / "classpath.txt").read_text(encoding="utf-8").strip()
    r = subprocess.run([str(java), "-cp", f"{VALIDATOR};{cp}", "ValidateInstance", *map(str, folders)],
                       capture_output=True, text=True, timeout=300)
    lines = [l for l in (r.stdout + r.stderr).splitlines() if l.startswith(("OK ", "FAIL "))]
    return {"atlauncherCanLoad": r.returncode == 0, "result": lines or (r.stdout + r.stderr)[-1500:]}


def compat(a):
    """Compare the installed ATLauncher with the clone the validator is built from; refresh=true updates and rebuilds it."""
    out = {"installedATLauncher": _installed_version()}
    cv, commit = _clone_version()
    out["validatorBuiltFrom"] = {"version": cv, "commit": commit}
    if a.get("refresh"):
        java_home = str(instances.java_for(17, need_javac=True).parents[1])
        steps = []
        if not (CLONE / ".git").exists():
            CLONE.parent.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["git", "clone", "--depth", "1", "https://github.com/ATLauncher/ATLauncher.git", str(CLONE)],
                               capture_output=True, text=True, timeout=900)
            steps.append(("git clone", r.returncode, (r.stdout + r.stderr)[-300:]))
        else:
            r = subprocess.run(["git", "-C", str(CLONE), "pull", "--ff-only"], capture_output=True, text=True, timeout=300)
            steps.append(("git pull", r.returncode, (r.stdout + r.stderr)[-300:]))
        env = {**__import__("os").environ, "JAVA_HOME": java_home}
        r = subprocess.run(["cmd", "/c", str(CLONE / "gradlew.bat"), "classes", "-q"], cwd=CLONE, capture_output=True, text=True,
                           timeout=1800, env=env)
        steps.append(("build", r.returncode, (r.stdout + r.stderr)[-500:]))
        init = CLONE / "build" / "claude-printcp.gradle"   # passed as a relative path: cmd mangles several quoted args
        init.parent.mkdir(exist_ok=True)
        init.write_text("allprojects { tasks.register('printCp') { doLast { println 'CP=' + sourceSets.main.runtimeClasspath.asPath } } }\n")
        r = subprocess.run(["cmd", "/c", str(CLONE / "gradlew.bat"), "-q", "-I", "build/claude-printcp.gradle", ":printCp"],
                           cwd=CLONE, capture_output=True, text=True, timeout=600, env=env)
        cp = next((l[3:] for l in r.stdout.splitlines() if l.startswith("CP=")), None)
        if cp:
            (VALIDATOR / "classpath.txt").write_text(cp, encoding="utf-8")
        if cp:
            r = subprocess.run([str(Path(java_home) / "bin" / "javac.exe"), "-proc:none", "--release", "17", "-cp", cp, "-d", str(VALIDATOR),
                                str(VALIDATOR / "ValidateInstance.java")], capture_output=True, text=True, timeout=300)
            steps.append(("validator", r.returncode, (r.stdout + r.stderr)[-500:]))
        else:
            steps.append(("validator", 1, "could not read ATLauncher's classpath; kept the previous validator"))
        out["refresh"] = [{"step": s, "exit": c, "output": o} for s, c, o in steps]
        out["validatorBuiltFrom"] = dict(zip(("version", "commit"), _clone_version()))
    if not (VALIDATOR / "classpath.txt").exists():
        out["validation"] = "validator not set up yet: run with --setup-validator (or atl_compat refresh=true)"
        return out
    managed = [d for d in core.instances_dir().iterdir() if (d / "instance.json").exists()] if core.instances_dir().exists() else []
    if a.get("all_instances"):
        targets = managed
    else:
        targets = [d for d in managed if core.is_managed(d)]
    out["validation"] = _run_validator(targets) if targets else "no instances to validate"
    iv, cv2 = out["installedATLauncher"], out["validatorBuiltFrom"].get("version")
    if iv and cv2 and iv.split(".")[:3] != cv2.split(".")[:3]:
        out["advice"] = ("The installed ATLauncher and the validator's source differ; run atl_compat refresh=true so the "
                         "format check uses the current ATLauncher code.")
    return out


# ------------------------------------------------------------------ more export formats

def export_curseforge(a):
    """CurseForge modpack zip: manifest.json (mods known to CurseForge as references) + overrides (everything else)."""
    folder, data = load_instance(a["instance"])
    mc, loader, lver = inst_target(data)
    out = Path(a.get("output") or (ATL_DIR / "exports" / f"{folder.name}-{a.get('version', '1.0.0')}-curseforge.zip"))
    out.parent.mkdir(parents=True, exist_ok=True)
    files, bundled = [], []
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for e in mod_entries(data):
            if e.get("disabled"):
                continue
            local = core.entry_path(folder, e)
            rel = f"{TYPE_DIRS.get(e.get('type', 'mods'))}/{e['file']}"
            if e.get("curseForgeProjectId") and e.get("curseForgeFileId"):
                files.append({"projectID": int(e["curseForgeProjectId"]), "fileID": int(e["curseForgeFileId"]), "required": True})
            elif local.exists():
                z.write(local, "overrides/" + rel)
                bundled.append(rel)
        for sub in a.get("include", ["config", "defaultconfigs", "kubejs", "resourcepacks", "shaderpacks", "global_packs"]):
            base = folder / sub
            for p in (base.rglob("*") if base.exists() else []):
                rel = p.relative_to(folder).as_posix()
                if p.is_file() and rel not in bundled and not any(
                        rel == f"{TYPE_DIRS.get(e.get('type', 'mods'))}/{e['file']}" for e in mod_entries(data) if e.get("curseForgeProjectId")):
                    z.write(p, "overrides/" + rel)
        loaders = [{"id": f"{loader}-{lver}", "primary": True}] if loader in ("forge", "neoforge", "fabric", "quilt") and lver else []
        z.writestr("manifest.json", json.dumps({
            "minecraft": {"version": mc, "modLoaders": loaders}, "manifestType": "minecraftModpack", "manifestVersion": 1,
            "name": data["launcher"]["name"], "version": a.get("version", "1.0.0"), "author": a.get("author", ""),
            "files": files, "overrides": "overrides"}, indent=1))
    return {"output": str(out), "curseforgeMods": len(files), "bundledJars": bundled,
            "note": "bundled jars are included directly; only share packs whose mod licenses allow it"}


MMC_UID = {"forge": "net.minecraftforge", "neoforge": "net.neoforged", "fabric": "net.fabricmc.fabric-loader",
           "quilt": "org.quiltmc.quilt-loader"}


def export_multimc(a):
    """MultiMC / Prism Launcher instance zip (instance.cfg, mmc-pack.json, .minecraft)."""
    folder, data = load_instance(a["instance"])
    mc, loader, lver = inst_target(data)
    out = Path(a.get("output") or (ATL_DIR / "exports" / f"{folder.name}-multimc.zip"))
    out.parent.mkdir(parents=True, exist_ok=True)
    l = data["launcher"]
    comps = [{"uid": "net.minecraft", "version": mc, "important": True}]
    if loader in MMC_UID and lver:
        comps.append({"uid": MMC_UID[loader], "version": lver})
    skip = set(a.get("exclude", ["logs", "crash-reports", "screenshots", "backups", "instance.json", "instance.png",
                                  core.MARKER, "bin", "disabledmods"]))
    if not a.get("include_saves"):
        skip.add("saves")
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        mem = l.get("maximumMemory") or l.get("requiredMemory") or 4096
        z.writestr("instance.cfg", "InstanceType=OneSix\nname=%s\nMaxMemAlloc=%d\nOverrideMemory=true\n%s" % (
            l["name"], int(mem), ("JvmArgs=%s\nOverrideJavaArgs=true\n" % l["javaArguments"]) if l.get("javaArguments") else ""))
        z.writestr("mmc-pack.json", json.dumps({"components": comps, "formatVersion": 1}, indent=1))
        for p in folder.rglob("*"):
            rel = p.relative_to(folder)
            if not p.is_file() or rel.parts[0] in skip:
                continue
            z.write(p, ".minecraft/" + rel.as_posix())
            n += 1
    return {"output": str(out), "files": n, "components": comps}


# ------------------------------------------------------------------ pack updates

def _origin(folder, data):
    m = core.read_json(folder / core.MARKER) if (folder / core.MARKER).exists() else {}
    if m.get("pack"):
        return m["pack"]
    l = data["launcher"]
    if l.get("modrinthProject") and l.get("modrinthVersion"):
        return {"source": "modrinth", "id": l["modrinthProject"]["id"], "version": l["modrinthVersion"]["id"],
                "versionName": l["modrinthVersion"].get("version_number")}
    if l.get("curseForgeProject") and l.get("curseForgeFile"):
        return {"source": "curseforge", "id": l["curseForgeProject"]["id"], "version": l["curseForgeFile"]["id"],
                "versionName": l["curseForgeFile"].get("displayName")}
    if l.get("packId"):
        return {"source": "atlauncher", "id": l["packId"], "version": l.get("version"), "versionName": l.get("version")}
    return None


def check_pack_update(a):
    from . import platforms
    folder, data = load_instance(a["instance"])
    o = _origin(folder, data)
    if not o:
        return {"pack": None, "note": "not installed from a modpack source (custom instance): use atl_updates for its mods"}
    mc = data["id"]
    vs = platforms.pack_versions({"source": o["source"], "id": o["id"], "limit": 60, "minecraft": mc})
    if o["source"] == "modrinth":
        vs = [v for v in vs if mc in v["minecraft"]]
    elif o["source"] == "ftb":
        vs = [v for v in vs if v["targets"].get("minecraft") == mc]
    elif o["source"] == "curseforge":
        vs = [v for v in vs if mc in v["minecraft"]]
    elif o["source"] == "atlauncher":
        vs = [v for v in vs if v.get("minecraft") == mc]
    latest = vs[0] if vs else None
    newer = bool(latest) and str(latest["id"]) != str(o.get("version")) and latest.get("name", latest["id"]) != o.get("versionName")
    return {"pack": o, "latest": latest, "updateAvailable": newer}


KEEP_ON_UPDATE = ["saves", "options.txt", "servers.dat", "screenshots", "journeymap", "XaeroWaypoints", "XaeroWorldMap",
                  "schematics", "backups", "logs", "crash-reports", "local"]


def update_pack(a):
    """Update a modpack instance: install the new version alongside, carry over worlds, settings and user-added mods,
    then swap it in. The old version goes to the trash folder (recoverable)."""
    from . import platforms
    folder, data = load_instance(a["instance"])
    core.guard_write(folder, a)
    o = _origin(folder, data)
    if not o:
        raise LookupError("this instance wasn't installed from a modpack source")
    info = check_pack_update(a)
    target = a.get("version") or (info["latest"] or {}).get("id")
    if not a.get("version") and not info.get("updateAvailable"):
        return {"updated": False, "note": "already on the latest version", "pack": o}
    tmp_name = f"{data['launcher']['name']} update {time.strftime('%H%M%S')}"
    res = platforms.install_pack({"source": o["source"], "id": o["id"], "version": target, "name": tmp_name,
                                  "ignore_running": a.get("ignore_running")})
    new = Path(res["folder"])
    moved = []
    for item in KEEP_ON_UPDATE + list(a.get("keep", [])):
        src = folder / item
        if src.exists():
            dst = new / item
            if dst.exists():
                shutil.rmtree(dst) if dst.is_dir() else dst.unlink()
            shutil.move(str(src), str(dst))
            moved.append(item)
    _, ndata = load_instance(new.name)
    carried = []
    for e in mod_entries(data):
        if e.get("userAdded") and not any(x.get("file") == e.get("file") for x in mod_entries(ndata)):
            src = core.entry_path(folder, e)
            if src.exists():
                dst = core.entry_path(new, e)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                mod_entries(ndata).append(e)
                carried.append(e.get("name"))
    l, nl = data["launcher"], ndata["launcher"]
    nl["name"] = l["name"]
    for k in ("requiredMemory", "maximumMemory", "javaArguments", "javaPath", "javaRuntimeOverride", "quickPlay", "account"):
        if l.get(k) is not None:
            nl[k] = l[k]
    ndata["uuid"] = data.get("uuid", ndata.get("uuid"))
    save_instance(new, ndata)
    old_trash = core.move_to_trash(folder)
    shutil.move(str(new), str(folder))
    return {"updated": True, "from": o.get("versionName"), "to": res.get("version") or target, "keptFromOld": moved,
            "userModsCarriedOver": carried, "oldVersionAt": str(old_trash), "install": {k: res.get(k) for k in ("failed", "manualDownloads")}}
