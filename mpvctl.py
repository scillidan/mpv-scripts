#!/usr/bin/env python3
"""mpv-scripts: source sync + atomic config rebuild.

Layout:
  manifest.toml        full source definitions
  configs/mpv.toml     global layer (names pkgs, ordered conf rules)
  configs/mpv-*.toml   group patches
  sources/             git clones
  downloads/           release zips / single files + unpacked dirs
  include/ input/      local conf fragments
  script-opts/ scripts/  local overrides

Read-only commands never write. sync is check -> fetch -> clean -> mklink.
"""

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    try:
        import tomli as tomllib
    except ModuleNotFoundError:
        sys.exit("Python >= 3.11 (tomllib) or `pip install tomli` required")

ROOT = Path(__file__).resolve().parent
ROOTS = {
    "repo": ROOT,
    "sources": ROOT / "sources",
    "downloads": ROOT / "downloads",
    "configs": ROOT / "configs",
}
MANAGED = ("scripts", "script-modules", "script-opts", "shaders")
PRESERVED = ("watch-later", "screenshots", "chapters", "fonts", "logs", "_screenshot", "cache", "state")
KEEP = (".gitkeep", ".meta.json")
SOURCES = ("git", "release", "file", "local")
IS_WINDOWS = (
    os.name == "nt"
    or bool(re.search(r"MINGW|MSYS|CYGWIN", platform.system(), re.I))
    or "MSYSTEM" in os.environ
)


def info(msg):
    print(f"[mpv] {msg}")


def warn(msg):
    print(f"[mpv] WARN  {msg}", file=sys.stderr)


def err(msg):
    print(f"[mpv] ERROR {msg}", file=sys.stderr)


def winpath(p):
    return subprocess.check_output(["cygpath", "-w", str(p)], text=True).strip()


def cmd_env():
    return dict(os.environ, MSYS_NO_PATHCONV="1")


def rm_tree(p):
    if p.is_symlink():
        p.unlink()
        return
    if not p.exists():
        return
    if IS_WINDOWS:
        # cmd's rmdir does not recurse into junctions / dir symlinks;
        # MSYS rm -rf would delete the link target.
        subprocess.run(["cmd", "/c", "rmdir", "/S", "/Q", winpath(p)], env=cmd_env(), check=False)
    else:
        shutil.rmtree(p, ignore_errors=True)


def make_link(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        a = ["cmd", "/c", "mklink"]
        if src.is_dir():
            a.append("/D")
        subprocess.run(a + [winpath(dst), winpath(src)], env=cmd_env(), check=True,
                       stdout=subprocess.DEVNULL)
    else:
        os.symlink(src, dst)


def git(*a, cwd=None):
    return subprocess.run(["git", *a], cwd=cwd, text=True, capture_output=True)


def load_env(path):
    out = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


class Ctx:
    def __init__(self, a):
        self.manifest = tomllib.loads((ROOT / "manifest.toml").read_text(encoding="utf-8"))
        self.vars = dict(self.manifest.get("vars", {}))
        self.vars.update(load_env(ROOT / (a.env_file or ".env")))
        self.vars.update(os.environ)
        self.vars.setdefault("USERHOME", os.environ.get("USERPROFILE", str(Path.home())))
        self.pkgs = {p["name"]: p for p in self.manifest.get("pkg", [])}
        self.data_root = self._data_root()
        self.strict = a.strict
        self.offline = a.offline
        self.only = a.only
        if self.only and self.only not in groups(self):
            sys.exit(f"unknown group {self.only!r}; have {', '.join(groups(self))}")

    def expand(self, s, depth=0):
        if depth > 8:
            sys.exit(f"cyclic ${{{s}}}")
        def sub(m):
            k = m.group(1)
            if k not in self.vars:
                sys.exit(f"unresolved variable ${{{k}}}; set it in .env or the environment")
            return str(self.vars[k])
        out = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", sub, str(s))
        return out if out == str(s) else self.expand(out, depth + 1)

    def _data_root(self):
        v = self.vars.get("MPV_DATA_ROOT")
        if v:
            return Path(self.expand(v)).expanduser()
        uh = Path(self.expand(self.vars.get("USERHOME", str(Path.home()))))
        return uh / ("Local/Data" if IS_WINDOWS else "Usr/Data")


def part(spec, ctx):
    root, _, rel = spec.partition(":")
    if root not in ROOTS or not rel:
        sys.exit(f"bad conf part: {spec!r}")
    return ROOTS[root] / ctx.expand(rel)


def groups(ctx):
    return sorted(p.stem[len("mpv-"):] for p in (ROOT / "configs").glob("mpv-*.toml"))


def load_config(ctx, group=None):
    p = ROOT / "configs" / ("mpv.toml" if group is None else f"mpv-{group}.toml")
    return tomllib.loads(p.read_text(encoding="utf-8"))


def opts(cfg):
    return cfg.get("config", {})


def effective_pkgs(ctx, group):
    g, gl = opts(load_config(ctx)), opts(load_config(ctx, group))
    names = list(dict.fromkeys(g.get("packages", []) + gl.get("packages", [])))
    return [n for n in names if n not in set(gl.get("remove_packages", []))]


def conf_rules(ctx, group):
    rules = [(r.get("order", 100), 0, i, r) for i, r in enumerate(load_config(ctx).get("conf", []))]
    rules += [(r.get("order", 100), 1, i, r) for i, r in enumerate(load_config(ctx, group).get("conf", []))]
    return [r for _, _, _, r in sorted(rules, key=lambda x: x[:3])]


def pkg_base(p, ctx):
    dest = p.get("dest", "sources" if p.get("source") == "git" else "downloads")
    if p.get("source") == "local":
        dest = "repo"
    d = p.get("dir", p["name"])
    return ROOTS[dest] / d if d else ROOTS[dest]


def plan_group(ctx, group, errors, missing):
    """Resolve one group into (links, conf writes). No filesystem writes.

    errors = structural problems, always fatal.
    missing = sources not on disk yet; warning unless --strict (fetch fills them).
    """
    links, seen = [], {}
    writes = []
    for name in effective_pkgs(ctx, group):
        if name not in ctx.pkgs:
            errors.append(f"{group}: config names unknown pkg {name!r}")
            continue
        p = ctx.pkgs[name]
        base = pkg_base(p, ctx)
        for f in p.get("files", []):
            if not f.get("enabled", True):
                continue
            fg = f.get("groups")
            if fg and group not in fg:
                continue
            src = ROOTS[f.get("from", "repo")] / f["src"] if f.get("from") else base / f["src"]
            dst = f["dst"]
            if dst in seen:
                if seen[dst] != str(src):
                    errors.append(f"{group}: dst collision {dst}: {seen[dst]} vs {src}")
                continue
            seen[dst] = str(src)
            if not src.exists():
                missing.append(f"{group}: missing source {src} (pkg {name})")
                continue
            links.append((Path(src), dst))
    for r in conf_rules(ctx, group):
        op, fn = r.get("op", "append"), r.get("file", "mpv.conf")
        if op not in ("write", "append", "default") or fn not in ("mpv.conf", "input.conf"):
            errors.append(f"{group}: bad conf rule op/file {op!r}/{fn!r}")
            continue
        ps = [part(s, ctx) for s in r.get("parts", [])]
        for x in ps:
            if not x.exists():
                missing.append(f"{group}: missing conf part {x}")
        writes.append((r.get("order", 100), op, fn, ps))
    return links, writes


# ---------------------------------------------------------------- check-config

def check_config(ctx, verbose=True):
    errors, missing = [], []
    for n, p in ctx.pkgs.items():
        if p.get("source") not in SOURCES:
            errors.append(f"{n}: bad source {p.get('source')!r}")
        d = p.get("dest", "sources" if p.get("source") == "git" else "downloads")
        if p.get("source") == "local":
            d = "repo"
        if d not in ROOTS:
            errors.append(f"{n}: bad dest {d!r}")
        for f in p.get("files", []):
            if not f.get("enabled", True):
                continue
            if f.get("from") and f["from"] not in ROOTS:
                errors.append(f"{n}: bad files.from {f['from']!r}")
    gs = groups(ctx)
    if not gs:
        errors.append("no configs/mpv-<group>.toml found")
    for g in gs:
        # group name is used as a path component
        if not re.fullmatch(r"[A-Za-z0-9_-]+", g):
            errors.append(f"bad group name {g!r}")
        for n in effective_pkgs(ctx, g):
            if n not in ctx.pkgs:
                errors.append(f"{g}: unknown pkg {n!r}")
    total = 0
    for g in gs:
        links, writes = plan_group(ctx, g, errors, missing)
        total += len(links)
        if verbose:
            info(f"{g}: {len(links)} links, {len(writes)} conf rules")
    if verbose:
        info(f"data root: {ctx.data_root}")
        info(f"referenced pkgs: {len(referenced(ctx))} / {len(ctx.pkgs)}")
    for m in missing:
        warn(m)
    if missing:
        info(f"check-config: {len(missing)} sources missing (fetch will fill them; --strict fails here)")
    if errors:
        for e in errors:
            err(e)
    if errors or (missing and ctx.strict):
        return False
    info(f"check-config: ok ({len(gs)} groups, {total} links)")
    return True


# ---------------------------------------------------------------- check-update

def status_git(p, dest, ctx, apply=False):
    if not dest.exists():
        return "missing (clone needed)"
    if not (dest / ".git").exists():
        return "not a git repo"
    if ctx.offline:
        dirty = git("status", "--porcelain", cwd=dest).stdout.strip()
        return "dirty" if dirty else "ok (offline)"
    r = git("fetch", "--depth=1", "origin", cwd=dest)
    if r.returncode:
        return f"fetch failed: {r.stderr.strip()[:80]}"
    head = git("rev-parse", "HEAD", cwd=dest).stdout.strip()
    fh = git("rev-parse", "FETCH_HEAD", cwd=dest).stdout.strip()
    dirty = git("status", "--porcelain", cwd=dest).stdout.strip()
    rev = p.get("rev")
    if rev:
        return f"pinned {rev}"
    if dirty:
        return "dirty (skip update)"
    if head == fh:
        return "up to date"
    if apply:
        x = git("reset", "--hard", "FETCH_HEAD", cwd=dest)
        return "updated" if x.returncode == 0 else f"reset failed: {x.stderr.strip()[:80]}"
    return "behind (update available)"


def sha(b):
    import hashlib
    return hashlib.sha256(b).hexdigest()


def status_asset(p, ctx, apply=False):
    asset = ROOTS["downloads"] / p.get("asset", p["name"] + ".zip")
    metaf = ROOTS["downloads"] / ".meta.json"
    meta = json.loads(metaf.read_text()) if metaf.exists() else {}
    key = p["name"]
    if not asset.exists():
        return "asset missing" if not ctx.offline else "asset missing (offline)"
    if ctx.offline:
        return "ok (offline)"
    h = {}
    if meta.get(key, {}).get("etag"):
        h["If-None-Match"] = meta[key]["etag"]
    try:
        req = urllib.request.Request(p["url"], headers=dict(h, **{"User-Agent": "mpv-scripts"}))
        with urllib.request.urlopen(req, timeout=30) as r:
            data, hdrs = r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return "up to date"
        return f"http {e.code}"
    except Exception as e:
        return f"check failed: {str(e)[:60]}"
    if meta.get(key, {}).get("sha") == sha(data):
        return "up to date"
    if not apply:
        return "changed (download available)"
    info(f"download {p['url']}")
    asset.write_bytes(data)
    meta[key] = {"etag": hdrs.get("ETag", ""), "last-modified": hdrs.get("Last-Modified", ""), "sha": sha(data)}
    metaf.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return "downloaded"


def check_update(ctx, apply=False):
    used = referenced(ctx)
    for n in sorted(used):
        p = ctx.pkgs[n]
        s = p.get("source")
        if s == "git":
            st = status_git(p, pkg_base(p, ctx), ctx, apply)
        elif s in ("release", "file"):
            st = status_asset(p, ctx, apply)
        else:
            continue
        info(f"{n}: {st}")
    return True


def fetch(ctx):
    """Update sources/ and downloads/; unpack release zips atomically."""
    if ctx.offline:
        info("fetch: offline, skipped")
        return True
    used = referenced(ctx)
    ok = True
    for n in sorted(used):
        p = ctx.pkgs[n]
        s = p.get("source")
        if s == "git":
            dest = pkg_base(p, ctx)
            if not dest.exists():
                info(f"clone {p['url']} -> {dest}")
                r = git("clone", "--depth=1", p["url"], str(dest))
                if r.returncode:
                    err(f"{n}: clone failed: {r.stderr.strip()[:120]}")
                    ok = False
            st = status_git(p, dest, ctx, apply=True)
            if "failed" in st:
                ok = False
            rev = p.get("rev")
            if rev:
                git("fetch", "--depth=1", "origin", rev, cwd=dest)
                x = git("checkout", "--detach", rev, cwd=dest)
                if x.returncode:
                    err(f"{n}: cannot checkout {rev}")
                    ok = False
                else:
                    info(f"{n}: pinned {rev}")
            continue
        if s in ("release", "file"):
            st = status_asset(p, ctx, apply=True)
            if "failed" in st or st.startswith("http"):
                ok = False
            if s == "release":
                asset = ROOTS["downloads"] / p.get("asset", p["name"] + ".zip")
                if st == "downloaded" or (asset.exists() and not pkg_base(p, ctx).exists()):
                    ok = unpack(p, ctx) and ok
            continue
    return ok


def unpack(p, ctx):
    asset = ROOTS["downloads"] / p.get("asset", p["name"] + ".zip")
    dest = pkg_base(p, ctx)
    tmp = ROOTS["downloads"] / f".unpack-{p['name']}-{os.getpid()}"
    rm_tree(tmp)
    tmp.mkdir()
    try:
        with zipfile.ZipFile(asset) as z:
            z.extractall(tmp)
    except zipfile.BadZipFile as e:
        err(f"{p['name']}: bad zip: {e}")
        rm_tree(tmp)
        return False
    top = list(tmp.iterdir())
    if p.get("strip", True) and len(top) == 1 and top[0].is_dir():
        src = top[0]
    else:
        src = tmp
    stage = ROOTS["downloads"] / f".stage-{p['name']}-{os.getpid()}"
    rm_tree(stage)
    shutil.copytree(src, stage, symlinks=True)
    rm_tree(dest)
    os.replace(stage, dest)
    rm_tree(tmp)
    info(f"{p['name']}: unpacked -> {dest}")
    return True


# ---------------------------------------------------------------- clean

def referenced(ctx):
    out = set()
    for g in groups(ctx):
        out.update(effective_pkgs(ctx, g))
    return {n for n in out if n in ctx.pkgs}


def clean(ctx, apply=False):
    used = referenced(ctx)
    dirs, assets = set(), set()
    for n in used:
        p = ctx.pkgs[n]
        s = p.get("source")
        d = "repo" if s == "local" else p.get("dest", "sources" if s == "git" else "downloads")
        dirs.add((d, p.get("dir", n)))
        if s in ("release", "file"):
            assets.add(p.get("asset", n + ".zip"))
    found = []
    for root in ("sources", "downloads"):
        d = ROOTS[root]
        if not d.exists():
            continue
        for e in sorted(d.iterdir()):
            if e.name in KEEP or e.name.startswith((".unpack-", ".stage-")):
                continue
            if (root, e.name) in dirs or (root == "downloads" and e.name in assets):
                continue
            found.append(e)
    if not found:
        info("clean: nothing to remove")
        return True
    for e in found:
        info(f"clean: {'remove' if apply else 'would remove'} {e}")
        if apply:
            rm_tree(e) if e.is_dir() else e.unlink()
    return True


# ---------------------------------------------------------------- mklink

def build_group(ctx, group, apply=True):
    errors, missing = [], []
    links, writes = plan_group(ctx, group, errors, missing)
    if not apply:
        return len(links)
    if errors or (missing and ctx.strict):
        for e in errors + missing:
            err(e)
        return 0
    for m in missing:
        warn(m)
    target = ctx.data_root / f"mpvc_{group}"
    stage = ctx.data_root / f".stage-mpvc_{group}-{os.getpid()}"
    rm_tree(stage)
    stage.mkdir(parents=True)
    for s in MANAGED:
        (stage / s).mkdir()
    for src, dst in links:
        make_link(src, stage / dst)
    for _, op, fn, ps in writes:
        out = stage / fn
        with out.open("ab") as fh:
            if op == "write":
                fh.truncate(0)
            if op == "default":
                fh.write(b"[default]\n")
            for p in ps:
                if not p.exists():
                    warn(f"{group}: skip missing conf part {p}")
                    continue
                b = p.read_bytes()
                fh.write(b)
                if not b.endswith(b"\n"):
                    fh.write(b"\n")
                fh.write(b"\n")
    # Move user data into the stage, then swap with a single rename.
    if target.exists() or target.is_symlink():
        for name in PRESERVED:
            p = target / name
            if p.exists() or p.is_symlink():
                q = stage / name
                if q.exists():
                    rm_tree(q)
                os.replace(p, q)
        backup = ctx.data_root / f".bak-mpvc_{group}-{os.getpid()}"
        rm_tree(backup)
        os.replace(target, backup)
        try:
            os.replace(stage, target)
        except Exception:
            os.replace(backup, target)
            raise
        rm_tree(backup)
    else:
        os.replace(stage, target)
    info(f"{group}: rebuilt {target} ({len(links)} links, {len(writes)} conf)")
    return len(links)


def entry_point(ctx, apply=True):
    """Point mpv's default config dir at the video group."""
    video = ctx.data_root / "mpvc_video"
    if IS_WINDOWS:
        dest = Path(ctx.expand(os.environ.get("SCOOP", "${USERHOME}/scoop"))) / "apps/mpv/current/portable_config"
    else:
        dest = Path(ctx.vars.get("USERHOME", str(Path.home()))) / ".config/mpv"
    if dest.is_symlink():
        return
    if dest.exists():
        if not apply:
            info(f"entry: {dest} exists as a real dir, left alone")
        return
    if not apply:
        info(f"entry: would link {dest} -> {video}")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        subprocess.run(["cmd", "/c", "mklink", "/J", winpath(dest), winpath(video)],
                       env=cmd_env(), check=True, stdout=subprocess.DEVNULL)
    else:
        os.symlink(video, dest)
    info(f"entry: {dest} -> {video}")


def mklink(ctx, apply=True):
    gs = [ctx.only] if ctx.only else groups(ctx)
    if not apply:
        check_config(ctx, verbose=False)
        return True
    # Validate everything before touching any group.
    if not check_config(ctx, verbose=False):
        return False
    for g in gs:
        build_group(ctx, g, apply=True)
    entry_point(ctx, apply=True)
    info("mklink: done")
    return True


# ---------------------------------------------------------------- cli

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["sync", "check", "check-config", "check-update", "clean", "fetch", "mklink", "status"])
    ap.add_argument("--strict", action="store_true", help="fail on any missing source")
    ap.add_argument("--offline", action="store_true", help="no network (implies --no-fetch for check)")
    ap.add_argument("--no-fetch", action="store_true", help="skip sources/downloads update")
    ap.add_argument("--no-clean", action="store_true", help="skip unreferenced cleanup")
    ap.add_argument("--only", help="only this group (mklink/sync)")
    ap.add_argument("--env-file", help="env file name under repo root")
    a = ap.parse_args()
    ctx = Ctx(a)
    for r in ROOTS.values():
        r.mkdir(parents=True, exist_ok=True)

    if a.command == "status":
        for g in groups(ctx):
            info(f"{g}: {len(effective_pkgs(ctx, g))} pkgs, {len(conf_rules(ctx, g))} conf rules")
        return 0

    if a.command == "check-config":
        return 0 if check_config(ctx) else 1
    if a.command == "check-update":
        return 0 if check_update(ctx) else 1
    if a.command == "check":
        ok = check_config(ctx)
        if not ctx.offline:
            check_update(ctx)
        return 0 if ok else 1
    if a.command == "clean":
        return 0 if clean(ctx, apply=True) else 1
    if a.command == "fetch":
        return 0 if fetch(ctx) else 1
    if a.command == "mklink":
        return 0 if mklink(ctx, apply=True) else 1

    # sync: check-config -> check-update -> fetch -> clean -> mklink
    if not check_config(ctx):
        err("sync: aborted (check-config failed)")
        return 1
    if not ctx.offline:
        check_update(ctx)
    if not a.no_fetch and not a.offline:
        if not fetch(ctx):
            err("sync: fetch had failures")
            if ctx.strict:
                return 1
    if not a.no_clean:
        clean(ctx, apply=True)
    return 0 if mklink(ctx, apply=True) else 1


if __name__ == "__main__":
    sys.exit(main())
