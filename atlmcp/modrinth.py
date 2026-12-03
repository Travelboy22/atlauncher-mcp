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
                    ver = m.get("version")
                    if not ver or "${" in str(ver):
                        ver = _manifest_version(z) or ver
                    meta["mods"].append({"id": m.get("modId"), "name": m.get("displayName"), "version": ver})
                for modid, deps in t["dependencies"].items():
                    for d in deps:
                        req = d.get("type", "required" if d.get("mandatory", False) else "optional")
                        if str(req).lower() == "required" or d.get("mandatory") is True:
                            meta["requires"].append({"id": d.get("modId"), "versionRange": d.get("versionRange"),
                                                     "side": d.get("side"), "by": modid, "style": "maven"})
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
                        meta["requires"].append({"id": did, "versionRange": j["depends"][did], "by": j.get("id"), "style": "fabric"})
                    for p in j.get("provides", []):
                        meta["mods"].append({"id": p, "provided": True})
                    for nested in j.get("jars", []):
                        f = nested.get("file")
                        if f in names and depth < 3:
                            sub = jar_metadata(z.read(f), depth + 1, prefer)
                            if sub:
                                meta["nested"] += 1
                                meta["mods"].extend({**m, "bundled": True} for m in sub["mods"])
                break
        if depth < 3:  # Forge/NeoForge jar-in-jar
            jj = {}
            if "META-INF/jarjar/metadata.json" in names:
                try:
                    for e in json.loads(z.read("META-INF/jarjar/metadata.json").decode("utf-8", "replace")).get("jars", []):
                        jj[e.get("path")] = (e.get("version") or {}).get("artifactVersion")
                except Exception:
                    pass
            for n in names:
                if (n.startswith("META-INF/jarjar/") or n.startswith("META-INF/jars/")) and n.endswith(".jar") \
                        and not any(m.get("id") and n.endswith(m["id"]) for m in meta["mods"]):
                    if meta.get("loader") in ("fabric", "quilt"):
                        continue  # Fabric/Quilt list their nested jars in the metadata (handled above)
                    sub = jar_metadata(z.read(n), depth + 1, prefer)
                    if sub:
                        meta["nested"] += 1
                        for m in sub["mods"]:
                            v = m.get("version")
                            if (not v or "${" in str(v)) and jj.get(n):
                                v = jj[n]
                            meta["mods"].append({**m, "version": v, "bundled": True})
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


def _manifest_version(z):
    try:
        for line in z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace").splitlines():
            if line.startswith("Implementation-Version:"):
                return line.split(":", 1)[1].strip()
    except KeyError:
        pass
    return None


# ------------------------------------------------------------------ version ranges

def vkey(v):
    """Comparable key for mod versions: numbers compare numerically, pre-release words sort before releases."""
    v = str(v).split("+", 1)[0].strip().lstrip("vV")
    key = []
    for tok in re.findall(r"\d+|[A-Za-z]+", v):
        key.append((1, int(tok), "") if tok.isdigit() else (0, 0, tok.lower()))
    return key


def vcmp(a, b):
    ka, kb = vkey(a), vkey(b)
    n = max(len(ka), len(kb))
    ka += [(1, 0, "")] * (n - len(ka))
    kb += [(1, 0, "")] * (n - len(kb))
    return (ka > kb) - (ka < kb)


def _maven_ok(v, rng):
    rng = (rng or "").strip()
    if not rng or rng == "*":
        return True
    parts = re.findall(r"[\[(][^\])]*[\])]", rng)
    if not parts:  # a bare version is only a recommendation in Maven/Forge: any version satisfies it
        return True
    for part in parts:
        lo_inc, hi_inc = part[0] == "[", part[-1] == "]"
        body = part[1:-1]
        if "," not in body:
            if maven_cmp(v, body) == 0:
                return True
            continue
        lo, hi = [x.strip() for x in body.split(",", 1)]
        ok = True
        if lo:
            c = maven_cmp(v, lo)
            ok = ok and (c > 0 or (c == 0 and lo_inc))
        if hi:
            c = maven_cmp(v, hi)
            ok = ok and (c < 0 or (c == 0 and hi_inc))
        if ok:
            return True
    return False


def _fabric_one(v, pred):
    pred = pred.strip()
    if pred in ("", "*"):
        return True
    for op in (">=", "<=", ">", "<", "="):
        if pred.startswith(op):
            c = vcmp(v, pred[len(op):].strip())
            return {">=": c >= 0, "<=": c <= 0, ">": c > 0, "<": c < 0, "=": c == 0}[op]
    if pred.startswith("~"):
        base = pred[1:].strip()
        nums = [x for x in re.split(r"[.\-+]", base) if x.isdigit()]
        upper = f"{nums[0]}.{int(nums[1]) + 1}" if len(nums) > 1 else f"{int(nums[0]) + 1}"
        return vcmp(v, base) >= 0 and vcmp(v, upper) < 0
    if pred.startswith("^"):
        base = pred[1:].strip()
        major = re.match(r"\d+", base)
        return vcmp(v, base) >= 0 and (not major or vcmp(v, str(int(major.group()) + 1)) < 0)
    if pred.endswith(".x") or pred.endswith(".*"):
        return str(v).startswith(pred[:-1])
    return vcmp(v, pred) == 0


def satisfies(version, rng, style="maven"):
    """Does a mod version meet a dependency's version range? None when it can't be decided."""
    if not version or "${" in str(version) or rng is None:
        return None
    try:
        if style == "fabric":
            preds = rng if isinstance(rng, list) else [rng]
            return any(all(_fabric_one(version, p) for p in str(alt).split()) for alt in preds)
        return _maven_ok(version, str(rng))
    except Exception:
        return None


# ------------------------------------------------------------------ Maven ComparableVersion (what Forge/NeoForge use)

_QUALIFIERS = ["alpha", "beta", "milestone", "rc", "snapshot", "", "sp"]
_ALIASES = {"ga": "", "final": "", "release": "", "cr": "rc"}


def _mv_parse(v):
    """Parse like org.apache.maven.artifact.versioning.ComparableVersion: '.' separates items, '-' starts a sub-list,
    and digit/letter boundaries split items."""
    v = str(v).strip().lower()
    root = []
    stack = [root]
    cur = root
    buf = ""
    is_digit = False

    def flush(followed_by_digit=False):
        nonlocal buf
        if buf == "":
            return
        if is_digit:
            cur.append(int(buf))
        else:
            t = buf
            if followed_by_digit and len(t) == 1:
                t = {"a": "alpha", "b": "beta", "m": "milestone"}.get(t, t)
            cur.append(_ALIASES.get(t, t))
        buf = ""

    i = 0
    while i < len(v):
        c = v[i]
        if c == ".":
            if buf == "":
                cur.append(0)
            flush()
        elif c == "-":
            if buf == "":
                cur.append(0)
            flush()
            sub = []
            cur.append(sub)
            cur = sub
        elif c.isdigit():
            if buf and not is_digit:
                flush(followed_by_digit=True)
                sub = []
                cur.append(sub)
                cur = sub
            is_digit = True
            buf += c
        else:
            if buf and is_digit:
                flush()
                sub = []
                cur.append(sub)
                cur = sub
            is_digit = False
            buf += c
        i += 1
    flush()
    _mv_normalize(root)
    return root


def _mv_normalize(lst):
    for x in lst:
        if isinstance(x, list):
            _mv_normalize(x)
    while lst and (lst[-1] == 0 or lst[-1] == "" or lst[-1] == []):
        lst.pop()


def _q(s):
    return (_QUALIFIERS.index(s), "") if s in _QUALIFIERS else (len(_QUALIFIERS), s)


def _mv_item_cmp(a, b):
    if a is None and b is None:
        return 0
    if b is None:
        return -_mv_item_cmp(None, a) if a is None else (
            (a > 0) - 0 if isinstance(a, int) else
            ((_q(a) > _q("")) - (_q(a) < _q(""))) if isinstance(a, str) else
            (0 if not a else _mv_item_cmp(a[0], None)))
    if a is None:
        return -_mv_item_cmp(b, None)
    if isinstance(a, int):
        if isinstance(b, int):
            return (a > b) - (a < b)
        return 1  # number > qualifier, number > sub-list
    if isinstance(a, str):
        if isinstance(b, int):
            return -1
        if isinstance(b, str):
            return (_q(a) > _q(b)) - (_q(a) < _q(b))
        return -1  # qualifier < sub-list
    # a is a list
    if isinstance(b, (int, str)):
        return -1 if isinstance(b, int) else 1
    for x, y in zip(a + [None] * (len(b) - len(a)), b + [None] * (len(a) - len(b))):
        c = _mv_item_cmp(x, y)
        if c:
            return c
    return 0


def maven_cmp(a, b):
    return _mv_item_cmp(_mv_parse(a), _mv_parse(b))
