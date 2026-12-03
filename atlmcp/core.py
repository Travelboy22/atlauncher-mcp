"""Shared state for the ATLauncher MCP: paths, instance loading/saving, safety guards, HTTP."""
import hashlib
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PKG = Path(__file__).resolve().parent            # <repo>/atlmcp
REPO = PKG.parent                                 # <repo>


def _env_path(name, default=None):
    v = os.environ.get(name)
    return Path(v) if v else (Path(default) if default else None)


# ATLauncher's folder (the one with instances/, libraries/, configs/). Default: the standard Windows install.
ATL_DIR = _env_path("ATL_DIR", Path(os.environ.get("APPDATA", Path.home())) / "ATLauncher")
# Instance folders whose launch data may be copied for new instances (';'-separated). Default: ATL_DIR\instances.
TEMPLATE_ROOTS = [Path(p) for p in (os.environ.get("ATL_TEMPLATES") or str(ATL_DIR / "instances")).split(";") if p]
ATL_EXE = _env_path("ATL_EXE", ATL_DIR / "ATLauncher.exe")
# ATLauncher source checkout used by the validator (atl_validate / atl_compat). Cloned here by --setup-validator.
ATL_SOURCE = _env_path("ATL_SOURCE", REPO / "vendor" / "ATLauncher")
VALIDATOR_DIR = REPO / "validator"
# A JDK (17+) for building the validator; otherwise JAVA_HOME or an installed JDK is used.
ATL_JDK = _env_path("ATL_JDK", os.environ.get("JAVA_HOME"))
# Optional: the Minecraft test bridge (dist/ with bridge jars, mcp/minecraft_mcp.py) for driving test launches.
TESTBRIDGE_DIR = _env_path("MC_TESTBRIDGE_DIR")
USER_AGENT = "atlauncher-mcp/0.3 (local ATLauncher modpack builder)"
MARKER = ".claude-modpack.json"
TYPE_DIRS = {"mods": "mods", "resourcepack": "resourcepacks", "shaderpack": "shaderpacks", "datapack": "datapacks",
             "jar": "jarmods"}
PROJECT_TYPE_TO_ATL = {"mod": "mods", "resourcepack": "resourcepack", "shader": "shaderpack", "datapack": "datapack"}
LOADER_IDS = {"neoforge": "neoforge", "forge": "forge", "fabric": "fabric-loader", "quilt": "quilt-loader"}
# Launcher settings that are never shown or changed (identity, proxy credentials).
SECRET_SETTINGS = {"lastAccount", "analyticsClientId", "proxyHost", "proxyPort", "proxyType"}


def instances_dir():
    return ATL_DIR / "instances"


def trash_dir():
    d = ATL_DIR / "claude-trash"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ------------------------------------------------------------------ HTTP

def _is_cert_error(e):
    return "CERTIFICATE_VERIFY_FAILED" in str(e)


def curl(url, dest=None, data=None, headers=None):
    """Fetch with Windows' curl (Schannel + Windows certificate store, still fully verified). Used when Python's
    OpenSSL rejects a certificate chain that Windows accepts (e.g. some cross-signed Let's Encrypt chains)."""
    cmd = ["curl.exe", "-fsSL", "--retry", "3", "-A", USER_AGENT]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    if data is not None:
        cmd += ["-H", "Content-Type: application/json", "--data-binary", "@-"]
    if dest:
        cmd += ["-o", str(dest)]
    cmd.append(url)
    r = subprocess.run(cmd, input=data, capture_output=True, timeout=600)
    if r.returncode != 0:
        if r.returncode == 22 and b"404" in r.stderr:
            raise LookupError("not found: " + url)
        raise IOError(f"curl failed ({r.returncode}) for {url}: {r.stderr.decode(errors='replace')[-300:]}")
    return r.stdout

def http(url, data=None, headers=None, retries=4, timeout=60, raw=False):
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode() if not isinstance(data, bytes) else data
        hdrs.setdefault("Content-Type", "application/json")
    for attempt in range(retries):
        req = urllib.request.Request(url, data=body, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                content = r.read()
                return content if raw else json.loads(content)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise LookupError("not found: " + url)
            if e.code in (429, 502, 503) and attempt < retries - 1:
                time.sleep(float(e.headers.get("Retry-After", "2")))
                continue
            raise
        except urllib.error.URLError as e:
            if _is_cert_error(e):
                content = curl(url, data=body, headers=headers)
                return content if raw else json.loads(content)
            if attempt < retries - 1:
                time.sleep(2)
                continue
            raise
    raise RuntimeError("request failed: " + url)


def download(url, dest, sha1=None, size=None):
    """Download to dest (atomic), verifying SHA-1 when given. Skips if dest already matches."""
    dest = Path(dest)
    if dest.exists() and sha1 and file_sha1(dest) == sha1:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    url = safe_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    h = hashlib.sha1()
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=180) as r, open(tmp, "wb") as f:
                while True:
                    chunk = r.read(1 << 16)
                    if not chunk:
                        break
                    h.update(chunk)
                    f.write(chunk)
            break
        except (urllib.error.URLError, TimeoutError) as e:
            h = hashlib.sha1()
            if _is_cert_error(e):
                curl(url, dest=tmp)
                h = hashlib.sha1(tmp.read_bytes())
                break
            if attempt == 2:
                raise
            time.sleep(2)
    if sha1 and h.hexdigest() != sha1:
        tmp.unlink(missing_ok=True)
        raise IOError(f"SHA-1 mismatch for {dest.name}")
    os.replace(tmp, dest)
    return True


def safe_url(url):
    """Percent-encode characters such as spaces that some pack files have in their download URLs."""
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(urllib.parse.unquote(parts.path), safe="/:@!$&'()*+,;=-._~")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def file_sha1(p):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def file_sha512(p):
    h = hashlib.sha512()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------ instances

def read_json(p):
    return json.loads(Path(p).read_text(encoding="utf-8"))


def load_instance(name):
    """Find an instance by folder name or display name (case-insensitive)."""
    root = instances_dir()
    cand = root / name
    if not (cand / "instance.json").exists():
        cand = None
        low = name.lower()
        for d in root.iterdir() if root.exists() else []:
            f = d / "instance.json"
            if not f.exists():
                continue
            if d.name.lower() == low:
                cand = d
                break
            try:
                if read_json(f)["launcher"]["name"].lower() == low:
                    cand = d
                    break
            except Exception:
                pass
    if cand is None:
        raise LookupError(f"no instance '{name}' in {root}")
    return cand, read_json(cand / "instance.json")


def inst_target(data):
    lv = data["launcher"].get("loaderVersion") or {}
    return data["id"], (lv.get("type") or "vanilla").lower(), lv.get("version")


def save_instance(folder, data):
    tmp = folder / "instance.json.tmp"
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, folder / "instance.json")


def mod_entries(data):
    return data["launcher"].setdefault("mods", [])


def entry_project_id(e):
    return (e.get("modrinthProject") or {}).get("id") or (e.get("modrinthVersion") or {}).get("project_id")


def entry_path(folder, e):
    t = e.get("type", "mods")
    if t == "mods" and e.get("disabled"):
        return folder / "disabledmods" / e["file"]
    return folder / TYPE_DIRS.get(t, t) / e["file"]


def find_entry(data, key):
    key = key.lower()
    for e in mod_entries(data):
        names = ((e.get("name") or "").lower(), (e.get("file") or "").lower(), (entry_project_id(e) or "").lower(),
                 ((e.get("modrinthProject") or {}).get("slug") or "").lower(), str(e.get("curseForgeProjectId") or ""))
        if key in names:
            return e
    for e in mod_entries(data):  # loose match on name
        if key in (e.get("name") or "").lower():
            return e
    raise LookupError("no mod matching " + key)


# ------------------------------------------------------------------ safety

_running_cache = [0.0, False]


def atlauncher_running():
    if time.time() - _running_cache[0] < 5:
        return _running_cache[1]
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'ATLauncher.exe' -or "
                              "($_.CommandLine -match 'atlauncher' -and $_.CommandLine -notmatch 'atl_modpack|atlmcp|ValidateInstance' "
                              "-and $_.Name -match '^javaw?.exe$' -and $_.CommandLine -match 'com.atlauncher.App|ATLauncher.exe') } | "
                              "Select-Object -ExpandProperty ProcessId"],
                             capture_output=True, text=True, timeout=25).stdout.strip()
        res = bool(out)
    except Exception:
        res = False
    _running_cache[:] = [time.time(), res]
    return res


def is_managed(folder):
    return (Path(folder) / MARKER).exists()


def guard_write(folder, args, need_closed=True):
    if not is_managed(folder) and not args.get("allow_unmanaged"):
        raise PermissionError(f"'{Path(folder).name}' was not created by this tool; pass allow_unmanaged=true to change it")
    if need_closed:
        guard_closed(args)


def guard_closed(args):
    if not args.get("ignore_running") and atlauncher_running():
        raise PermissionError("ATLauncher is running; close it first (it keeps instances in memory and would overwrite "
                              "changes), or pass ignore_running=true")


def safe_path(folder, rel, allow_instance_json=False):
    folder = Path(folder).resolve()
    p = (folder / rel).resolve()
    if folder not in p.parents and p != folder:
        raise PermissionError("path leaves the instance folder")
    if not allow_instance_json and p.name == "instance.json" and p.parent == folder:
        raise PermissionError("instance.json is changed through the other tools")
    return p


def move_to_trash(path):
    path = Path(path)
    dest = trash_dir() / f"{path.name}-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.move(str(path), str(dest))
    return dest


def slim(obj, drop=("body", "gallery", "changelog")):
    return {k: v for k, v in obj.items() if k not in drop}


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def dir_size(p):
    total = 0
    for root, _, files in os.walk(p):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


# ------------------------------------------------------------------ parallel downloads

def download_many(items, workers=8):
    """items: dicts with url, dest, and optionally sha1 / md5. Returns a list of failures."""
    import concurrent.futures

    def one(it):
        dest = Path(it["dest"])
        if dest.exists() and ((it.get("sha1") and file_sha1(dest) == it["sha1"]) or
                              (it.get("md5") and file_md5(dest) == it["md5"])):
            return None
        try:
            download(it["url"], dest, it.get("sha1"))
            if it.get("md5") and file_md5(dest) != it["md5"]:
                dest.unlink(missing_ok=True)
                return {"file": str(dest), "error": "MD5 mismatch"}
        except Exception as e:
            return {"file": str(dest), "url": it["url"], "error": f"{type(e).__name__}: {e}"}
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        return [r for r in ex.map(one, items) if r]


def file_md5(p):
    h = hashlib.md5()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def update_marker(folder, **kv):
    """Merge keys into the tool's marker file (e.g. where a pack came from, for updates)."""
    p = Path(folder) / MARKER
    m = read_json(p) if p.exists() else {"createdBy": "claude-modpack-tool"}
    m.update(kv)
    p.write_text(json.dumps(m, indent=1), encoding="utf-8")
    return m
