"""Files inside an instance: configs (with key-level edits), options.txt, servers.dat, worlds, logs, crash reports."""
import gzip
import io
import json
import re
import shutil
import struct
import time
import zipfile
from pathlib import Path

from . import core
from .core import guard_write, load_instance, safe_path


# ------------------------------------------------------------------ generic files

def list_files(a):
    folder, _ = load_instance(a["instance"])
    base = safe_path(folder, a.get("path", "."))
    out = []
    it = base.rglob(a.get("pattern", "*")) if a.get("recursive") else base.glob(a.get("pattern", "*"))
    for p in sorted(it):
        if len(out) >= int(a.get("limit", 300)):
            out.append("... (limit reached)")
            break
        out.append(str(p.relative_to(folder)).replace("\\", "/") + ("/" if p.is_dir() else f"  ({core.human(p.stat().st_size)})"))
    return out


def read_file(a):
    folder, _ = load_instance(a["instance"])
    p = safe_path(folder, a["path"], allow_instance_json=True)
    text = p.read_text(encoding="utf-8", errors="replace")
    if a.get("lines"):
        lines = text.splitlines()
        s, e = a["lines"]
        return "\n".join(f"{i + 1}: {l}" for i, l in enumerate(lines[max(0, s - 1):e], start=max(0, s - 1)))
    return text[: int(a.get("max_chars", 60000))]


def write_file(a):
    folder, _ = load_instance(a["instance"])
    guard_write(folder, a, need_closed=False)
    p = safe_path(folder, a["path"])
    p.parent.mkdir(parents=True, exist_ok=True)
    if a.get("append"):
        with open(p, "a", encoding="utf-8") as f:
            f.write(a["content"])
    else:
        p.write_text(a["content"], encoding="utf-8")
    return {"written": str(p.relative_to(folder)), "bytes": p.stat().st_size}


def replace_in_file(a):
    folder, _ = load_instance(a["instance"])
    guard_write(folder, a, need_closed=False)
    p = safe_path(folder, a["path"])
    text = p.read_text(encoding="utf-8")
    n = text.count(a["old"])
    if n == 0:
        raise LookupError("text not found")
    if n > 1 and not a.get("all"):
        raise ValueError(f"text found {n} times; pass all=true or make it unique")
    p.write_text(text.replace(a["old"], a["new"]) if a.get("all") else text.replace(a["old"], a["new"], 1), encoding="utf-8")
    return {"path": a["path"], "replaced": n if a.get("all") else 1}


def delete_files(a):
    folder, _ = load_instance(a["instance"])
    guard_write(folder, a, need_closed=False)
    moved = []
    for rel in a["paths"]:
        p = safe_path(folder, rel)
        if p.exists():
            moved.append(str(core.move_to_trash(p)))
    return {"movedToTrash": moved}


def copy_in(a):
    """Copy a file or folder from anywhere into the instance (e.g. a config set, a KubeJS folder, a world)."""
    folder, _ = load_instance(a["instance"])
    guard_write(folder, a, need_closed=False)
    src = Path(a["source"])
    dest = safe_path(folder, a["path"])
    if src.is_dir():
        shutil.copytree(src, dest, dirs_exist_ok=True)
    elif zipfile.is_zipfile(src) and a.get("extract"):
        with zipfile.ZipFile(src) as z:
            for n in z.namelist():
                t = safe_path(folder, f"{a['path']}/{n}")
                if n.endswith("/"):
                    t.mkdir(parents=True, exist_ok=True)
                else:
                    t.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(n) as s, open(t, "wb") as o:
                        shutil.copyfileobj(s, o)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    return {"copied": str(src), "to": str(dest.relative_to(folder))}


def search_files(a):
    """Search text in instance files (configs, scripts, logs)."""
    folder, _ = load_instance(a["instance"])
    base = safe_path(folder, a.get("path", "config"))
    rx = re.compile(a["pattern"], 0 if a.get("case_sensitive") else re.I)
    out = []
    files = [base] if base.is_file() else [p for p in base.rglob("*") if p.is_file() and p.suffix.lower() in
                                            (".toml", ".json", ".json5", ".cfg", ".txt", ".properties", ".js", ".yml",
                                             ".yaml", ".ini", ".conf", ".snbt", ".log", ".mcmeta", ".zs", ".lang")]
    for p in files:
        try:
            for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    out.append(f"{p.relative_to(folder).as_posix()}:{i}: {line.strip()[:200]}")
                    if len(out) >= int(a.get("limit", 200)):
                        return out
        except OSError:
            pass
    return out


# ------------------------------------------------------------------ key-level config edits

def _fmt_toml(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_fmt_toml(x) for x in v) + "]"
    return json.dumps(str(v))


def _set_toml(text, key, value, create):
    *sect, name = key.split(".")
    sect = ".".join(sect)
    lines = text.splitlines()
    cur = ""
    sect_end = None
    for i, line in enumerate(lines):
        s = line.strip()
        m = re.match(r"^\[\[?\s*([^\]]+?)\s*\]\]?$", s)
        if m:
            if cur == sect and sect_end is None and sect:
                sect_end = i
            cur = m.group(1).replace('"', "")
            continue
        m = re.match(r'^(\s*)("?)([A-Za-z0-9_\-.]+)\2\s*=\s*(.*)$', line)
        if m and cur == sect and m.group(3) == name:
            old = m.group(4)
            comment = ""
            if "#" in old and not old.strip().startswith(('"', "'")):
                old, comment = old.split("#", 1)
                comment = " #" + comment
            lines[i] = f"{m.group(1)}{m.group(2)}{name}{m.group(2)} = {_fmt_toml(value)}{comment}"
            return "\n".join(lines) + "\n", old.strip()
    if not create:
        raise LookupError(f"key '{key}' not found (pass create=true to add it)")
    entry = f"{name} = {_fmt_toml(value)}"
    if not sect:
        first_table = next((i for i, l in enumerate(lines) if l.strip().startswith("[")), len(lines))
        lines.insert(first_table, entry)
    elif cur == sect and sect_end is None:
        lines.append(entry)
    elif sect_end is not None:
        lines.insert(sect_end, entry)
    else:
        lines += ["", f"[{sect}]", entry]
    return "\n".join(lines) + "\n", None


def _set_json(text, key, value, create):
    data = json.loads(text)
    node = data
    parts = key.split(".")
    for k in parts[:-1]:
        if isinstance(node, list):
            node = node[int(k)]
        elif k in node:
            node = node[k]
        elif create:
            node = node.setdefault(k, {})
        else:
            raise LookupError(f"key '{key}' not found")
    last = parts[-1]
    if isinstance(node, list):
        old = node[int(last)]
        node[int(last)] = value
    else:
        if last not in node and not create:
            raise LookupError(f"key '{key}' not found (pass create=true to add it)")
        old = node.get(last)
        node[last] = value
    return json.dumps(data, indent=2) + "\n", old


def _set_kv(text, key, value, create, sep):
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.lstrip().startswith(("#", "!", ";")):
            continue
        if line.split(sep, 1)[0].strip() == key and sep in line:
            old = line.split(sep, 1)[1]
            lines[i] = f"{key}{sep}{value if not isinstance(value, bool) else str(value).lower()}"
            return "\n".join(lines) + "\n", old.strip()
    if not create:
        raise LookupError(f"key '{key}' not found (pass create=true to add it)")
    lines.append(f"{key}{sep}{value if not isinstance(value, bool) else str(value).lower()}")
    return "\n".join(lines) + "\n", None


def _set_cfg(text, key, value, create):
    """Old Forge .cfg: category { S:name=value }"""
    *cats, name = key.split(".")
    lines = text.splitlines()
    depth_names = []
    for i, line in enumerate(lines):
        s = line.strip()
        m = re.match(r'^"?([^"{]+?)"?\s*\{$', s)
        if m:
            depth_names.append(m.group(1).strip())
            continue
        if s == "}":
            depth_names and depth_names.pop()
            continue
        m = re.match(r'^(\s*)([BIDS]):"?([^"=]+?)"?=(.*)$', line)
        if m and depth_names == cats and m.group(3) == name:
            lines[i] = f"{m.group(1)}{m.group(2)}:{m.group(3) if ' ' not in m.group(3) else json.dumps(m.group(3))}=" \
                       f"{str(value).lower() if isinstance(value, bool) else value}"
            return "\n".join(lines) + "\n", m.group(4)
    raise LookupError(f"key '{key}' not found in .cfg")


def set_config_value(a):
    """Change one setting in a config file, keeping comments and layout. key uses dots for sections: 'client.renderDistance'."""
    folder, _ = load_instance(a["instance"])
    guard_write(folder, a, need_closed=False)
    p = safe_path(folder, a["path"])
    value = a["value"]
    create = a.get("create", False)
    text = p.read_text(encoding="utf-8") if p.exists() else ""
    if not p.exists() and not create:
        raise LookupError(f"{a['path']} does not exist (it is usually created the first time the game runs)")
    ext = p.suffix.lower()
    if p.name == "options.txt" or ext == ".txt" and ":" in text and "=" not in text:
        new, old = _set_kv(text, a["key"], value, create, ":")
    elif ext == ".toml":
        new, old = _set_toml(text, a["key"], value, create)
    elif ext in (".json", ".json5", ".mcmeta"):
        new, old = _set_json(text or "{}", a["key"], value, create)
    elif ext == ".cfg" and "{" in text:
        new, old = _set_cfg(text, a["key"], value, create)
    else:
        new, old = _set_kv(text, a["key"], value, create, "=")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(new, encoding="utf-8")
    return {"path": a["path"], "key": a["key"], "old": old, "new": value}


# ------------------------------------------------------------------ NBT (servers.dat, level.dat)

def nbt_read(buf):
    def rd(t):
        nonlocal buf
        if t == 1:
            v, = struct.unpack(">b", buf.read(1)); return v
        if t == 2:
            v, = struct.unpack(">h", buf.read(2)); return v
        if t == 3:
            v, = struct.unpack(">i", buf.read(4)); return v
        if t == 4:
            v, = struct.unpack(">q", buf.read(8)); return v
        if t == 5:
            v, = struct.unpack(">f", buf.read(4)); return v
        if t == 6:
            v, = struct.unpack(">d", buf.read(8)); return v
        if t == 7:
            n, = struct.unpack(">i", buf.read(4)); return ("bytes", buf.read(n))
        if t == 8:
            n, = struct.unpack(">H", buf.read(2)); return buf.read(n).decode("utf-8", "replace")
        if t == 9:
            et, = struct.unpack(">b", buf.read(1)); n, = struct.unpack(">i", buf.read(4))
            return ("list", et, [rd(et) for _ in range(n)])
        if t == 10:
            d = {}
            while True:
                tt, = struct.unpack(">b", buf.read(1))
                if tt == 0:
                    return d
                n, = struct.unpack(">H", buf.read(2)); name = buf.read(n).decode("utf-8", "replace")
                d[name] = (tt, rd(tt))
        if t == 11:
            n, = struct.unpack(">i", buf.read(4)); return ("ints", list(struct.unpack(f">{n}i", buf.read(4 * n))))
        if t == 12:
            n, = struct.unpack(">i", buf.read(4)); return ("longs", list(struct.unpack(f">{n}q", buf.read(8 * n))))
        raise ValueError(f"bad NBT tag {t}")
    t, = struct.unpack(">b", buf.read(1))
    n, = struct.unpack(">H", buf.read(2)); buf.read(n)
    return rd(t)


def nbt_write(root):
    out = io.BytesIO()

    def wr(t, v):
        if t == 1: out.write(struct.pack(">b", v))
        elif t == 2: out.write(struct.pack(">h", v))
        elif t == 3: out.write(struct.pack(">i", v))
        elif t == 4: out.write(struct.pack(">q", v))
        elif t == 5: out.write(struct.pack(">f", v))
        elif t == 6: out.write(struct.pack(">d", v))
        elif t == 7: out.write(struct.pack(">i", len(v[1]))); out.write(v[1])
        elif t == 8:
            b = v.encode("utf-8"); out.write(struct.pack(">H", len(b))); out.write(b)
        elif t == 9:
            _, et, items = v
            out.write(struct.pack(">b", et)); out.write(struct.pack(">i", len(items)))
            for x in items:
                wr(et, x)
        elif t == 10:
            for name, (tt, vv) in v.items():
                out.write(struct.pack(">b", tt)); b = name.encode("utf-8")
                out.write(struct.pack(">H", len(b))); out.write(b); wr(tt, vv)
            out.write(b"\x00")
        elif t == 11:
            out.write(struct.pack(">i", len(v[1]))); out.write(struct.pack(f">{len(v[1])}i", *v[1]))
        elif t == 12:
            out.write(struct.pack(">i", len(v[1]))); out.write(struct.pack(f">{len(v[1])}q", *v[1]))
    out.write(b"\x0a\x00\x00")
    wr(10, root)
    return out.getvalue()


def _plain(v):
    t, x = v
    if t == 10:
        return {k: _plain(vv) for k, vv in x.items()}
    if t == 9:
        return [_plain((x[1], i)) for i in x[2]]
    if isinstance(x, tuple):
        return f"<{x[0]} {len(x[1])}>"
    return x


def servers(a):
    """List, add or remove servers in the multiplayer list (servers.dat)."""
    folder, _ = load_instance(a["instance"])
    p = folder / "servers.dat"
    root = nbt_read(io.BytesIO(p.read_bytes())) if p.exists() else {"servers": (9, ("list", 10, []))}
    lst = root.setdefault("servers", (9, ("list", 10, [])))[1][2]
    action = a.get("action", "list")
    if action in ("add", "remove"):
        guard_write(folder, a, need_closed=False)
        if action == "add":
            entry = {"name": (8, a["name"]), "ip": (8, a["address"])}
            if a.get("accept_textures") is not None:
                entry["acceptTextures"] = (1, 1 if a["accept_textures"] else 0)
            lst.insert(0, entry) if a.get("first") else lst.append(entry)
        else:
            key = (a.get("name") or a.get("address")).lower()
            before = len(lst)
            lst[:] = [s for s in lst if key not in (s.get("name", (8, ""))[1].lower(), s.get("ip", (8, ""))[1].lower())]
            if len(lst) == before:
                raise LookupError("no server matching " + key)
        if p.exists():
            shutil.copy2(p, p.with_name("servers.dat_old"))
        p.write_bytes(nbt_write(root))
    return [{"name": s.get("name", (8, ""))[1], "address": s.get("ip", (8, ""))[1]} for s in lst]


# ------------------------------------------------------------------ worlds

def _level_info(world):
    try:
        root = nbt_read(io.BytesIO(gzip.decompress((world / "level.dat").read_bytes())))
        d = root.get("Data", (10, {}))[1]
        g = lambda k: d.get(k, (0, None))[1]
        ver = d.get("Version", (10, {}))[1].get("Name", (8, None))[1] if "Version" in d else None
        return {"levelName": g("LevelName"), "gameType": {0: "survival", 1: "creative", 2: "adventure", 3: "spectator"}.get(g("GameType")),
                "hardcore": bool(g("hardcore")), "cheats": bool(g("allowCommands")), "version": ver,
                "lastPlayed": time.strftime("%Y-%m-%d %H:%M", time.localtime((g("LastPlayed") or 0) / 1000))}
    except Exception as e:
        return {"error": str(e)}


def worlds(a):
    folder, _ = load_instance(a["instance"])
    saves = folder / "saves"
    out = []
    for w in sorted(saves.iterdir()) if saves.exists() else []:
        if (w / "level.dat").exists():
            info = {"folder": w.name, **_level_info(w)}
            if a.get("size"):
                info["size"] = core.human(core.dir_size(w))
            dp = w / "datapacks"
            if dp.exists():
                info["datapacks"] = sorted(x.name for x in dp.iterdir())
            out.append(info)
    return out


def world_action(a):
    """backup | copy | delete (to trash) | import (zip or folder) a world."""
    folder, _ = load_instance(a["instance"])
    act = a["action"]
    saves = folder / "saves"
    saves.mkdir(exist_ok=True)
    if act == "import":
        guard_write(folder, a, need_closed=False)
        src = Path(a["source"])
        name = a.get("world") or src.stem
        dest = safe_path(folder, f"saves/{name}")
        if dest.exists():
            raise FileExistsError(dest)
        if src.is_dir():
            shutil.copytree(src, dest)
        else:
            with zipfile.ZipFile(src) as z:
                tmp = core.ATL_DIR / "temp" / f"claude-world-{time.time():.0f}"
                z.extractall(tmp)
                lvl = next(tmp.rglob("level.dat"))
                shutil.move(str(lvl.parent), str(dest))
                shutil.rmtree(tmp, ignore_errors=True)
        return {"imported": name}
    world = safe_path(folder, f"saves/{a['world']}")
    if not world.exists():
        raise LookupError("no world " + a["world"])
    if act == "backup":
        out = core.ATL_DIR / "backups" / f"{folder.name}-{world.name}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
        out.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for f in world.rglob("*"):
                if f.is_file() and f.name != "session.lock":
                    z.write(f, f"{world.name}/{f.relative_to(world).as_posix()}")
        return {"backup": str(out), "size": core.human(out.stat().st_size)}
    guard_write(folder, a, need_closed=False)
    if act == "copy":
        dest = safe_path(folder, f"saves/{a['new_name']}")
        shutil.copytree(world, dest, ignore=shutil.ignore_patterns("session.lock"))
        return {"copied": str(dest.relative_to(folder))}
    if act == "delete":
        if not a.get("confirm"):
            return {"deleted": False, "note": "pass confirm=true (the world is moved to the trash folder, not erased)"}
        return {"movedTo": str(core.move_to_trash(world))}
    raise ValueError("action must be backup, copy, delete or import")


# ------------------------------------------------------------------ logs and crash reports

ERR_RX = re.compile(r"(/ERROR\]|/FATAL\]|\bERROR\b|Exception|Caused by:|Mixin apply failed|Missing or unsupported mandatory "
                    r"dependencies|Mod .* requires|failed to load|Failed to create mod instance)", re.I)


def logs(a):
    folder, _ = load_instance(a["instance"])
    name = a.get("file", "latest.log")
    p = safe_path(folder, f"logs/{name}")
    if not p.exists():
        avail = sorted(x.name for x in (folder / "logs").iterdir()) if (folder / "logs").exists() else []
        raise LookupError(f"no logs/{name}; available: {avail[-15:]}")
    if p.suffix == ".gz":
        text = gzip.decompress(p.read_bytes()).decode("utf-8", "replace")
    else:
        text = p.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    if a.get("errors_only"):
        out = []
        for i, l in enumerate(lines):
            if ERR_RX.search(l):
                out.append(f"{i + 1}: {l[:400]}")
        return {"file": name, "lines": len(lines), "matches": len(out), "errors": out[-int(a.get("limit", 120)):]}
    if a.get("grep"):
        rx = re.compile(a["grep"], re.I)
        out = [f"{i + 1}: {l[:400]}" for i, l in enumerate(lines) if rx.search(l)]
        return {"file": name, "matches": len(out), "lines": out[-int(a.get("limit", 200)):]}
    n = int(a.get("tail", 150))
    return {"file": name, "lines": len(lines), "tail": "\n".join(lines[-n:])}


def fml_failures(text):
    """Pull the 'Mod file / Failure message' blocks out of a Forge/NeoForge loading crash report."""
    out = []
    for m in re.finditer(r"^-- Mod loading issue for: (.+?) --\n(.*?)(?=^-- |\Z)", text, re.M | re.S):
        body = m.group(2)
        f = re.search(r"^\s*Mod file: (.*)$", body, re.M)
        msg = re.search(r"^\s*Failure message: (.*?)(?=^\s*Mod version:|^\s*Mod issues URL:|^\s*Exception message:|\Z)", body, re.M | re.S)
        exc = re.search(r"^\s*Exception message: (.*)$", body, re.M)
        item = {"mod": m.group(1).strip(),
                "file": f.group(1).strip().rsplit("/", 1)[-1] if f else None,
                "message": "; ".join(l.strip() for l in msg.group(1).splitlines() if l.strip()) if msg else None}
        if exc and "No associated exception" not in exc.group(1):
            item["exception"] = exc.group(1).strip()[:300]
        out.append(item)
    return out


def log_dependency_failures(lines):
    """The 'Missing or unsupported mandatory dependencies' block from latest.log."""
    out = []
    for i, l in enumerate(lines):
        if "Missing or unsupported mandatory dependencies" in l:
            for nxt in lines[i + 1:i + 60]:
                if not nxt.startswith(("	", " ")) or not nxt.strip():
                    break
                out.append(nxt.strip())
    return list(dict.fromkeys(out))[:40]


def crash_reports(a):
    folder, _ = load_instance(a["instance"])
    d = folder / "crash-reports"
    files = sorted(d.glob("*.txt"), key=lambda p: p.stat().st_mtime) if d.exists() else []
    if not files:
        return {"crashReports": []}
    if a.get("list"):
        return {"crashReports": [f.name for f in files[-30:]]}
    p = d / a["file"] if a.get("file") else files[-1]
    text = p.read_text(encoding="utf-8", errors="replace")
    desc = re.search(r"^Description: (.*)$", text, re.M)
    exc = re.search(r"^Description: .*?\n\n(.+?)\n\n", text, re.S)
    suspects = re.findall(r"Suspected Mods?: (.*)", text) + re.findall(r"^\s+Mod File: (.*)$", text, re.M)[:5]
    mixin = re.findall(r"(?:mixin|Mixin).{0,40}?([a-z0-9_]+\.mixins\.json)", text)
    fml = fml_failures(text)
    res = {"fmlFailures": fml} if fml else {}
    return {**res, "file": p.name, "time": time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime)),
            "description": desc.group(1) if desc else None, "exception": (exc.group(1) if exc else "")[:3000],
            "suspects": suspects, "mixinConfigs": sorted(set(mixin))[:10], "count": len(files),
            "text": text[: int(a.get("max_chars", 0))] if a.get("max_chars") else None}
