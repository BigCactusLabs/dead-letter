"""Release-notes extraction and guarded package/plugin release cutting (stdlib only).

`extract_release_notes` and `release_notes` are offline/read-only.
`cut` and `cut_plugin` default to a dry-run plan (zero local or remote writes)
and only tag, push, or create a GitHub release when `publish=True` is explicitly
requested by a maintainer. See docs/reference/publishing.md.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import date
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import tempfile

REPO = "BigCactusLabs/dead-letter"
BLOB_ROOT = f"https://github.com/{REPO}/blob"
COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
REF_DEF_RE = re.compile(r"^([ ]{0,3}\[[^\]]+\]:[ \t]*)(<[^>\n]+>|[^\s]+)(.*)$")
ALLOWED_REMOTES = frozenset({
    f"https://github.com/{REPO}.git",
    f"https://github.com/{REPO}",
    f"git@github.com:{REPO}.git",
    f"git@github.com:{REPO}",
    f"ssh://git@github.com/{REPO}.git",
    f"ssh://git@github.com/{REPO}",
})


def commit_sha(value: str) -> str:
    if not isinstance(value, str) or not COMMIT_SHA.fullmatch(value):
        raise ValueError(f"expected a full 40-character lowercase hex commit SHA, got {value!r}")
    return value


def ensure_outside_repo(path: Path, root: Path) -> Path:
    root_resolved = root.resolve()
    path_resolved = path.resolve()
    if path_resolved == root_resolved or path_resolved.is_relative_to(root_resolved):
        raise ValueError("release notes file must be outside the repository")
    return path_resolved


def _rewrite_target(
    raw_target: str,
    version: str,
    *,
    path_exists: Callable[[str], bool] | None,
    rewritten: list[str],
) -> str:
    wrapped = raw_target.startswith("<") and raw_target.endswith(">")
    target = raw_target[1:-1] if wrapped else raw_target
    if not target or target.startswith("#") or SCHEME_RE.match(target):
        return raw_target
    if target.startswith("/"):
        raise ValueError(f"unsupported root-relative link in changelog: {raw_target!r}")
    path_part, hash_sep, fragment = target.partition("#")
    if "?" in path_part:
        raise ValueError(f"unsupported query string in repo-relative changelog link: {raw_target!r}")
    while path_part.startswith("./"):
        path_part = path_part[2:]
    if not path_part or "\\" in path_part or any(c.isspace() or ord(c) < 32 for c in path_part):
        raise ValueError(f"invalid repo-relative changelog link: {raw_target!r}")
    trailing_slash = path_part.endswith("/")
    normalized = path_part.rstrip("/")
    segments = normalized.split("/")
    if not normalized or any(seg in {"", ".", ".."} for seg in segments):
        raise ValueError(f"invalid repo-relative changelog link: {raw_target!r}")
    if path_exists is not None and not path_exists(normalized):
        raise ValueError(f"changelog link target {path_part!r} does not exist in target tree")
    rewritten_path = f"{normalized}/" if trailing_slash else normalized
    rewritten.append(rewritten_path)
    absolute = f"{BLOB_ROOT}/v{version}/{rewritten_path}{hash_sep}{fragment}"
    return f"<{absolute}>" if wrapped else absolute


def _parse_inline_destination(line: str, open_paren: int) -> tuple[int, int] | None:
    """Return (target_start, target_end) for the URL inside `](...)`, or None."""
    n = len(line)
    i = open_paren + 1
    while i < n and line[i] in " \t":
        i += 1
    if i >= n or line[i] == ")":
        return None
    if line[i] == "<":
        end = line.find(">", i + 1)
        if end == -1:
            return None
        rest = line[end + 1 :].lstrip(" \t")
        if not rest or (not rest.startswith(")") and ")" not in rest):
            return None
        return i, end + 1
    start = i
    depth = 0
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in " \t":
            break
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                break
            depth -= 1
        i += 1
    if i == start or i >= n:
        return None
    if line[i] != ")" and ")" not in line[i:]:
        return None
    return start, i


def _rewrite_line(
    line: str,
    version: str,
    *,
    path_exists: Callable[[str], bool] | None,
    rewritten: list[str],
) -> str:
    ref_match = REF_DEF_RE.match(line)
    if ref_match:
        prefix, target, suffix = ref_match.groups()
        updated = _rewrite_target(target, version, path_exists=path_exists, rewritten=rewritten)
        return f"{prefix}{updated}{suffix}"

    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "`":
            ticks = i
            while ticks < n and line[ticks] == "`":
                ticks += 1
            fence = line[i:ticks]
            close = i + len(fence)
            found = -1
            while close < n:
                idx = line.find(fence, close)
                if idx == -1:
                    break
                end_idx = idx + len(fence)
                before_ok = idx == 0 or line[idx - 1] != "`"
                after_ok = end_idx == n or line[end_idx] != "`"
                if before_ok and after_ok:
                    found = end_idx
                    break
                close = idx + 1
            if found != -1:
                out.append(line[i:found])
                i = found
            else:
                out.append(fence)
                i = ticks
            continue
        if line[i] == "]" and i + 1 < n and line[i + 1] == "(":
            span = _parse_inline_destination(line, i + 1)
            if span is not None:
                start, end = span
                updated = _rewrite_target(
                    line[start:end], version, path_exists=path_exists, rewritten=rewritten
                )
                out.append(line[i:start])
                out.append(updated)
                i = end
                continue
        out.append(line[i])
        i += 1
    return "".join(out)


def extract_release_notes(
    changelog: str,
    version: str,
    *,
    stable_check: Callable[[str], str],
    path_exists: Callable[[str], bool] | None = None,
) -> tuple[str, str, list[str]]:
    """Extract dated `## [X.Y.Z] - YYYY-MM-DD` section and rewrite repo-relative links."""
    stable_check(version)
    lines = changelog.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    heading_re = re.compile(rf"^## \[{re.escape(version)}\] - (\d{{4}}-\d{{2}}-\d{{2}})[ \t]*$")

    fence_char: str | None = None
    fence_len = 0
    matches: list[tuple[int, str]] = []
    section_starts: list[int] = []

    for idx, line in enumerate(lines):
        if fence_char is not None:
            close_match = re.match(rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", line)
            if close_match:
                fence_char = None
                fence_len = 0
            continue
        open_match = FENCE_RE.match(line)
        if open_match:
            marker = open_match.group(1)
            fence_char = marker[0]
            fence_len = len(marker)
            continue
        if line.startswith("## "):
            section_starts.append(idx)
            heading_match = heading_re.match(line)
            if heading_match:
                matches.append((idx, heading_match.group(1)))

    if len(matches) == 0:
        raise ValueError(f"missing dated CHANGELOG.md section for {version}")
    if len(matches) > 1:
        raise ValueError(f"duplicate CHANGELOG.md sections for {version}")

    start_idx, release_date = matches[0]
    try:
        date.fromisoformat(release_date)
    except ValueError:
        raise ValueError(f"invalid release date {release_date!r} in CHANGELOG.md for {version}") from None

    end_idx = len(lines)
    for boundary in section_starts:
        if boundary > start_idx:
            end_idx = boundary
            break

    section_lines = lines[start_idx + 1 : end_idx]
    while section_lines and not section_lines[0].strip():
        section_lines.pop(0)
    while section_lines and not section_lines[-1].strip():
        section_lines.pop()
    if not section_lines:
        raise ValueError(f"CHANGELOG.md section for {version} is empty")

    rewritten: list[str] = []
    output_lines: list[str] = []
    fence_char = None
    fence_len = 0
    for line in section_lines:
        if fence_char is not None:
            output_lines.append(line)
            if re.match(rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", line):
                fence_char = None
                fence_len = 0
            continue
        open_match = FENCE_RE.match(line)
        if open_match:
            marker = open_match.group(1)
            fence_char = marker[0]
            fence_len = len(marker)
            output_lines.append(line)
            continue
        output_lines.append(_rewrite_line(line, version, path_exists=path_exists, rewritten=rewritten))

    return release_date, "\n".join(output_lines) + "\n", rewritten


def _run_cmd(
    command: list[str],
    *,
    cwd: Path,
    check: bool = True,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        command,
        cwd=cwd,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        label = " ".join(command[:3])
        raise ValueError(f"{label} failed{f': {detail}' if detail else ''}")
    return completed


def _git_show(root: Path, commit: str, rel_path: str) -> str:
    return _run_cmd(["git", "show", f"{commit}:{rel_path}"], cwd=root).stdout


def _commit_path_exists(root: Path, commit: str, rel_path: str) -> bool:
    return _run_cmd(["git", "cat-file", "-e", f"{commit}:{rel_path}"], cwd=root, check=False).returncode == 0


def _check_origin(root: Path) -> None:
    toplevel = Path(_run_cmd(["git", "rev-parse", "--show-toplevel"], cwd=root).stdout.strip()).resolve()
    if toplevel != root.resolve():
        raise ValueError("--root must be the git checkout root")
    for flag in ((), ("--push",)):
        url = _run_cmd(["git", "remote", "get-url", *flag, "origin"], cwd=root).stdout.strip()
        if url not in ALLOWED_REMOTES:
            raise ValueError(f"origin fetch and push URLs must both be {REPO}, got {url!r}")


def _ensure_commit_on_main(root: Path, commit: str, *, fetch: bool) -> None:
    if fetch:
        _run_cmd(["git", "fetch", "origin", "main", "--tags"], cwd=root)
    obj_type = _run_cmd(["git", "cat-file", "-t", commit], cwd=root).stdout.strip()
    if obj_type != "commit":
        raise ValueError(f"{commit} is not a git commit (found {obj_type!r})")
    ancestry = _run_cmd(["git", "merge-base", "--is-ancestor", commit, "origin/main"], cwd=root, check=False)
    if ancestry.returncode != 0:
        raise ValueError(f"commit {commit} is not an ancestor of origin/main")


def _ensure_tag_absent(root: Path, tag: str, *, check_remote: bool) -> None:
    local = _run_cmd(["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"], cwd=root, check=False)
    if local.returncode == 0:
        raise ValueError(f"tag {tag} already exists locally; never reuse or move a release tag")
    if check_remote:
        remote = _run_cmd(["git", "ls-remote", "--tags", "origin", f"refs/tags/{tag}"], cwd=root)
        if remote.stdout.strip():
            raise ValueError(f"tag {tag} already exists on origin; never reuse or move a release tag")


def render_release_notes(
    root: Path,
    version: str,
    *,
    stable_check: Callable[[str], str],
    commit: str | None = None,
    output: Path | None = None,
    verify_links: bool = False,
) -> tuple[str, str, list[str]]:
    stable_check(version)
    path_exists: Callable[[str], bool] | None = None
    if commit is not None:
        commit = commit_sha(commit)
        changelog = _git_show(root, commit, "CHANGELOG.md")

        def _exists_in_commit(rel: str) -> bool:
            return _commit_path_exists(root, commit, rel)

        path_exists = _exists_in_commit
    else:
        changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
        if verify_links:

            def _exists_in_root(rel: str) -> bool:
                return (root / rel).exists()

            path_exists = _exists_in_root
    release_date, notes, rewritten = extract_release_notes(
        changelog, version, stable_check=stable_check, path_exists=path_exists
    )
    if output is not None:
        if output.is_symlink() or output.is_dir():
            raise ValueError("--output must not be a symlink or existing directory")
        target = ensure_outside_repo(output, root)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(notes, encoding="utf-8")
    return release_date, notes, rewritten


def cut_package(
    root: Path,
    version: str,
    commit: str,
    *,
    files: tuple[str, ...],
    stable_check: Callable[[str], str],
    check_sources: Callable[[dict[str, str]], dict[str, str]],
    check_tag: Callable[..., None],
    publish: bool = False,
    no_fetch: bool = False,
) -> dict:
    """Validate and dry-run (or publish with publish=True) a stable package release."""
    stable_check(version)
    commit = commit_sha(commit)
    if publish and no_fetch:
        raise ValueError("--no-fetch cannot be combined with --publish")

    tag = f"v{version}"
    title = f"dead-letter {version}"
    _check_origin(root)
    _ensure_commit_on_main(root, commit, fetch=not no_fetch)
    _ensure_tag_absent(root, tag, check_remote=not no_fetch)

    sources = {name: _git_show(root, commit, name) for name in files}
    versions = check_sources(sources)
    check_tag(versions, tag, plugin=False)

    changelog = _git_show(root, commit, "CHANGELOG.md")
    changelog_date, notes, rewritten = extract_release_notes(
        changelog,
        version,
        stable_check=stable_check,
        path_exists=lambda rel: _commit_path_exists(root, commit, rel),
    )
    notes_sha256 = hashlib.sha256(notes.encode("utf-8")).hexdigest()

    tag_cmd = ["git", "tag", "-a", tag, commit, "-m", title]
    push_cmd = ["git", "push", "origin", f"refs/tags/{tag}"]
    release_cmd_template = [
        "gh", "release", "create", tag,
        "--repo", REPO,
        "--verify-tag", "--latest",
        "--title", title,
        "--notes-file", "<temp-notes-outside-repo>",
    ]
    result = {
        "kind": "package",
        "published": False,
        "version": version,
        "tag": tag,
        "title": title,
        "commit": commit,
        "changelog_date": changelog_date,
        "notes_sha256": notes_sha256,
        "rewritten_links": rewritten,
        "plugin_pin": versions["plugin_pin"],
        "commands": [tag_cmd, push_cmd, release_cmd_template],
    }
    if not publish:
        return result

    _run_cmd(["gh", "auth", "status"], cwd=root)
    existing_release = _run_cmd(
        ["gh", "release", "view", tag, "--repo", REPO, "--json", "tagName"],
        cwd=root,
        check=False,
    )
    if existing_release.returncode == 0:
        raise ValueError(f"GitHub release for {tag} already exists; refusing to cut duplicate release")
    view_err = (existing_release.stderr or existing_release.stdout or "").strip()
    if "not found" not in view_err.lower():
        raise ValueError(
            f"unable to verify GitHub release absence for {tag}"
            f"{f': {view_err}' if view_err else ''}"
        )

    with tempfile.TemporaryDirectory(prefix="dead-letter-release-notes-") as tmp_dir:
        notes_path = ensure_outside_repo(Path(tmp_dir) / f"dead-letter-{version}-notes.md", root)
        notes_path.write_text(notes, encoding="utf-8")
        _run_cmd(tag_cmd, cwd=root)
        pushed = _run_cmd(push_cmd, cwd=root, check=False)
        if pushed.returncode != 0:
            detail = (pushed.stderr or pushed.stdout or "").strip()
            raise ValueError(
                f"local tag {tag} was created, but git push failed"
                f"{f': {detail}' if detail else ''}. "
                f"Inspect `git ls-remote --tags origin refs/tags/{tag}` before retrying."
            )
        real_release_cmd = [*release_cmd_template[:-1], str(notes_path)]
        created = _run_cmd(real_release_cmd, cwd=root, check=False)
        if created.returncode != 0:
            detail = (created.stderr or created.stdout or "").strip()
            raise ValueError(
                f"tag {tag} was pushed to origin, but gh release create failed"
                f"{f': {detail}' if detail else ''}. "
                f"Do not re-tag; generate notes with `python scripts/release.py release-notes {version} "
                f"--commit {commit} --output /tmp/dead-letter-{version}-notes.md` and run `gh release create`."
            )
        result["published"] = True
        release_url = created.stdout.strip()
        if release_url:
            result["release_url"] = release_url
    return result


def cut_plugin(
    root: Path,
    version: str,
    commit: str,
    *,
    files: tuple[str, ...],
    stable_check: Callable[[str], str],
    check_sources: Callable[[dict[str, str]], dict[str, str]],
    check_tag: Callable[..., None],
    wait_pypi: Callable[[str], None],
    publish: bool = False,
    no_fetch: bool = False,
) -> dict:
    """Validate and dry-run (or publish with publish=True) an independent plugin tag."""
    stable_check(version)
    commit = commit_sha(commit)
    if publish and no_fetch:
        raise ValueError("--no-fetch cannot be combined with --publish")

    tag = f"plugin-v{version}"
    message = f"dead-letter plugin {version}"
    _check_origin(root)
    _ensure_commit_on_main(root, commit, fetch=not no_fetch)
    _ensure_tag_absent(root, tag, check_remote=not no_fetch)

    sources = {name: _git_show(root, commit, name) for name in files}
    versions = check_sources(sources)
    check_tag(versions, tag, plugin=True)

    pin = versions["plugin_pin"]
    tag_cmd = ["git", "tag", "-a", tag, commit, "-m", message]
    push_cmd = ["git", "push", "origin", f"refs/tags/{tag}"]
    result = {
        "kind": "plugin",
        "published": False,
        "version": version,
        "tag": tag,
        "commit": commit,
        "plugin_pin": pin,
        "commands": [tag_cmd, push_cmd],
    }
    if not publish:
        return result

    wait_pypi(pin)
    _run_cmd(tag_cmd, cwd=root)
    pushed = _run_cmd(push_cmd, cwd=root, check=False)
    if pushed.returncode != 0:
        detail = (pushed.stderr or pushed.stdout or "").strip()
        raise ValueError(
            f"local tag {tag} was created, but git push failed"
            f"{f': {detail}' if detail else ''}. "
            f"Inspect `git ls-remote --tags origin refs/tags/{tag}` before retrying."
        )
    result["published"] = True
    return result


def format_cut_report(report: dict, *, as_json: bool = False) -> str:
    if as_json:
        return json.dumps(report, indent=2, sort_keys=True) + "\n"
    mode = "PUBLISHED" if report["published"] else "DRY-RUN PLAN (no local or remote writes)"
    lines = [
        f"{report['kind']} release {report['version']}: {mode}",
        f"  tag:        {report['tag']}",
        f"  commit:     {report['commit']}",
    ]
    if report["kind"] == "package":
        lines.append(f"  title:      {report['title']}")
        lines.append(f"  date:       {report['changelog_date']}")
        lines.append(f"  notes_sha:  {report['notes_sha256']}")
        lines.append(f"  links:      {len(report['rewritten_links'])} rewritten")
        if report.get("release_url"):
            lines.append(f"  release:    {report['release_url']}")
    else:
        pin = report["plugin_pin"]
        pin_req = f"dead-letter[mcp]=={pin}" if tuple(map(int, pin.split("."))) >= (0, 6, 0) else f"dead-letter=={pin}"
        lines.append(f"  plugin_pin: {pin_req}")
        if not report["published"]:
            lines.append("  precheck:   --publish verifies PyPI readiness for plugin_pin before tagging")
    if not report["published"]:
        lines.append("  commands:")
        for cmd in report["commands"]:
            lines.append(f"    {shlex.join(cmd)}")
        lines.append("Re-run with --publish to execute.")
    return "\n".join(lines) + "\n"
