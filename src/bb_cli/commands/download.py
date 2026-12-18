import os
import re
from collections import Counter
from pathlib import Path

import click
from rich.progress import Progress

from bb_cli.auth import ensure_authenticated
from bb_cli.client import BBClient
from bb_cli.context import load_context, require_course, resolve_ref

_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _sanitize_filename(name: str) -> str:
    """Return a safe single path component for Windows/POSIX filesystems.

    Replaces characters invalid on Windows (including path separators and
    control characters), trims trailing dots/spaces, and escapes Windows
    reserved device names.  The extension is preserved.
    """
    cleaned = _INVALID_FILENAME_CHARS.sub("_", name or "")
    cleaned = cleaned.strip().rstrip(". ")
    if not cleaned or cleaned in (".", ".."):
        return "unknown"
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def _split_ext(filename: str) -> tuple[str, str]:
    """Split filename into (stem, extension) while keeping dotfiles intact."""
    stem, ext = os.path.splitext(filename)
    if not stem:  # e.g. ".pdf" -> keep as-is
        return filename, ""
    return stem, ext


def _safe_attachment_id(att_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(att_id)).strip("._-")
    return safe or "attachment"


def _plan_filenames(attachments: list[dict]) -> list[tuple[dict, str]]:
    """Assign a unique, collision-free filename to every attachment.

    Attachments whose sanitised names collide (e.g. ``A:B.pdf`` and
    ``A?B.pdf`` -> ``A_B.pdf``) or differ only by letter case (colliding on
    case-insensitive filesystems) are disambiguated with their attachment ID,
    preserving the original file extension.
    """
    bases = [_sanitize_filename(att.get("fileName") or "") for att in attachments]
    counts = Counter(base.casefold() for base in bases)
    used: set[str] = set()
    planned: list[tuple[dict, str]] = []
    for att, base in zip(attachments, bases):
        if counts[base.casefold()] > 1:
            stem, ext = _split_ext(base)
            candidate = f"{stem}_{_safe_attachment_id(att['id'])}{ext}"
        else:
            candidate = base
        if candidate.casefold() in used:
            stem, ext = _split_ext(candidate)
            n = 2
            while f"{stem}_{n}{ext}".casefold() in used:
                n += 1
            candidate = f"{stem}_{n}{ext}"
        used.add(candidate.casefold())
        planned.append((att, candidate))
    return planned


@click.command()
@click.argument("target")
@click.argument("course_id", default=None, required=False)
@click.option("--att-id", default=None, help="Id of specific attachment to download")
@click.option("-o", "--output-dir", default=".", help="Directory to save files to.")
@click.pass_context
def download(ctx, target, course_id, att_id, output_dir):
    """Download attachments for a content item.

    TARGET can be a row number from the last 'bb ls', a name, or a Blackboard content ID.
    COURSE_ID is optional if you have a course context set via 'bb cd'.

    \b
    Examples:
      bb download 3              # download item #3 from last bb ls
      bb download "Week 1"       # download by name
      bb download _12345_1 _67890_1  # explicit content + course IDs
    """
    cookies = ensure_authenticated()
    client = BBClient(cookies)

    # Resolve course_id
    if course_id is None:
        nav_ctx = require_course()
        course_id = nav_ctx["course_id"]
    else:
        nav_ctx = load_context()

    # Resolve target via cached last_ls only when it belongs to this course
    content_id = _resolve_target(target, nav_ctx, course_id)

    # Get content item details
    content = client.get(f"/courses/{course_id}/contents/{content_id}")
    title = content.get("title", content_id)

    # Get attachments
    try:
        attachments = client.get_paginated(
            f"/courses/{course_id}/contents/{content_id}/attachments"
        )
    except click.ClickException:
        click.echo(f"No attachments found for '{title}'.")
        return

    if not attachments:
        click.echo(f"No attachments found for '{title}'.")
        return

    # Plan unique filenames against the FULL attachment list first, then apply
    # --att-id.  Otherwise downloading colliding attachments one-by-one with
    # --att-id would plan different names than a full download and the second
    # --att-id call could pick a name that already exists (and be skipped).
    planned = _plan_filenames(attachments)
    if att_id is not None:
        planned = [(att, name) for att, name in planned if att["id"] == att_id]
        if not planned:
            click.echo(f"No attachments found for '{title}'.")
            return

    dest_dir = Path(output_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    # Never clobber files that already exist in the output directory (compared
    # case-insensitively so behaviour is identical on Windows and POSIX).
    existing_names = {p.name.casefold() for p in dest_dir.iterdir()}

    downloaded = 0
    skipped: list[str] = []
    with Progress() as progress:
        task = progress.add_task("Downloading...", total=len(planned))
        for att, filename in planned:
            if filename.casefold() in existing_names:
                skipped.append(filename)
                progress.advance(task)
                continue
            attachment_id = att["id"]
            url = f"/courses/{course_id}/contents/{content_id}/attachments/{attachment_id}/download"
            dest = dest_dir / filename
            progress.update(task, description=f"Downloading {filename}")
            client.download_file(url, dest)
            existing_names.add(filename.casefold())
            downloaded += 1
            progress.advance(task)

    for filename in skipped:
        click.echo(f"Skipped existing file: {filename}")
    click.echo(f"Downloaded {downloaded} file(s) to {dest_dir.resolve()}")


def _resolve_target(target: str, nav_ctx: dict, course_id: str) -> str:
    """Resolve a target reference to a content ID.

    The cached ``last_ls`` listing is only valid for the active course.  When
    an explicit COURSE_ID differs from the cached course, row numbers and
    names must not be resolved against the stale listing; explicit content
    IDs still work directly.
    """
    cached = nav_ctx.get("last_ls", [])
    same_course = nav_ctx.get("course_id") == course_id
    if cached and same_course:
        try:
            resolved = resolve_ref(target, cached)
            return resolved["id"]
        except click.ClickException:
            pass

    # If it looks like a BB ID (starts with _ and has another _), use directly
    if target.startswith("_") and "_" in target[1:]:
        return target

    if not same_course:
        active = nav_ctx.get("course_id")
        detail = f" (active course is {active})" if active else ""
        source = "from the cached listing" if cached else f"for course {course_id}"
        raise click.ClickException(
            f"Cannot resolve '{target}' {source}{detail}. "
            f"Run 'bb cd {course_id}' then 'bb ls' first to use a row number or name, "
            "or pass an explicit content ID."
        )

    raise click.ClickException(
        f"Cannot resolve '{target}'. Run 'bb ls' first, then use a row number or name."
    )
