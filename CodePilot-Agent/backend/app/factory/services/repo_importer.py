"""
Repository importer, file-version manager, diff calculator, rollback & sync-back.

All imported files live inside Factory's isolated workspace (`project_root(id)`)
with immutable `FileVersion` snapshots created at baseline and on every agent/user edit.
"""
from __future__ import annotations

import difflib
import io
import os
import posixpath
import zipfile
from pathlib import Path
from typing import Optional

from sqlalchemy.orm import Session

from app.factory.models import FileVersion, GeneratedFile, Project
from app.factory.security import (
    is_safe_import_relpath,
    project_root,
    validate_import_folder,
    validate_path,
)

MAX_IMPORT_FILES = 300
MAX_FILE_BYTES = 512 * 1024
MAX_ZIP_TOTAL_BYTES = 25 * 1024 * 1024


def _detect_language(rel_path: str) -> str:
    ext = Path(rel_path).suffix.lstrip(".").lower()
    mapping = {
        "py": "python", "js": "javascript", "ts": "typescript", "jsx": "jsx", "tsx": "tsx",
        "html": "html", "htm": "html", "css": "css", "scss": "scss", "json": "json",
        "md": "markdown", "yml": "yaml", "yaml": "yaml", "toml": "toml", "txt": "text",
        "sh": "shell", "sql": "sql", "go": "go", "rs": "rust", "java": "java",
    }
    return mapping.get(ext, ext or "text")


def _next_version_number(db: Session, project_id: str, rel_path: str) -> int:
    latest = (
        db.query(FileVersion)
        .filter(FileVersion.project_id == project_id, FileVersion.file_path == rel_path)
        .order_by(FileVersion.version_number.desc())
        .first()
    )
    return (latest.version_number + 1) if latest else 1


def record_file_version(
    db: Session,
    project_id: str,
    rel_path: str,
    content: str,
    previous_content: str,
    action: str,
    author: str,
    summary: str = "",
) -> FileVersion:
    """Create an immutable `FileVersion` row for diff & rollback tracking."""
    ver_num = _next_version_number(db, project_id, rel_path)
    fv = FileVersion(
        project_id=project_id,
        file_path=rel_path,
        version_number=ver_num,
        action=action,
        author=author,
        content=content,
        previous_content=previous_content,
        summary=summary,
    )
    db.add(fv)
    return fv


def upsert_workspace_file(
    db: Session,
    project_id: str,
    rel_path: str,
    content: Optional[str],
    author: str,
    language: str = "",
    action_override: Optional[str] = None,
    summary: str = "",
) -> dict:
    """
    Validate *rel_path*, write/delete in the project's isolated workspace, update
    `GeneratedFile`, and append an immutable `FileVersion` entry.
    """
    norm = rel_path.replace("\\", "/").lstrip("/")
    if not is_safe_import_relpath(norm):
        raise ValueError(f"Unsafe or protected file path blocked: {rel_path}")

    ws = project_root(project_id)
    full = validate_path(norm, str(ws))

    row = (
        db.query(GeneratedFile)
        .filter(GeneratedFile.project_id == project_id, GeneratedFile.path == norm)
        .first()
    )
    prev = row.content if row else ""

    if action_override == "delete":
        if full.exists() and full.is_file():
            full.unlink()
        if row:
            db.delete(row)
        fv = record_file_version(
            db, project_id, norm, "", prev, "deleted", author, summary=summary or f"Deleted by {author}",
        )
        db.commit()
        return {"path": norm, "action": "deleted", "version": fv.version_number}

    text = content or ""
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(text, encoding="utf-8")
    lang = language or _detect_language(norm)

    if row:
        action = action_override or "modified"
        next_ver = _next_version_number(db, project_id, norm)
        row.previous_content = prev
        row.content = text
        row.modified_by = author
        row.language = lang
        row.version = str(next_ver)
        row.change_count = (row.change_count or 1) + 1
    else:
        action = action_override or "created"
        next_ver = _next_version_number(db, project_id, norm)
        row = GeneratedFile(
            project_id=project_id,
            path=norm,
            language=lang,
            content=text,
            previous_content=prev,
            created_by=author,
            version=str(next_ver),
            change_count=1,
        )
        db.add(row)

    fv = record_file_version(
        db, project_id, norm, text, prev, action, author, summary=summary or f"{action} by {author}",
    )
    db.commit()
    return {"path": norm, "action": action, "version": fv.version_number}


def _seed_baseline_files(db: Session, project: Project, entries: list[tuple[str, str]]) -> dict:
    """Write imported text entries into workspace + DB with v1 baseline FileVersions."""
    ws = project_root(project.id)
    imported_paths: list[str] = []
    skipped = 0

    for rel_path, content in entries:
        norm = rel_path.replace("\\", "/").lstrip("/")
        if not is_safe_import_relpath(norm):
            skipped += 1
            continue
        try:
            full = validate_path(norm, str(ws))
        except ValueError:
            skipped += 1
            continue
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
        lang = _detect_language(norm)
        db.add(GeneratedFile(
            project_id=project.id,
            path=norm,
            language=lang,
            content=content,
            previous_content="",
            created_by="import",
            version="1",
            change_count=1,
        ))
        db.add(FileVersion(
            project_id=project.id,
            file_path=norm,
            version_number=1,
            action="baseline",
            author="import",
            content=content,
            previous_content="",
            summary="Initial imported baseline",
        ))
        imported_paths.append(norm)

    db.commit()
    return {"imported_count": len(imported_paths), "skipped_count": skipped, "files": imported_paths}


def import_local_folder(db: Session, project: Project, folder_path: str) -> dict:
    """Validate and safely snapshot a local repository directory into Factory workspace."""
    src_root = validate_import_folder(folder_path)
    entries: list[tuple[str, str]] = []
    skipped_binary_or_large = 0

    for root_dir, dirnames, filenames in os.walk(src_root):
        dirnames[:] = sorted(
            d for d in dirnames
            if not d.startswith(".") and d.lower() not in {"__pycache__", "node_modules", ".venv", "venv", "env", "dist", "build", "chroma"}
        )
        for fname in sorted(filenames):
            fpath = Path(root_dir) / fname
            if fpath.is_symlink():
                skipped_binary_or_large += 1
                continue
            rel = str(fpath.relative_to(src_root)).replace("\\", "/")
            if not is_safe_import_relpath(rel):
                skipped_binary_or_large += 1
                continue
            try:
                size = fpath.stat().st_size
                if size > MAX_FILE_BYTES:
                    skipped_binary_or_large += 1
                    continue
                raw = fpath.read_bytes()
                if b"\x00" in raw[:4096]:
                    skipped_binary_or_large += 1
                    continue
                text = raw.decode("utf-8", errors="strict")
            except (OSError, UnicodeDecodeError):
                skipped_binary_or_large += 1
                continue
            entries.append((rel, text))
            if len(entries) >= MAX_IMPORT_FILES:
                break
        if len(entries) >= MAX_IMPORT_FILES:
            break

    if not entries:
        raise ValueError("No readable text source files found in the selected folder")

    seeded = _seed_baseline_files(db, project, entries)
    seeded["skipped_count"] += skipped_binary_or_large
    seeded["source_path"] = str(src_root)
    return seeded


def import_zip_archive(db: Session, project: Project, zip_bytes: bytes, filename: str = "upload.zip") -> dict:
    """Safely extract text files from an uploaded ZIP archive with Zip-Slip & size protection."""
    if not zip_bytes:
        raise ValueError("Uploaded ZIP file is empty")
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid ZIP archive") from exc

    raw_members: list[tuple[str, bytes]] = []
    total_uncompressed = 0
    skipped = 0

    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            # Reject symlinks stored in ZIP unix external attributes
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                skipped += 1
                continue
            # Normalize & enforce strict relative path inside archive
            raw_name = info.filename.replace("\\", "/")
            if raw_name.startswith("/") or (len(raw_name) >= 2 and raw_name[1] == ":"):
                raise ValueError(f"Unsafe absolute path in ZIP: {info.filename}")
            norm_posix = posixpath.normpath(raw_name)
            if norm_posix == ".." or norm_posix.startswith("../") or "/../" in norm_posix:
                raise ValueError(f"Path traversal detected in ZIP: {info.filename}")

            total_uncompressed += info.file_size
            if total_uncompressed > MAX_ZIP_TOTAL_BYTES:
                raise ValueError("ZIP archive exceeds maximum allowed uncompressed size (25 MB)")
            if info.file_size > MAX_FILE_BYTES:
                skipped += 1
                continue

            data = zf.read(info.filename)
            if b"\x00" in data[:4096]:
                skipped += 1
                continue
            raw_members.append((norm_posix, data))
            if len(raw_members) >= MAX_IMPORT_FILES:
                break

    # Strip single shared top-level wrapper directory (e.g. "my-repo-main/...")
    if raw_members:
        top_dirs = {m[0].split("/")[0] for m in raw_members if "/" in m[0]}
        all_nested = all("/" in m[0] for m in raw_members)
        if all_nested and len(top_dirs) == 1:
            prefix = next(iter(top_dirs)) + "/"
            raw_members = [(p[len(prefix):], d) for p, d in raw_members]

    entries: list[tuple[str, str]] = []
    for rel, data in raw_members:
        if not is_safe_import_relpath(rel):
            skipped += 1
            continue
        try:
            text = data.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            skipped += 1
            continue
        entries.append((rel, text))

    if not entries:
        raise ValueError("ZIP archive contains no readable text source files")

    seeded = _seed_baseline_files(db, project, entries)
    seeded["skipped_count"] += skipped
    seeded["source_path"] = filename
    return seeded


def compute_project_changes(db: Session, project_id: str) -> list[dict]:
    """Compare baseline snapshot (first FileVersion) against current files and produce unified diffs."""
    current_rows = {
        f.path: f
        for f in db.query(GeneratedFile).filter(GeneratedFile.project_id == project_id).all()
    }
    versions = (
        db.query(FileVersion)
        .filter(FileVersion.project_id == project_id)
        .order_by(FileVersion.file_path.asc(), FileVersion.version_number.asc())
        .all()
    )

    by_path: dict[str, list[FileVersion]] = {}
    for v in versions:
        by_path.setdefault(v.file_path, []).append(v)

    all_paths = sorted(set(current_rows.keys()) | set(by_path.keys()))
    changes: list[dict] = []

    for rel in all_paths:
        cur = current_rows.get(rel)
        hist = by_path.get(rel, [])
        baseline = next((v for v in hist if v.action == "baseline" or v.version_number == 1 and v.author == "import"), None)
        latest = hist[-1] if hist else None

        base_text = baseline.content if baseline else ""
        cur_text = cur.content if cur else ""

        if cur is None:
            status = "deleted"
        elif baseline is None:
            status = "added"
        elif cur_text != base_text:
            status = "modified"
        else:
            status = "unchanged"

        diff_lines = list(difflib.unified_diff(
            base_text.splitlines(keepends=True),
            cur_text.splitlines(keepends=True),
            fromfile=f"a/{rel}" if baseline else "/dev/null",
            tofile=f"b/{rel}" if cur else "/dev/null",
            n=3,
        ))
        added_lines = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
        removed_lines = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))

        changes.append({
            "path": rel,
            "status": status,
            "language": (cur.language if cur else _detect_language(rel)),
            "author": (latest.author if latest else (cur.created_by if cur else "")),
            "version_count": len(hist) or (1 if cur else 0),
            "latest_version": (latest.version_number if latest else 1),
            "has_baseline": baseline is not None,
            "added_lines": added_lines,
            "removed_lines": removed_lines,
            "diff": "".join(diff_lines)[:8000],
        })

    return changes


def rollback_file(
    db: Session,
    project_id: str,
    rel_path: str,
    target_version: Optional[int] = None,
) -> dict:
    """
    Roll back *rel_path* to *target_version* (default: baseline v1 if present, else
    delete the newly added file). Records an auditable `"rollback"` FileVersion.
    """
    norm = rel_path.replace("\\", "/").lstrip("/")
    hist = (
        db.query(FileVersion)
        .filter(FileVersion.project_id == project_id, FileVersion.file_path == norm)
        .order_by(FileVersion.version_number.asc())
        .all()
    )
    if not hist:
        raise ValueError(f"No version history found for {norm}")

    if target_version is not None:
        target = next((v for v in hist if v.version_number == target_version), None)
        if not target:
            raise ValueError(f"Version {target_version} not found for {norm}")
        if target.action == "deleted":
            res = upsert_workspace_file(
                db, project_id, norm, None, author="user", action_override="delete",
                summary=f"Rolled back to deleted state (v{target_version})",
            )
            return {**res, "restored_version": target_version}
        res = upsert_workspace_file(
            db, project_id, norm, target.content, author="user", action_override="rollback",
            summary=f"Rolled back to v{target_version} ({target.action})",
        )
        return {**res, "restored_version": target_version}

    # Default: restore baseline import if present, else remove agent-created file
    baseline = next((v for v in hist if v.action == "baseline"), None)
    if baseline is not None:
        res = upsert_workspace_file(
            db, project_id, norm, baseline.content, author="user", action_override="rollback",
            summary="Rolled back to imported baseline (v1)",
        )
        return {**res, "restored_version": baseline.version_number}

    # File was added after import -> remove it cleanly to match baseline
    res = upsert_workspace_file(
        db, project_id, norm, None, author="user", action_override="delete",
        summary="Removed file created after baseline",
    )
    return {**res, "restored_version": 0}


def rollback_project_to_baseline(db: Session, project_id: str) -> dict:
    """Restore every file in the project to its imported baseline (or remove post-import files)."""
    changes = compute_project_changes(db, project_id)
    restored = []
    for ch in changes:
        if ch["status"] == "unchanged":
            continue
        res = rollback_file(db, project_id, ch["path"], target_version=None)
        restored.append(res)
    return {"success": True, "restored_count": len(restored), "files": restored}


def apply_changes_to_source(
    db: Session,
    project: Project,
    paths: Optional[list[str]] = None,
    include_deletions: bool = False,
) -> dict:
    """
    Sync approved changes from Factory's isolated workspace back to the user's
    original local folder (`project.source_path`). Validates every destination path.
    """
    if project.project_mode != "import" or project.source_type != "local_folder":
        raise ValueError("Source sync is only available for projects imported from a local folder")

    src_root = validate_import_folder(project.source_path)
    changes = compute_project_changes(db, project.id)
    wanted = set(p.replace("\\", "/").lstrip("/") for p in paths) if paths else None

    current_files = {
        f.path: f
        for f in db.query(GeneratedFile).filter(GeneratedFile.project_id == project.id).all()
    }

    written: list[str] = []
    deleted: list[str] = []
    skipped: list[str] = []

    for ch in changes:
        rel = ch["path"]
        if ch["status"] == "unchanged":
            continue
        if wanted is not None and rel not in wanted:
            continue
        if not is_safe_import_relpath(rel):
            skipped.append(rel)
            continue

        dest = validate_path(rel, str(src_root))
        if ch["status"] == "deleted":
            if include_deletions and dest.exists() and dest.is_file():
                dest.unlink()
                deleted.append(rel)
            else:
                skipped.append(rel)
            continue

        row = current_files.get(rel)
        if row is not None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(row.content or "", encoding="utf-8")
            written.append(rel)

    return {"success": True, "written": written, "deleted": deleted, "skipped": skipped, "target": str(src_root)}
