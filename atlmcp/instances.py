"""Instance management: list/info, create (from a template or from scratch), clone, settings, delete, backup."""
import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from . import core
from .core import (ATL_DIR, MARKER, inst_target, load_instance, mod_entries, read_json, save_instance,
                   guard_write, guard_closed, entry_project_id)

VANILLA_KEYS = ("id", "complianceLevel", "javaVersion", "arguments", "minecraftArguments", "type", "time", "releaseTime",
                "minimumLauncherVersion", "assetIndex", "assets", "downloads", "logging", "libraries", "mainClass")


# ------------------------------------------------------------------ read-only

def list_instances(a):
    out = []
    root = core.instances_dir()
    for d in sorted(root.iterdir()) if root.exists() else []:
        f = d / "instance.json"
        if not f.exists():
            continue
        try:
            data = read_json(f)
            mc, loader, lver = inst_target(data)
            l = data["launcher"]
            out.append({"folder": d.name, "name": l["name"], "minecraft": mc, "loader": loader, "loaderVersion": lver,
                        "pack": l.get("pack"), "packVersion": l.get("version"), "mods": len(mod_entries(data)),
                        "managed": core.is_managed(d), "lastPlayed": l.get("lastPlayed")})
        except Exception as e:
            out.append({"folder": d.name, "error": str(e)})
    return {"atlDir": str(ATL_DIR), "atlauncherRunning": core.atlauncher_running(), "instances": out}


def instance_info(a):
    folder, data = load_instance(a["instance"])
    mc, loader, lver = inst_target(data)
    l = data["launcher"]
    mods = [{"name": e.get("name"), "file": e.get("file"), "type": e.get("type"), "disabled": e.get("disabled", False),
             "version": e.get("version"), "modrinth": (e.get("modrinthProject") or {}).get("slug") or entry_project_id(e),
             "curseforge": e.get("curseForgeProjectId"), "userAdded": e.get("userAdded")}
            for e in mod_entries(data)] if a.get("include_mods", True) else None
    settings = {k: l.get(k) for k in ("requiredMemory", "maximumMemory", "permGen", "javaPath", "javaArguments",
                                      "javaRuntimeOverride", "account", "quickPlay", "enableCommands",
                                      "preLaunchCommand", "postExitCommand", "wrapperCommand", "checkForUpdates",
                                      "ignoreAllUpdates", "enableCurseForgeIntegration", "enableEditingMods")}
    return {"folder": str(folder), "name": l["name"], "pack": l.get("pack"), "packVersion": l.get("version"),
            "description": l.get("description"), "minecraft": mc, "loader": loader, "loaderVersion": lver,
            "java": (data.get("javaVersion") or {}).get("majorVersion"), "managed": core.is_managed(folder),
            "source": "curseforge" if l.get("curseForgeProject") else "modrinth" if l.get("modrinthProject")
            else "vanilla/custom", "settings": settings, "size": core.human(core.dir_size(folder)) if a.get("size") else None,
            "worlds": sorted(p.name for p in (folder / "saves").iterdir() if p.is_dir()) if (folder / "saves").exists() else [],
            "mods": mods}


def find_template(mc, loader, loader_version=None):
    best = None
    for root in core.TEMPLATE_ROOTS:
        if not root.exists():
            continue
        # Forge/NeoForge also need installer-made files that instance.json doesn't list; those only exist in the
        # template's own ATLauncher folder, so only same-folder templates are usable for them.
        if loader in ("forge", "neoforge") and root.parent.resolve() != ATL_DIR.resolve():
            continue
        for d in root.iterdir():
            f = d / "instance.json"
            if not f.exists():
                continue
            try:
                data = read_json(f)
            except Exception:
                continue
            tmc, tl, tv = inst_target(data)
            if tmc == mc and tl == loader and (loader_version is None or tv == loader_version):
                key = tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.\-+]", tv or "0"))
                if best is None or key > best[0]:
                    best = (key, d, data)
    return best


def templates(a):
    out = []
    for root in core.TEMPLATE_ROOTS:
        if not root.exists():
            continue
        for d in sorted(root.iterdir()):
            f = d / "instance.json"
            if f.exists():
                try:
                    mc, l, v = inst_target(read_json(f))
                    out.append({"from": str(d), "minecraft": mc, "loader": l, "loaderVersion": v})
                except Exception:
                    pass
    return out


# ------------------------------------------------------------------ game files (client jar, libraries, assets)

def library_allowed(lib):
    rules = lib.get("rules")
    if not rules:
        return True
    allowed = False
    for r in rules:
        osr = r.get("os")
        if osr and osr.get("name") and osr["name"] != "windows":
            continue
        if osr and osr.get("arch") and osr["arch"] not in ("x86_64", "x64", "amd64"):
            continue
        allowed = r["action"] == "allow"
    return allowed


def _copy_from_other_atl(rel, dest):
    """Installer-made files (no download URL) can come from the ATLauncher folder a template lives in."""
    for root in core.TEMPLATE_ROOTS:
        other = root.parent / "libraries" / rel
        if other.exists() and other.resolve() != dest.resolve():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(other, dest)
            return True
    return False


def ensure_game_files(data, assets=True):
    """Download what this instance needs into ATL_DIR (client jar, libraries, asset index/objects, log config)."""
    libs_dir = ATL_DIR / "libraries"
    got = {"libraries": 0, "assets": 0, "client": False, "missingNoUrl": []}
    mc = data["id"]
    client = libs_dir / f"net/minecraft/client/{mc}/client-{mc}.jar"
    dl = (data.get("downloads") or {}).get("client")
    if dl and not client.exists():
        core.download(dl["url"], client, dl.get("sha1"))
        got["client"] = True
    for lib in data.get("libraries", []):
        if not library_allowed(lib):
            continue
        art = (lib.get("downloads") or {}).get("artifact")
        if not art or not art.get("path"):
            continue
        dest = libs_dir / art["path"]
        if dest.exists():
            continue
        if art.get("url"):
            core.download(art["url"], dest, art.get("sha1") or None)
            got["libraries"] += 1
        elif _copy_from_other_atl(art["path"], dest):
            got["libraries"] += 1
        else:
            got["missingNoUrl"].append(art["path"])
    log = ((data.get("logging") or {}).get("client") or {}).get("file")
    if log:
        dest = ATL_DIR / "assets" / "log_configs" / log["id"]
        if not dest.exists():
            core.download(log["url"], dest, log.get("sha1"))
    if assets and data.get("assetIndex"):
        ai = data["assetIndex"]
        idx_path = ATL_DIR / "assets" / "indexes" / f"{ai['id']}.json"
        if not idx_path.exists():
            core.download(ai["url"], idx_path, ai.get("sha1"))
        index = read_json(idx_path)
        objs = ATL_DIR / "assets" / "objects"
        for obj in index.get("objects", {}).values():
            h = obj["hash"]
            dest = objs / h[:2] / h
            if not dest.exists():
                core.download(f"https://resources.download.minecraft.net/{h[:2]}/{h}", dest, h)
                got["assets"] += 1
    return got


# ------------------------------------------------------------------ launch data from scratch

def vanilla_json(mc):
    manifest = core.http("https://piston-meta.mojang.com/mc/game/version_manifest_v2.json")
    v = next((x for x in manifest["versions"] if x["id"] == mc), None)
    if v is None:
        raise LookupError(f"Minecraft {mc} not found in Mojang's version list")
    return core.http(v["url"])


def _maven_path(name):
    parts = name.split(":")
    group, artifact, ver = parts[0], parts[1], parts[2]
    classifier = ("-" + parts[3]) if len(parts) > 3 else ""
    ext = "jar"
    if "@" in ver:
        ver, ext = ver.split("@")
    return f"{group.replace('.', '/')}/{artifact}/{ver}/{artifact}-{ver}{classifier}.{ext}"


def _norm_lib(lib):
    """Give a library 'downloads.artifact' (ATLauncher's format) if it only has name + url (Fabric/Quilt meta)."""
    if (lib.get("downloads") or {}).get("artifact") or not lib.get("name"):
        return lib
    path = _maven_path(lib["name"])
    base = (lib.get("url") or "https://libraries.minecraft.net/").rstrip("/") + "/"
    art = {"path": path, "url": base + path}
    if lib.get("sha1"):
        art["sha1"] = lib["sha1"]
    if lib.get("size"):
        art["size"] = lib["size"]
    out = {"name": lib["name"], "downloads": {"artifact": art}}
    if lib.get("rules"):
        out["rules"] = lib["rules"]
    return out


def merge_loader(vanilla, prof):
    data = {k: copy.deepcopy(vanilla[k]) for k in VANILLA_KEYS if k in vanilla}
    names = {}
    libs = []
    for lib in [_norm_lib(l) for l in prof.get("libraries", [])] + data.get("libraries", []):
        key = ":".join(lib.get("name", "").split(":")[:2] + lib.get("name", "").split(":")[3:4])
        if key in names:
            continue  # loader's copy of a library wins over vanilla's
        names[key] = True
        libs.append(lib)
    data["libraries"] = libs
    data["mainClass"] = prof.get("mainClass", data["mainClass"])
    if prof.get("arguments"):
        args = data.setdefault("arguments", {"game": [], "jvm": []})
        args["game"] = args.get("game", []) + prof["arguments"].get("game", [])
        args["jvm"] = args.get("jvm", []) + prof["arguments"].get("jvm", [])
    return data


def latest_loader_version(mc, loader):
    if loader == "fabric":
        vs = core.http(f"https://meta.fabricmc.net/v2/versions/loader/{mc}")
        stable = [v for v in vs if v["loader"].get("stable")] or vs
        return stable[0]["loader"]["version"]
    if loader == "quilt":
        vs = core.http(f"https://meta.quiltmc.org/v3/versions/loader/{mc}")
        return vs[0]["loader"]["version"]
    if loader == "neoforge":
        xml = core.http("https://maven.neoforged.net/releases/net/neoforged/neoforge/maven-metadata.xml", raw=True)
        versions = [v.text for v in ET.fromstring(xml).iter("version")]
        parts = mc.split(".")
        prefix = (f"{parts[1]}.{parts[2] if len(parts) > 2 else 0}." if parts[0] == "1"
                  else f"{mc}." if len(parts) > 2 else f"{mc}.0.")
        cands = [v for v in versions if v.startswith(prefix)]
        stable = [v for v in cands if "beta" not in v and "alpha" not in v] or cands
        if not stable:
            raise LookupError(f"no NeoForge build for Minecraft {mc}")
        return stable[-1]
    if loader == "forge":
        promos = core.http("https://files.minecraftforge.net/net/minecraftforge/forge/promotions_slim.json")["promos"]
        v = promos.get(f"{mc}-recommended") or promos.get(f"{mc}-latest")
        if not v:
            raise LookupError(f"no Forge build for Minecraft {mc}")
        return v
    raise ValueError("unknown loader " + loader)


JDK_ROOTS = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / d
             for d in ("Java", "Eclipse Adoptium", "Microsoft", "Zulu", "Amazon Corretto", "BellSoft")]


def java_for(major, need_javac=False):
    """A Java executable for the given major version (or newer): ATL_JDK/JAVA_HOME, ATLauncher's runtimes, then
    installed JDKs. need_javac=True only accepts full JDKs (for building the validator)."""
    cands = []
    if core.ATL_JDK:
        cands.append(core.ATL_JDK / "bin" / "java.exe")
    rt = ATL_DIR / "runtimes" / "minecraft"
    if rt.exists() and not need_javac:
        for comp in rt.iterdir():
            for exe in comp.rglob("bin/java.exe"):
                cands.append(exe)
    for root in JDK_ROOTS:
        if root.exists():
            cands += [d / "bin" / "java.exe" for d in root.iterdir() if d.is_dir()]
    best = None
    for exe in cands:
        if not exe.exists() or (need_javac and not exe.with_name("javac.exe").exists()):
            continue
        ver = java_major(exe)
        if ver == major:
            return exe
        if ver and ver >= major and (best is None or ver < best[0]):
            best = (ver, exe)
    if best:
        return best[1]
    raise LookupError(f"no Java {major}+ found (ATLauncher runtimes or installed JDKs)")


_java_ver_cache = {}


def java_major(exe):
    exe = str(exe)
    if exe not in _java_ver_cache:
        rel = Path(exe).parents[1] / "release"
        v = None
        if rel.exists():
            m = re.search(r'JAVA_VERSION="(\d+)(?:\.(\d+))?', rel.read_text(errors="replace"))
            if m:
                v = int(m.group(2)) if m.group(1) == "1" else int(m.group(1))
        if v is None:
            try:
                out = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=30).stderr
                m = re.search(r'version "(\d+)(?:\.(\d+))?', out)
                v = (int(m.group(2)) if m.group(1) == "1" else int(m.group(1))) if m else None
            except Exception:
                v = None
        _java_ver_cache[exe] = v
    return _java_ver_cache[exe]


def run_installer(loader, mc, lver, vanilla):
    """Run the official Forge/NeoForge installer headless and return the merged launch data."""
    if loader == "neoforge":
        url = f"https://maven.neoforged.net/releases/net/neoforged/neoforge/{lver}/neoforge-{lver}-installer.jar"
        flag = "--install-client"
    else:
        url = (f"https://maven.minecraftforge.net/net/minecraftforge/forge/{mc}-{lver}/"
               f"forge-{mc}-{lver}-installer.jar")
        flag = "--installClient"
    work = Path(tempfile.mkdtemp(prefix="atl-installer-"))
    try:
        inst = work / "installer.jar"
        core.download(url, inst)
        mcdir = work / "mc"
        (mcdir / "versions" / mc).mkdir(parents=True)
        (mcdir / "launcher_profiles.json").write_text('{"profiles":{}}')
        (mcdir / "versions" / mc / f"{mc}.json").write_text(json.dumps(vanilla))
        # give the installer the client jar so it doesn't download it again
        client = ATL_DIR / "libraries" / f"net/minecraft/client/{mc}/client-{mc}.jar"
        if client.exists():
            shutil.copy(client, mcdir / "versions" / mc / f"{mc}.jar")
        java = java_for(int((vanilla.get("javaVersion") or {}).get("majorVersion", 17)))
        r = subprocess.run([str(java), "-jar", str(inst), flag, str(mcdir)], cwd=work, capture_output=True,
                           text=True, timeout=1800)
        prof_file = next((p for p in (mcdir / "versions").glob("*/*.json") if p.parent.name != mc), None)
        if r.returncode != 0 or prof_file is None:
            raise RuntimeError(f"{loader} installer failed (exit {r.returncode}): " + (r.stdout + r.stderr)[-1500:])
        prof = read_json(prof_file)
        # Same fix-up ATLauncher's NeoForgeLoader / Forge113Loader apply: the Minecraft jar is named client-<mc>.jar,
        # so the loader's module ignore list must name it that way.
        jvm = (prof.get("arguments") or {}).get("jvm") or []
        for i, arg in enumerate(jvm):
            if isinstance(arg, str) and arg.startswith("-DignoreList="):
                if loader == "neoforge":
                    jvm[i] = arg.replace("${version_name}.jar", "client-${version_name}.jar")
                elif int(lver.split(".")[0]) >= 37:
                    jvm[i] = f"{arg},client-{mc}.jar"
        # copy every library the installer produced into ATLauncher's libraries folder
        src_libs = mcdir / "libraries"
        dst_libs = ATL_DIR / "libraries"
        copied = 0
        for p in src_libs.rglob("*"):
            if p.is_file():
                dst = dst_libs / p.relative_to(src_libs)
                if not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, dst)
                    copied += 1
        return merge_loader(vanilla, prof), copied
    finally:
        shutil.rmtree(work, ignore_errors=True)


def build_launch_data(mc, loader, lver):
    vanilla = vanilla_json(mc)
    ensure_game_files(vanilla, assets=False)  # client jar first (installers want it)
    if loader == "vanilla":
        return {k: vanilla[k] for k in VANILLA_KEYS if k in vanilla}, None, 0
    lver = lver or latest_loader_version(mc, loader)
    if loader == "fabric":
        prof = core.http(f"https://meta.fabricmc.net/v2/versions/loader/{mc}/{lver}/profile/json")
        return merge_loader(vanilla, prof), lver, 0
    if loader == "quilt":
        prof = core.http(f"https://meta.quiltmc.org/v3/versions/loader/{mc}/{lver}/profile/json")
        return merge_loader(vanilla, prof), lver, 0
    data, copied = run_installer(loader, mc, lver, vanilla)
    return data, lver, copied


LOADER_TYPE_NAMES = {"neoforge": "NeoForge", "forge": "Forge", "fabric": "Fabric", "quilt": "Quilt"}


def new_launcher_section(name, mc, loader, lver, description, memory):
    l = {"name": name, "pack": "Minecraft", "description": description or "Modpack built with Claude",
         "packId": 0, "externalPackId": 0, "version": mc, "enableCurseForgeIntegration": True,
         "enableEditingMods": True, "requiredMemory": int(memory or 0), "requiredPermGen": 0, "quickPlay": {},
         "isDev": False, "isPlayable": True, "assetsMapToResources": False, "overridePaths": [],
         "checkForUpdates": True, "mods": [], "ignoredUpdates": [], "ignoreAllUpdates": False,
         "vanillaInstance": True, "numPlays": 0}
    if loader != "vanilla":
        l["loaderVersion"] = {"version": lver, "rawVersion": lver, "recommended": False,
                              "type": LOADER_TYPE_NAMES[loader], "downloadables": {}}
    return l


# ------------------------------------------------------------------ create / clone / settings / delete

def _folder_for(name):
    folder_name = re.sub(r"[^A-Za-z0-9]", "", name) or "Modpack"
    folder = core.instances_dir() / folder_name
    if folder.exists():
        raise FileExistsError(f"{folder} already exists")
    return folder


def _write_new(folder, data, extra_marker):
    for sub in ("mods", "config", "resourcepacks", "shaderpacks", "disabledmods", "jarmods"):
        (folder / sub).mkdir(parents=True, exist_ok=True)
    save_instance(folder, data)
    (folder / MARKER).write_text(json.dumps({"createdBy": "claude-modpack-tool",
                                             "created": time.strftime("%Y-%m-%d %H:%M:%S"), **extra_marker}, indent=1),
                                 encoding="utf-8")


def create_instance(a):
    mc, loader = a["minecraft"], a["loader"].lower()
    guard_closed(a)
    folder = _folder_for(a["name"])
    method = a.get("method", "auto")
    t = find_template(mc, loader, a.get("loader_version")) if method in ("auto", "template") and loader != "vanilla" else None
    if method == "template" and t is None:
        raise LookupError(f"no existing instance with Minecraft {mc} + {loader} to copy launch data from")
    if t is not None:
        _, src, tdata = t
        data = {k: copy.deepcopy(v) for k, v in tdata.items() if k != "launcher"}
        lver = inst_target(tdata)[2]
        origin = {"template": str(src)}
        copied = 0
    else:
        launch, lver, copied = build_launch_data(mc, loader, a.get("loader_version"))
        data = launch
        origin = {"builtFrom": "official metadata" + (" + installer" if loader in ("forge", "neoforge") else "")}
    data["uuid"] = str(uuid.uuid4())
    data["launcher"] = new_launcher_section(a["name"], mc, loader, lver, a.get("description"), a.get("memory_mb"))
    data = {"uuid": data.pop("uuid"), "launcher": data.pop("launcher"), **data}
    files = ensure_game_files(data, assets=a.get("download_assets", True))
    _write_new(folder, data, origin)
    return {"created": str(folder), "name": a["name"], "minecraft": mc, "loader": loader, "loaderVersion": lver,
            **origin, "downloaded": files, "installerLibrariesCopied": copied}


def clone_instance(a):
    src, data = load_instance(a["instance"])
    guard_closed(a)
    folder = _folder_for(a["name"])
    skip = set(a.get("exclude", ["logs", "crash-reports", "screenshots"]))
    if not a.get("include_saves", False):
        skip.add("saves")
    shutil.copytree(src, folder, ignore=lambda d, names: [n for n in names if Path(d) == src and (n in skip or n == MARKER)])
    data["uuid"] = str(uuid.uuid4())
    data["launcher"]["name"] = a["name"]
    for k in ("lastPlayed",):
        data["launcher"].pop(k, None)
    data["launcher"]["numPlays"] = 0
    save_instance(folder, data)
    (folder / MARKER).write_text(json.dumps({"createdBy": "claude-modpack-tool", "clonedFrom": str(src),
                                             "created": time.strftime("%Y-%m-%d %H:%M:%S")}, indent=1), encoding="utf-8")
    return {"cloned": str(src), "to": str(folder), "name": a["name"], "savesCopied": "saves" not in skip,
            "size": core.human(core.dir_size(folder))}


SETTABLE = {"name": str, "description": str, "requiredMemory": int, "maximumMemory": int, "permGen": int,
            "javaPath": str, "javaArguments": str, "javaRuntimeOverride": str, "enableCommands": bool,
            "preLaunchCommand": str, "postExitCommand": str, "wrapperCommand": str, "checkForUpdates": bool,
            "ignoreAllUpdates": bool, "enableCurseForgeIntegration": bool, "enableEditingMods": bool,
            "quickPlay": dict, "useJavaProvidedByMinecraft": bool, "disableLegacyLaunching": bool,
            "useSystemGlfw": bool, "useSystemOpenAl": bool}


def set_instance(a):
    """Change per-instance launcher settings (memory, Java, name, quick play, ...). null removes a setting."""
    folder, data = load_instance(a["instance"])
    guard_write(folder, a)
    l = data["launcher"]
    changed = {}
    for k, v in (a.get("settings") or {}).items():
        if k not in SETTABLE:
            raise ValueError(f"unknown setting {k}; allowed: {sorted(SETTABLE)}")
        if v is None:
            l.pop(k, None)
        else:
            l[k] = SETTABLE[k](v) if SETTABLE[k] in (int, str, bool) else v
        changed[k] = v
    save_instance(folder, data)
    return {"instance": l["name"], "changed": changed}


def set_icon(a):
    folder, _ = load_instance(a["instance"])
    guard_write(folder, a, need_closed=False)
    src = Path(a["image"])
    if src.suffix.lower() != ".png":
        raise ValueError("icon must be a .png")
    shutil.copy(src, folder / "instance.png")
    return {"icon": str(folder / "instance.png")}


def delete_instance(a):
    folder, data = load_instance(a["instance"])
    guard_write(folder, a)
    if not a.get("confirm"):
        return {"deleted": False, "note": f"pass confirm=true to move '{data['launcher']['name']}' to {core.trash_dir()}"}
    dest = core.move_to_trash(folder)
    return {"deleted": data["launcher"]["name"], "movedTo": str(dest), "note": "recoverable: move it back into instances"}


def backup_instance(a):
    """Zip an instance (or parts of it) into ATL_DIR/backups. Reads only."""
    folder, data = load_instance(a["instance"])
    parts = a.get("parts") or ["config", "defaultconfigs", "kubejs", "saves", "options.txt", "instance.json", "mods",
                               "resourcepacks", "shaderpacks"]
    out = ATL_DIR / "backups" / f"{folder.name}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for part in parts:
            p = folder / part
            if p.is_file():
                z.write(p, part)
                n += 1
            elif p.is_dir():
                for f in p.rglob("*"):
                    if f.is_file():
                        z.write(f, f.relative_to(folder).as_posix())
                        n += 1
    return {"backup": str(out), "files": n, "size": core.human(out.stat().st_size)}


def restore_backup(a):
    folder, data = load_instance(a["instance"])
    guard_write(folder, a)
    zp = Path(a["backup"])
    with zipfile.ZipFile(zp) as z:
        names = [n for n in z.namelist() if not n.endswith("/")]
        for n in names:
            if n == "instance.json" and not a.get("restore_instance_json"):
                continue
            dest = core.safe_path(folder, n, allow_instance_json=True)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(n) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
    return {"restored": len(names), "into": str(folder)}


def change_loader_version(a):
    """Switch an instance to another loader version (mods and files stay)."""
    folder, data = load_instance(a["instance"])
    guard_write(folder, a)
    mc, loader, old = inst_target(data)
    lver = a.get("loader_version") or latest_loader_version(mc, loader)
    t = find_template(mc, loader, lver)
    if t:
        launch = {k: v for k, v in t[2].items() if k not in ("launcher", "uuid")}
    else:
        launch, lver, _ = build_launch_data(mc, loader, lver)
    for k in VANILLA_KEYS:
        data.pop(k, None)
    data.update(launch)
    data["launcher"]["loaderVersion"] = new_launcher_section("", mc, loader, lver, "", 0)["loaderVersion"]
    ensure_game_files(data, assets=False)
    save_instance(folder, data)
    return {"instance": data["launcher"]["name"], "loader": loader, "from": old, "to": lver,
            "launchDataFrom": str(t[1]) if t else "installer/metadata"}


def repair_files(a):
    """Download any missing client jar, libraries, assets and log config for an instance (safe for any instance)."""
    folder, data = load_instance(a["instance"])
    return ensure_game_files(data, assets=a.get("assets", True))
