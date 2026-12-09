"""Whether the panel, the client and the model server are up to date, and updating them.

Each of them is a git checkout; the client and the server usually share one,
the Lumine2 repository. A check fetches the branch the checkout follows and
counts the commits it lacks. An update only fast-forwards: a checkout with
commits of its own, or one that is not a git checkout, is left to its owner.

Run as a module, this file performs one update for the panel's runner, so that
its output appears in the panel like the installer's:

    python -m lumine2_panel.updates --repo FOLDER --upstream origin/main \
        [--dependencies client] [--install-dir FOLDER -- INSTALLER...]
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import time

GIT_SECONDS = 20
FETCH_SECONDS = 60
# Files whose change means the environment has to be installed again.
DEPENDENCY_FILES = ("pyproject.toml", "setup.py", "setup.cfg", "uv.lock", "install.sh",
                    "install.ps1")
DEPENDENCY_PATTERNS = ("requirements*.txt",)
# The folder holding the lumine2_panel package, which is also the panel's checkout.
PACKAGE_PARENT = Path(__file__).resolve().parent.parent
PANEL_ROOT = PACKAGE_PARENT


def git_environment():
    """An environment in which git never waits for a password and answers in English."""
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never",
            "GIT_ASKPASS": "", "SSH_ASKPASS": "", "LC_ALL": "C", "LANGUAGE": "C"}


def _quiet_window():
    # On Windows each git call would otherwise flash a console window.
    return {"creationflags": 0x08000000} if sys.platform == "win32" else {}  # CREATE_NO_WINDOW


def git(folder, *arguments, timeout=GIT_SECONDS):
    """Run git in a folder; (exit code, output). Never raises for git's own failures."""
    executable = shutil.which("git")
    if executable is None:
        return None, "git is not installed"
    try:
        result = subprocess.run([executable, "-C", str(folder), *arguments], capture_output=True,
                                encoding="utf-8", errors="replace", timeout=timeout,
                                stdin=subprocess.DEVNULL, env=git_environment(), **_quiet_window())
    except subprocess.TimeoutExpired:
        return 1, f"git {arguments[0]} did not finish within {timeout} s"
    except OSError as exc:
        return None, str(exc)
    output = (result.stdout or "").strip() if result.returncode == 0 else \
        (result.stderr or result.stdout or "").strip()
    return result.returncode, output


def checkout_root(folder):
    """The top folder of the git checkout that holds `folder`, or None."""
    if folder is None or not Path(folder).is_dir():
        return None
    code, output = git(folder, "rev-parse", "--show-toplevel")
    return Path(output).resolve() if code == 0 and output else None


def upstream_of(root):
    """The remote branch a checkout follows, e.g. "origin/main", or None."""
    code, output = git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    if code == 0 and output and output != "@{upstream}":
        return output
    # A branch without an upstream (a detached checkout, a local branch): the
    # remote's default branch is what "the official version" means.
    code, output = git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if code == 0 and output:
        return output
    for candidate in ("origin/main", "origin/master"):
        if git(root, "rev-parse", "--verify", "--quiet", f"refs/remotes/{candidate}")[0] == 0:
            return candidate
    return None


def remote_of(root, upstream):
    """The remote of an upstream such as "origin/main" (remote names may contain a slash)."""
    code, output = git(root, "remote")
    remotes = output.splitlines() if code == 0 else []
    for remote in sorted(remotes, key=len, reverse=True):
        if upstream.startswith(remote + "/"):
            return remote, upstream[len(remote) + 1:]
    return None, None


def _commit(root, revision):
    code, output = git(root, "log", "-1", "--format=%H%x00%cI%x00%s", revision, "--")
    if code != 0 or "\0" not in output:
        return None
    full, date, subject = output.split("\0", 2)
    return {"commit": full[:12], "date": date, "subject": subject[:200]}


def _count(root, revisions):
    code, output = git(root, "rev-list", "--count", revisions)
    return int(output) if code == 0 and output.isdigit() else 0


def inspect(folder, *, fetch=True):
    """Describe one checkout: where it is, which commit, and how it relates to its upstream.

    `status` is one of:
      current      nothing new upstream (the checkout may have commits of its own)
      behind       new commits upstream, and a fast-forward brings them in
      diverged     new commits upstream, and the checkout has commits of its own
      no_upstream  a checkout that follows no remote branch
      no_git       not a git checkout, or git is not installed
      missing      no folder
      error        git failed
    """
    if folder is None:
        return {"status": "missing", "path": "", "can_update": False}
    if shutil.which("git") is None:
        return {"status": "no_git", "path": str(folder), "can_update": False,
                "error": "git is not installed"}
    root = checkout_root(folder)
    if root is None:
        return {"status": "no_git", "path": str(folder), "can_update": False}
    result = {"status": "error", "path": str(root), "can_update": False, "branch": None,
              "upstream": None, "behind": 0, "ahead": 0, "dirty": False, "error": None,
              "fetch_error": None, "installed": _commit(root, "HEAD"), "latest": None}
    code, branch = git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
    result["branch"] = branch if code == 0 else None
    code, changes = git(root, "status", "--porcelain", "--untracked-files=no")
    result["dirty"] = code == 0 and bool(changes)
    upstream = upstream_of(root)
    if upstream is None:
        result["status"] = "no_upstream"
        return result
    result["upstream"] = upstream
    if fetch:
        remote, branch_name = remote_of(root, upstream)
        if remote is None:
            result["fetch_error"] = f"no remote for {upstream}"
        else:
            code, output = git(root, "fetch", "--quiet", "--no-tags", remote, branch_name,
                               timeout=FETCH_SECONDS)
            if code != 0:
                lines = [line for line in output.splitlines() if line.strip()]
                result["fetch_error"] = (lines[-1] if lines else "fetch failed")[:300]
    if git(root, "rev-parse", "--verify", "--quiet", upstream)[0] != 0:
        result["error"] = result["fetch_error"] or f"{upstream} is not known"
        return result
    result["behind"] = _count(root, f"HEAD..{upstream}")
    result["ahead"] = _count(root, f"{upstream}..HEAD")
    result["latest"] = _commit(root, upstream)
    if not result["behind"]:
        result["status"] = "current"
    elif result["ahead"]:
        result["status"] = "diverged"
    else:
        result["status"] = "behind"
        result["can_update"] = True
    return result


def common_directory(folder):
    """The git directory shared by all worktrees of a repository, or None."""
    code, output = git(folder, "rev-parse", "--git-common-dir")
    if code != 0 or not output:
        return None
    return str((Path(folder) / output).resolve())  # relative to the folder in older gits


def inspect_all(folders, *, fetch=True):
    """inspect() for several folders at once; one fetch per checkout.

    Worktrees of one repository (a client and a server checkout made with
    `git worktree`, say) share its refs, and two fetches into them at once fail
    to lock them. They are
    inspected one after the other; separate repositories in parallel.
    """
    folders = list(folders)
    groups = {}
    for index, folder in enumerate(folders):
        groups.setdefault(common_directory(folder) or f"#{index}", []).append(index)
    results: list = [None] * len(folders)

    def inspect_group(indices):
        for index in indices:
            results[index] = inspect(folders[index], fetch=fetch)

    with ThreadPoolExecutor(max_workers=max(1, len(groups))) as pool:
        list(pool.map(inspect_group, groups.values()))
    return results


def head_commit(folder):
    root = checkout_root(folder)
    if root is None:
        return None
    code, output = git(root, "rev-parse", "HEAD")
    return output if code == 0 else None


def dependency_changes(root, old, new, subfolder):
    """Dependency files under `subfolder` that differ between two commits."""
    code, output = git(root, "diff", "--name-only", old, new, "--", subfolder or ".")
    if code != 0:
        return []
    changed = []
    for name in output.splitlines():
        path = PurePosixPath(name)
        if path.name in DEPENDENCY_FILES or any(path.match(pattern) for pattern in DEPENDENCY_PATTERNS):
            changed.append(name)
    return changed


# --- The update itself, run by the panel's runner ---------------------------------

def _say(text):
    print(text, flush=True)


def apply(repo, upstream, *, dependencies=None, install_dir=None, installer=None,
          after=None, started=None):
    """Fast-forward `repo` to `upstream`, then install again if dependencies changed.

    Returns the exit code. Every step is printed: this runs as a child of the
    panel, whose page shows the output.
    """
    root = checkout_root(repo)
    if root is None:
        _say(f"{repo} is not a git checkout.")
        return 2
    remote, branch = remote_of(root, upstream)
    if remote is None:
        _say(f"{upstream} names no remote of {root}.")
        return 2
    _say(f"Updating {root} from {upstream}")
    code, output = git(root, "fetch", "--no-tags", remote, branch, timeout=FETCH_SECONDS)
    if output:
        _say(output)
    if code != 0:
        _say("Could not download the new version.")
        return code or 1
    old = head_commit(root)
    code, output = git(root, "merge", "--ff-only", upstream, timeout=120)
    if output:
        _say(output)
    if code != 0:
        _say("The update was not applied: the folder has changes that the new version also "
             "touches, or commits of its own. Update it by hand.")
        return code or 1
    new = head_commit(root)
    latest = _commit(root, "HEAD") or {}
    _say(f"Now at {latest.get('commit', new)} ({latest.get('date', '')}): "
         f"{latest.get('subject', '')}")
    changed = dependency_changes(root, old, new, dependencies) if old and new and old != new else []
    if changed:
        _say("Changed dependency files: " + ", ".join(changed))
        if installer:
            _say("Installing again: " + " ".join(installer))
            try:
                code = subprocess.call(installer, cwd=install_dir or root,
                                       stdin=subprocess.DEVNULL)
            except OSError as exc:
                _say(f"The installer could not be started: {exc}")
                return 1
            if code != 0:
                _say(f"The installer failed with exit code {code}.")
                return code
        else:
            _say("Its dependencies changed: run its install script again.")
    _say(f"Update finished in {time.monotonic() - started:.0f} s." if started is not None
         else "Update finished.")
    if after:
        # The last line is what the panel shows as the result.
        _say(after)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m lumine2_panel.updates")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--dependencies", help="Subfolder whose dependency files are watched")
    parser.add_argument("--install-dir")
    parser.add_argument("--after", help="Line printed after a successful update")
    parser.add_argument("installer", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    installer = args.installer[1:] if args.installer[:1] == ["--"] else args.installer
    started = time.monotonic()
    code = apply(args.repo, args.upstream, dependencies=args.dependencies,
                 install_dir=args.install_dir, installer=installer or None, after=args.after,
                 started=started)
    return code


if __name__ == "__main__":
    sys.exit(main())
