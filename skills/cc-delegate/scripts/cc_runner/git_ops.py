"""Git and non-git baselines, diffs, snapshots, and safe task diff accounting."""

import difflib
import hashlib
import json
import os
import re
import select
import stat
import subprocess
import time

from .common import (
    ACTIVE_STATUSES, DIFF_LIMIT, atomic_write_text, load_state, open_regular_text, redact_secrets, run_lock,
)

TEST_FILE = re.compile(r"^test_|_test\.|\.(?:test|spec)\.")


def git_output(cwd: str, *args: str) -> str:
    try:
        with subprocess.Popen(["git", *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            data = bytearray()
            deadline = time.monotonic() + 5
            try:
                while len(data) < DIFF_LIMIT:
                    ready, _, _ = select.select([proc.stdout], [], [], max(0, deadline - time.monotonic()))
                    if not ready:
                        return ""
                    chunk = os.read(proc.stdout.fileno(), min(8192, DIFF_LIMIT - len(data)))
                    if not chunk:
                        if proc.wait(timeout=max(0, deadline - time.monotonic())):
                            return ""
                        break
                    data.extend(chunk)
            finally:
                if proc.poll() is None:
                    proc.kill()
        # Preserve valid UTF-8 without letting replacement characters exceed the byte cap.
        return data.decode("utf-8", errors="replace").encode("utf-8")[:DIFF_LIMIT].decode("utf-8", errors="ignore")
    except (OSError, subprocess.TimeoutExpired):
        return ""


def collect_git_summary(cwd: str) -> tuple[str, str]:
    return (
        git_output(cwd, "status", "--short").rstrip(),
        git_output(cwd, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--stat").strip(),
    )


def collect_git_diff(cwd: str) -> str:
    return git_output(cwd, "diff", "--no-ext-diff", "--no-textconv", "--no-color")


def delivery_stat(gate: dict, *, unverified: bool = False) -> str:
    files, lines = gate["files_changed"], gate["diff_lines"]
    if files:
        stat = f"{len(files)} file(s) changed, {lines['added']} insertions(+), {lines['deleted']} deletions(-)"
    else:
        stat = ""
    if unverified:
        label = "Unverified delivery" if gate["diff"] is not None else "Unverified delivery: diff unavailable"
        return f"{label}: {stat}" if stat else label
    return stat


def delivery_diff(cwd: str, gate: dict) -> tuple[str, str, str, bool]:
    patch, stale = gate["diff"], gate.get("delivery_stale", False)
    if patch is None and not stale:
        status, diff_stat = collect_git_summary(cwd)
        return status, diff_stat, collect_git_diff(cwd), False
    return git_output(cwd, "status", "--short").rstrip(), delivery_stat(gate, unverified=stale), patch or "", True


def task_diff(run_dir: str, state: dict, save: bool = False) -> dict:
    patch_path = os.path.join(run_dir, "diff.patch")
    patch = ""
    status = state.get("git_status") or ""
    diff_stat = state.get("git_diff_stat") or ""
    cached = None
    recorded = state.get("diff_recorded") is True
    # A cached patch is only authoritative once the run is no longer active;
    # a live run keeps working after earlier exports were written.
    if state.get("status") not in ACTIVE_STATUSES:
        try:
            with open_regular_text(patch_path) as file:
                cached = file.read(DIFF_LIMIT + 1)[:DIFF_LIMIT]
        except FileNotFoundError:
            if recorded:
                return {"error": "Recorded delivery diff is unavailable", "http_status": 500}
            # Legacy missing/unsafe caches can still use the live fallback.
        except OSError as exc:
            # Fail closed: never fall back to a live scan when the recorded
            # artifact exists but cannot be read.
            return {"error": f"Unable to read the recorded diff: {exc.__class__.__name__}", "http_status": 500}
    if cached is not None and (cached or recorded or state.get("rework_diff") is True):
        patch = cached
    else:
        cwd = state.get("cwd")
        if isinstance(cwd, str) and os.path.isdir(cwd):
            status, diff_stat = collect_git_summary(cwd)
            patch = collect_git_diff(cwd)
            if save:
                # A live export may have started before the final patch was published.
                with run_lock(run_dir):
                    if load_state(os.path.join(run_dir, "state.json")) == state:
                        atomic_write_text(patch_path, redact_secrets(patch))
    return {"git_status": redact_secrets(status), "git_diff_stat": redact_secrets(diff_stat),
            "git_diff": redact_secrets(patch)}


SNAPSHOT_EXCLUDES = {".git", "node_modules", "__pycache__", ".venv", ".pytest_cache"}

# Agent-harness state that inherited host hooks write into the worker's cwd
# (observed: oh-my-claudecode SessionEnd/PreToolUse hooks). Only new untracked
# paths here are ignored; tracked or pre-existing harness files remain real
# workspace content, and nothing else is exempted.
HARNESS_STATE = (".omc/",)


def is_harness_state(path: str) -> bool:
    return path.startswith(HARNESS_STATE)


GIT_DIFF_OPTIONS = ("--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--relative",
                    "--src-prefix=a/", "--dst-prefix=b/", "--output-indicator-new=+",
                    "--output-indicator-old=-", "--output-indicator-context= ")
INDEX_SNAPSHOT_ARGS = ("ls-files", "-v", "--stage", "-z", "--", ".")


def git_snapshot_output(cwd: str, *args: str) -> bytes | None:
    # Unlike the display diff, gate inputs must not silently stop at 64 KiB.
    result = subprocess.run(["git", *args], cwd=cwd, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=15)
    return result.stdout if result.returncode == 0 else None


def git_status_map(cwd: str, prefix: str) -> dict:
    raw = git_snapshot_output(cwd, "status", "--porcelain", "-z", "-uall", "--", ".")
    if raw is None:
        raise OSError("Unable to read Git status for the gate")
    status = {}
    entries = iter(raw.split(b"\0"))
    for entry in entries:
        if not entry:
            continue
        xy = entry[:2].decode("ascii")
        path = os.fsdecode(entry[3:])
        if path.startswith(prefix):
            status[path[len(prefix):]] = xy
        if "R" in xy or "C" in xy:
            old = os.fsdecode(next(entries, b""))
            if "R" in xy and old.startswith(prefix):
                status[old[len(prefix):]] = " D"
    return status


def file_snapshot(cwd: str, name: str, *, digest: bool = False) -> tuple[int, bytes] | None:
    parts = name.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    directory = os.open(cwd, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # Open relative to workspace directory descriptors, never through a symlink parent.
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        leaf = parts[-1]
        mode = os.stat(leaf, dir_fd=directory, follow_symlinks=False).st_mode
        if stat.S_ISLNK(mode):
            target = os.fsencode(os.readlink(leaf, dir_fd=directory))
            return (0o120000, hashlib.sha256(target).digest() if digest else target)
        if not stat.S_ISREG(mode):
            return None
        fd = os.open(leaf, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(fd, "rb") as file:
            current = os.fstat(file.fileno()).st_mode
            if stat.S_ISREG(current):
                if digest:
                    return current, hashlib.file_digest(file, "sha256").digest()
                return (0o100755 if current & stat.S_IXUSR else 0o100644, file.read())
    except (FileNotFoundError, NotADirectoryError):
        return None
    finally:
        os.close(directory)
    return None


def walk_snapshot(cwd: str, *, deadline=None) -> tuple[dict, dict]:
    def unreadable(exc):
        raise exc

    files, contents = {}, {}
    for root, dirs, names in os.walk(cwd, onerror=unreadable if deadline is not None else None):
        if deadline is not None and time.monotonic() > deadline:
            raise OSError("Delivery evidence collection timed out")
        dirs[:] = sorted(name for name in dirs if name not in SNAPSHOT_EXCLUDES)
        for name in sorted(names):
            if name in SNAPSHOT_EXCLUDES:
                continue
            path = os.path.join(root, name)
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            rel = os.path.relpath(path, cwd)
            if deadline is not None and time.monotonic() > deadline:
                raise OSError("Delivery evidence collection timed out")
            content = file_snapshot(cwd, rel, digest=deadline is not None)
            if content is not None:
                files[rel] = [info.st_mtime_ns, info.st_size]
                contents[rel] = content
                if len(files) >= 5000:
                    return files, contents
    return files, contents


def linked_worktree(cwd: str, candidate) -> str | None:
    if not isinstance(candidate, str) or not os.path.isabs(candidate) or not os.path.isdir(candidate):
        return None
    candidate = os.path.realpath(candidate)
    if candidate == os.path.realpath(cwd):
        return None
    common_args = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    common = git_snapshot_output(cwd, *common_args)
    if not common or common != git_snapshot_output(candidate, *common_args):
        return None
    # Do not trust an arbitrary session-reported cwd. Require a registered
    # linked checkout in the same repository, not the primary worktree.
    git_dir = git_snapshot_output(candidate, "rev-parse", "--absolute-git-dir")
    top = git_snapshot_output(candidate, "rev-parse", "--show-toplevel")
    if git_dir and git_dir != common and top and os.path.realpath(os.fsdecode(top).removesuffix("\n")) == candidate:
        return candidate
    return None


def required_git(cwd: str, *args: str) -> bytes:
    raw = git_snapshot_output(cwd, *args)
    if raw is None:
        raise OSError("Unable to read Git delivery evidence")
    return raw


def nul_paths(raw: bytes) -> set[str]:
    return {os.fsdecode(path) for path in raw.split(b"\0") if path}


def index_records(raw: bytes) -> dict[str, list[bytes]]:
    entries = {}
    for row in raw.split(b"\0"):
        if row:
            info, name = row.split(b"\t", 1)
            entries.setdefault(os.fsdecode(name), []).append(info)
    return entries


def divergent_staged(cwd: str) -> dict:
    # Compare only files pending a commit, not earlier commits compared to the
    # cumulative anchor. Git handles clean filters and mode normalization.
    names = ("diff", *GIT_DIFF_OPTIONS, "--name-only", "-z")
    staged = nul_paths(required_git(cwd, *names, "--cached", "--", "."))
    if not staged:
        return {}
    changed = nul_paths(required_git(cwd, *names, "--", "."))
    index = index_records(required_git(cwd, *INDEX_SNAPSHOT_ARGS))
    result = {}
    for path in staged:
        rows = index.get(path, [])
        # Assume-unchanged and skip-worktree entries can hide worktree changes from diff.
        visible = len(rows) == 1 and rows[0].startswith(b"H ") and rows[0].endswith(b" 0")
        if not visible or path in changed:
            signature = file_snapshot(cwd, path, digest=True)
            # A path removed from the index but still on disk is not listed by
            # an ordinary index-to-worktree diff.
            if rows or signature is not None:
                result[path] = (tuple(rows), signature)
    return result


def unverified_staged_paths(cwd: str, baseline: dict) -> list[str]:
    if not baseline["git_available"]:
        return []
    prior = baseline.get("divergent_staged", {})
    return sorted(path for path, pair in divergent_staged(cwd).items() if prior.get(path) != pair)


def capture_baseline(cwd: str, *, clean_worktree: bool = False) -> dict:
    try:
        git_available = git_snapshot_output(cwd, "rev-parse", "--is-inside-work-tree") == b"true\n"
    except FileNotFoundError:
        git_available = False
    if not git_available:
        files, contents = walk_snapshot(cwd)
        return {"git_available": False, "files": files, "contents": contents}
    prefix = os.fsdecode(git_snapshot_output(cwd, "rev-parse", "--show-prefix") or b"").removesuffix("\n")
    head = (git_snapshot_output(cwd, "rev-parse", "HEAD") or b"").decode().strip()
    status = {} if clean_worktree else git_status_map(cwd, prefix)
    return {"git_available": True, "head_sha": head, "prefix": prefix, "status_map": status,
            "dirty_files": set(status), "untracked_files": {path for path, xy in status.items() if xy == "??"},
            "contents": {path: file_snapshot(cwd, path) for path in status},
            "divergent_staged": divergent_staged(cwd) if status else {}}


def delivery_signature(cwd: str, baseline: dict) -> bytes:
    """Observe publication inputs without storing source bytes or trusting mtimes."""
    deadline = time.monotonic() + 15
    digest = hashlib.sha256()
    if baseline["git_available"]:
        index = required_git(cwd, *INDEX_SNAPSHOT_ARGS)
        head = git_snapshot_output(cwd, "rev-parse", "--verify", "HEAD") or b""
        digest.update(head + b"\0" + index)
        status = git_status_map(cwd, baseline["prefix"])
        names = index_records(index).keys() | baseline["contents"].keys() | {
            name for name, xy in status.items() if xy == "??" and not is_harness_state(name)}
        snapshots = ((name, file_snapshot(cwd, name, digest=True)) for name in sorted(names))
    else:
        _, contents = walk_snapshot(cwd, deadline=deadline)
        if max(len(contents), len(baseline["contents"])) >= 5000:
            raise OSError("Non-Git delivery exceeds the snapshot limit")
        snapshots = sorted(contents.items())
    for name, snap in snapshots:
        if time.monotonic() > deadline:
            raise OSError("Delivery evidence collection timed out")
        digest.update(json.dumps([name, snap[0] if snap else None]).encode())
        if snap:
            digest.update(snap[1])
    return digest.digest()


def clean_git_anchor(cwd: str, baseline: dict | None) -> list | None:
    # Only persist an object ID and location, not the potentially secret bytes in a dirty baseline.
    if baseline and baseline.get("git_available") and baseline["head_sha"] and not baseline["contents"]:
        return [os.path.realpath(cwd), baseline["head_sha"]]
    return None


def baseline_from_anchor(cwd: str, current: dict, anchor) -> dict | None:
    if (not isinstance(anchor, list) or len(anchor) != 2 or anchor[0] != os.path.realpath(cwd)
            or not current.get("git_available") or not isinstance(anchor[1], str)
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", anchor[1])):
        return None
    if git_snapshot_output(cwd, "cat-file", "-t", anchor[1]) != b"commit\n":
        return None
    return {**current, "head_sha": anchor[1], "contents": {}, "untracked_files": set(), "divergent_staged": {}}


def patch_label(side: str, path: str) -> str:
    name = f"{side}/{path}"
    return json.dumps(name) if any(ch in name for ch in '\n\r\t"\\') else name


def baseline_changes(cwd: str, baseline: dict) -> tuple[list, list, list, dict, str]:
    before = baseline["contents"]
    git_added = git_deleted = 0
    git_changed, git_removed = set(), set()
    git_patch = ""
    if baseline["git_available"]:
        status = git_status_map(cwd, baseline["prefix"])
        paths = before.keys() | status.keys()
        head = baseline["head_sha"]
        if head:
            # Git itself counts clean tracked changes, including staged and
            # committed changes. Initially dirty paths use their saved bytes.
            pathspecs = [".", *(f":(exclude,literal){path}" for path in before)]
            raw = git_snapshot_output(cwd, "diff", *GIT_DIFF_OPTIONS, "--numstat", "-z", head, "--", *pathspecs)
            patch = git_snapshot_output(cwd, "-c", "core.quotePath=false", "diff", *GIT_DIFF_OPTIONS, head, "--", *pathspecs)
            removed = git_snapshot_output(cwd, "diff", *GIT_DIFF_OPTIONS, "--diff-filter=D", "--name-only", "-z", head, "--", *pathspecs)
            if raw is None or patch is None or removed is None:
                raise OSError("Unable to read Git diff for the gate")
            for entry in raw.split(b"\0"):
                if not entry:
                    continue
                adds, dels, name = entry.split(b"\t", 2)
                git_changed.add(os.fsdecode(name))
                git_added += int(adds) if adds != b"-" else 0
                git_deleted += int(dels) if dels != b"-" else 0
            git_patch = patch.decode("utf-8", "replace").rstrip("\n")
            git_removed.update(os.fsdecode(path) for path in removed.split(b"\0") if path)
            # Git also owns tracked paths that are unchanged against the original HEAD even
            # if they are dirty against a commit made during the task.
            paths = (before.keys() | {path for path, xy in status.items() if xy == "??"}) - git_changed
        else:
            raw = git_snapshot_output(cwd, "ls-files", "-z", "--", ".")
            if raw is None:
                raise OSError("Unable to read Git index for the gate")
            paths |= {os.fsdecode(entry) for entry in raw.split(b"\0") if entry}
        after = {path: file_snapshot(cwd, path) for path in paths}
        untracked = {path for path, xy in status.items() if xy == "??"} - baseline["untracked_files"]
        # New untracked harness state is not task output. Tracked harness files
        # still reach git_changed above and stay visible.
        noise = {path for path in untracked if is_harness_state(path)}
        paths -= noise
        untracked -= noise
    else:
        _, after = walk_snapshot(cwd)
        paths = before.keys() | after.keys()
        untracked = after.keys() - before.keys()

    changed, deleted = list(git_changed), list(git_removed)
    patches = [git_patch] if git_patch else []
    added_lines, deleted_lines = git_added, git_deleted
    for path in sorted(paths):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        changed.append(path)
        if old is not None and new is None:
            deleted.append(path)
        old_data, new_data = old[1] if old else b"", new[1] if new else b""
        if b"\0" in old_data or b"\0" in new_data:
            continue
        old_text, new_text = (data.decode("utf-8", "replace").split("\n") for data in (old_data, new_data))
        # LF, not str.splitlines(), is the Git line separator. Drop only the
        # sentinel from split so a real trailing blank line is still counted.
        for lines in (old_text, new_text):
            if lines[-1] == "":
                lines.pop()
        if old_text == new_text:
            if old_data != new_data:  # Only a final newline changed.
                added_lines += 1
                deleted_lines += 1
            continue
        left, right = (patch_label(side, path) for side in ("a", "b"))
        patch = list(difflib.unified_diff(old_text, new_text, left if old else "/dev/null",
                                          right if new else "/dev/null", lineterm=""))
        if patch:
            added_lines += sum(line.startswith("+") for line in patch[2:])
            deleted_lines += sum(line.startswith("-") for line in patch[2:])
            patches.extend([f"diff --git {left} {right}", *patch])
    lines = {"added": added_lines, "deleted": deleted_lines, "total": added_lines + deleted_lines}
    return changed, deleted, sorted(untracked & set(changed)), lines, "\n".join(patches)


def is_test_file(path: str) -> bool:
    parts = path.split("/")
    return bool(TEST_FILE.search(parts[-1])) or any(part in {"tests", "__tests__"} for part in parts[:-1])
