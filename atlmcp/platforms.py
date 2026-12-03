"""Every pack/mod source ATLauncher itself uses: Modrinth, CurseForge, FTB, Technic and ATLauncher's own packs.
Unified search, pack versions, and installing packs from any of them (plus CurseForge/MultiMC zip files)."""
import json
import os
import re
import shutil
import time
import urllib.parse
import zipfile
from pathlib import Path

from . import core, instances, modrinth as mr
from .core import ATL_DIR, TYPE_DIRS, inst_target, load_instance, mod_entries, save_instance, slim, guard_closed
from .mods import entry_from_modrinth

FTB_API = "https://api.feed-the-beast.com/v1/modpacks/public"
TECHNIC_API = "https://api.technicpack.net"
ATL_CDN = os.environ.get("ATL_CDN", "https://download.nodecdn.net/containers/atl")
CF_API = "https://api.curseforge.com/v1"
CF_KEY = os.environ.get("CURSEFORGE_API_KEY")  # the user's own key; ATLauncher's built-in key is never used
CF_CLASS = {"mod": 6, "modpack": 4471, "resourcepack": 12, "shader": 6552, "world": 17}
CF_LOADER = {"forge": 1, "fabric": 4, "quilt": 5, "neoforge": 6}
CF_LOADER_NAME = {v: k for k, v in CF_LOADER.items()}
SOURCES = ("modrinth", "curseforge", "ftb", "technic", "atlauncher")
NO_CF_KEY = ("CurseForge needs an API key. Get a free one at https://console.curseforge.com (API keys), then add "
             "\"CURSEFORGE_API_KEY\" to this server's env in .mcp.json. ATLauncher's own key is not used by this tool.")


# ------------------------------------------------------------------ low-level clients

def cf(path, method="GET", body=None, **query):
    if not CF_KEY:
        raise PermissionError(NO_CF_KEY)
    q = {k: v for k, v in query.items() if v is not None}
    url = CF_API + path + ("?" + urllib.parse.urlencode(q) if q else "")
    return core.http(url, data=body, headers={"x-api-key": CF_KEY})


def ftb(path):
    return core.http(FTB_API + path)


def technic(path, **query):
    query.setdefault("build", 999)
    return core.http(TECHNIC_API + path + "?" + urllib.parse.urlencode(query))


def atl_packs():
    """ATLauncher's pack list: the launcher's cached copy if present, else the CDN."""
    p = ATL_DIR / "configs" / "json" / "packsnew.json"
    if p.exists():
        return core.read_json(p)
    return core.http(f"{ATL_CDN}/launcher/json/packsnew.json")


def atl_safe(name):
    return re.sub(r"[^A-Za-z0-9]", "", name)


# ------------------------------------------------------------------ unified search

def search(a):
    q = a.get("query", "")
    ptype = a.get("type", "modpack")
    mc = a.get("minecraft")
    loader = (a.get("loader") or "").lower() or None
    limit = int(a.get("limit", 8))
    sources = a.get("sources") or list(SOURCES)
    out, errors = {}, {}
    for src in sources:
        try:
            if src == "modrinth":
                facets = [[f"project_type:{ptype}"]] + ([[f"versions:{mc}"]] if mc else []) + \
                         ([[f"categories:{loader}"]] if loader and ptype in ("mod", "modpack") else [])
                r = mr.get("/search", query=q, facets=facets, limit=limit, index=a.get("sort", "relevance"))
                out[src] = [{"id": h["project_id"], "slug": h["slug"], "name": h["title"], "summary": h["description"],
                             "downloads": h["downloads"], "minecraft": h.get("versions", [])[-3:],
                             "loaders": [c for c in h.get("categories", []) if c in CF_LOADER], "url": f"https://modrinth.com/{ptype}/{h['slug']}"}
                            for h in r["hits"]]
            elif src == "curseforge":
                r = cf("/mods/search", gameId=432, classId=CF_CLASS.get(ptype, 6), searchFilter=q, gameVersion=mc,
                       modLoaderType=CF_LOADER.get(loader) if loader else None, sortField=2, sortOrder="desc", pageSize=limit)
                out[src] = [{"id": m["id"], "slug": m["slug"], "name": m["name"], "summary": m.get("summary"),
                             "downloads": m.get("downloadCount"), "minecraft": sorted({v for f in m.get("latestFilesIndexes", [])
                                                                                      for v in [f.get("gameVersion")] if v})[-3:],
                             "url": (m.get("links") or {}).get("websiteUrl")} for m in r["data"]]
            elif src == "ftb" and ptype == "modpack":
                ids = ftb(f"/modpack/search/{limit}?term={urllib.parse.quote(q)}").get("packs", [])[:limit]
                res = []
                for i in ids:
                    p = ftb(f"/modpack/{i}")
                    v = (p.get("versions") or [{}])[-1]
                    t = {x["name"]: x["version"] for x in v.get("targets", [])}
                    if mc and t.get("minecraft") != mc:
                        continue
                    res.append({"id": p["id"], "slug": p.get("slug"), "name": p["name"], "summary": p.get("synopsis"),
                                "installs": p.get("installs"), "minecraft": t.get("minecraft"),
                                "loader": next((k for k in t if k in CF_LOADER), None), "latest": v.get("name")})
                out[src] = res
            elif src == "technic" and ptype == "modpack":
                r = technic("/search", q=q)
                out[src] = [{"id": m["slug"], "name": m["name"], "url": m.get("url")} for m in r.get("modpacks", [])[:limit]]
            elif src == "atlauncher" and ptype == "modpack":
                ql = q.lower()
                res = []
                for p in atl_packs():
                    if p.get("type") != "public" or not p.get("versions"):
                        continue
                    if ql and ql not in p["name"].lower() and ql not in (p.get("description") or "").lower():
                        continue
                    if mc and not any(v.get("minecraft") == mc for v in p["versions"]):
                        continue
                    res.append({"id": p["id"], "name": p["name"], "summary": (p.get("description") or "")[:200],
                                "minecraft": p["versions"][0].get("minecraft"), "latest": p["versions"][0].get("version")})
                    if len(res) >= limit:
                        break
                out[src] = res
        except PermissionError as e:
            errors[src] = str(e)
        except Exception as e:
            errors[src] = f"{type(e).__name__}: {e}"
    return {"type": ptype, "results": out, "unavailable": errors or None}


def pack_versions(a):
    src, pid = a["source"], str(a["id"])
    if src == "modrinth":
        vs = mr.get(f"/project/{pid}/version", game_versions=[a["minecraft"]] if a.get("minecraft") else None)
        return [{"id": v["id"], "name": v["version_number"], "minecraft": v["game_versions"], "loaders": v["loaders"],
                 "type": v["version_type"], "released": v["date_published"][:10]} for v in vs[:int(a.get("limit", 20))]]
    if src == "curseforge":
        r = cf(f"/mods/{pid}/files", pageSize=int(a.get("limit", 20)))
        return [{"id": f["id"], "name": f["displayName"], "minecraft": [g for g in f["gameVersions"] if g[0].isdigit()],
                 "released": f["fileDate"][:10], "serverPack": f.get("serverPackFileId")} for f in r["data"]]
    if src == "ftb":
        p = ftb(f"/modpack/{pid}")
        return [{"id": v["id"], "name": v["name"], "type": v.get("type"),
                 "targets": {t["name"]: t["version"] for t in v.get("targets", [])}} for v in reversed(p.get("versions", []))][:int(a.get("limit", 20))]
    if src == "technic":
        p = technic(f"/modpack/{pid}")
        return {"name": p.get("displayName"), "minecraft": p.get("minecraft"), "version": p.get("version"),
                "solder": p.get("solder"), "zip": p.get("url"), "note": "Technic packs install through ATLauncher itself (atl_launch_atlauncher); "
                                                                         "most are pre-1.13 Forge, which has no headless installer"}
    if src == "atlauncher":
        p = next((x for x in atl_packs() if str(x["id"]) == pid or x["name"].lower() == pid.lower()), None)
        if not p:
            raise LookupError("no ATLauncher pack " + pid)
        return [{"id": v["version"], "minecraft": v.get("minecraft"), "recommended": v.get("isRecommended")} for v in p["versions"]]
    raise ValueError("source must be one of " + ", ".join(SOURCES))


# ------------------------------------------------------------------ shared install helpers

def _register(folder, data, files, user_added=False):
    """Add instance.json entries for top-level files in mods/resourcepacks/shaderpacks, with Modrinth details by hash.
    files: list of (relative path, sha1 or None, extra entry fields)."""
    types = {v: k for k, v in TYPE_DIRS.items()}
    tops = []
    for rel, sha1, extra in files:
        parts = rel.replace("\\", "/").split("/")
        if len(parts) == 2 and parts[0] in types:
            p = folder / rel
            tops.append((rel, sha1 or (core.file_sha1(p) if p.exists() else None), types[parts[0]], extra or {}))
    known = mr.versions_by_hash([h for _, h, _, _ in tops if h]) if tops else {}
    mr.projects([v["project_id"] for v in known.values()])
    existing = {(e.get("type"), e.get("file")) for e in mod_entries(data)}
    for rel, h, t, extra in tops:
        fname = rel.split("/")[-1]
        if (t, fname) in existing:
            continue
        v = known.get(h)
        if v:
            f = next((x for x in v["files"] if x["hashes"]["sha1"] == h), mr.primary_file(v))
            e = entry_from_modrinth(mr.project(v["project_id"]), v, f, t)
            e["file"] = fname
        else:
            e = {"name": extra.get("name") or fname, "version": extra.get("version") or "Unknown", "optional": False,
                 "file": fname, "type": t, "description": extra.get("description"), "disabled": False}
        e.update({"userAdded": user_added, "wasSelected": True, "skipped": False})
        for k in ("curseForgeProjectId", "curseForgeFileId", "curseForgeProject", "curseForgeFile"):
            if extra.get(k) is not None:
                e[k] = extra[k]
        mod_entries(data).append(e)


def _new_instance(a, name, mc, loader, lver, description):
    created = instances.create_instance({"name": name, "minecraft": mc, "loader": loader, "loader_version": lver,
                                         "description": description, "ignore_running": a.get("ignore_running"),
                                         "memory_mb": a.get("memory_mb"), "download_assets": True})
    return Path(created["created"]), created


def _extract(zf, prefix, folder):
    n = 0
    for name in zf.namelist():
        if name.startswith(prefix) and not name.endswith("/"):
            dest = core.safe_path(folder, name[len(prefix):])
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(name) as s, open(dest, "wb") as o:
                shutil.copyfileobj(s, o)
            n += 1
    return n


# ------------------------------------------------------------------ install from each source

def install_pack(a):
    """Install a modpack from any source as a new instance. source: modrinth | ftb | atlauncher | curseforge | file."""
    guard_closed(a)
    src = a["source"]
    if src == "modrinth":
        from . import packs
        return packs.install_mrpack({**a, "source": str(a["id"])})
    if src == "ftb":
        return _install_ftb(a)
    if src == "atlauncher":
        return _install_atl(a)
    if src == "curseforge":
        return _install_cf(a)
    if src == "file":
        p = Path(a["id"])
        with zipfile.ZipFile(p) as z:
            names = set(z.namelist())
        if "modrinth.index.json" in names:
            from . import packs
            return packs.install_mrpack({**a, "source": str(p)})
        if "manifest.json" in names:
            return _install_cf(a, local_zip=p)
        if any(n.endswith("mmc-pack.json") for n in names):
            return _install_multimc(a, p)
        raise ValueError("unknown pack file (expected .mrpack, a CurseForge zip, or a MultiMC/Prism zip)")
    if src == "technic":
        raise NotImplementedError("Technic packs install through ATLauncher itself: use atl_launch_atlauncher and its "
                                  "Packs > Technic tab (most are old Forge with no headless installer)")
    raise ValueError("source must be modrinth, ftb, atlauncher, curseforge or file")


def _install_ftb(a):
    p = ftb(f"/modpack/{a['id']}")
    versions = p.get("versions", [])
    v = next((x for x in versions if str(x["id"]) == str(a.get("version")) or x["name"] == a.get("version")), None) \
        if a.get("version") else next((x for x in reversed(versions) if x.get("type", "").lower() == "release"), versions[-1])
    vd = ftb(f"/modpack/{p['id']}/{v['id']}")
    t = {x["name"]: x["version"] for x in vd.get("targets", [])}
    loader = next((k for k in t if k in CF_LOADER), "vanilla")
    folder, created = _new_instance(a, a.get("name") or p["name"], t["minecraft"], loader, t.get(loader), p.get("synopsis"))
    items, rels = [], []
    for f in vd["files"]:
        if f.get("serveronly"):
            continue
        rel = (f["path"].lstrip("./").rstrip("/") + "/" + f["name"]).lstrip("/")
        items.append({"url": f["url"], "dest": core.safe_path(folder, rel), "sha1": f.get("sha1")})
        rels.append((rel, f.get("sha1"), {"curseForgeProjectId": (f.get("curseforge") or {}).get("project"),
                                          "curseForgeFileId": (f.get("curseforge") or {}).get("file")}))
    failed = core.download_many(items)
    folder, data = load_instance(folder.name)
    _register(folder, data, rels)
    l = data["launcher"]
    l.update(pack=p["name"], version=v["name"], description=p.get("synopsis") or l.get("description"))
    save_instance(folder, data)
    core.update_marker(folder, pack={"source": "ftb", "id": p["id"], "version": v["id"], "versionName": v["name"]})
    return {"installed": l["name"], "folder": str(folder), "pack": p["name"], "version": v["name"], "minecraft": t["minecraft"],
            "loader": loader, "loaderVersion": t.get(loader), "files": len(items), "failed": failed[:20],
            "launchData": created.get("template") or created.get("builtFrom")}


ATL_TYPES = {"mods": "mods", "resourcepack": "resourcepacks", "shaderpack": "shaderpacks", "jar": "jarmods",
             "coremods": "coremods", "plugins": "plugins", "texturepack": "resourcepacks"}


def _install_atl(a):
    packs = atl_packs()
    p = next((x for x in packs if str(x["id"]) == str(a["id"]) or x["name"].lower() == str(a["id"]).lower()), None)
    if not p:
        raise LookupError("no ATLauncher pack " + str(a["id"]))
    ver = a.get("version") or next((v["version"] for v in p["versions"] if v.get("isRecommended")), p["versions"][0]["version"])
    base = f"{ATL_CDN}/packs/{atl_safe(p['name'])}/versions/{ver}"
    cfg = core.http(f"{base}/Configs.json")
    ld = cfg.get("loader") or {}
    loader = (ld.get("type") or "vanilla").lower()
    lver = (ld.get("metadata") or {}).get("version") or (ld.get("metadata") or {}).get("loader")
    folder, created = _new_instance(a, a.get("name") or p["name"], cfg["minecraft"], loader, lver, p.get("description", "")[:300])
    want_optional = {s.lower() for s in (a.get("optional_mods") or [])}
    items, rels, manual, skipped = [], [], [], []
    for m in cfg.get("mods", []):
        if m.get("serverOnly") or (m.get("client") is False):
            continue
        if m.get("optional") and not (m.get("recommended") or m["name"].lower() in want_optional):
            skipped.append(m["name"])
            continue
        sub = ATL_TYPES.get(m.get("type"))
        if not sub:
            skipped.append(f"{m['name']} (type {m.get('type')})")
            continue
        if m.get("download") == "browser" or not m.get("url"):
            manual.append({"name": m["name"], "file": m.get("file"), "website": m.get("website") or m.get("url")})
            continue
        url = m["url"] if m.get("download") == "direct" or m["url"].startswith("http") else f"{ATL_CDN}/{m['url']}"
        rel = f"{sub}/{m['file']}"
        items.append({"url": url.replace(" ", "%20"), "dest": core.safe_path(folder, rel), "md5": m.get("md5")})
        rels.append((rel, None, {"name": m["name"], "version": m.get("version"), "description": m.get("description"),
                                 "curseForgeProjectId": m.get("curse_id"), "curseForgeFileId": m.get("curse_file_id")}))
    failed = core.download_many(items)
    if not cfg.get("noConfigs") and cfg.get("configs"):
        cz = ATL_DIR / "temp" / f"claude-atl-{atl_safe(p['name'])}-{ver}-Configs.zip"
        core.download(f"{base}/Configs.zip", cz, (cfg["configs"] or {}).get("sha1"))
        with zipfile.ZipFile(cz) as z:
            _extract(z, "", folder)
    folder, data = load_instance(folder.name)
    _register(folder, data, rels)
    l = data["launcher"]
    l.update(pack=p["name"], version=ver)
    if cfg.get("memory"):
        l["requiredMemory"] = int(cfg["memory"])
    save_instance(folder, data)
    core.update_marker(folder, pack={"source": "atlauncher", "id": p["id"], "version": ver, "versionName": ver})
    return {"installed": l["name"], "folder": str(folder), "pack": p["name"], "version": ver, "minecraft": cfg["minecraft"],
            "loader": loader, "loaderVersion": lver, "files": len(items), "failed": failed[:20],
            "manualDownloads": manual, "skippedOptional": skipped[:30]}


def _install_cf(a, local_zip=None):
    if local_zip is None:
        if not a.get("version"):
            files = cf(f"/mods/{a['id']}/files", pageSize=1)["data"]
            fid = files[0]["id"]
        else:
            fid = a["version"]
        f = cf(f"/mods/{a['id']}/files/{fid}")["data"]
        if not f.get("downloadUrl"):
            raise PermissionError("this pack's author disabled third-party downloads; download the zip from CurseForge and "
                                  "install it with source=file")
        local_zip = ATL_DIR / "temp" / f["fileName"]
        core.download(f["downloadUrl"], local_zip)
    with zipfile.ZipFile(local_zip) as z:
        man = json.loads(z.read("manifest.json"))
        mc = man["minecraft"]["version"]
        ml = next((x for x in man["minecraft"].get("modLoaders", []) if x.get("primary")), (man["minecraft"].get("modLoaders") or [{}])[0])
        loader, _, lver = (ml.get("id") or "vanilla-").partition("-")
        folder, created = _new_instance(a, a.get("name") or man.get("name") or Path(local_zip).stem, mc, loader or "vanilla",
                                        lver or None, f"{man.get('name')} {man.get('version', '')} by {man.get('author', '')}")
        _extract(z, man.get("overrides", "overrides") + "/", folder)
    files = man.get("files", [])
    manual, items, rels = [], [], []
    if files:
        info = {d["id"]: d for d in cf("/mods/files", method="POST", body={"fileIds": [x["fileID"] for x in files]})["data"]}
        mods_meta = {d["id"]: d for d in cf("/mods", method="POST", body={"modIds": list({x["projectID"] for x in files})})["data"]}
        for x in files:
            d = info.get(x["fileID"])
            proj = mods_meta.get(x["projectID"], {})
            if not d:
                continue
            sub = {6: "mods", 12: "resourcepacks", 6552: "shaderpacks"}.get(proj.get("classId"), "mods")
            if not d.get("downloadUrl"):
                manual.append({"name": proj.get("name"), "file": d["fileName"], "url": (proj.get("links") or {}).get("websiteUrl")})
                continue
            rel = f"{sub}/{d['fileName']}"
            sha1 = next((h["value"] for h in d.get("hashes", []) if h.get("algo") == 1), None)
            items.append({"url": d["downloadUrl"], "dest": core.safe_path(folder, rel), "sha1": sha1})
            rels.append((rel, sha1, {"name": proj.get("name"), "curseForgeProjectId": x["projectID"], "curseForgeFileId": x["fileID"],
                                     "curseForgeProject": proj or None, "curseForgeFile": d}))
    failed = core.download_many(items)
    folder, data = load_instance(folder.name)
    # jars bundled in the zip's overrides too, not only the ones the manifest references
    listed = {r[0] for r in rels}
    rels += [(f"{sub}/{f.name}", None, {}) for sub in ("mods", "resourcepacks", "shaderpacks")
             for f in ((folder / sub).iterdir() if (folder / sub).exists() else []) if f.is_file() and f"{sub}/{f.name}" not in listed]
    _register(folder, data, rels)
    l = data["launcher"]
    l.update(pack=man.get("name") or l["name"], version=man.get("version") or mc)
    save_instance(folder, data)
    if a.get("source") == "curseforge":
        core.update_marker(folder, pack={"source": "curseforge", "id": a["id"], "versionName": man.get("version")})
    return {"installed": l["name"], "folder": str(folder), "minecraft": mc, "loader": loader, "loaderVersion": lver,
            "files": len(items), "failed": failed[:20], "manualDownloads": manual}


MMC_LOADERS = {"net.minecraftforge": "forge", "net.neoforged": "neoforge", "net.fabricmc.fabric-loader": "fabric",
               "org.quiltmc.quilt-loader": "quilt"}


def _install_multimc(a, zp):
    with zipfile.ZipFile(zp) as z:
        names = z.namelist()
        pack_json = next(n for n in names if n.endswith("mmc-pack.json"))
        root = pack_json[: -len("mmc-pack.json")]
        comps = json.loads(z.read(pack_json)).get("components", [])
        mc = next(c["version"] for c in comps if c["uid"] == "net.minecraft")
        loader, lver = "vanilla", None
        for c in comps:
            if c["uid"] in MMC_LOADERS:
                loader, lver = MMC_LOADERS[c["uid"]], c.get("version")
        cfg = {}
        if root + "instance.cfg" in names:
            for line in z.read(root + "instance.cfg").decode("utf-8", "replace").splitlines():
                k, _, v = line.partition("=")
                cfg[k.strip()] = v.strip()
        gamedir = next((root + d + "/" for d in (".minecraft", "minecraft") if any(n.startswith(root + d + "/") for n in names)), None)
        folder, created = _new_instance(a, a.get("name") or cfg.get("name") or zp.stem, mc, loader, lver, "Imported from MultiMC/Prism")
        n = _extract(z, gamedir, folder) if gamedir else 0
    folder, data = load_instance(folder.name)
    rels = [(f"{sub}/{f.name}", None, {}) for sub in ("mods", "resourcepacks", "shaderpacks")
            for f in ((folder / sub).iterdir() if (folder / sub).exists() else []) if f.is_file()]
    _register(folder, data, rels, user_added=True)
    save_instance(folder, data)
    return {"installed": data["launcher"]["name"], "folder": str(folder), "minecraft": mc, "loader": loader,
            "loaderVersion": lver, "filesCopied": n}


# ------------------------------------------------------------------ CurseForge mods (with the user's key)

def add_cf_mods(a):
    folder, data = load_instance(a["instance"])
    core.guard_write(folder, a)
    mc, loader, _ = inst_target(data)
    have = {e.get("curseForgeProjectId") for e in mod_entries(data) if e.get("curseForgeProjectId")}
    queue, plan, manual = [(int(x), None) for x in a["projects"]], {}, []
    while queue:
        pid, parent = queue.pop(0)
        if pid in have or pid in plan:
            continue
        proj = cf(f"/mods/{pid}")["data"]
        files = cf(f"/mods/{pid}/files", gameVersion=mc,
                   modLoaderType=CF_LOADER.get(loader) if proj.get("classId") == 6 else None, pageSize=10)["data"]
        if not files:
            manual.append({"name": proj["name"], "problem": f"no file for {mc} / {loader}"})
            continue
        f = files[0]
        plan[pid] = (proj, f, parent)
        for d in f.get("dependencies", []):
            if d.get("relationType") == 3:
                queue.append((d["modId"], proj["name"]))
    if a.get("dry_run"):
        return {"plan": [{"name": p["name"], "file": f["fileName"], "neededBy": par} for p, f, par in plan.values()], "problems": manual}
    items, rels = [], []
    for pid, (proj, f, par) in plan.items():
        sub = {6: "mods", 12: "resourcepacks", 6552: "shaderpacks"}.get(proj.get("classId"), "mods")
        if not f.get("downloadUrl"):
            manual.append({"name": proj["name"], "file": f["fileName"], "url": (proj.get("links") or {}).get("websiteUrl"),
                           "problem": "author disabled third-party downloads; download it in a browser and add with atl_add_files"})
            continue
        rel = f"{sub}/{f['fileName']}"
        sha1 = next((h["value"] for h in f.get("hashes", []) if h.get("algo") == 1), None)
        items.append({"url": f["downloadUrl"], "dest": folder / rel, "sha1": sha1})
        rels.append((rel, sha1, {"name": proj["name"], "curseForgeProjectId": pid, "curseForgeFileId": f["id"],
                                 "curseForgeProject": proj, "curseForgeFile": f}))
    failed = core.download_many(items)
    _register(folder, data, rels, user_added=True)
    save_instance(folder, data)
    return {"added": [r[0] for r in rels], "failed": failed, "manual": manual}
