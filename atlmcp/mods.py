"""Mods, resource packs, shaders and datapacks: add (Modrinth / local file / URL), remove, enable, update, check."""
import os
import shutil
import urllib.parse
from pathlib import Path

from . import core, modrinth as mr
from .core import (TYPE_DIRS, PROJECT_TYPE_TO_ATL, entry_path, entry_project_id, find_entry, guard_write,
                   inst_target, load_instance, mod_entries, save_instance, slim)


# ------------------------------------------------------------------ search

def search(a):
    ptype = a.get("type", "mod")
    facets = [[f"project_type:{ptype}"]]
    if a.get("minecraft"):
        facets.append([f"versions:{a['minecraft']}"])
    if a.get("loader") and ptype in ("mod", "modpack"):
        facets.append([f"categories:{a['loader'].lower()}"])
    for c in a.get("categories") or []:
        facets.append([f"categories:{c}"])
    r = mr.get("/search", query=a.get("query", ""), facets=facets, limit=int(a.get("limit", 10)),
               offset=int(a.get("offset", 0)), index=a.get("sort", "relevance"))
    return {"total": r.get("total_hits"), "hits": [
        {"slug": h["slug"], "id": h["project_id"], "title": h["title"], "downloads": h["downloads"],
         "description": h["description"], "client": h.get("client_side"), "server": h.get("server_side"),
         "categories": h.get("categories"), "updated": h.get("date_modified", "")[:10]} for h in r["hits"]]}


def project_info(a):
    p = mr.project(a["project"])
    return {k: p.get(k) for k in ("id", "slug", "title", "description", "project_type", "client_side", "server_side",
                                  "categories", "loaders", "game_versions", "downloads", "license", "source_url",
                                  "issues_url", "wiki_url", "updated")} | {"body": (p.get("body") or "")[:int(a.get("body_chars", 1500))]}


def versions(a):
    p = mr.project(a["project"])
    vs = mr.compatible_versions(p["id"], a["minecraft"], (a.get("loader") or "").lower(), p["project_type"])
    return {"project": p["slug"], "type": p["project_type"],
            "versions": [{"id": v["id"], "version": v["version_number"], "type": v["version_type"],
                          "published": v["date_published"][:10], "loaders": v["loaders"],
                          "required": [d.get("project_id") for d in v.get("dependencies", []) if d.get("dependency_type") == "required"],
                          "incompatible": [d.get("project_id") for d in v.get("dependencies", []) if d.get("dependency_type") == "incompatible"]}
                         for v in vs[:int(a.get("limit", 15))]]}


# ------------------------------------------------------------------ planning

def plan_mods(data, wanted, allow_prerelease=True, pinned=None, include_optional=False):
    mc, loader, _ = inst_target(data)
    installed = {entry_project_id(e): e for e in mod_entries(data) if entry_project_id(e)}
    pinned = pinned or {}
    plan, problems, queue = {}, [], [(w, None, pinned.get(w)) for w in wanted]
    optional = []
    while queue:
        ref, parent, version_id = queue.pop(0)
        try:
            p = mr.project(ref)
        except LookupError as e:
            problems.append({"project": ref, "problem": str(e)})
            continue
        pid = p["id"]
        if pid in installed:
            if parent is None:
                problems.append({"project": p["slug"], "problem": "already in the instance (skipped)"})
            continue
        if pid in plan:
            continue
        ptype = p["project_type"]
        v = None
        if version_id:
            try:
                cand = mr.version(version_id)
                if mr.version_fits(cand, mc, loader, ptype):
                    v = cand
            except LookupError:
                pass
        if v is None:
            v = mr.pick_version(mr.compatible_versions(pid, mc, loader, ptype), allow_prerelease)
        if v is None:
            problems.append({"project": p["slug"], "problem": f"no version for Minecraft {mc} / {loader}", "neededBy": parent})
            continue
        plan[pid] = {"project": p, "version": v, "neededBy": parent}
        for d in v.get("dependencies", []):
            if d.get("dependency_type") == "required" or (include_optional and d.get("dependency_type") == "optional"):
                ref2 = d.get("project_id")
                if not ref2 and d.get("version_id"):
                    try:
                        ref2 = mr.version(d["version_id"])["project_id"]
                    except LookupError:
                        problems.append({"project": p["slug"], "problem": "required dependency version not found"})
                        continue
                if ref2:
                    queue.append((ref2, p["slug"], d.get("version_id")))
            elif d.get("dependency_type") == "optional" and d.get("project_id"):
                optional.append({"for": p["slug"], "project": d["project_id"]})
    present = set(installed) | set(plan)
    for pid, item in plan.items():
        for d in item["version"].get("dependencies", []):
            if d.get("dependency_type") == "incompatible" and d.get("project_id") in present:
                other = plan[d["project_id"]]["project"]["slug"] if d["project_id"] in plan else installed[d["project_id"]].get("name")
                problems.append({"project": item["project"]["slug"], "problem": "marked incompatible with " + str(other)})
    for pid, e in installed.items():
        for d in (e.get("modrinthVersion") or {}).get("dependencies", []):
            if d.get("dependency_type") == "incompatible" and d.get("project_id") in plan:
                problems.append({"project": e.get("name"), "problem": "installed mod is marked incompatible with "
                                 + plan[d["project_id"]]["project"]["slug"]})
    return plan, problems, optional


def plan_summary(plan):
    return [{"project": i["project"]["slug"], "title": i["project"]["title"], "version": i["version"]["version_number"],
             "type": i["version"]["version_type"], "neededBy": i["neededBy"],
             "client": i["project"].get("client_side"), "server": i["project"].get("server_side")} for i in plan.values()]


def entry_from_modrinth(p, v, f, atl_type):
    return {"name": p["title"], "version": v["version_number"], "optional": False, "file": f["filename"],
            "type": atl_type, "description": p.get("description"), "disabled": False, "userAdded": True,
            "wasSelected": True, "skipped": False, "modrinthProject": slim(p), "modrinthVersion": slim(v)}


def install_plan_item(folder, item):
    p, v = item["project"], item["version"]
    f = mr.primary_file(v)
    atl_type = PROJECT_TYPE_TO_ATL.get(p["project_type"], "mods")
    core.download(f["url"], folder / TYPE_DIRS[atl_type] / f["filename"], f["hashes"].get("sha1"))
    return entry_from_modrinth(p, v, f, atl_type)


def add_mods(a):
    folder, data = load_instance(a["instance"])
    plan, problems, optional = plan_mods(data, a["projects"], a.get("allow_prerelease", True), a.get("pinned"),
                                         a.get("include_optional", False))
    blocking = [p for p in problems if "skipped" not in p["problem"]]
    result = {"plan": plan_summary(plan), "problems": problems,
              "optionalDependencies": optional[:20] if optional else []}
    if a.get("dry_run") or (blocking and not a.get("force")):
        result["installed"] = False
        if blocking and not a.get("dry_run"):
            result["note"] = "Nothing installed because of the problems above; pass force=true to install anyway."
        return result
    guard_write(folder, a)
    added = []
    for item in plan.values():
        entry = install_plan_item(folder, item)
        mod_entries(data).append(entry)
        added.append(entry["file"])
    save_instance(folder, data)
    result.update(installed=True, files=added)
    return result


# ------------------------------------------------------------------ local files / URLs

def _type_for(path, explicit):
    if explicit:
        return {"mod": "mods", "mods": "mods", "resourcepack": "resourcepack", "shader": "shaderpack",
                "shaderpack": "shaderpack", "datapack": "datapack"}[explicit]
    meta = mr.jar_metadata(str(path)) if str(path).endswith((".jar", ".zip")) else None
    if meta and meta.get("mods"):
        return "mods"
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
        if "pack.mcmeta" in names:
            return "datapack" if any(n.startswith("data/") for n in names) and not any(n.startswith("assets/") for n in names) else "resourcepack"
        if any(n.startswith("shaders/") for n in names):
            return "shaderpack"
    except Exception:
        pass
    return "mods"


def add_files(a):
    """Add local files or URLs (jars, resource packs, shader packs). Modrinth details are filled in by hash when known."""
    folder, data = load_instance(a["instance"])
    guard_write(folder, a)
    mc, loader, _ = inst_target(data)
    results = []
    tmp_dir = core.ATL_DIR / "temp" / "claude-downloads"
    for src in a["files"]:
        if src.startswith(("http://", "https://")):
            name = urllib.parse.unquote(src.rsplit("/", 1)[-1].split("?")[0]) or "download.jar"
            local = tmp_dir / name
            core.download(src, local)
        else:
            local = Path(src)
            if not local.exists():
                results.append({"file": src, "error": "not found"})
                continue
        atl_type = _type_for(local, a.get("type"))
        dest = folder / TYPE_DIRS[atl_type] / local.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if any(e.get("file") == local.name and e.get("type") == atl_type for e in mod_entries(data)):
            results.append({"file": local.name, "error": "already listed (remove it first to replace)"})
            continue
        shutil.copy2(local, dest)
        sha1 = core.file_sha1(dest)
        entry = None
        try:
            known = mr.versions_by_hash([sha1]).get(sha1)
            if known:
                p = mr.project(known["project_id"])
                entry = entry_from_modrinth(p, known, next(f for f in known["files"] if f["hashes"]["sha1"] == sha1), atl_type)
        except Exception:
            pass
        meta = mr.jar_metadata(str(dest)) if atl_type == "mods" else None
        if entry is None:
            first = (meta or {}).get("mods", [{}])[0] if (meta or {}).get("mods") else {}
            entry = {"name": first.get("name") or first.get("id") or local.stem, "version": first.get("version") or "Unknown",
                     "optional": True, "file": local.name, "type": atl_type, "description": None, "disabled": False,
                     "userAdded": True, "wasSelected": True, "skipped": False}
        mod_entries(data).append(entry)
        warn = None
        if meta and meta.get("loader") and loader != "vanilla" and meta["loader"] != loader and not (
                loader == "neoforge" and meta["loader"] == "forge" and mc == "1.20.1"):
            warn = f"jar is for {meta['loader']}, instance uses {loader}"
        results.append({"file": local.name, "type": atl_type, "name": entry["name"],
                        "modrinth": (entry.get("modrinthProject") or {}).get("slug"), "warning": warn})
    save_instance(folder, data)
    return {"added": results}


def add_datapack(a):
    """Install a Modrinth datapack (or local zip) into a world's datapacks folder."""
    folder, data = load_instance(a["instance"])
    guard_write(folder, a, need_closed=False)
    world = core.safe_path(folder, f"saves/{a['world']}")
    if not world.exists():
        raise LookupError("no world " + a["world"])
    dp = world / "datapacks"
    dp.mkdir(exist_ok=True)
    mc, _, _ = inst_target(data)
    out = []
    for ref in a["projects"]:
        if Path(ref).exists():
            shutil.copy2(ref, dp / Path(ref).name)
            out.append(Path(ref).name)
            continue
        p = mr.project(ref)
        vs = mr.get(f"/project/{p['id']}/version", game_versions=[mc], loaders=["datapack"])
        v = mr.pick_version(vs)
        if not v:
            out.append({"project": ref, "error": f"no datapack version for {mc}"})
            continue
        f = mr.primary_file(v)
        core.download(f["url"], dp / f["filename"], f["hashes"]["sha1"])
        out.append(f["filename"])
    return {"world": a["world"], "added": out}


# ------------------------------------------------------------------ remove / enable / info

def remove_mod(a):
    folder, data = load_instance(a["instance"])
    guard_write(folder, a)
    e = find_entry(data, a["mod"])
    pid = entry_project_id(e)
    entries = mod_entries(data)
    dependents = [o.get("name") for o in entries if o is not e and pid and any(
        d.get("dependency_type") == "required" and d.get("project_id") == pid
        for d in (o.get("modrinthVersion") or {}).get("dependencies", []))]
    if dependents and not a.get("force"):
        return {"removed": False, "requiredBy": dependents, "note": "pass force=true to remove anyway"}
    entry_path(folder, e).unlink(missing_ok=True)
    entries.remove(e)
    save_instance(folder, data)
    return {"removed": e.get("name"), "file": e.get("file"), "requiredBy": dependents}


def set_enabled(a):
    folder, data = load_instance(a["instance"])
    guard_write(folder, a)
    out = []
    for key in (a["mods"] if isinstance(a.get("mods"), list) else [a["mod"]]):
        e = find_entry(data, key)
        if e.get("type", "mods") != "mods":
            raise ValueError("only mods can be disabled")
        src = entry_path(folder, e)
        e["disabled"] = not a["enabled"]
        dst = entry_path(folder, e)
        dst.parent.mkdir(exist_ok=True)
        if src.exists() and src != dst:
            os.replace(src, dst)
        out.append({"mod": e.get("name"), "file": str(dst.relative_to(folder))})
    save_instance(folder, data)
    return {"enabled": a["enabled"], "mods": out}


def mod_info(a):
    folder, data = load_instance(a["instance"])
    e = find_entry(data, a["mod"])
    path = entry_path(folder, e)
    meta = mr.jar_metadata(str(path), prefer=inst_target(data)[1]) if path.exists() and e.get("type", "mods") == "mods" else None
    v = e.get("modrinthVersion") or {}
    p = e.get("modrinthProject") or {}
    cf = e.get("curseForgeProject") or {}
    return {"name": e.get("name"), "file": e.get("file"), "type": e.get("type"), "disabled": e.get("disabled"),
            "version": e.get("version"), "exists": path.exists(), "size": core.human(path.stat().st_size) if path.exists() else None,
            "modrinth": {"slug": p.get("slug"), "versionId": v.get("id"), "gameVersions": v.get("game_versions"),
                         "loaders": v.get("loaders"), "client": p.get("client_side"), "server": p.get("server_side")} if p else None,
            "curseforge": {"id": e.get("curseForgeProjectId"), "fileId": e.get("curseForgeFileId"), "name": cf.get("name"),
                           "url": (cf.get("links") or {}).get("websiteUrl")} if e.get("curseForgeProjectId") else None,
            "jar": meta}


# ------------------------------------------------------------------ identify / updates

def identify(a):
    """Fill in Modrinth details for entries without them and list unlisted files, using file hashes (like ATLauncher's scan)."""
    folder, data = load_instance(a["instance"])
    entries = mod_entries(data)
    listed = {(e.get("type", "mods"), e.get("file")) for e in entries}
    unlisted = []
    for t, sub in (("mods", "mods"), ("resourcepack", "resourcepacks"), ("shaderpack", "shaderpacks")):
        d = folder / sub
        if d.exists():
            unlisted += [(t, f) for f in d.iterdir() if f.is_file() and f.suffix in (".jar", ".zip") and (t, f.name) not in listed]
    need = [e for e in entries if not e.get("modrinthProject") and entry_path(folder, e).exists()]
    hashes = {core.file_sha1(entry_path(folder, e)): e for e in need}
    new_hashes = {core.file_sha1(f): (t, f) for t, f in unlisted}
    known = mr.versions_by_hash(list(hashes) + list(new_hashes)) if (hashes or new_hashes) else {}
    mr.projects([v["project_id"] for v in known.values()])
    filled, added = [], []
    write = a.get("apply", False)
    for h, e in hashes.items():
        v = known.get(h)
        if v:
            filled.append({"mod": e.get("name"), "modrinth": mr.project(v["project_id"])["slug"]})
            if write:
                e["modrinthProject"] = slim(mr.project(v["project_id"]))
                e["modrinthVersion"] = slim(v)
    for h, (t, f) in new_hashes.items():
        v = known.get(h)
        name = mr.project(v["project_id"])["title"] if v else f.name
        added.append({"file": f"{TYPE_DIRS[t]}/{f.name}", "modrinth": mr.project(v["project_id"])["slug"] if v else None})
        if write:
            if v:
                entries.append(entry_from_modrinth(mr.project(v["project_id"]), v,
                                                   next(x for x in v["files"] if x["hashes"]["sha1"] == h), t))
            else:
                meta = mr.jar_metadata(str(f)) if t == "mods" else None
                first = (meta or {}).get("mods", [{}])[0] if (meta or {}).get("mods") else {}
                entries.append({"name": first.get("name") or name, "version": first.get("version") or "Unknown",
                                "optional": True, "file": f.name, "type": t, "disabled": False, "userAdded": True,
                                "wasSelected": True, "skipped": False})
    if write and (filled or added):
        guard_write(folder, a)
        save_instance(folder, data)
    return {"applied": write, "modrinthDetailsFound": filled, "unlistedFiles": added,
            "note": None if write else "pass apply=true to write these into instance.json"}


def updates(a):
    """Find (and optionally apply) newer compatible versions, using Modrinth's update-by-hash lookup."""
    folder, data = load_instance(a["instance"])
    mc, loader, _ = inst_target(data)
    only = {k.lower() for k in (a.get("mods") or [])}
    cands = []
    for e in mod_entries(data):
        p = entry_path(folder, e)
        if not p.exists():
            continue
        if only and not ({(e.get("name") or "").lower(), (e.get("file") or "").lower(),
                          ((e.get("modrinthProject") or {}).get("slug") or "").lower()} & only):
            continue
        cands.append((core.file_sha1(p), e))
    by_type = {}
    for h, e in cands:
        by_type.setdefault(e.get("type", "mods"), []).append((h, e))
    found = []
    for t, items in by_type.items():
        ldr = loader if t == "mods" else None
        res = mr.latest_by_hash([h for h, _ in items], mc, ldr)
        for h, e in items:
            v = res.get(h)
            if not v or any(f["hashes"]["sha1"] == h for f in v["files"]):
                continue
            if not a.get("allow_prerelease", False) and v["version_type"] != "release":
                continue
            found.append((h, e, v))
    report = [{"mod": e.get("name"), "from": e.get("version"), "to": v["version_number"], "type": v["version_type"]}
              for _, e, v in found]
    if not a.get("apply") or not found:
        return {"updates": report, "applied": False}
    guard_write(folder, a)
    mr.projects([v["project_id"] for _, _, v in found])
    done = []
    for h, e, v in found:
        f = mr.primary_file(v)
        old = entry_path(folder, e)
        new = old.with_name(f["filename"])
        core.download(f["url"], new, f["hashes"]["sha1"])
        if old != new:
            old.unlink(missing_ok=True)
        p = mr.project(v["project_id"])
        e.update(file=f["filename"], version=v["version_number"], modrinthProject=slim(p), modrinthVersion=slim(v))
        if e.get("curseForgeFileId"):
            for k in ("curseForgeFileId", "curseForgeFile"):
                e.pop(k, None)
        done.append(e.get("name"))
    save_instance(folder, data)
    return {"updates": report, "applied": True, "updated": done}


# ------------------------------------------------------------------ check

def check(a):
    folder, data = load_instance(a["instance"])
    mc, loader, _ = inst_target(data)
    entries = mod_entries(data)
    issues = []
    by_pid = {}
    for e in entries:
        if not entry_path(folder, e).exists():
            issues.append({"mod": e.get("name"), "issue": "file missing: " + str(entry_path(folder, e).relative_to(folder))})
        pid = entry_project_id(e)
        if pid:
            if pid in by_pid:
                issues.append({"mod": e.get("name"), "issue": "same Modrinth project listed twice"})
            by_pid[pid] = e
        v = e.get("modrinthVersion")
        ptype = (e.get("modrinthProject") or {}).get("project_type", "mod")
        if v and not mr.version_fits(v, mc, loader, ptype):
            issues.append({"mod": e.get("name"), "issue": f"version is for {v.get('game_versions')} / {v.get('loaders')}, "
                                                          f"instance is {mc} / {loader}", "severity": "warning"})
    for e in entries:
        if e.get("disabled"):
            continue
        for d in (e.get("modrinthVersion") or {}).get("dependencies", []):
            dp = d.get("project_id")
            if dp and d.get("dependency_type") == "incompatible" and dp in by_pid and not by_pid[dp].get("disabled"):
                issues.append({"mod": e.get("name"), "issue": "incompatible with " + (by_pid[dp].get("name") or dp)})
    # dependencies declared inside the jars themselves (works for CurseForge mods too), with version ranges
    provided, required, loaders_seen = set(mr.BUILTIN_IDS.get(loader, {"minecraft", "java"})), [], {}
    versions = {"minecraft": [(mc, "Minecraft", False)]}  # mod id -> [(version, where, bundled)]
    lver = inst_target(data)[2]
    if lver and loader in ("forge", "neoforge"):
        versions[loader] = [(lver, loader, False)]
    if lver and loader in ("fabric", "quilt"):
        versions["fabricloader" if loader == "fabric" else "quilt_loader"] = [(lver, loader, False)]
    if a.get("jars", True):
        mods_dir = folder / "mods"
        for f in sorted(mods_dir.iterdir()) if mods_dir.exists() else []:
            if not f.is_file() or f.suffix not in (".jar", ".zip"):
                continue
            meta = mr.jar_metadata(str(f), prefer=loader if loader != "vanilla" else None)
            if not meta:
                continue
            for m in meta["mods"]:
                if m.get("id"):
                    provided.add(m["id"])
                    if m.get("version") and not m.get("provided"):
                        versions.setdefault(m["id"], []).append((m["version"], f.name, bool(m.get("bundled"))))
            for r in meta["requires"]:
                required.append((f.name, r))
            if meta.get("loaders"):
                compatible = {"fabric": {"fabric", "quilt"}, "quilt": {"fabric", "quilt"}, "forge": {"forge"},
                              "neoforge": {"neoforge", "forge"} if mc == "1.20.1" else {"neoforge"}}.get(loader)
                if compatible and not (set(meta["loaders"]) & compatible):
                    loaders_seen.setdefault("wrong", []).append(f.name)
        # Sinytra Connector runs Fabric mods on (Neo)Forge, with Forgified Fabric API providing fabric_* ids
        connector = any(p.startswith("connector") for p in provided)
        if connector:
            provided |= {"fabricloader", "fabric-loader", "fabric", "java", "minecraft"}
            provided |= {p.replace("_", "-") for p in provided}
        if "fabric-api" in provided or any(p.startswith("fabric-") for p in provided):
            provided.add("fabric")

        def effective(mod_id):
            """The copy that actually loads: a standalone jar wins over bundled copies; else the newest bundled one."""
            cands = versions.get(mod_id) or versions.get(mod_id.replace("-", "_")) or []
            top = [c for c in cands if not c[2]]
            pool = top or cands
            if not pool:
                return None
            best = pool[0]
            for c in pool[1:]:
                if (mr.vcmp if loader in ("fabric", "quilt") else mr.maven_cmp)(c[0], best[0]) > 0:
                    best = c
            return best

        for fname, r in required:
            rid = r.get("id")
            if not rid or (r.get("side") or "BOTH").upper() == "SERVER":
                continue
            if rid not in provided and rid.replace("-", "_") not in provided:
                issues.append({"mod": fname, "issue": f"requires mod id '{rid}' ({r.get('versionRange') or 'any'}), "
                                                      "which no jar in mods/ provides"})
                continue
            if connector and r.get("style") == "fabric":
                continue  # Connector remaps Fabric dependency versions; don't second-guess it
            eff = effective(rid)
            if eff and r.get("versionRange") not in (None, "", "*"):
                ok = mr.satisfies(eff[0], r["versionRange"], r.get("style", "maven"))
                if ok is False:
                    where = f" (bundled inside {eff[1]})" if eff[2] else f" ({eff[1]})" if eff[1] not in ("Minecraft", loader) else ""
                    issue = {"mod": fname, "issue": f"'{r.get('by') or fname}' requires {rid} {r['versionRange']}, "
                                                    f"but the version that loads is {eff[0]}{where}"}
                    if rid == "minecraft":  # many mods declare narrow Minecraft ranges that the loader still accepts
                        issue["severity"] = "warning"
                    issues.append(issue)
        for f in ([] if connector and loader in ("forge", "neoforge") else loaders_seen.get("wrong", [])):
            issues.append({"mod": f, "issue": f"jar is for another loader (instance uses {loader})"})
    listed = {(TYPE_DIRS.get(e.get("type", "mods")), e.get("file")) for e in entries}
    listed |= {("disabledmods", e.get("file")) for e in entries if e.get("disabled")}
    unlisted = []
    for sub in ("mods", "disabledmods", "resourcepacks", "shaderpacks"):
        p = folder / sub
        if p.exists():
            unlisted += [f"{sub}/{f.name}" for f in p.iterdir() if f.is_file() and (sub, f.name) not in listed]
    errors = [i for i in issues if i.get("severity") != "warning"]
    return {"instance": data["launcher"]["name"], "minecraft": mc, "loader": loader, "mods": len(entries),
            "ok": not errors, "issues": issues, "unlistedFiles": unlisted,
            "note": "unlisted files are fine: ATLauncher (or atl_identify apply=true) adds them" if unlisted else None}
