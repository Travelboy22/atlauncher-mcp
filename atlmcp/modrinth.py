"""Modrinth API (public, no key) and mod-jar metadata reading."""
import json
import re
import urllib.parse
import zipfile
from io import BytesIO

from . import core

API = __import__("os").environ.get("MODRINTH_API", "https://api.modrinth.com/v2")
_project_cache = {}


def get(path, **query):
    q = {k: (json.dumps(v) if isinstance(v, (list, dict)) else v) for k, v in query.items() if v is not None}
    return core.http(API + path + ("?" + urllib.parse.urlencode(q) if q else ""))


def post(path, body):
    return core.http(API + path, data=body)


def project(id_or_slug):
    p = _project_cache.get(id_or_slug)
    if p is None:
        p = get("/project/" + urllib.parse.quote(id_or_slug))
        _project_cache[p["id"]] = _project_cache[p["slug"]] = p
    return p


def projects(ids):
    ids = [i for i in dict.fromkeys(ids) if i and i not in _project_cache]
    for i in range(0, len(ids), 100):
        for p in get("/projects", ids=ids[i:i + 100]):
            _project_cache[p["id"]] = _project_cache[p["slug"]] = p


def version(version_id):
    return get("/version/" + version_id)


def compatible_versions(project_id, mc, loader, project_type):
    loaders = [loader] if project_type == "mod" else None
    return get(f"/project/{project_id}/version", game_versions=[mc], loaders=loaders)


def pick_version(versions, allow_prerelease=True):
    for kind in ("release", "beta", "alpha"):
        if kind != "release" and not allow_prerelease:
            break
        for v in versions:
            if v["version_type"] == kind:
                return v
    return None


def version_fits(v, mc, loader, project_type):
    return mc in v.get("game_versions", []) and (project_type != "mod" or loader in v.get("loaders", []))


def versions_by_hash(sha1s):
    """sha1 -> version object, for files Modrinth knows."""
    out = {}
    sha1s = list(sha1s)
    for i in range(0, len(sha1s), 200):
        out.update(post("/version_files", {"hashes": sha1s[i:i + 200], "algorithm": "sha1"}))
    return out


def latest_by_hash(sha1s, mc, loader, project_type_by_hash=None):
    """sha1 -> newest version compatible with mc/loader for the same project (Modrinth's update endpoint)."""
    out = {}
    sha1s = list(sha1s)
    for i in range(0, len(sha1s), 200):
        body = {"hashes": sha1s[i:i + 200], "algorithm": "sha1", "game_versions": [mc]}
        if loader and loader != "vanilla":
            body["loaders"] = [loader]
        out.update(post("/version_files/update", body))
    return out


def primary_file(v):
    return next((x for x in v["files"] if x.get("primary")), v["files"][0])


# ------------------------------------------------------------------ jar metadata

def _toml_tables(text):
    """Very small TOML reader for mods.toml: returns {"mods": [...], "dependencies": {modid: [...]}} plus top-level."""
    data = {"mods": [], "dependencies": {}}
    cur = data
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip() if not raw.strip().startswith(("'", '"')) else raw.strip()
        if not line:
            continue
        m = re.match(r"^\[\[\s*([^\]]+?)\s*\]\]$", line)
        if m:
            name = m.group(1)
            if name == "mods":
                cur = {}
                data["mods"].append(cur)
            elif name.startswith("dependencies."):
                cur = {}
                data["dependencies"].setdefault(name.split(".", 1)[1].strip('"'), []).append(cur)
            else:
                cur = {}
            continue
        if re.match(r"^\[[^\]]+\]$", line):
            cur = {}
            continue
        m = re.match(r'^([A-Za-z0-9_\-."]+)\s*=\s*(.+)$', line)
        if m:
            key = m.group(1).strip('"')
            val = m.group(2).strip()
            if val[:1] in "\"'":
                q = val[0]
                end = val.find(q, 1)
                val = val[1:end] if end > 0 else val[1:]
            elif val in ("true", "false"):
                val = val == "true"
            cur[key] = val
    return data


def jar_metadata(data_bytes_or_path, depth=0, prefer=None):
    """Mod ids a jar provides (including jar-in-jar) and the mod ids it requires.
    Multi-loader jars carry metadata for several loaders; prefer picks the one the instance uses."""
    try:
        z = zipfile.ZipFile(data_bytes_or_path if not isinstance(data_bytes_or_path, bytes) else BytesIO(data_bytes_or_path))
    except zipfile.BadZipFile:
        return None
    meta = {"loader": None, "loaders": [], "mods": [], "requires": [], "nested": 0}
    names = set(z.namelist())
    present = [l for l, f in (("neoforge", "META-INF/neoforge.mods.toml"), ("forge", "META-INF/mods.toml"),
                              ("fabric", "fabric.mod.json"), ("quilt", "quilt.mod.json")) if f in names]
    meta["loaders"] = present
    use_toml = not prefer or prefer in ("forge", "neoforge") or not any(l in present for l in ("fabric", "quilt"))
    use_fabric = not prefer or prefer in ("fabric", "quilt") or not any(l in present for l in ("forge", "neoforge"))
    try:
        toml_files = ("META-INF/mods.toml", "META-INF/neoforge.mods.toml") if prefer == "forge" else             ("META-INF/neoforge.mods.toml", "META-INF/mods.toml")
        for tf in (toml_files if use_toml else ()):
            if tf in names:
                t = _toml_tables(z.read(tf).decode("utf-8", "replace"))
                meta["loader"] = "neoforge" if "neoforge" in tf else "forge"
                for m in t["mods"]:
                    meta["mods"].append({"id": m.get("modId"), "name": m.get("displayName"), "version": m.get("version")})
                for modid, deps in t["dependencies"].items():
                    for d in deps:
                        req = d.get("type", "required" if d.get("mandatory", False) else "optional")
                        if str(req).lower() == "required" or d.get("mandatory") is True:
                            meta["requires"].append({"id": d.get("modId"), "versionRange": d.get("versionRange"),
                                                     "side": d.get("side"), "by": modid})
                break
        for fj in (("quilt.mod.json", "fabric.mod.json") if prefer == "quilt" else ("fabric.mod.json", "quilt.mod.json"))                 if use_fabric and not meta["mods"] else ():
            if fj in names:
                j = json.loads(z.read(fj).decode("utf-8", "replace"), strict=False)
                if fj == "quilt.mod.json":
                    ql = j.get("quilt_loader", {})
                    meta["loader"] = "quilt"
                    meta["mods"].append({"id": ql.get("id"), "name": (ql.get("metadata") or {}).get("name"), "version": ql.get("version")})
                    for d in ql.get("depends", []):
                        did = d if isinstance(d, str) else d.get("id")
                        if not (isinstance(d, dict) and d.get("optional")):
                            meta["requires"].append({"id": did, "by": ql.get("id")})
                    for p in ql.get("provides", []):
                        meta["mods"].append({"id": p if isinstance(p, str) else p.get("id"), "provided": True})
                else:
                    meta["loader"] = meta["loader"] or "fabric"
                    meta["mods"].append({"id": j.get("id"), "name": j.get("name"), "version": j.get("version")})
                    for did in (j.get("depends") or {}):
                        meta["requires"].append({"id": did, "versionRange": j["depends"][did], "by": j.get("id")})
                    for p in j.get("provides", []):
                        meta["mods"].append({"id": p, "provided": True})
                    for nested in j.get("jars", []):
                        f = nested.get("file")
                        if f in names and depth < 3:
                            sub = jar_metadata(z.read(f), depth + 1, prefer)
                            if sub:
                                meta["nested"] += 1
                                meta["mods"].extend(sub["mods"])
                break
        if depth < 3:  # Forge/NeoForge jar-in-jar
            for n in names:
                if (n.startswith("META-INF/jarjar/") or n.startswith("META-INF/jars/")) and n.endswith(".jar") \
                        and not any(m.get("id") and n.endswith(m["id"]) for m in meta["mods"]):
                    if meta.get("loader") in ("fabric", "quilt"):
                        continue  # Fabric/Quilt list their nested jars in the metadata (handled above)
                    sub = jar_metadata(z.read(n), depth + 1, prefer)
                    if sub:
                        meta["nested"] += 1
                        meta["mods"].extend(sub["mods"])
    except Exception as e:
        meta["error"] = str(e)
    finally:
        z.close()
    return meta


# Mod ids every instance of a loader provides without a jar.
BUILTIN_IDS = {
    "forge": {"minecraft", "forge", "java", "javafml", "lowcodefml", "mcp"},
    "neoforge": {"minecraft", "neoforge", "forge", "java", "javafml", "lowcodefml", "fml"},
    "fabric": {"minecraft", "java", "fabricloader", "fabric-loader", "mixinextras"},
    "quilt": {"minecraft", "java", "quilt_loader", "fabricloader", "fabric-loader", "mixinextras"},
}
