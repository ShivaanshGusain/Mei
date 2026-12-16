"""File management — trash deletion, move, download with size enforcement."""
import errno
import os
import shutil
from pathlib import Path, PurePosixPath
from typing import Dict, Any, Tuple, Optional
from urllib.parse import urlparse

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

def _ext(p: Path) -> str:
    """p's extension for hint text, keeping a '.tar.gz'-style double one."""
    s = p.suffixes
    return "".join(s[-2:]) if len(s) > 1 and s[-2].lower() == ".tar" else p.suffix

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
                     f"{source} is already at {final}; nothing was moved. To rename it, give "
                     f"'destination' as its full new path: the folder {source.parent} followed by "
                     f"the new name. (Names that differ only in letter case are the same path on "
                     f"Windows.)")
    if source.is_dir() and source in final.parents:
        return _fail("invalid_destination",
                     f"Cannot move the folder {source} into itself ({final}). "
                     f"Give a 'destination' outside it.")
    if os.path.lexists(final):
        return _fail("destination_exists", _exists_msg(final))
    if source.is_file() and source.suffix and not final.suffix:
        # Hint examples are full paths: the planner may copy them on its retry,
        # and the executor resolves a bare name against the process folder
        # (Mei's own, inside a write root), not the source's folder.
        renamed = final.with_name(final.name + _ext(source))
        if _same_path(renamed, source):
            # 'report.txt' -> 'report', 'Makefile.bak' -> 'Makefile': the rename
            # example would be the source itself, and moving it into a new folder
            # of that name is not what was asked, so offer no example.
            return _fail("destination_ambiguous",
                         f"'{final}' does not exist, so nothing was moved. rename_or_move never "
                         f"removes a file's extension, so {source.name} cannot be renamed to "
                         f"'{final.name}'.")
        return _fail("destination_ambiguous",
                     f"'{final}' does not exist, so nothing was moved. To move {source.name} into "
                     f"a folder, give 'destination' as the full path including the file name "
                     f"(e.g. {final / source.name}); missing folders are created. To rename it, "
                     f"give the full new path including the extension (e.g. {renamed}).")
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

def _content_length(headers):
    """Content-Length as an int, or None when missing or malformed."""
    try:
        return int(headers.get("Content-Length"))
    except (TypeError, ValueError):
        return None

def _new_temp_beside(dest: Path):
    """Create a new, empty temporary file next to dest; returns (binary file, path).
    Not tempfile.mkstemp: on Windows (Python 3.11) it takes a PermissionError for
    a name clash and retries up to os.TMP_MAX times, so a folder Mei may not
    write to could stall the step and then fail as FileExistsError."""
    for _ in range(20):
        tmp = dest.with_name(f".{dest.name[:40]}.{os.urandom(4).hex()}.part")
        try:
            return open(tmp, "xb"), str(tmp)
        except FileExistsError:
            continue
    raise FileExistsError(errno.EEXIST, "No free temporary file name", str(dest.parent))

def download_file_execute(params, context):
    """Download to a new file (1a.4). The body streams into a temporary file
    next to the destination and is published with a no-replace rename only when
    complete, so an existing file is never replaced and a failed download never
    leaves a partial file under the final name."""
    import requests
    
    url = str(params["url"]).strip()
    _, _, dest = validate_path_safe(params["destination"], allow_write=True)
    limit_mb = get_limits().max_download_size_mb
    max_bytes = limit_mb * 1024 * 1024

    # Refused before any network traffic.
    if dest.is_dir():
        name = PurePosixPath(urlparse(url).path).name or "downloaded_file"  # hint text only
        return _fail("destination_is_folder",
                     f"{dest} is a folder, so nothing was downloaded. Give 'destination' as the "
                     f"full file path, e.g. {dest / name}.", "requests")
    if os.path.lexists(dest):
        return _fail("destination_exists",
                     f"{dest} already exists, so nothing was downloaded (a download never replaces "
                     f"an existing file). Give a different full path in 'destination', e.g. {_alt_name(dest)}.",
                     "requests")

    tmp_path = None
    response = None
    try:
        response = requests.get(url, stream=True, timeout=30)
        response.raise_for_status()
        
        declared = _content_length(response.headers)
        if declared is not None and declared > max_bytes:
            return _fail("size_limit",
                         f"File too large: {declared / 1024 / 1024:.1f}MB (limit: {limit_mb}MB). "
                         f"Nothing was saved.", "requests")

        # Created only now, so a failed request leaves no new empty folder.
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return _fail("invalid_destination",
                         f"Cannot use {dest.parent} as the destination folder: {e}. "
                         f"Nothing was downloaded.", "requests")
        f, tmp_path = _new_temp_beside(dest)
        total = 0
        with f:
            for chunk in response.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    return _fail("size_limit",
                                 f"Download aborted at {total / 1024 / 1024:.1f}MB (limit: {limit_mb}MB). "
                                 f"Content-Length header was "
                                 f"{'missing' if declared is None else 'inaccurate'}. Nothing was saved.",
                                 "requests")
                f.write(chunk)

        # requests decodes gzip/deflate, so only an identity body can be
        # compared with Content-Length.
        encoding = (response.headers.get("Content-Encoding") or "identity").strip().lower()
        if declared is not None and encoding == "identity" and total != declared:
            return _fail("incomplete_download",
                         f"Download incomplete: received {total} of {declared} bytes. "
                         f"Nothing was saved.", "requests")

        try:
            _rename_no_replace(tmp_path, str(dest))
        except FileExistsError:
            return _fail("destination_exists",
                         f"{dest} appeared while downloading; it was left untouched and the "
                         f"download was discarded.", "requests")
        tmp_path = None
        return ActionResult(
            success=True,
            data={
                "url": url, "destination": str(dest),
                "size_bytes": total,
                "content_type": response.headers.get("Content-Type", "unknown"),
            },
            method_used="requests"
        )
    except PermissionError as e:
        return _fail("permission_denied",
                     f"Permission denied saving to {dest} ({e}); is the folder read-only or the "
                     f"file locked by another program? Nothing was saved.", "requests")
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
    except requests.exceptions.RequestException as e:
        # Mid-stream failures (connection reset, chunked-encoding errors).
        return _fail("connection_error", f"Download failed: {e}. Nothing was saved.", "requests")
    except Exception as e:
        return ActionResult(
            success=False, error=str(e), method_used="requests"
        )
    finally:
        # Every failure path ends here: drop the temporary file (closed by the
        # `with` above, which matters on Windows) and the connection.
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        if response is not None:
            try:
                response.close()
            except Exception:
                pass