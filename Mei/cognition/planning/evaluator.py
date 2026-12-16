import os
from typing import List, Dict, Any, Optional

from ...core.task import IntentStep
from ...core.config import ActionResult
from ...action.context import ExecutionContext
from ..fs_request import requested_fs_type, CREATE_TOOL_TYPES, LEGACY_CREATE_TOOL, FOLDER, FILE

# Domains verify_step() actually has a real, domain-specific check for.
# "utility"/"input"/"unknown" steps (e.g. wait, hotkey) fall through to the
# trivial "nothing to check, assume ok" case below and are not, by themselves,
# evidence that the user's goal was achieved.
_VERIFIABLE_DOMAINS = {"app", "window", "web", "file"}


def sequence_has_verified_evidence(step_results: List[Dict[str, Any]]) -> bool:
    """
    Goal-level signal: True only if at least one step in the sequence went
    through a real domain-specific check, not just "no error occurred".
    A sequence made entirely of trivial steps (e.g. just `wait`) succeeding
    is not, on its own, proof the requested outcome actually happened.
    """
    return any(sr.get("step_domain") in _VERIFIABLE_DOMAINS for sr in step_results)


def is_verifiable_domain(domain: str) -> bool:
    """Whether verify_step() has a real, domain-specific check for `domain`."""
    return domain in _VERIFIABLE_DOMAINS

def _check_created(step: IntentStep, action: str, result: ActionResult) -> tuple[bool, str]:
    """A create tool's step passes only if the path exists AND is the type the
    step asked for. "Asked" is read from the step's own text (fs_request), so a
    wrong tool pick can't pass; "made" is read from the disk, not from the tool
    name or the handler's report. When the text names no type, the tool's own
    type is expected (the legacy alias has none: existence only, as before)."""
    data = result.data if isinstance(result.data, dict) else {}
    params = getattr(step, "parameters", None)
    params = params if isinstance(params, dict) else {}
    path = data.get("path") or params.get("path") or getattr(step, "target", None)
    if not path:
        return (False, "The create tool reported no path")
    resolved = os.path.abspath(path)
    if not os.path.exists(resolved):
        return (False, f"Expected path '{resolved}' does not exist")
    actual = FOLDER if os.path.isdir(resolved) else FILE
    expected = requested_fs_type(step) or CREATE_TOOL_TYPES.get(action)
    if expected and actual != expected:
        return (False, f"The step asks for a {expected}, but '{resolved}' is a {actual}.")
    return (True, "Success")


def verify_step(step: IntentStep, result: ActionResult, context: ExecutionContext,
                action: Optional[str] = None) -> tuple[bool, str]:
    """
    Step 1: If result.success is False, return (False, result.error).
    Step 2: A create tool (by `action`, whatever the step's domain) must have
            made the type the step asked for (1a.8).
    Step 3: Check domain-specific verification signals.
    Step 4: If no domain-specific check applies, return (True, "Success")

    `action` is the tool that ran; callers that don't pass it get the checks
    as before.
    """
    if not result.success:
        return (False, result.error or "Unknown error")
        
    if isinstance(action, str) and (action in CREATE_TOOL_TYPES or action == LEGACY_CREATE_TOOL):
        return _check_created(step, action, result)

    domain = step.domain
    
    if domain == "app":
        # check if current_window is not None
        if not context.current_window:
            return (False, "No active window found after app operation")
            
    elif domain == "window":
        if step.target:
            fg = context.get_variable('current_window_title', '')
            if step.target.lower() not in fg.lower():
                return (False, f"Foreground window '{fg}' does not match target '{step.target}'")
                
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
              return (False, f"Target '{step.target}' not found in current URL '{url}'")
        
    elif domain == "file":
      import os
      data = result.data if isinstance(result.data, dict) else {}
      if data.get("method") == "recycle_bin":
          # delete_path: success means the path is GONE. (The old check required
          # it to exist, so every successful delete was reported as a failure.)
          gone = data.get("path")
          if gone and os.path.exists(gone):
              return (False, f"'{gone}' still exists after deleting it")
          return (True, "Success")
      if data.get("destination"):
          # rename_or_move / download_file: the result lives at the destination.
          if not os.path.exists(data["destination"]):
              return (False, f"Expected '{data['destination']}' to exist")
          return (True, "Success")
      # Use the actual path from the tool result, not the step parameters
      path = data.get("path") \
             or step.parameters.get("path") \
             or step.target
      if path:
          resolved = os.path.abspath(path)
          if not os.path.exists(resolved):
              return (False, f"Expected path '{resolved}' does not exist")
        
    return (True, "Success")
