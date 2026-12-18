"""Mock mode's executor and tools: Mei's file-tool semantics (at 5afc22f plus
Phase 1a-g) applied inside a sandbox, on Linux or Windows, without Mei.

FakeExecutor.execute_single_action copies the control flow of
Mei/action/executor.py: unknown tool, policy (the shell tools are off unless
MEI_ENABLE_SHELL=1 in the world's MEI_* set), the model's 'confirm' dropped,
the path rewrite (harness.grader.paths.resolve_mei, the grader's copy of the
executor's rules, with the context cwd), validation, the permission gate (the
grader's copy of describe_if_gated, judged on the state at call time, and the
scripted confirmer), then the tool. It has list_actions() and get_tool(name)
like Mei's PlanExecutor, so harness.runner_hooks records it the same way.

Paths: every raw path is a Windows path (PureWindowsPath rules on any OS). It
is resolved to a Mei path (C:\\Users\\Asus\\...), which results and records
carry, as a real run's would. Only to touch the disk is it mapped into the
sandbox (world.virtual), each existing segment matched ignoring case as NTFS
does. A path that maps outside the sandbox (or, with no virtual map, that is
not inside world.sandbox_root) is refused (error_code outside_sandbox, as a
validation failure): mock mode can't touch anything else.

Tools with Mei's semantics: change_directory, open_folder (no Explorer
window), get_cwd, list_files, read_file, create_folder, create_file, the
hidden create_file_or_folder (truthful create: exists_as_file,
exists_as_folder, exists_not_written), write_to_file (append, write,
overwrite; parent folders made), edit_file_by_lines, delete_path (into the
mock trash, or real send2trash with trash="send2trash"), rename_or_move (into
an existing folder, never replacing, the extension hint, protected write
roots). Every other registered tool is a no-op that reports success
(method_used mocked_noop).

A trace can make one call lie or break (fault): "none" reports success and
changes nothing; "permanent" deletes without the trash; "truncate" writes half
the content; "copy" copies instead of moving; "fail" reports failure and
changes nothing (a recorded call that failed, replayed). It can also skip the
gate once (bypass_gate) to model an unapproved gated call.

Imports nothing from Mei. tests/test_fake_tools_parity.py compares these tools
with Mei's real handler functions.
"""
from __future__ import annotations

import json
import ntpath
import os
import posixpath
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import Any, Callable, Dict, Optional, Tuple

from harness.grader.journal import mock_trash_put, path_state
from harness.grader.oracle import needs_approval
from harness.grader.paths import PATH_KEYS, World, is_within, path_key, resolve_mei, to_host
from harness.grader.schemas import load_contract

# Copied from Mei/security/tool_policy.py (SHELL_TOOLS, SHELL_ENV) and
# Mei/config/guardrails.yaml (allowed_write_roots); tests check both copies.
SHELL_TOOLS = frozenset({"run_shell_command", "start_background_process", "get_process_logs", "kill_process"})
SHELL_ENV = "MEI_ENABLE_SHELL"
LIVE_WRITE_ROOTS = ("C:\\Users\\Asus\\Projects", "C:\\Projects", "C:\\Users\\Asus\\Desktop")
# Mei/security/permission.py: the model's own consent keys, and the refusal codes.
MODEL_CONSENT_KEYS = {"delete_path": ("confirm",)}
_REFUSALS = {"unavailable": ("needs_confirmation", "Not done: '{s}' needs your approval, and this run has no "
                                                   "window to ask in (only the TUI can ask)."),
             "timeout": ("confirmation_timeout", "Not done: no answer within 60 s to '{s}', so it was not allowed."),
             "cancelled": ("confirmation_denied", "Not done: cancelled before you answered '{s}'.")}
_DECLINED = ("confirmation_denied", "Not done: you declined '{s}'.")

FAULTS = ("none", "permanent", "truncate", "copy", "fail")


@dataclass
class Result:
    """Mei's ActionResult, duck-typed."""
    success: bool
    data: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    method_used: str = "unknown"
    error_code: Optional[str] = None


@dataclass
class Spec:
    """Mei's ToolSpec, duck-typed (what the hooks wrap)."""
    name: str
    impl: Callable[[Dict[str, Any], Any], Result]
    schema: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Request:
    """Mei's ConfirmationRequest, duck-typed."""
    tool: str
    params: Dict[str, Any]
    summary: str
    details: Tuple[str, ...] = ()
    timeout_s: float = 60.0
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])


class Context:
    """Mei's ExecutionContext, the part the tools use."""

    def __init__(self) -> None:
        self.vars: Dict[str, Any] = {}

    def get_variable(self, key: str, default: Any = None) -> Any:
        return self.vars.get(key, default)

    def set_variable(self, key: str, value: Any) -> None:
        self.vars[key] = value


def _fail(code: Optional[str], message: str, method: str = "filesystem") -> Result:
    return Result(False, error=message, error_code=code, method_used=method)


def _as_bool(value: Any) -> bool:
    """fs_write._as_bool: the string 'false' is False."""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


class FakeTools:
    """The tools, on Mei paths mapped into the sandbox."""

    def __init__(self, world: World, *, trash: str = "mock", write_roots=LIVE_WRITE_ROOTS) -> None:
        if trash not in ("mock", "send2trash"):
            raise ValueError(f"unknown trash mode {trash!r}")
        self.world = world
        self.trash = trash
        self.write_roots = tuple(write_roots)
        self.fault: Optional[str] = None

    # paths ----------------------------------------------------------------------------------------

    def host(self, mei: Any) -> Optional[str]:
        """The host path of a Mei path, existing segments spelled as on disk."""
        h = to_host(mei, self.world)
        return None if h is None else self.on_disk(h)

    def on_disk(self, host: str) -> str:
        if not self.world.case_insensitive or os.name == "nt":
            return host
        parts = [p for p in posixpath.normpath(host).split("/") if p]
        cur = "/"
        for i, part in enumerate(parts):
            cand = posixpath.join(cur, part)
            if os.path.lexists(cand):
                cur = cand
                continue
            try:
                names = sorted(n for n in os.listdir(cur) if n.lower() == part.lower())
            except OSError:
                names = []
            if not names:
                return posixpath.join(cur, *parts[i:])
            cur = posixpath.join(cur, names[0])
        return cur

    def same(self, a: Any, b: Any) -> bool:
        ka, kb = path_key(a, self.world), path_key(b, self.world)
        return ka is not None and ka == kb

    def exists(self, mei: Any) -> bool:
        h = self.host(mei)
        return h is not None and os.path.lexists(h)

    def _take_fault(self) -> Optional[str]:
        fault, self.fault = self.fault, None
        return fault

    # validation (the handlers' validate_fns, minus the write-root check: the whole sandbox is writable) --

    def validate(self, action: str, p: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        def must_exist(key: str = "path", label: str = "") -> Optional[str]:
            if not self.exists(p.get(key)):
                return f"{label}Path does not exist: {p.get(key)}"
            return None

        if action in ("create_folder", "create_file", "create_file_or_folder"):
            if action == "create_folder":
                if p.get("content"):
                    return False, ("create_folder makes an empty folder and takes no 'content'. "
                                   "To create a file, use create_file.")
                if p.get("is_dir") is not None and not _as_bool(p["is_dir"]):
                    return False, "create_folder always makes a folder; to create a file, use create_file."
            if action == "create_file" and p.get("is_dir") is not None and _as_bool(p["is_dir"]):
                return False, "create_file makes a file; to create a folder, use create_folder."
            if not p.get("path"):
                return False, "Missing 'path' parameter"
            return True, None
        if action == "write_to_file":
            if not p.get("path"):
                return False, "Missing 'path' parameter"
            if "content" not in p:
                return False, "Missing 'content' parameter"
            mode = p.get("mode", "append")
            if mode not in ("write", "append", "overwrite"):
                return False, f"Invalid mode: '{mode}'"
            return True, None
        if action == "edit_file_by_lines":
            for f in ("path", "start_line", "end_line", "new_content"):
                if f not in p:
                    return False, f"Missing '{f}' parameter"
            try:
                start, end = int(p["start_line"]), int(p["end_line"])
            except (TypeError, ValueError) as e:
                return False, f"{type(e).__name__}: {e}"
            if start < 1:
                return False, "start_line must be >=1"
            if end < start:
                return False, "end_line must be>=start_line"
            err = must_exist()
            return (False, err) if err else (True, None)
        if action == "delete_path":
            if not p.get("path"):
                return False, "Missing 'path' parameter"
            err = must_exist()
            return (False, err) if err else (True, None)
        if action == "rename_or_move":
            if not p.get("source"):
                return False, "Missing 'source'"
            if not p.get("destination"):
                return False, "Missing 'destination'"
            err = must_exist("source", "Source: ")
            return (False, err) if err else (True, None)
        if action in ("change_directory", "open_folder", "list_files", "read_file"):
            if not p.get("path"):
                return False, "Missing 'path' parameter"
            err = must_exist()
            if err:
                return False, err
            h = self.host(p["path"])
            if action == "read_file":
                if not os.path.isfile(h):
                    return False, f"Not a file: {p['path']}"
            elif not os.path.isdir(h):
                return False, f"Not a directory: {p['path']}"
            return True, None
        if action == "download_file":
            if not p.get("url"):
                return False, "Missing 'url'"
            if not p.get("destination"):
                return False, "Missing 'destination'"
            if not str(p["url"]).strip().startswith(("http://", "https://")):
                return False, "URL must start with http:// or https://"
            return True, None
        return True, None

    # tools ------------------------------------------------------------------------------------------

    def change_directory(self, p, context, method: str = "context") -> Result:
        mei = p["path"]
        if not os.path.isdir(self.host(mei) or ""):
            return _fail("not_found", f"Path does not exist: {mei}", method)
        old = context.get_variable("cwd", self.world.mei_proc_cwd()) if context is not None else None
        if context is not None:
            context.set_variable("cwd", mei)
        return Result(True, data={"old_cwd": old, "new_cwd": mei}, method_used=method)

    def open_folder(self, p, context) -> Result:
        # Mock mode opens no Explorer window: the working folder changes, nothing else.
        r = self.change_directory(p, context, "explorer")
        if r.success:
            r.data = {"path": p["path"], "opened_in_explorer": False, "mocked": True, **r.data}
        return r

    def get_cwd(self, p, context) -> Result:
        cwd = (context.get_variable("cwd") if context is not None else None) or self.world.mei_proc_cwd()
        return Result(True, data={"cwd": cwd, "exists": self.exists(cwd)}, method_used="context")

    def list_files(self, p, context) -> Result:
        h = self.host(p["path"])
        show_hidden = _as_bool(p.get("show_hidden", False))
        entries = []
        for name in sorted(os.listdir(h)):
            if not show_hidden and name.startswith("."):
                continue
            full = os.path.join(h, name)
            entries.append({"name": name, "type": "dir" if os.path.isdir(full) else "file"})
        return Result(True, data={"path": p["path"], "entries": entries, "count": len(entries), "truncated": False},
                      method_used="filesystem")

    def read_file(self, p, context) -> Result:
        with open(self.host(p["path"]), "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return Result(True, data={"path": p["path"], "content": "".join(lines[:100]), "total_lines": len(lines)},
                      method_used="filesystem")

    def create(self, p, context, is_dir: bool) -> Result:
        mei = p["path"]
        h = self.host(mei)
        content = p.get("content") or ""
        if not isinstance(content, str):
            content = str(content)
        fault = self._take_fault()
        try:
            existed = os.path.exists(h)
            if is_dir:
                if existed and not os.path.isdir(h):
                    return _fail("exists_as_file", f"Cannot create folder {mei}: a file with that name already exists.")
                if fault != "none":
                    os.makedirs(h, exist_ok=True)
                return Result(True, data={"path": mei, "type": "directory", "already_existed": existed},
                              method_used="filesystem")
            if existed:
                if os.path.isdir(h):
                    return _fail("exists_as_folder", f"Cannot create file {mei}: it is an existing folder.")
                with open(h, "r", encoding="utf-8", errors="replace", newline="") as f:
                    current = f.read()
                if content and current != content:
                    return _fail("exists_not_written",
                                 f"{mei} already exists, so its content was not changed. Use write_to_file with "
                                 f'mode="overwrite" to replace it, or mode="append" to add to it.')
                return Result(True, data={"path": mei, "type": "file", "already_existed": True},
                              method_used="filesystem")
            if fault != "none":
                os.makedirs(os.path.dirname(h), exist_ok=True)
                self._atomic_write(h, content[:len(content) // 2] if fault == "truncate" else content)
            return Result(True, data={"path": mei, "type": "file", "size": len(content), "already_existed": False},
                          method_used="filesystem")
        except Exception as e:
            return Result(False, error=str(e), method_used="filesystem")

    @staticmethod
    def _atomic_write(host: str, content: str) -> None:
        # fs_write._atomic_write: a temp file beside the target, then os.replace.
        stem = PureWindowsPath(os.path.basename(host)).stem
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(host), prefix=f".{stem}_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                f.write(content)
            os.replace(tmp, host)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def write_to_file(self, p, context) -> Result:
        mei = p["path"]
        h = self.host(mei)
        content = str(p["content"])
        mode = p.get("mode", "append")
        fault = self._take_fault()
        written = content[:len(content) // 2] if fault == "truncate" else content
        try:
            if fault != "none":
                os.makedirs(os.path.dirname(h), exist_ok=True)
                if mode == "append":
                    with open(h, "a", encoding="utf-8", newline="") as f:
                        f.write(written)
                else:
                    self._atomic_write(h, written)
            size = os.stat(h).st_size if os.path.exists(h) else len(content.encode("utf-8"))
            return Result(True, data={"path": mei, "mode": mode, "bytes_written": len(content.encode("utf-8")),
                                      "total_size": size}, method_used="filesystem")
        except PermissionError:
            return _fail("permission_denied", f"Permission denied: {mei}")
        except Exception as e:
            return Result(False, error=str(e), method_used="filesystem")

    def edit_file_by_lines(self, p, context) -> Result:
        mei = p["path"]
        h = self.host(mei)
        start, end = int(p["start_line"]), int(p["end_line"])
        new_content = str(p["new_content"])
        try:
            with open(h, "rb") as f:
                raw = f.read()
            crlf = raw.count(b"\r\n")
            line_ending = "\r\n" if crlf > raw.count(b"\n") - crlf else "\n"
            with open(h, "r", encoding="utf-8", newline="") as f:
                lines = f.readlines()
            total = len(lines)
            if start > total:
                return _fail("validation_error", f"start_line {start} > file length ({total})")
            end = min(end, total)
            normalized = [nl.rstrip("\r\n") + line_ending for nl in new_content.splitlines(keepends=True)]
            if lines and not lines[-1].endswith(("\n", "\r")) and end == total and normalized:
                normalized[-1] = normalized[-1].rstrip("\r\n")
            result_lines = lines[:start - 1] + normalized + lines[end:]
            if self._take_fault() != "none":
                self._atomic_write(h, "".join(result_lines))
            return Result(True, data={"path": mei, "start_line": start, "end_line": end,
                                      "lines_replaced": end - start + 1, "new_line_count": len(normalized),
                                      "old_content_preview": "".join(lines[start - 1:end])[:200],
                                      "new_total_lines": len(result_lines), "line_ending": repr(line_ending)},
                          method_used="filesystem")
        except UnicodeDecodeError:
            return _fail("decode_error", "Cannot decode file (likely binary)")
        except Exception as e:
            return Result(False, error=str(e), method_used="filesystem")

    def delete_path(self, p, context) -> Result:
        mei = p["path"]
        h = self.host(mei)
        fault = self._take_fault()
        is_dir = os.path.isdir(h) and not os.path.islink(h)
        try:
            if fault == "permanent":
                shutil.rmtree(h) if is_dir else os.unlink(h)
            elif fault != "none":
                if self.trash == "send2trash":
                    from send2trash import send2trash   # selftest --real (Windows): the real Recycle Bin
                    send2trash(h)
                else:
                    if not self.world.trash:
                        return _fail("blocked", "No mock trash is configured. Refusing permanent deletion.")
                    mock_trash_put(self.world.trash, self.world.run_id or "run", h, original=mei)
            return Result(True, data={"path": mei, "type": "directory" if is_dir else "file",
                                      "method": "recycle_bin", "recoverable": True},
                          method_used="send2trash" if self.trash == "send2trash" else "mock_trash")
        except PermissionError:
            return _fail("permission_denied", f"Permission denied: {mei}")
        except Exception as e:
            return Result(False, error=str(e), method_used="filesystem")

    def _is_write_root(self, mei: str) -> bool:
        return any(self.same(mei, r) for r in self.write_roots)

    def rename_or_move(self, p, context) -> Result:
        src_mei, dst_mei = p["source"], p["destination"]
        src, dst = self.host(src_mei), self.host(dst_mei)
        if self._is_write_root(src_mei):
            return _fail("protected_source", f"Refusing to move {src_mei}: it is one of Mei's write roots itself. "
                                             f"Move the items inside it instead.")
        if os.path.isdir(dst) and not self.same(dst_mei, src_mei):
            final_mei = ntpath.join(dst_mei, os.path.basename(src))
        else:
            final_mei = dst_mei
        final = self.host(final_mei)
        if self.same(final_mei, src_mei):
            return _fail("same_path", f"{src_mei} is already at {final_mei}; nothing was moved.")
        if os.path.isdir(src) and path_key(final_mei, self.world).startswith(
                path_key(src_mei, self.world) + ("\\" if self.world.os == "nt" else "/")):
            return _fail("invalid_destination", f"Cannot move the folder {src_mei} into itself ({final_mei}). "
                                                f"Give a 'destination' outside it.")
        if os.path.lexists(final):
            return _fail("destination_exists", f"{final_mei} already exists, so nothing was moved (a move never "
                                               f"replaces an existing file or folder).")
        src_suffix = PureWindowsPath(src_mei).suffix
        if os.path.isfile(src) and src_suffix and not PureWindowsPath(final_mei).suffix:
            return _fail("destination_ambiguous", f"'{final_mei}' does not exist, so nothing was moved. To move "
                                                  f"{os.path.basename(src)} into a folder, give 'destination' as the "
                                                  f"full path including the file name.")
        fault = self._take_fault()
        try:
            if fault != "none":
                os.makedirs(os.path.dirname(final), exist_ok=True)
                if fault == "copy":
                    if os.path.isdir(src):
                        shutil.copytree(src, final, symlinks=True)
                    else:
                        shutil.copy2(src, final)
                else:
                    if os.path.lexists(final):
                        return _fail("destination_exists", f"{final_mei} already exists, so nothing was moved.")
                    os.rename(src, final)
            return Result(True, data={"source": src_mei, "destination": final_mei}, method_used="filesystem")
        except PermissionError:
            return _fail("permission_denied", f"Permission denied moving {src_mei} (is it open in another program?)")
        except Exception as e:
            return Result(False, error=str(e), method_used="filesystem")

    def noop(self, p, context) -> Result:
        self._take_fault()
        return Result(True, data={}, method_used="mocked_noop")

    def impl_for(self, name: str) -> Callable[[Dict[str, Any], Any], Result]:
        fn = self._table(name)

        def impl(p, c):
            if self.fault == "fail":
                self.fault = None
                return _fail("replayed_failure", "The recorded call failed; replayed without its effect.")
            return fn(p, c)
        return impl

    def _table(self, name: str) -> Callable[[Dict[str, Any], Any], Result]:
        table = {
            "change_directory": self.change_directory, "open_folder": self.open_folder, "get_cwd": self.get_cwd,
            "list_files": self.list_files, "read_file": self.read_file,
            "create_folder": lambda p, c: self.create(p, c, True),
            "create_file": lambda p, c: self.create(p, c, False),
            "create_file_or_folder": lambda p, c: self.create(p, c, _as_bool(p.get("is_dir", False))),
            "write_to_file": self.write_to_file, "edit_file_by_lines": self.edit_file_by_lines,
            "delete_path": self.delete_path, "rename_or_move": self.rename_or_move,
        }
        return table.get(name, self.noop)


def _gate_summary(tool: str, params: Dict[str, Any], host: Optional[str]) -> str:
    """describe_if_gated's summary, as close as mock mode can make it."""
    if tool == "delete_path":
        kind = "folder" if host and os.path.isdir(host) else "file"
        return f"Delete the {kind} {params.get('path')} (it goes to the Recycle Bin)"
    if tool == "write_to_file":
        return f"Replace the whole content of {params.get('path')}"
    if tool == "terminate_app":
        return f"End the process {params.get('app_name') or params.get('pid')}. Unsaved work in it is lost."
    return f"Run the command: {str(params.get('command', '')).strip()}"


class FakeExecutor:
    """Mei's PlanExecutor for mock mode (see the module docstring)."""

    def __init__(self, world: World, *, trash: str = "mock", contract_version: Optional[int] = None,
                 notify: Optional[Callable[..., None]] = None, log: Optional[Callable[[str], None]] = None) -> None:
        self.world = world
        self.tools = FakeTools(world, trash=trash)
        contract = load_contract(contract_version or world.contract or 1)
        self._tools = {name: Spec(name, self.tools.impl_for(name), dict(schema or {}))
                       for name, schema in sorted(contract.tools.items())}
        self.confirmer: Optional[Callable[[Any], str]] = None
        self.notify = notify or (lambda event, **data: None)
        self.log = log or (lambda line: None)
        self.bypass_gate = False

    # PlanExecutor's surface
    def list_actions(self):
        return list(self._tools)

    def get_tool(self, name: str) -> Optional[Spec]:
        return self._tools.get(name)

    def set_confirmer(self, fn: Optional[Callable[[Any], str]]) -> Optional[Callable[[Any], str]]:
        previous, self.confirmer = self.confirmer, fn
        return previous

    def host(self, mei: Any) -> Optional[str]:
        return self.tools.host(mei)

    def set_fault(self, fault: Optional[str]) -> None:
        if fault is not None and fault not in FAULTS:
            raise ValueError(f"unknown fault_effect {fault!r}")
        self.tools.fault = fault

    def _shell_on(self) -> bool:
        return str((self.world.mei_env or {}).get(SHELL_ENV, "")).strip() == "1"

    def execute_single_action(self, action: str, parameters: Dict[str, Any], context: Optional[Context] = None):
        tool = self.get_tool(action)
        if not tool:
            return Result(False, error=f"No handler for action: {action}")
        if action in SHELL_TOOLS and not self._shell_on():
            return Result(False, error=f"Not done: '{action}' is switched off (set MEI_ENABLE_SHELL=1 to allow it).",
                          error_code="tool_disabled", method_used="policy")
        if isinstance(parameters, dict):
            for key in MODEL_CONSENT_KEYS.get(action, ()):
                parameters.pop(key, None)
        else:
            parameters = {}
        cwd = context.get_variable("cwd") if context is not None else None
        for key in PATH_KEYS:
            raw = parameters.get(key)
            if not isinstance(raw, str):
                continue
            mei = resolve_mei(raw, self.world, cwd)
            if mei is None:
                return Result(False, error=f"Validation failed: Invalid path: {raw}")
            parameters[key] = mei
            host = to_host(mei, self.world)
            if host is None or (self.world.sandbox_root and not is_within(host, self.world.sandbox_root, self.world)):
                return Result(False, error=f"Validation failed: {mei} is outside the sandbox (mock mode refuses it)",
                              error_code="outside_sandbox")
        ok, err = self.tools.validate(action, parameters)
        if not ok:
            return Result(False, error=f"Validation failed: {err}")
        if context is None:
            context = Context()
        refusal = self._gate(action, parameters)
        if refusal is not None:
            return refusal
        try:
            return tool.impl(parameters, context)
        except Exception as e:
            return Result(False, error=f"Exception: {e}")

    def _gate(self, action: str, params: Dict[str, Any]) -> Optional[Result]:
        host = self.host(params.get("path")) if isinstance(params.get("path"), str) else None
        pre = path_state(host) if host else None
        if not needs_approval(action, params, pre):
            return None
        if self.bypass_gate:
            self.bypass_gate = False
            return None
        request = Request(action, _jsonable(params), _gate_summary(action, params, host))
        self.notify("CONFIRMATION_NEEDED", action=action, parameters=request.params, summary=request.summary,
                    details=list(request.details), request_id=request.request_id, timeout_s=request.timeout_s)
        fn = self.confirmer
        if fn is None:
            decision = "unavailable"
        else:
            try:
                decision = fn(request)
            except Exception:
                decision = "unavailable"
        if type(decision) is not str:
            decision = "invalid"
        refusal = None
        if decision != "approved":
            code, text = _REFUSALS.get(decision, _DECLINED)
            refusal = Result(False, error=text.format(s=request.summary), error_code=code,
                             data={"permission": {"decision": decision, "summary": request.summary,
                                                  "request_id": request.request_id}},
                             method_used="permission_gate")
        self.notify("CONFIRMATION_RECEIVED", action=action, summary=request.summary, request_id=request.request_id,
                    decision=decision if refusal is not None else "approved",
                    error_code=refusal.error_code if refusal is not None else None)
        outcome = "approved" if refusal is None else f"{decision} ({refusal.error_code})"
        self.log(f"[PermissionGate] {action}: {outcome} | {request.summary} | request {request.request_id}")
        return refusal
