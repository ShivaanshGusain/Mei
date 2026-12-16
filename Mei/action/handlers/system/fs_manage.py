"""File management — trash deletion, move, download with size enforcement."""
import errno
import os
import shutil
from pathlib import Path
from typing import Dict, Any, Tuple, Optional

from ....core.config import ActionResult
from ....core.events import emit, EventType
from ...context import ExecutionContext
from .guardrails import validate_path_safe, get_limits, is_write_root


def _fail(code, message, method="filesystem"):
    return ActionResult(success=False, error=message, error_code=code, method_used=method)

def _same_path(a, b) -> bool:
    """Same location; case-insensitive on Windows, like its file system."""
    return os.path.normcase(str(a)) == os.path.normcase(str(b))

def _alt_name(p: Path) -> Path:
    """A suggested other name next to p, e.g. 'app (2).log' (hint text only)."""
    return p.with_name(f"{p.stem} (2){p.suffix}")

def _rename_no_replace(src: str, dst: str) -> None:
    """os.rename that never replaces dst. On Windows (Mei's runtime) os.rename
    already raises FileExistsError when dst exists, atomically (documented).
    Elsewhere (Linux tests) rename silently replaces files and empty folders,
    so check first; the small race left there is acceptable off Windows."""
    if os.name != "nt" and os.path.lexists(dst):
        raise FileExistsError(errno.EEXIST, "Destination exists", dst)
    os.rename(src, dst)


DELETE_PATH_SCHEMA = {
    "path": {"type": "str", "required": True},
    "confirm": {"type": "bool", "required": False, "default": False,
                "description": "Must be true to delete"},
}

def delete_path_validate(params):
    path = params.get("path")
    if not path:
        return (False, "Missing 'path' parameter")
    valid, err, resolved = validate_path_safe(
        path, must_exist=True, allow_write=True
    )
    if not valid:
        return (False, err)
    if not params.get("confirm", False):
        return (False, f"Set confirm=true to delete: {resolved}")
    return (True, None)

def delete_path_execute(params, context):
    _, _, path = validate_path_safe(
        params["path"], must_exist=True, allow_write=True
    )
    
    try:
        from send2trash import send2trash
    except ImportError:
        return ActionResult(
            success=False,
            error="send2trash not installed. pip install send2trash. "
                  "Refusing permanent deletion.",
            error_code="blocked", method_used="filesystem"
        )
    
    try:
        is_dir = path.is_dir()
        send2trash(str(path))
        
        return ActionResult(
            success=True,
            data={
                "path": str(path),
                "type": "directory" if is_dir else "file",
                "method": "recycle_bin",
                "recoverable": True,
            },
            method_used="send2trash"
        )
    except PermissionError:
        return ActionResult(
            success=False, error=f"Permission denied: {path}",
            error_code="permission_denied", method_used="filesystem"
        )
    except Exception as e:
        return ActionResult(
            success=False, error=str(e), method_used="filesystem"
        )


RENAME_MOVE_SCHEMA = {
    "source": {"type": "str", "required": True},
    "destination": {"type": "str", "required": True},
}

def rename_move_validate(params):
    if not params.get("source"):
        return (False, "Missing 'source'")
    if not params.get("destination"):
        return (False, "Missing 'destination'")
    # Moving removes the item from where it was, so the source needs write
    # permission too (1a.3: before, anything readable could be moved away).
    valid, err, _ = validate_path_safe(params["source"], must_exist=True, allow_write=True)
    if not valid:
        return (False, f"Source: {err}")
    valid, err, _ = validate_path_safe(
        params["destination"], allow_write=True
    )
    if not valid:
        return (False, f"Destination: {err}")
    return (True, None)

def _exists_msg(final):
    return (f"{final} already exists, so nothing was moved (a move never replaces an "
            f"existing file or folder). Give a different 'destination', e.g. {_alt_name(final)}.")

def rename_move_execute(params, context):
    """Move or rename (1a.3). An existing folder as 'destination' means "move
    into it"; otherwise 'destination' is the item's full new path (missing
    parent folders are created). An existing file or folder is never replaced,
    and a move that would change nothing fails instead of passing."""
    _, _, source = validate_path_safe(params["source"], must_exist=True, allow_write=True)
    _, _, dest = validate_path_safe(params["destination"], allow_write=True)

    if is_write_root(source):
        return _fail("protected_source",
                     f"Refusing to move {source}: it is one of Mei's write roots itself. "
                     f"Move the items inside it instead.")

    final = dest / source.name if dest.is_dir() and not _same_path(dest, source) else dest

    if _same_path(final, source):
        return _fail("same_path",
                     f"{source} is already at {final}; nothing was moved. To rename it, give the "
                     f"new name in 'destination'. (Names that differ only in letter case are the "
                     f"same path on Windows.)")
    if source.is_dir() and source in final.parents:
        return _fail("invalid_destination",
                     f"Cannot move the folder {source} into itself ({final}). "
                     f"Give a 'destination' outside it.")
    if os.path.lexists(final):
        return _fail("destination_exists", _exists_msg(final))
    if source.is_file() and source.suffix and not final.suffix:
        return _fail("destination_ambiguous",
                     f"'{final}' does not exist, so nothing was moved. To move {source.name} into "
                     f"a folder, give 'destination' as the full path including the file name "
                     f"(e.g. {final / source.name}); missing folders are created. To rename it, "
                     f"include the extension (e.g. {final.name}{source.suffix}).")
    try:
        final.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return _fail("invalid_destination",
                     f"Cannot use {final.parent} as the destination folder: {e}")

    try:
        try:
            _rename_no_replace(str(source), str(final))
        except FileExistsError:
            raise
        except OSError as e:
            # Another drive: os.rename can't, shutil.move copies then deletes.
            # (Windows ERROR_NOT_SAME_DEVICE is winerror 17; both are checked.)
            if e.errno != errno.EXDEV and getattr(e, "winerror", None) != 17:
                raise
            if os.path.lexists(final):
                raise FileExistsError(errno.EEXIST, "Destination exists", str(final))
            shutil.move(str(source), str(final))
        return ActionResult(
            success=True,
            data={"source": str(source), "destination": str(final)},
            method_used="filesystem"
        )
    except FileExistsError:
        return _fail("destination_exists", _exists_msg(final))
    except PermissionError:
        return _fail("permission_denied",
                     f"Permission denied moving {source} (is it open in another program?)")
    except Exception as e:
        return ActionResult(
            success=False, error=str(e), method_used="filesystem"
        )


DOWNLOAD_FILE_SCHEMA = {
    "url": {"type": "str", "required": True},
    "destination": {"type": "str", "required": True},
}

def download_file_validate(params):
    if not params.get("url"):
        return (False, "Missing 'url'")
    if not params.get("destination"):
        return (False, "Missing 'destination'")
    url = str(params["url"]).strip()
    if not url.startswith(("http://", "https://")):
        return (False, "URL must start with http:// or https://")
    valid, err, _ = validate_path_safe(
        params["destination"], allow_write=True
    )
    return (valid, err) if not valid else (True, None)

def download_file_execute(params, context):
    import requests
    
    url = str(params["url"]).strip()
    _, _, dest = validate_path_safe(params["destination"], allow_write=True)
    max_bytes = get_limits().max_download_size_mb * 1024 * 1024
    
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        response = requests.get(url, stream=True, timeout=30)
        response.raise_for_status()
        
        # ── Check Content-Length header (advisory) ──
        content_length = response.headers.get("Content-Length")
        if content_length and int(content_length) > max_bytes:
            return ActionResult(
                success=False,
                error=f"File too large: {int(content_length) / 1024 / 1024:.1f}MB "
                      f"(limit: {get_limits().max_download_size_mb}MB)",
                error_code="size_limit", method_used="requests"
            )
        
        total = 0
        with open(dest, "wb") as f:
            for chunk in response.iter_content(chunk_size=8192):
                total += len(chunk)
                if total > max_bytes:
                    f.close()
                    try:
                        os.unlink(str(dest))
                    except OSError:
                        pass
                    return ActionResult(
                        success=False,
                        error=f"Download aborted at {total / 1024 / 1024:.1f}MB "
                              f"(limit: {get_limits().max_download_size_mb}MB). "
                              f"Content-Length header was "
                              f"{'missing' if not content_length else 'inaccurate'}.",
                        error_code="size_limit", method_used="requests"
                    )
                f.write(chunk)
        
        return ActionResult(
            success=True,
            data={
                "url": url, "destination": str(dest),
                "size_bytes": total,
                "content_type": response.headers.get("Content-Type", "unknown"),
            },
            method_used="requests"
        )
    except requests.exceptions.Timeout:
        return ActionResult(
            success=False, error="Download timed out (30s)",
            error_code="timeout", method_used="requests"
        )
    except requests.exceptions.HTTPError as e:
        return ActionResult(
            success=False, error=f"HTTP error: {e}",
            error_code="connection_error", method_used="requests"
        )
    except Exception as e:
        return ActionResult(
            success=False, error=str(e), method_used="requests"
        )