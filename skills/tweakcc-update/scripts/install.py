#!/usr/bin/env python3
"""
tweakcc-gilligan installer script.

Mechanizes the verified dual-patcher setup sequence (tweakcc-fixed + unnerfcc) cross-platform.
Supports staged execution (--prepare, --apply, --verify, --clean-backup) to respect the hard boundary
that patching must occur outside an active Claude Code session.
"""

import os
import sys
import json
import re
import time
import shutil
import urllib.request
import subprocess
import pathlib
import datetime
import argparse
import threading

# --- Constants & Configuration -----------------------------------------------

# Home for tweakcc-gilligan workspace
GILLIGAN_HOME = pathlib.Path(os.environ.get("TWEAKCC_GILLIGAN_HOME") or pathlib.Path.home())
GILLIGAN_DIR = GILLIGAN_HOME / ".tweakcc-gilligan"
REPOS_DIR = GILLIGAN_DIR / "repos"
LOGS_DIR = GILLIGAN_DIR / "logs"
MANIFEST_FILE = GILLIGAN_DIR / "manifest.json"
LOCK_FILE = GILLIGAN_DIR / "install.lock"

# TWEAKCC_HOME ALWAYS targets the user's real home directory
REAL_HOME = pathlib.Path.home()
TWEAKCC_HOME = REAL_HOME / ".tweakcc"
SYS_REMINDERS_DIR = TWEAKCC_HOME / "system-reminders"

BUILTIN_SKILLS = [
    "batch", "claude-api", "claude-in-chrome", "debug", "design", "design-sync",
    "explain-usage", "loop", "plan-artifact", "run", "run-skill-generator",
    "schedule", "setup-cowork", "update-config", "whiteboard", "workshop"
]

LOG_FILE = None
PID_REGISTRY = []

# Real upstream sources whose commit subjects carry the supported Claude Code
# version (the author syncs by commit, not by release, so commit subjects are
# the version truth). Keyed by repo_name as used in ensure_repo.
UPSTREAM_PROBES = {
    "unnerfcc": ("https://github.com/lukehutch/unnerfcc.git", "main"),
}

# The unnerfcc fork the apply chain installs from. --prepare clones it into the
# disposable runtime clone, so only PUSHED work reaches the binary; --publish
# pushes the dev clone's work there first.
UNNERFCC_URL = "https://github.com/brooksbUWO/unnerfcc.git"
UNNERFCC_BRANCH = "master"

# Matches upstream sync-commit subjects like "sync to Claude Code v2.1.235",
# "sync prompts to Claude Code v2.1.222", and "support Claude Code v2.1.258"
# (upstream has no releases; the subject is the only version signal).
SYNC_SUBJECT_RE = re.compile(r"(?:sync(?:\s+prompts)?\s+to|support)\s+Claude Code\s+v(\d+\.\d+\.\d+)", re.IGNORECASE)


def _arm_watchdog(max_seconds: float, probe_seconds: float) -> None:
    """Deterministic termination guard: hard-kill with exit code 3 at the wall-clock ceiling.
    From recipe-skill-script-hardening (threading.Timer + os._exit; signal.alarm is POSIX-only)."""
    if max_seconds <= 0:
        print("error: --max-seconds must be greater than 0", file=sys.stderr)
        sys.exit(2)
    if probe_seconds < 0:
        print("error: --watchdog-probe must be at least 0", file=sys.stderr)
        sys.exit(2)
    timer = threading.Timer(max_seconds, lambda: os._exit(3))
    timer.daemon = True
    timer.start()
    if probe_seconds > 0:
        time.sleep(probe_seconds)

# --- Logging & Process Helpers -----------------------------------------------

def log(msg):
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    formatted = f"[{timestamp}] {msg}"
    print(formatted)
    if LOG_FILE:
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(formatted + "\n")
        except Exception:
            pass

def die(msg, remediation=None):
    log(f"ERROR: {msg}")
    if remediation:
        log(f"REMEDIATION: {remediation}")
    remove_lock()
    sys.exit(1)

def register_pid(pid):
    PID_REGISTRY.append(pid)
    try:
        pid_file = LOGS_DIR / "active_pids.json"
        pid_file.write_text(json.dumps(PID_REGISTRY), encoding="utf-8")
    except Exception:
        pass

def kill_process_tree(proc):
    if not proc or proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            proc.terminate()
            time.sleep(0.5)
            if proc.poll() is None:
                proc.kill()
    except Exception as e:
        log(f"Warning: Exception while terminating process PID {proc.pid}: {e}")

def run_cmd(cmd, cwd=None, env=None, timeout=600, shell=False, capture_label=None):
    log(f"Running: {cmd if isinstance(cmd, str) else ' '.join(cmd)}")
    proc = None
    try:
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, shell=shell
        )
        register_pid(proc.pid)
        stdout, stderr = proc.communicate(timeout=timeout)
        if capture_label:
            # Persist the patcher's full per-item accounting in the log. The
            # summary "[OK] applied successfully" alone hides per-override
            # failures (silent-failure class; observed 2026-08-30: a one-item
            # startup banner with no way to reconstruct which overrides failed).
            log(f"----- BEGIN {capture_label} -----\n{stdout}\n----- END {capture_label} -----")
            if stderr.strip():
                log(f"----- BEGIN {capture_label} (stderr) -----\n{stderr}\n----- END {capture_label} (stderr) -----")
        if proc.returncode != 0:
            log(f"Command exited with code {proc.returncode}")
            if not capture_label:
                log(f"STDOUT:\n{stdout}")
                log(f"STDERR:\n{stderr}")
            raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout, stderr=stderr)
        if capture_label and stderr.strip():
            # A captured patcher's stderr is classified too: a per-item failure
            # printed only there (patch: ...: failed to ..., [LOST] ...) must not
            # pass the gate because the patcher exited 0.
            return stdout + "\n" + stderr
        return stdout
    except subprocess.TimeoutExpired:
        log(f"Command timed out after {timeout} seconds")
        if proc:
            kill_process_tree(proc)
        raise
    except Exception as e:
        if proc:
            kill_process_tree(proc)
        raise e

# --- Lockfile Management -----------------------------------------------------

# A lock older than this is treated as orphaned regardless of its PID: a
# watchdog kill (os._exit(3)) skips remove_lock(), and PID reuse can make an
# orphaned lock's PID read as a live unrelated process, permanently blocking
# runs. Age is the tiebreaker; the ceiling comfortably exceeds any real run.
STALE_LOCK_SECONDS = 4 * 3600


def acquire_lock():
    GILLIGAN_DIR.mkdir(parents=True, exist_ok=True)
    if LOCK_FILE.exists():
        try:
            lock_data = json.loads(LOCK_FILE.read_text(encoding="utf-8"))
            pid = lock_data.get("pid")
            lock_ts = lock_data.get("timestamp")
            if isinstance(lock_ts, (int, float)) and (time.time() - lock_ts) > STALE_LOCK_SECONDS:
                age_h = (time.time() - lock_ts) / 3600
                log(f"  [WARN] Removing stale install.lock (age {age_h:.1f} h, PID {pid}); "
                    f"a lock this old is an orphan from a killed run, not a live install.")
            elif sys.platform == "win32":
                res = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True)
                if str(pid) in res.stdout:
                    die(f"Another install process is running (PID {pid}).", "Wait for active install to finish or remove ~/.tweakcc-gilligan/install.lock.")
            else:
                os.kill(pid, 0)
                die(f"Another install process is running (PID {pid}).", "Wait for active install to finish or remove ~/.tweakcc-gilligan/install.lock.")
        except Exception:
            pass
    LOCK_FILE.write_text(json.dumps({"pid": os.getpid(), "timestamp": time.time()}), encoding="utf-8")

def remove_lock():
    try:
        if LOCK_FILE.exists():
            LOCK_FILE.unlink()
    except Exception:
        pass

# --- Preflight Checks --------------------------------------------------------

def preflight_checks(require_no_claude=True):
    log("Running preflight checks...")

    # 1. Node.js Version Check (>= 20)
    node_cmd = shutil.which("node")
    if not node_cmd:
        die("Node.js not found on PATH.", "Install Node.js 20 or newer.")
    try:
        node_ver_str = subprocess.check_output([node_cmd, "--version"], text=True).strip()
        m = re.search(r"v(\d+)\.", node_ver_str)
        if m and int(m.group(1)) < 20:
            die(f"Node.js version {node_ver_str} is below required v20.", "Upgrade Node.js to version 20 or newer.")
        log(f"  [OK] Node.js version: {node_ver_str}")
    except Exception as e:
        log(f"  Warning: Could not parse Node.js version: {e}")

    # 2. Disk Space Check (~1 GB free)
    try:
        total, used, free = shutil.disk_usage(GILLIGAN_DIR)
        free_mb = free / (1024 * 1024)
        if free_mb < 1000:
            die(f"Insufficient disk space: {free_mb:.1f} MB available, ~1000 MB required.", "Free up disk space on the home directory drive.")
        log(f"  [OK] Disk space: {free_mb:.1f} MB free")
    except Exception as e:
        log(f"  Warning: Disk space check failed: {e}")

    # 3. Check for running claude processes if applying
    if require_no_claude:
        if sys.platform == "win32":
            try:
                res = subprocess.run(["tasklist", "/FI", "IMAGENAME eq claude.exe"], capture_output=True, text=True)
                if "claude.exe" in res.stdout:
                    die("A Claude Code session (claude.exe) is currently running.", "Close all active Claude Code terminal and editor sessions before applying binary patches.")
            except Exception:
                pass
        else:
            try:
                res = subprocess.run(["pgrep", "-f", "claude"], capture_output=True, text=True)
                if res.returncode == 0 and res.stdout.strip():
                    die("A Claude Code process is currently running.", "Close all active Claude Code sessions before applying binary patches.")
            except Exception:
                pass
        log("  [OK] No running claude processes detected")

    # 4. Check for native installer layout out-of-scope conflict
    native_versions = REAL_HOME / ".local" / "share" / "claude" / "versions"
    if native_versions.exists():
        dirs = [d for d in native_versions.iterdir() if d.is_dir()]
        if len(dirs) > 1:
            die(f"Multiple Claude Code installs detected under {native_versions}.",
                f"Delete obsolete version directories under {native_versions} so npm global install remains authoritative.")

    # 5. Tool Prerequisites
    for tool in ["node", "git"]:
        if not shutil.which(tool):
            die(f"Required command '{tool}' not found on PATH.", f"Install {tool} and ensure it is on PATH.")
    
    pnpm = shutil.which("pnpm")
    if not pnpm:
        log("  [WARN] pnpm not found on PATH. Will attempt fallback to npx pnpm.")

    log("  [OK] Tool prerequisites present")

# --- Git Repo Helpers --------------------------------------------------------

def ensure_repo(repo_name, git_url, branch=None, version_source=False):
    REPOS_DIR.mkdir(parents=True, exist_ok=True)
    target = REPOS_DIR / repo_name
    if not target.exists() or not (target / ".git").exists():
        if target.exists():
            shutil.rmtree(target)
        log(f"Cloning {repo_name} from {git_url}...")
        cmd = ["git", "clone"]
        if branch:
            cmd.extend(["-b", branch])
        cmd.extend([git_url, str(target)])
        run_cmd(cmd, timeout=300)
    else:
        log(f"Updating {repo_name}...")
        try:
            run_cmd(["git", "-C", str(target), "fetch", "origin"], timeout=30)
            target_branch = branch or "main"
            # The runtime clone is disposable (source is edited only in its
            # dev location). The pre-flight below rewrites tracked files in
            # it (sync-version + apply-unnerfs replay), so a dirty worktree is
            # the normal state on the next run; discard it before the
            # fast-forward instead of failing on it.
            # A run interrupted mid-git leaves .git/index.lock behind; nothing
            # else runs git in this disposable clone, so the lock is stale.
            stale_lock = target / ".git" / "index.lock"
            if stale_lock.exists():
                stale_lock.unlink()
                log(f"  [OK] {repo_name}: removed stale .git/index.lock")
            dirty = run_cmd(["git", "-C", str(target), "status", "--porcelain"], timeout=30).strip()
            if dirty:
                run_cmd(["git", "-C", str(target), "checkout", "-q", "--", "."], timeout=60)
                run_cmd(["git", "-C", str(target), "clean", "-fdq"], timeout=60)
                log(f"  [OK] {repo_name}: discarded local replay output in the runtime clone "
                    f"({len(dirty.splitlines())} path(s))")
            try:
                run_cmd(["git", "-C", str(target), "checkout", target_branch], timeout=30)
            except Exception:
                # The master fallback exists only for default-branch detection
                # (main vs master). An EXPLICITLY requested branch must exist;
                # silently landing on master could sync catalogs from the wrong
                # branch and record a target version from the wrong source.
                if branch:
                    raise
                target_branch = "master"
                run_cmd(["git", "-C", str(target), "checkout", target_branch], timeout=30)
            # Fast-forward to the fetched remote head. Without this the fetch is
            # inert: the local branch silently pins its old commit (observed 143
            # commits stale), which poisons the version-intersection result while
            # the log still reports the repo as "ready".
            try:
                behind = run_cmd(["git", "-C", str(target), "rev-list", "--count",
                                  f"{target_branch}..origin/{target_branch}"], timeout=30).strip()
                run_cmd(["git", "-C", str(target), "merge", "--ff-only",
                         f"origin/{target_branch}"], timeout=30)
                if behind not in ("", "0"):
                    log(f"  [OK] {repo_name} fast-forwarded {behind} commit(s) to origin/{target_branch}")
            except Exception as e:
                # A version-source repo feeds the greatest-common-version target computation; a clone
                # that cannot reach the fetched remote head would silently record
                # a stale target, which is the exact failure this sync exists to
                # prevent. Fatal for version sources, warn-and-continue otherwise.
                # (A dirty worktree also fails --ff-only, not only true divergence.)
                if version_source:
                    die(f"{repo_name} could not fast-forward to origin/{target_branch} ({e}). "
                        f"This repo's catalogs decide the target Claude Code version, so a "
                        f"stale or diverged clone must not proceed.",
                        f"Inspect {target}: commit/stash or discard local changes, or delete the "
                        f"clone directory and re-run --prepare to get a fresh clone.")
                log(f"  [WARN] {repo_name} could NOT fast-forward to origin/{target_branch} ({e}); "
                    f"local branch has diverged or is dirty — resolve manually. "
                    f"Continuing with the existing (possibly stale) checkout.")
        except Exception as e:
            if version_source:
                die(f"Fetch failed for version-source repo {repo_name} ({e}); its catalogs "
                    f"decide the target Claude Code version, so prepare cannot continue on "
                    f"a possibly stale clone.",
                    "Check network/GitHub access and re-run --prepare.")
            log(f"  [WARN] Fetch failed for {repo_name} ({e}); using existing checkout.")

    sha = "unknown"
    try:
        sha = run_cmd(["git", "-C", str(target), "rev-parse", "HEAD"]).strip()
    except Exception:
        pass

    log(f"  [OK] {repo_name} ready at commit {sha[:10]}")

    # Upstream sync-version probe: when the repo has a declared real upstream,
    # compare the newest "sync to Claude Code vX.Y.Z" commit subject upstream
    # against the newest one reachable from the local HEAD. The author ships
    # syncs as commits without releases, so commit subjects are the version
    # truth; a gap here means the tracked branch needs updating and no
    # amount of re-running prepare can see past it.
    probe = UPSTREAM_PROBES.get(repo_name)
    if probe:
        upstream_url, upstream_branch = probe
        try:
            # Fetch by URL into FETCH_HEAD: no persistent named remote is created
            # or trusted, so a user-configured "upstream" remote pointing at some
            # other URL can never be silently compared while the log names this one.
            run_cmd(["git", "-C", str(target), "fetch", upstream_url, upstream_branch], timeout=60)
            up_subjects = run_cmd(["git", "-C", str(target), "log", "FETCH_HEAD",
                                   "--pretty=%s", "-100"], timeout=30)
            local_subjects = run_cmd(["git", "-C", str(target), "log", "HEAD",
                                      "--pretty=%s", "-200"], timeout=30)

            def newest_sync_version(subjects):
                # Highest semver among matched sync subjects, not first-in-log:
                # a revert or a hotfix onto an old line would otherwise report a
                # lower version as current.
                versions = SYNC_SUBJECT_RE.findall(subjects)
                if not versions:
                    return None
                return max(versions, key=lambda v: [int(x) for x in v.split(".")])

            up_ver = newest_sync_version(up_subjects)
            local_ver = newest_sync_version(local_subjects)
            def semver_key(v):
                return [int(x) for x in v.split(".")]

            if up_ver and local_ver and semver_key(up_ver) > semver_key(local_ver):
                log(f"  [WARN] {repo_name}: real upstream ({upstream_url}) has synced to "
                    f"Claude Code v{up_ver} (per commit subjects), but the tracked branch "
                    f"supports only v{local_ver}. The tracked branch needs updating "
                    f"before newer Claude Code versions can be targeted.")
            elif up_ver and local_ver and semver_key(local_ver) > semver_key(up_ver):
                log(f"  [OK] {repo_name}: tracked branch (v{local_ver}) is AHEAD of the real "
                    f"upstream (v{up_ver} per commit subjects); no update needed.")
            elif up_ver and not local_ver:
                log(f"  [WARN] {repo_name}: upstream reports sync to v{up_ver}, but no sync "
                    f"commit subject was found on the local branch; cannot compare.")
            elif up_ver:
                log(f"  [OK] {repo_name}: in sync with real upstream (both at v{up_ver} per commit subjects)")
            else:
                log(f"  [WARN] {repo_name}: no 'sync to Claude Code vX.Y.Z' commit subject found "
                    f"in the newest 100 upstream commits; upstream may have changed its "
                    f"commit conventions — probe inconclusive.")
        except Exception as e:
            log(f"  [WARN] {repo_name}: upstream sync-version probe failed ({e}); "
                f"continuing without upstream comparison.")

    return target, sha

def find_bash_executable():
    bash_path = shutil.which("bash")
    if bash_path:
        return pathlib.Path(bash_path)
    
    if sys.platform == "win32":
        candidates = [
            pathlib.Path(r"C:\Programs\Programming\Git\bin\bash.exe"),
            pathlib.Path(r"C:\Program Files\Git\bin\bash.exe"),
            pathlib.Path(r"C:\Program Files (x86)\Git\bin\bash.exe")
        ]
        for c in candidates:
            if c.exists():
                return c
    return None

def clean_poisoned_backup():
    log("Checking for poisoned tweakcc backup...")
    backup_file = TWEAKCC_HOME / "native-binary.backup"
    orig_js = TWEAKCC_HOME / "native-claudejs-orig.js"
    removed = False
    if backup_file.exists():
        backup_file.unlink()
        log(f"  [OK] Removed {backup_file}")
        removed = True
    if orig_js.exists():
        orig_js.unlink()
        log(f"  [OK] Removed {orig_js}")
        removed = True
    if not removed:
        log("  [INFO] No tweakcc backup files were present.")

# --- Staged Workflow Actions -------------------------------------------------

def ensure_python3_shim():
    """Windows only. install.sh and upgrade.sh spawn `python3`; no python3.exe
    exists on Windows, and a bare extensionless `python3` shim gets ShellExecuted
    into an endless "Select an app" picker. A `python3.bat` in ~/.local/bin is
    what cmd/CreateProcess PATH lookups resolve instead. Verify it, create it
    when absent, and warn when the directory is not on PATH."""
    if os.name != "nt":
        return
    bin_dir = pathlib.Path.home() / ".local" / "bin"
    shim = bin_dir / "python3.bat"
    if shim.exists():
        log(f"  [OK] python3 shim present: {shim}")
    else:
        bin_dir.mkdir(parents=True, exist_ok=True)
        shim.write_text("@echo off\r\nrem Windows-side python3 shim (written by tweakcc-update install.py --prepare)\r\npython %*\r\n", encoding="ascii")
        log(f"  [OK] python3 shim created: {shim}")
    path_entries = [e.strip().lower().rstrip("\\") for e in os.environ.get("PATH", "").split(os.pathsep)]
    if str(bin_dir).lower().rstrip("\\") not in path_entries:
        log(f"  [WARN] {bin_dir} is not on PATH; Windows-side python3 spawns in install.sh/upgrade.sh will fail until it is.")



# --- tweakcc-fixed checkout selection ---------------------------------------

def _git_out(repo, *args, timeout=60):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True,
                                   stderr=subprocess.STDOUT, timeout=timeout)

_CATALOG_RE = re.compile(r"prompts-(\d+)\.(\d+)\.(\d+)\.json")

def _newest_catalog_version(repo, ref):
    names = _git_out(repo, "ls-tree", "--name-only", f"{ref}:data/prompts").split()
    versions = [tuple(int(x) for x in m.groups()) for n in names if (m := _CATALOG_RE.fullmatch(n))]
    return max(versions) if versions else None

def select_tweakcc_ref(repo, target):
    """Derive the tweakcc-fixed commit to build for the target Claude Code version.

    Each tweakcc-fixed release patches ONE Bun binary format (old single-module
    up to CC 2.1.241; code-split from 2.1.246), yet origin/main still ships
    every old catalog, so catalog presence does not prove the checked-out
    extractor can parse the target. The release that CATALOGUED the target did
    parse that binary, so: pick the newest release tag whose newest catalog is
    the target. Fallback: the last commit on origin/main that touched the
    target's catalog file. Returns (label, sha); raises ValueError when the
    target was never catalogued (then it cannot be the greatest common version,
    so this is a real defect, not a skip).
    ponytail: a same-era patcher fix that lands after the selected release is
    not picked up until tweakcc-fixed re-catalogues the target; safe over optimal.
    """
    tv = tuple(int(x) for x in target.split("."))
    for tag in _git_out(repo, "tag", "--list", "v*", "--sort=-v:refname").split():
        if _newest_catalog_version(repo, tag) == tv:
            return tag, _git_out(repo, "rev-list", "-n", "1", tag).strip()
    sha = _git_out(repo, "log", "-1", "--format=%H", "origin/main", "--",
                   f"data/prompts/prompts-{target}.json").strip()
    if sha:
        return f"last commit that catalogued CC {target}", sha
    # No release catalogued the target EXACTLY (tweakcc-fixed can skip a version:
    # it went 2.1.319 -> 2.1.322, so 2.1.321 has no catalog). The extractor still
    # parses the target when it is the SAME Bun binary-format era (old
    # single-module <= 2.1.241; code-split >= 2.1.246), so pick the NEAREST
    # release whose newest catalog is >= the target and in the same era. That
    # release parsed a binary of the target's format, so its extractor reads the
    # target binary (see the binary-format section of version-update.md).
    def _era(v):
        return "code-split" if v >= (2, 1, 246) else "old"
    target_era = _era(tv)
    best_tag, best_ver = None, None
    for tag in _git_out(repo, "tag", "--list", "v*", "--sort=-v:refname").split():
        cv = _newest_catalog_version(repo, tag)
        if cv is None:
            continue
        if cv >= tv and _era(cv) == target_era:
            if best_ver is None or cv < best_ver:
                best_ver, best_tag = cv, tag
    if best_tag is not None:
        bv = ".".join(str(x) for x in best_ver)
        return (f"nearest same-era release catalogues CC {bv} >= target {target}",
                _git_out(repo, "rev-list", "-n", "1", best_tag).strip())
    raise ValueError(f"tweakcc-fixed has no release tag or commit that catalogues CC {target} "
                     f"or a newer version in the same binary-format era")

def checkout_exact(repo, sha):
    # reset --hard, not a bare checkout: an install run leaves CRLF/LF churn in
    # tracked files, and a bare checkout would build modified source while
    # rev-parse HEAD reports the selected commit.
    run_cmd(["git", "-C", str(repo), "checkout", "-q", sha], timeout=30)
    run_cmd(["git", "-C", str(repo), "reset", "--hard", "-q", sha], timeout=30)

def _norm_url(url):
    url = (url or "").strip().rstrip("/")
    return url[:-4] if url.endswith(".git") else url


def resolve_dev_repo(arg=None):
    """The unnerfcc dev clone to publish from: --dev-repo, else UNNERFCC_DEV_REPO,
    else <project root>/unnerfcc when this script runs from a project-local skill
    (<root>/.claude/skills/tweakcc-update/scripts). None when no clone exists, so
    an installed plugin copy with no dev clone skips the publish step."""
    cand = arg or os.environ.get("UNNERFCC_DEV_REPO")
    if not cand:
        parents = pathlib.Path(__file__).resolve().parents
        if len(parents) < 5:
            return None
        cand = str(parents[4] / "unnerfcc")
    p = pathlib.Path(cand)
    return str(p) if (p / ".git").exists() else None


def publish_stage(dev_repo, message, expected_url=UNNERFCC_URL, branch=UNNERFCC_BRANCH):
    """Commit the dev clone's uncommitted work with `message`, then push `branch`
    to origin, so the runtime clone that --prepare syncs holds the work.
    Returns the pushed sha, or None when no dev clone is configured.
    Dies on: a wrong origin, a wrong branch, uncommitted work with no message,
    or an origin that is ahead (pull first; never force)."""
    if not dev_repo:
        log("No unnerfcc dev clone found (set UNNERFCC_DEV_REPO or --dev-repo); publish skipped. "
            "The apply installs what is already pushed.")
        return None
    repo = pathlib.Path(dev_repo)
    if not (repo / ".git").exists():
        die(f"{repo} is not a git clone.", "Point --dev-repo or UNNERFCC_DEV_REPO at the unnerfcc dev clone.")
    g = lambda *a: run_cmd(["git", "-C", str(repo), *a], timeout=120).strip()
    # Every effective URL must be the install source: the fetch URL, and each push
    # URL (remote.origin.pushurl can send a push somewhere else than the fetch URL).
    urls = [g("remote", "get-url", "origin")] + g("remote", "get-url", "--push", "--all", "origin").splitlines()
    wrong = [u for u in urls if u.strip() and _norm_url(u) != _norm_url(expected_url)]
    if wrong:
        die(f"{repo} origin uses {', '.join(wrong)}, but the apply installs from {expected_url}.",
            "Publish from the clone whose origin fetch and push URLs are the install source.")
    current = g("branch", "--show-current")
    if current != branch:
        die(f"{repo} is on branch '{current}', but the apply installs '{branch}'.",
            f"Check out {branch} in the dev clone, then run the script again.")
    if g("status", "--porcelain"):
        msg = (message or "").strip()
        if not msg:
            die(f"{repo} has uncommitted changes and no commit message was given.",
                "Run the script again and type a commit message that states the intent of the change.")
        g("add", "-A")
        g("commit", "-q", "-m", msg)
        log(f"  [OK] Committed the dev clone's changes: {msg}")
    # Full refspecs, so remote.origin.fetch and remote.origin.push cannot change
    # which ref is read or written. No "+": a rewritten remote history fails loudly.
    tracking = f"refs/remotes/origin/{branch}"
    g("fetch", "-q", "origin", f"refs/heads/{branch}:{tracking}")
    behind = int(g("rev-list", "--count", f"HEAD..{tracking}") or "0")
    if behind:
        die(f"origin/{branch} has {behind} commit(s) that the dev clone lacks.",
            f"Pull origin/{branch} into the dev clone and resolve any conflict, then run the script again. Never force-push.")
    ahead = int(g("rev-list", "--count", f"{tracking}..HEAD") or "0")
    if ahead:
        g("push", "-q", "origin", f"refs/heads/{branch}:refs/heads/{branch}")
        log(f"  [OK] Pushed {ahead} commit(s) to {expected_url} {branch}")
    sha = g("rev-parse", "HEAD")
    # Read the branch from the remote itself, not from a local tracking ref.
    remote_line = g("ls-remote", "origin", f"refs/heads/{branch}")
    remote_sha = remote_line.split()[0] if remote_line else ""
    if remote_sha != sha:
        die(f"{expected_url} {branch} is at {remote_sha[:7] or 'nothing'}, not at the dev clone HEAD {sha[:7]}.",
            "Read the git output above, fix the push, then run the script again.")
    log(f"  [OK] {expected_url} {branch} is at {sha[:7]}; --prepare installs this commit")
    return sha


def external_script_text(platform, install_py, verify_py, pinned_target):
    """The external apply script: publish the dev clone, prepare (its rule replay in
    the fresh runtime clone is the dry run), pause for review, apply, verify."""
    pin = f" --target-version {pinned_target}" if pinned_target else ""
    if platform == "win32":
        return f"""@echo off
echo === tweakcc-gilligan: publish, dry run, apply ===
echo Step 1 of 4: commit and push the unnerfcc dev clone.
set "UNNERF_MSG="
set /p "UNNERF_MSG=Commit message for uncommitted unnerfcc changes (press Enter if there are none): "
python "{install_py}" --publish --message "%UNNERF_MSG%"
if %errorlevel% neq 0 (
    echo install.py --publish failed!
    pause
    exit /b 1
)
echo Step 2 of 4: prepare. The rule replay below is the dry run.
python "{install_py}" --prepare --no-external-script{pin}
if %errorlevel% neq 0 (
    echo install.py --prepare failed! Nothing was applied to the binary.
    pause
    exit /b 1
)
echo Step 3 of 4: read the dry run above. Close ALL Claude Code sessions now.
echo Press a key to apply to the binary, or close this window to stop.
pause
python "{install_py}" --apply
if %errorlevel% neq 0 (
    echo install.py --apply failed!
    pause
    exit /b 1
)
echo Step 4 of 4: verify.
python "{verify_py}"
if %errorlevel% neq 0 (
    echo verify.py failed!
    pause
    exit /b 1
)
echo === Published, applied, and verified ===
pause
"""
    return f"""#!/usr/bin/env bash
set -e
echo "=== tweakcc-gilligan: publish, dry run, apply ==="
echo "Step 1 of 4: commit and push the unnerfcc dev clone."
read -r -p "Commit message for uncommitted unnerfcc changes (press Enter if there are none): " UNNERF_MSG
python3 "{install_py}" --publish --message "$UNNERF_MSG"
echo "Step 2 of 4: prepare. The rule replay below is the dry run."
python3 "{install_py}" --prepare --no-external-script{pin}
echo "Step 3 of 4: read the dry run above. Close ALL Claude Code sessions now."
read -r -p "Press Enter to apply to the binary, or Ctrl+C to stop. " _
python3 "{install_py}" --apply
echo "Step 4 of 4: verify."
python3 "{verify_py}"
echo "=== Published, applied, and verified ==="
"""


def write_if_changed(path, text):
    """Write only when the content differs. The running external script calls
    --prepare, which regenerates that same script; cmd.exe reads a running
    batch file from disk by offset, so rewriting it mid-run corrupts the run."""
    path = pathlib.Path(path)
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def prepare_stage(pinned_target=None, write_external_script=True):
    log("=== Stage 1: Preparing tweakcc-gilligan Setup ===")
    preflight_checks(require_no_claude=False)
    ensure_python3_shim()

    # Recipe Step 5: Clean Poisoned Backup
    clean_poisoned_backup()

    # Sync repositories FIRST. The greatest-common-version check below reads the clones' catalogs,
    # so computing it before the sync would record a target from stale clones
    # (observed: a 143-commit-stale tweakcc-fixed pinned the target at an old
    # version while newer catalogs sat unfetched).
    tweakcc_repo, twk_sha = ensure_repo("tweakcc-fixed", "https://github.com/skrabe/tweakcc-fixed.git", version_source=True)
    unnerf_repo, unf_sha = ensure_repo("unnerfcc", UNNERFCC_URL, branch=UNNERFCC_BRANCH, version_source=True)
    lcc_repo, lcc_sha = ensure_repo("lobotomized-claude-code", "https://github.com/skrabe/lobotomized-claude-code.git")

    # Recipe Step 3: Determine the greatest-common-version target (from the now-current clones).
    # A prepare that cannot determine and record the target is a failed prepare:
    # the apply stage would either skip the stock reset or reset to the wrong
    # version, so every miss here dies loudly instead of skipping silently.
    version_check_script = pathlib.Path(__file__).resolve().parent / "check_version_intersection.py"
    if not version_check_script.exists():
        die(f"check_version_intersection.py not found next to install.py ({version_check_script}).",
            "Restore the skill's scripts directory; prepare cannot record a target version without it.")
    log("Checking greatest common supported Claude Code version...")
    try:
        version_check_out = run_cmd([sys.executable, str(version_check_script)])
        log(version_check_out.strip())
    except subprocess.CalledProcessError as e:
        # The script exits 1 (so run_cmd raises) when an upstream probe failed
        # and it printed RESULT-UNCERTAIN, a local-catalog fallback that may
        # understate the true target. Recording that would present a guess as
        # authoritative, so prepare stops with the specific remediation.
        if re.search(r"^RESULT-UNCERTAIN:", e.output or "", re.MULTILINE):
            log((e.output or "").strip())
            die("The version check could not read one or both upstreams; its RESULT is an uncertain local fallback.",
                "Restore GitHub API access (or wait out the rate limit) and re-run --prepare; do not record an uncertain target.")
        die(f"Greatest-common-version check failed: {e}",
            "Fix the error above and re-run --prepare; the apply stage must not run without a recorded target version.")
    except Exception as e:
        die(f"Greatest-common-version check failed: {e}",
            "Fix the error above and re-run --prepare; the apply stage must not run without a recorded target version.")
    # The RESULT line may carry a parenthetical between the label and "=":
    # "RESULT: greatest common version (both patchers' upstream support) = 2.1.257".
    m = re.search(r"^RESULT: greatest common version[^=\n]*= (\d+\.\d+\.\d+)", version_check_out, re.MULTILINE)
    if not m:
        die("The greatest-common-version check ran but its output did not contain a 'RESULT: greatest common version ... = <ver>' line.",
            f"check_version_intersection.py output format drifted; raw output above. Fix the parser or the script.")
    greatest_common_version = m.group(1)

    # An explicit --target-version pins a DELIBERATELY older target, so a
    # content remediation can ship against the installed binary without being
    # dragged into a version update (hard rule 7: never mix the two jobs).
    # RESULT names the newest SERVABLE catalog, which rises whenever an upstream
    # publishes, so without a pin --prepare would keep re-targeting that newer
    # version and the recorded target would never match the installed binary.
    pinned = pinned_target
    if pinned:
        applicable = re.search(r"^APPLICABLE:[^=\n]*= (\d+\.\d+\.\d+)",
                               version_check_out, re.MULTILINE)
        servable = {applicable.group(1)} if applicable else set()
        servable.add(greatest_common_version)
        if pinned not in servable:
            die(f"--target-version {pinned} is not a servable target "
                f"(the check reports APPLICABLE "
                f"{applicable.group(1) if applicable else 'unknown'} and RESULT "
                f"{greatest_common_version}).",
                "Pin a version whose prompt catalog can be resolved, or drop the "
                "flag to take RESULT. A target with no catalog dies later in "
                "sync-version.mjs with 'prompts-<ver>.json not found'.")
        if pinned != greatest_common_version:
            log(f"  [WARN] Pinned target @{pinned} is older than RESULT "
                f"@{greatest_common_version}; this prepare targets the pin.")
        greatest_common_version = pinned

    # Record the target for the apply stage (do NOT run npm install during prepare)
    target_version_file = GILLIGAN_DIR / "target_version.txt"
    target_version_file.write_text(greatest_common_version, encoding="utf-8")
    log(f"  [OK] Recorded target version @{greatest_common_version} for apply stage")

    # Derive the tweakcc-fixed checkout from the target (no hard-coded pin; see
    # select_tweakcc_ref). Done AFTER the version check, which needs the full
    # catalog set that origin/main carries, and BEFORE the build below.
    try:
        run_cmd(["git", "-C", str(tweakcc_repo), "fetch", "-q", "origin", "--tags"], timeout=60)
        ref_label, ref_sha = select_tweakcc_ref(tweakcc_repo, greatest_common_version)
        checkout_exact(tweakcc_repo, ref_sha)
    except Exception as e:
        die(f"Could not select a tweakcc-fixed commit for CC {greatest_common_version} ({e}).",
            "tweakcc-fixed must carry a release whose newest catalog is the target, or a commit that "
            "catalogued it. Check https://github.com/skrabe/tweakcc-fixed/tree/main/data/prompts, then re-run --prepare.")
    twk_sha = ref_sha
    log(f"  [OK] tweakcc-fixed checked out at {ref_label} ({ref_sha[:7]}) for CC {greatest_common_version}")

    # Pre-flight rule-set drift check. install.sh runs apply-unnerfs --check at
    # APPLY time (external, all sessions closed); a single stale rule there aborts
    # the whole apply before the binary splice, so a fresh correct fix reaches
    # nothing and the user round-trips back into a session to fix it. Run the same
    # sync + full-set --check HERE, inside the session, so any drifted stock
    # (e.g. a bare ${} that a new CC version renamed to a named placeholder) fails
    # prepare loudly with apply-unnerfs's own drift diagnosis, cheap to fix, before
    # the external run. Uses the same bash the apply uses so the check sees exactly
    # what the apply will splice.
    log("Pre-flight: syncing system-prompts and checking the full rule set for stock drift...")
    bash_exe = find_bash_executable()
    if bash_exe is None:
        die("bash not found; cannot run the pre-flight rule-set check.",
            "Install Git for Windows (bash) or ensure bash is on PATH, then re-run --prepare.")
    bash_exe = str(bash_exe)  # find_bash_executable returns a Path; run_cmd joins the list to log it
    sync_mjs = (unnerf_repo / "scripts" / "sync-version.mjs").as_posix()
    apply_py = (unnerf_repo / "scripts" / "apply-unnerfs.py").as_posix()
    # Mirror install.sh's own sequence (sync -> apply -> check): --check alone
    # exits 1 on a FRESH sync because every rule "would change" (not-yet-applied),
    # which is not drift. Applying first, THEN checking, isolates true drift: a
    # stale-stock rule reports FAILED (exit 1) while a clean set exits 0.
    # A fresh clone has no node_modules; sync-version.mjs imports gray-matter
    # and dies with ERR_MODULE_NOT_FOUND without it. Install the declared
    # dependencies once, inside the same login shell that resolves node/npm.
    preflight_cmd = (
        f"cd '{unnerf_repo.as_posix()}' && "
        f"if [ ! -d node_modules ]; then npm install --no-audit --no-fund; fi && "
        f"node '{sync_mjs}' '{greatest_common_version}' && "
        f"python3 '{apply_py}' --quiet && "
        f"python3 '{apply_py}' --check --quiet"
    )
    try:
        # -lc (login shell) is required, not -c: the login shell sources the
        # Git-Bash profile that puts node and python3 on PATH. A change to -c
        # would break their resolution and misfire this block as a phantom sync
        # error. This matches the apply stage's own bash invocation.
        run_cmd([bash_exe, "-lc", preflight_cmd])
        log("  [OK] Rule-set pre-flight check clean (0 FAILED); no stale stock.")
    except Exception as e:
        # The compound command can fail for drift (a rule's stock no longer
        # byte-matches the store -> apply-unnerfs reports FAILED) OR for a
        # non-drift reason (sync-version.mjs download/dep error, a timeout).
        # {e} is only the CalledProcessError summary; run_cmd already logged the
        # sub-process STDOUT/STDERR above, so point the user there and let the
        # reported FAILED-rule count, not this message, decide the remediation.
        die(f"Pre-flight sync+apply+check failed ({e}). See the sub-process output logged above "
            f"for the real cause against the {greatest_common_version} store.",
            "If the output above shows one or more FAILED rules, re-anchor each FAILED rule's stock "
            "in unnerfcc/scripts/apply-unnerfs.py to the current store body, commit and push, then "
            "re-run --prepare. If it shows a sync or dependency error instead (not a FAILED rule), "
            "fix that error and re-run --prepare. Do not run the external apply until this check is "
            "clean: install.sh aborts the whole apply on any FAILED rule.")

    # Build tweakcc-fixed. ALWAYS rebuild, never gate on dist/ existing: dist/
    # is gitignored, so a checkout or fast-forward that changes src/ leaves a
    # stale dist/ in place. The old "if not dist_mjs.exists()" gate then ran the
    # leftover build from the PREVIOUS source (a 2.8.0 dist over v2.7.38
    # source), silently defeating the selected checkout. Deleting dist/ forces
    # the build to reflect the currently checked-out source.
    dist_mjs = tweakcc_repo / "dist" / "index.mjs"
    dist_dir = tweakcc_repo / "dist"
    log("Building tweakcc-fixed (from current checkout)...")
    if dist_dir.exists():
        shutil.rmtree(dist_dir, ignore_errors=True)
    pnpm = shutil.which("pnpm") or "pnpm"
    run_cmd([pnpm, "install"], cwd=str(tweakcc_repo), timeout=300, shell=(sys.platform == "win32"))
    run_cmd([pnpm, "build"], cwd=str(tweakcc_repo), timeout=180, shell=(sys.platform == "win32"))
    if not dist_mjs.exists():
        die("Failed to build tweakcc-fixed (dist/index.mjs missing).", "Check pnpm build output in logs.")

    # Populate system-reminders from LCC repo
    log("Populating system-reminders directory in real HOME...")
    SYS_REMINDERS_DIR.mkdir(parents=True, exist_ok=True)
    lcc_reminders = lcc_repo / "system-reminders"
    if lcc_reminders.exists():
        copied_count = 0
        for md_file in lcc_reminders.glob("*.md"):
            shutil.copy(md_file, SYS_REMINDERS_DIR / md_file.name)
            copied_count += 1
        log(f"  [OK] Copied {copied_count} reminder override files into {SYS_REMINDERS_DIR}")
    else:
        log("  Warning: LCC system-reminders directory not found.")

    # Refuse any un-nerf rule whose surface an override SHADOWS. tweakcc-fixed
    # applies the override first, so the rule's stock text is gone from the
    # bundle before unnerfcc runs; the external apply then reports
    # "[LOST] <id>: couldNotFind" and aborts (2026-09-01: the
    # system-reminder-task-tools-reminder rule did exactly this on 2.1.258).
    # The store-based --check above cannot see it (the store still holds the
    # stock text), so intersect the rule ids with the `shadows:` lists here.
    log("Pre-flight: checking that no un-nerf rule targets a surface an override shadows...")
    shadowed = set()
    for md_file in sorted(lcc_reminders.glob("*.md")) if lcc_reminders.exists() else []:
        m = re.search(r"^shadows:\s*\n((?:[ \t]+-[ \t]*\S+[ \t]*\n)+)",
                      md_file.read_text(encoding="utf-8"), re.M)
        if m:
            shadowed.update(x.strip().lstrip("-").strip() for x in m.group(1).splitlines())
    rules_dump = GILLIGAN_DIR / "logs" / "rules-dump.json"
    run_cmd([bash_exe, "-lc", f"python3 '{apply_py}' --dump-rules '{rules_dump.as_posix()}'"])
    try:
        rule_ids = {r["id"] for r in json.loads(rules_dump.read_text(encoding="utf-8"))}
    except (OSError, ValueError, KeyError, TypeError) as e:
        die(f"Cannot read the rules dump at {rules_dump} ({e}).",
            "apply-unnerfs.py --dump-rules must write a JSON list of {id, stock, unnerf}; fix that first.")
    clash = sorted(rule_ids & shadowed)
    if clash:
        die(f"{len(clash)} un-nerf rule(s) target a surface that a system-reminder override shadows: "
            f"{', '.join(clash)}. The external apply would report [LOST] couldNotFind for each.",
            "Remove each named rule from unnerfcc/scripts/apply-unnerfs.py, reset its .md to stock, "
            "leave a NO RULE comment naming the override, commit and push, then re-run --prepare. "
            "Carry the change in the override file instead (SKILL.md runbook, shadowed rules).")
    log(f"  [OK] {len(rule_ids)} rule ids, {len(shadowed)} shadowed surfaces, no overlap.")

    # Configure tweakcc Installation Path
    launcher = shutil.which("claude")
    if not launcher:
        die("Claude Code 'claude' binary not found on PATH.", "Install Claude Code via npm install -g @anthropic-ai/claude-code@<version>.")

    real_bin = pathlib.Path(launcher).resolve()
    if sys.platform == "win32" and real_bin.suffix.lower() != ".exe":
        npm_exe = real_bin.parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        if npm_exe.exists():
            real_bin = npm_exe

    log(f"Configuring tweakcc config.json in {TWEAKCC_HOME}...")
    TWEAKCC_HOME.mkdir(parents=True, exist_ok=True)
    cfg_file = TWEAKCC_HOME / "config.json"
    cfg_data = {}
    if cfg_file.exists():
        try:
            cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
        except Exception:
            cfg_data = {}
    cfg_data["ccInstallationPath"] = str(real_bin).replace("\\", "/")
    cfg_file.write_text(json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8")
    log(f"  [OK] Configured ccInstallationPath = {real_bin}")

    # Generate External Apply Script (to respect hard session boundary)
    install_py_path = pathlib.Path(__file__).resolve().as_posix()
    verify_py_path = (pathlib.Path(__file__).resolve().parent / "verify.py").as_posix()
    ext_script = GILLIGAN_DIR / ("apply-external.bat" if sys.platform == "win32" else "apply-external.sh")
    if not write_external_script:
        # The external script itself runs this prepare. cmd.exe reads a running
        # batch file by byte offset, so rewriting it here would corrupt the run.
        log(f"  [OK] External apply script left as is (--no-external-script): {ext_script}")
    else:
        script_content = external_script_text(sys.platform, install_py_path, verify_py_path, pinned_target)
        if write_if_changed(ext_script, script_content):
            log(f"  [OK] Generated external apply script: {ext_script}")
        else:
            log(f"  [OK] External apply script unchanged: {ext_script}")
        if sys.platform != "win32":
            ext_script.chmod(0o755)

    log("\n=== Stage 1 Complete ===")
    log(f"To complete patching outside Claude Code, run: {ext_script}")

# Per-item failure markers in patcher output. Exit code 0 from a patcher does
# NOT prove every override landed: tweakcc-fixed exits 0 while individual
# prompt overrides fail or skip. These patterns turn per-item failures into a
# loud abort instead of a silently incomplete patch.
# Anchored to line start: tweakcc-fixed prints one free-text description line
# per prompt file ("...subscription failed to arm...") and an unanchored
# "failed to " matched those descriptions as failures (2026-09-01: 5 false
# positives aborted a successful 2.1.258 apply). Real failures are
# "patch: <name>: failed to ...", "Error: ...", "\u2716 Error ..." at column 0
# (descriptions are indented, so lines are matched unstripped).
# The "\u2716 Error downloading system prompts" line is NOT a real failure: it is
# tweakcc-fixed reporting that its release ships no stock prompts for the target
# CC version, which it treats as non-fatal ("skipping system prompt
# customizations", then "Customizations applied successfully!", exit 0). This
# project applies the system-prompt un-nerfs through unnerfcc, not tweakcc-fixed,
# so that condition is benign here and must not abort the chain before unnerfcc
# runs (2026-11-10: it aborted a 2.1.321 apply, leaving the binary un-nerf-free).
# It is surfaced as a version-conditional skip instead.
# The per-item patch listing marks each entry with a leading glyph: ✓ for
# applied, ✗ for failed. Both are INDENTED, so the column-0 anchors above
# cannot reach them, and a failed entry went uncounted: the 2026-12-07 2.1.321
# apply printed "✗ Reminder: Nested memory reference (override): unknown
# placeholder" while install.py counted zero failures and verify.py then
# certified "no failure markers" over a real per-item failure.
# The GLYPH disambiguates here, not the column: that run carried 46 "✓"
# lines and exactly 1 "✗", and every free-text per-prompt description the
# column-0 anchors exist to exclude carries "✓". So match "✗" at any
# indentation.
TWEAKCC_FAIL_PATTERNS = [r"^patch: .*: failed to ", r"^inline-blob: failed", r"^Error: ",
                         r"^✖ Error(?! downloading system prompts)",
                         r"^\s*✗ ",
                         r"^Failed to read markdown file", r"\[FAILED"]
# Version-conditional skips worth surfacing (not the free-text descriptions).
TWEAKCC_SKIP_PATTERN = r"\bskipping\b|^Skipped \d+ up-to-date|^Unresolved placeholder|^\u2716 Error downloading system prompts"
# unnerfcc's summary counter line carries "skipped=N"; a zero count is not a skipped
# item (2026-09-02: "skipped=0" was logged as "[WARN] skipped item").
UNNERFCC_SKIP_PATTERN = r"\bskipped\b(?!=0\b)"
TWEAKCC_NOTFOUND_PATTERN = r"^Could not find system prompt"  # hundreds per run (platform-conditional prompts); counted, not listed
# "[LOST] <id>: couldNotFind" is patch-prompts.mjs reporting an un-nerf that never
# reached the bundle; install.sh still exits 0 (2026-09-01: one lost rule passed
# this gate as "applied successfully").
UNNERFCC_FAIL_PATTERNS = [r"\[FAILED", r"\[LOST\]", r"UN-NERF\(S\) FAILED TO SPLICE",
                         r"Rules FAILED\s*:\s*[1-9]", r"Missing files\s*:\s*[1-9]"]


# A leading run of ANSI SGR escapes (chalk color, when a caller forces color onto
# the captured pipe) must not defeat the column-0 anchors above.
ANSI_SGR_PREFIX = re.compile(r"^(?:\x1b\[[0-9;]*m)+")

PATCHER_FAIL_PATTERNS = {"tweakcc-fixed": TWEAKCC_FAIL_PATTERNS, "unnerfcc": UNNERFCC_FAIL_PATTERNS}


def classify_patcher_output(name, output):
    """Pure classifier shared by the installer and verify.py: returns
    (failures, skipped, not_found_count) for one patcher's captured output.
    Lines are matched after stripping a leading ANSI SGR run and trailing
    whitespace only, so indentation still distinguishes a real column-0 marker
    from an indented free-text description."""
    fail_patterns = PATCHER_FAIL_PATTERNS[name]
    bad, skipped, not_found = [], [], 0
    for line in output.splitlines():
        s = ANSI_SGR_PREFIX.sub("", line).rstrip()
        if any(re.search(p, s, re.IGNORECASE) for p in fail_patterns):
            bad.append(s)
        elif name == "tweakcc-fixed" and re.search(TWEAKCC_NOTFOUND_PATTERN, s):
            not_found += 1
        elif re.search(TWEAKCC_SKIP_PATTERN if name == "tweakcc-fixed" else UNNERFCC_SKIP_PATTERN, s, re.IGNORECASE) and not re.search(r"already un-nerfed", s, re.IGNORECASE):
            skipped.append(s)
    return bad, skipped, not_found


def check_patcher_output(name, output):
    """Die loudly when a patcher's output carries per-item failure markers.
    'skipped' lines are surfaced as warnings but do not abort: some skips are
    version-conditional by design; a failure marker never is."""
    bad, skipped, not_found = classify_patcher_output(name, output)
    for s in skipped:
        log(f"  [WARN] {name} skipped item: {s}")
    if not_found:
        log(f"  [WARN] {name}: {not_found} prompt override(s) not found in cli.js (platform-conditional; full list in this log)")
    if bad:
        for s in bad:
            log(f"  [FAIL] {name}: {s}")
        die(f"{name} reported {len(bad)} per-item failure(s); the patch is INCOMPLETE.",
            "Read the failure lines above (full output is in this log). Fix the named overrides/rules, then re-run the apply. Do not treat this binary as fully patched.")


def apply_stage():
    log("=== Stage 2: Applying Patches to Binary ===")
    preflight_checks(require_no_claude=True)

    # Recipe Step 4: Reset Target Version to Stock
    greatest_common_version = None
    target_version_file = GILLIGAN_DIR / "target_version.txt"
    if target_version_file.exists():
        try:
            greatest_common_version = target_version_file.read_text(encoding="utf-8").strip()
        except Exception:
            pass

    if not greatest_common_version:
        # No recompute fallback here, deliberately: the apply stage patches the
        # binary against the repository state the PREPARE stage staged, so the
        # target version must be the one prepare recorded. Recomputing now could
        # silently pick a different version than the staged artifacts were
        # prepared for (catalogs may have advanced since), defeating the staged
        # handoff. A missing record means prepare did not complete; fail loudly.
        die("No recorded target Claude Code version (target_version.txt missing or unreadable).",
            "Run python scripts/install.py --prepare first; the apply stage only accepts the version prepare recorded.")

    log(f"Resetting Claude Code to stock version @{greatest_common_version}...")
    try:
        npm_cmd = shutil.which("npm") or "npm"
        run_cmd([npm_cmd, "install", "-g", f"@anthropic-ai/claude-code@{greatest_common_version}"], timeout=300, shell=(sys.platform == "win32"))
        log(f"  [OK] Reset Claude Code to stock @{greatest_common_version}")
    except Exception as e:
        die(f"Stock reset to @{greatest_common_version} failed: {e}",
            "Patching on top of an unknown or already-patched binary is unsafe. Fix npm/network and re-run the apply.")

    tweakcc_repo = REPOS_DIR / "tweakcc-fixed"
    unnerf_repo = REPOS_DIR / "unnerfcc"
    dist_mjs = tweakcc_repo / "dist" / "index.mjs"

    if not dist_mjs.exists():
        die("tweakcc-fixed dist/index.mjs missing.", "Run python scripts/install.py --prepare first.")

    # Apply tweakcc-fixed
    log("Applying tweakcc-fixed code patches...")
    twk_out = run_cmd(["node", str(dist_mjs), "--apply"], timeout=180,
                      capture_label="TWEAKCC-FIXED OUTPUT")
    check_patcher_output("tweakcc-fixed", twk_out)
    log("  [OK] tweakcc-fixed applied successfully (per-item accounting logged, no failure markers)")

    # Apply unnerfcc
    log("Applying unnerfcc prompt un-nerfs...")
    if sys.platform == "win32":
        git_bash = find_bash_executable()
        if not git_bash or not git_bash.exists():
            die("Git Bash not found.", "Install Git for Windows or check bash installation path.")
        bash_cmd = f"cd '{unnerf_repo.as_posix()}' && ./install.sh"
        unf_out = run_cmd([str(git_bash), "-lc", bash_cmd], timeout=600,
                          capture_label="UNNERFCC OUTPUT")
    else:
        unf_out = run_cmd(["./install.sh"], cwd=str(unnerf_repo), timeout=600,
                          capture_label="UNNERFCC OUTPUT")
    check_patcher_output("unnerfcc", unf_out)
    log("  [OK] unnerfcc applied successfully (per-item accounting logged, no failure markers)")

    # Write Manifest
    launcher = shutil.which("claude")
    manifest = {
        "installed_at": datetime.datetime.now().isoformat(),
        "tweakcc_fixed_sha": run_cmd(["git", "-C", str(tweakcc_repo), "rev-parse", "HEAD"]).strip(),
        "unnerfcc_sha": run_cmd(["git", "-C", str(unnerf_repo), "rev-parse", "HEAD"]).strip(),
        "target_binary": launcher
    }
    MANIFEST_FILE.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    log(f"  [OK] Manifest recorded at {MANIFEST_FILE}")

def main():
    global LOG_FILE
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    timestamp_str = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    LOG_FILE = LOGS_DIR / f"install_{timestamp_str}.log"

    parser = argparse.ArgumentParser(description="tweakcc-gilligan installer")
    parser.add_argument("--prepare", action="store_true", help="Stage repos, reminders, config, and external apply script")
    parser.add_argument("--apply", action="store_true", help="Execute binary patchers (must run outside active CC session)")
    parser.add_argument("--verify", action="store_true", help="Run verification check on binary")
    parser.add_argument("--clean-backup", action="store_true", help="Clear poisoned tweakcc backup files")
    parser.add_argument("--publish", action="store_true",
                        help="Commit the unnerfcc dev clone's changes with --message and push them, "
                             "so the next --prepare installs them")
    parser.add_argument("--message", default="", help="Commit message for --publish")
    parser.add_argument("--no-external-script", action="store_true", dest="no_external_script",
                        help="With --prepare: do not write the external apply script (the "
                             "external script passes this, because it must not rewrite itself)")
    parser.add_argument("--dev-repo", default=None, dest="dev_repo",
                        help="unnerfcc dev clone for --publish (default: UNNERFCC_DEV_REPO, "
                             "else <project root>/unnerfcc)")
    parser.add_argument("--target-version", default=None, dest="target_version", metavar="X.Y.Z",
                        help="Pin the recorded target to this version instead of the check's "
                             "RESULT. For shipping a content remediation against the installed "
                             "binary without starting a version update. Refused unless the "
                             "version is servable (APPLICABLE or RESULT).")
    parser.add_argument("--max-seconds", type=float, default=1800.0, dest="max_seconds",
                        help="Hard wall-clock ceiling in seconds; the process exits with code 3 when it fires (default: 1800)")
    parser.add_argument("--watchdog-probe", type=float, default=0.0, dest="watchdog_probe",
                        help="Diagnostic: idle this many seconds after arming the watchdog (default: 0)")
    args = parser.parse_args()
    _arm_watchdog(args.max_seconds, args.watchdog_probe)

    acquire_lock()
    try:
        if args.clean_backup:
            clean_poisoned_backup()
        elif args.publish:
            publish_stage(resolve_dev_repo(args.dev_repo), args.message)
        elif args.verify:
            verify_script = pathlib.Path(__file__).resolve().parent / "verify.py"
            sys.exit(subprocess.call([sys.executable, str(verify_script)]))
        elif args.apply:
            apply_stage()
        else:
            prepare_stage(pinned_target=args.target_version,
                          write_external_script=not args.no_external_script)
    finally:
        remove_lock()

if __name__ == "__main__":
    main()
