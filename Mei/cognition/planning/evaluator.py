import os
from typing import List, Dict, Any, Optional, Tuple

from ...core.task import IntentStep
from ...core.config import ActionResult, VerifyResult
from ...action.context import ExecutionContext
from ..fs_request import requested_fs_type, CREATE_TOOL_TYPES, LEGACY_CREATE_TOOL, FOLDER, FILE

# A tool verifier's positive verdict confirms a step only at this confidence:
# the same bar as Mei/action/verification.BLOCKING_CONFIDENCE for negatives
# (not imported: tests load this module with Mei.action stubbed; a test
# asserts the two are equal).
STRONG_CONFIDENCE = 0.85


def sequence_has_verified_evidence(step_results: List[Dict[str, Any]]) -> bool:
    """
    Goal-level signal (1a.6): True only if EVERY step was confirmed, i.e. its
    record carries evidence level "verified" (see step_evidence). A record
    without an 'evidence' entry (TUI-taught steps, older shapes) counts as
    unconfirmed. The old rule, "any step has a file/app/window/web label",
    passed sequences in which nothing was ever checked.
    """
    if not step_results:
        return False
    return all(isinstance(sr.get("evidence"), dict) and sr["evidence"].get("level") == "verified"
               for sr in step_results)


def attempt_is_verified(step_results: List[Dict[str, Any]], failed: bool) -> bool:
    """Whether an attempt may move a goal's verified stats (one rule for both
    outcomes). A failure always may: the tool error, the failed step check or
    the confident tool verdict IS the evidence, and counting it can only lower
    trust. A success only if every step was confirmed."""
    return True if failed else sequence_has_verified_evidence(step_results)


def _check_created(step: IntentStep, action: str, result: ActionResult) -> Tuple[bool, str, bool]:
    """A create tool's step passes only if the path exists AND is the type the
    step asked for. "Asked" is read from the step's own text (fs_request), so a
    wrong tool pick can't pass; "made" is read from the disk, not from the tool
    name or the handler's report. When the text names no type, the tool's own
    type is expected (the legacy alias has none: existence only, as before).
    Returns (ok, reason, checked) like check_step."""
    data = result.data if isinstance(result.data, dict) else {}
    params = getattr(step, "parameters", None)
    params = params if isinstance(params, dict) else {}
    path = data.get("path") or params.get("path") or getattr(step, "target", None)
    if not path:
        return (False, "The create tool reported no path", False)
    resolved = os.path.abspath(path)
    if not os.path.exists(resolved):
        return (False, f"Expected path '{resolved}' does not exist", True)
    actual = FOLDER if os.path.isdir(resolved) else FILE
    expected = requested_fs_type(step) or CREATE_TOOL_TYPES.get(action)
    if expected and actual != expected:
        return (False, f"The step asks for a {expected}, but '{resolved}' is a {actual}.", True)
    if expected:
        return (True, f"'{resolved}' is a {actual}", True)
    return (True, f"'{resolved}' exists", True)


# Step parameters whose values are paths: compared as paths (after
# normcase(abspath(...))), every other parameter as a value.
_PATH_PARAMETERS = ("path", "source", "destination")


def _same_path(a: Any, b: Any) -> bool:
    """Whether two reported/planned values name the same path. Anything that
    is not a non-empty string names no path."""
    if not (isinstance(a, str) and a.strip() and isinstance(b, str) and b.strip()):
        return False
    try:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))
    except (TypeError, ValueError):
        return False


def _has_value(value: Any) -> bool:
    """A parameter asks for something unless it is None, blank or empty."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return bool(value)
    return True


def _echoed(key: str, value: Any, data: Dict[str, Any]) -> bool:
    """Whether the tool's own result reports the step's parameter `key` with
    the same value (download_file reports its url, rename_or_move its source)."""
    if key not in data:
        return False
    got = data[key]
    if key in _PATH_PARAMETERS:
        return _same_path(value, got)
    if isinstance(value, str) and isinstance(got, str):
        return value.strip() == got.strip()
    try:
        return bool(value == got)
    except Exception:
        return False


def _matches_the_plan(step: IntentStep, data: Dict[str, Any], reported: str,
                      planned_keys: Tuple[str, ...]) -> bool:
    """1a-f4 review (F12): outside the file branch a path the tool reported
    confirms the step only if it is the step's own planned path - the first
    of `planned_keys` in its parameters that is a non-empty string, else its
    target - and every other parameter the step carries is reported back by
    the tool with the same value. A step that asks for a command, url, query,
    text or keys the tool did not report is not confirmed by a path: the
    planner's change_directory for "run git status in <folder>" ran no command."""
    params = getattr(step, "parameters", None)
    if not params:
        params = {}
    elif not isinstance(params, dict):
        return False          # an ask in a shape nothing can account for
    used = next((k for k in planned_keys
                 if isinstance(params.get(k), str) and params[k].strip()), None)
    planned = params[used] if used else getattr(step, "target", None)
    if not _same_path(reported, planned):
        return False
    return all(_echoed(k, v, data) for k, v in params.items() if k != used and _has_value(v))


def _reported_path_seen(step: IntentStep, result: ActionResult) -> Optional[str]:
    """What the disk shows for a path the tool itself reported (1a-f4), as a
    check reason, or None when that confirms nothing. The same keys, order and
    reasons as the file branch of check_step: a delete (method recycle_bin) is
    confirmed when its path is gone, a move or download when its destination
    exists, any other tool when its path, else its new_cwd, exists - and, as
    the file branch does not require, only when that path is the step's own
    planned path and the tool accounts for the rest of what the step asked
    (_matches_the_plan; a destination is compared with the plan's
    destination, else its path). Only evidence: a path that contradicts the
    tool or the plan does not fail the step here."""
    data = result.data if isinstance(result.data, dict) else {}
    if data.get("method") == "recycle_bin":
        gone = data.get("path")
        if (isinstance(gone, str) and gone and not os.path.exists(gone)
                and _matches_the_plan(step, data, gone, ("path",))):
            return f"'{gone}' no longer exists"
        return None
    if data.get("destination"):
        dest = data["destination"]
        if (isinstance(dest, str) and os.path.exists(dest)
                and _matches_the_plan(step, data, dest, ("destination", "path"))):
            return f"'{dest}' exists"
        return None
    reported = data.get("path") or data.get("new_cwd")
    if (isinstance(reported, str) and reported and os.path.exists(reported)
            and _matches_the_plan(step, data, reported, ("path",))):
        return f"'{os.path.abspath(reported)}' exists"
    return None


def check_step(step: IntentStep, result: ActionResult, context: ExecutionContext,
               action: Optional[str] = None) -> Tuple[bool, str, bool]:
    """
    Step 1: If result.success is False, return (False, result.error).
    Step 2: A create tool (by `action`, whatever the step's domain) must have
            made the type the step asked for (1a.8).
    Step 3: Check domain-specific verification signals.
    Step 4: If no domain-specific check applies (any domain but 'file',
            whose branch checks the reported path itself), a path the tool
            itself reported confirms the step when it is the step's own
            planned path and the tool accounts for the rest of what the step
            asked (1a-f4, _reported_path_seen); otherwise return
            (True, "Success")

    Returns (ok, reason, checked). `checked` is True only when a real
    inspection ran (1a.6): a pass with checked=False means "nothing
    contradicted it", not "confirmed". A pass that was checked says what was
    seen instead of "Success". Step 4 never fails a step: ok/fail still
    depends on the domain branches only.

    `action` is the tool that ran; callers that don't pass it get the checks
    as before.
    """
    if not result.success:
        return (False, result.error or "Unknown error", False)
        
    if isinstance(action, str) and (action in CREATE_TOOL_TYPES or action == LEGACY_CREATE_TOOL):
        return _check_created(step, action, result)

    domain = step.domain
    
    if domain == "app":
        # check if current_window is not None
        if not context.current_window:
            return (False, "No active window found after app operation", True)
        # A passing app step falls through to step 4: the current window may
        # be left over from an earlier step, so it is no evidence; only a path
        # the tool reported for the step's own planned path could confirm it.
            
    elif domain == "window":
        if step.target:
            fg = context.get_variable('current_window_title', '')
            if step.target.lower() not in fg.lower():
                return (False, f"Foreground window '{fg}' does not match target '{step.target}'", True)
            return (True, f"Foreground window '{fg}' matches '{step.target}'", True)
                
    elif domain == "web":
      url = context.get_variable("current_url", "")
      if step.target and url:
          # Normalize both: strip protocol, www., trailing slash
          def _norm(u):
              u = u.lower().split("?")[0].split("#")[0]
              for prefix in ("https://www.", "http://www.", "https://", "http://"):
                  if u.startswith(prefix):
                      u = u[len(prefix):]
              return u.rstrip("/")

          if _norm(step.target) not in _norm(url) and _norm(url) not in _norm(step.target):
              return (False, f"Target '{step.target}' not found in current URL '{url}'", True)
          return (True, f"URL '{url}' matches '{step.target}'", True)
        
    elif domain == "file":
      import os
      data = result.data if isinstance(result.data, dict) else {}
      if data.get("method") == "recycle_bin":
          # delete_path: success means the path is GONE. (The old check required
          # it to exist, so every successful delete was reported as a failure.)
          gone = data.get("path")
          if gone and os.path.exists(gone):
              return (False, f"'{gone}' still exists after deleting it", True)
          if gone:
              return (True, f"'{gone}' no longer exists", True)
          return (True, "Success", False)
      if data.get("destination"):
          # rename_or_move / download_file: the result lives at the destination.
          if not os.path.exists(data["destination"]):
              return (False, f"Expected '{data['destination']}' to exist", True)
          return (True, f"'{data['destination']}' exists", True)
      # Use the actual path from the tool result, not the step parameters
      path = data.get("path") \
             or step.parameters.get("path") \
             or step.target
      if path:
          resolved = os.path.abspath(path)
          if not os.path.exists(resolved):
              return (False, f"Expected path '{resolved}' does not exist", True)
      # ok/fail is decided above, as before. Only a path the tool itself
      # reported is evidence: the planned path may have existed before a
      # tool that touches no path (hotkey, type_text, click) ran in a file
      # step. change_directory reports only new_cwd.
      reported = data.get("path") or data.get("new_cwd")
      if reported and os.path.exists(reported):
          return (True, f"'{os.path.abspath(reported)}' exists", True)
      if path:
          return (True, f"Planned path '{resolved}' exists; the tool reported no path", False)
        
    # 1a-f4 (F4/F10): what ran decides the evidence, not the step's domain
    # label. change_directory's new_cwd counted in a 'file' step and not in a
    # 'system' one, so the same command was stored verified or not at random.
    # Only for the step's own planned path, and only when the tool accounts
    # for everything else the step asked (F12: a change_directory that ran
    # for "run git status in <folder>" confirms nothing).
    seen = _reported_path_seen(step, result)
    if seen:
        return (True, seen, True)
    return (True, "Success", False)


def verify_step(step: IntentStep, result: ActionResult, context: ExecutionContext,
                action: Optional[str] = None) -> tuple[bool, str]:
    """check_step without the `checked` flag: (ok, reason)."""
    ok, reason, _ = check_step(step, result, context, action=action)
    return (ok, reason)


def step_evidence(result: ActionResult, checked: bool, check_reason: str) -> Dict[str, Any]:
    """What confirms a step that passed (1a.6): {"level", "confidence", "reason", "source"}.

    - The tool verifier's verdict in result.data["verification"] (Phase 0.5)
      wins when present, because it is more specific: launch_app's "process
      running, no window" (0.6) beats the app branch's "some window is current".
    - "verified" needs verified=True at confidence >= STRONG_CONFIDENCE.
      Anything else from the tool is "weak": a weak negative, a positive below
      the bar (find_element_verify can return one), or a verifier that raised
      (verified None). A weak verdict also keeps "leaned": the tool's own
      verified flag (True/False), None when the verifier raised.
    - Without a tool verdict (no verify_fn, or MEI_TOOL_VERIFY=0), a real step
      check counts as "verified"; it is yes/no, so its confidence is None.
    - Otherwise "none": nothing was checked.
    """
    data = result.data if isinstance(result.data, dict) else {}
    v = data.get("verification")
    if isinstance(v, dict):
        try:
            conf = float(v.get("confidence") or 0.0)
        except (TypeError, ValueError):
            conf = 0.0
        reason = str(v.get("reason") or "")
        if v.get("verified") is True and conf >= STRONG_CONFIDENCE:
            return {"level": "verified", "confidence": conf, "reason": reason, "source": "tool"}
        leaned = v.get("verified")
        return {"level": "weak", "confidence": conf,
                "reason": reason or "the tool's own check was inconclusive", "source": "tool",
                "leaned": leaned if isinstance(leaned, bool) else None}
    if checked:
        return {"level": "verified", "confidence": None, "reason": check_reason, "source": "step_check"}
    return {"level": "none", "confidence": None, "reason": "", "source": None}


def observation_verdict(evidence: Optional[Dict[str, Any]]) -> Optional[VerifyResult]:
    """What the planner's next prompt is told about a finished step (1a.7):
    "verified" -> Verified: yes, "weak" -> Verified: unverified plus which way
    the tool leaned (leaned=True/False; None if its verifier raised), with the
    verifier's own confidence (None for a yes/no step check) and reason.
    None when nothing was checked: no claim beats a weak one."""
    if not isinstance(evidence, dict) or evidence.get("level") not in ("verified", "weak"):
        return None
    weak = evidence["level"] == "weak"
    leaned = evidence.get("leaned") if weak else None
    return VerifyResult(verified=not weak,
                        confidence=evidence.get("confidence"),
                        reason=evidence.get("reason") or None,
                        leaned=leaned if isinstance(leaned, bool) else None)
