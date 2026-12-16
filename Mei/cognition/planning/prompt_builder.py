import json
from typing import Any
import numpy as np

from ...core.task import IntentStep
from ...action.context import ExecutionContext
from ..llm.tool_schema import NO_TOOL_ACTION, grammar_mode
from ..tool_ranking import rank_tools, score_tools, resolve_anchor
from ..fs_request import requested_fs_type, requested_fs_type_in_text, CREATE_TOOL_FOR_TYPE, FOLDER
from ...security.tool_policy import disabled_tools, is_tool_enabled

# ─────────────────────────────────────────────────────────────────────────────
# TOOL_REGISTRY  — one-line descriptions, used for embedding & similarity search
# ─────────────────────────────────────────────────────────────────────────────
TOOL_REGISTRY = {
    "launch_app":               "Launch or focus an application by name",
    "terminate_app":            "Terminate a running application by name or PID",
    "find_window":              "Find an open window by title or handle",
    "verify_window":            "Wait for a window to appear after launching an app",
    "focus_window":             "Bring a window to the foreground",
    "minimize_window":          "Minimize a window",
    "maximize_window":          "Maximize a window",
    "restore_window":           "Restore a minimized or maximized window",
    "close_window":             "Close a window",
    "find_element":             "Find and cache a UI element without clicking it",
    "type_text":                "Type text into current focus or a specific UI element",
    "hotkey":                   "Press a keyboard shortcut combination",
    "click":                    "Click a UI element by name or at screen coordinates",
    "scroll":                   "Scroll the mouse wheel up or down",
    "web_navigate":             "Navigate to a URL in the browser via Playwright CDP",
    "web_search":               "Search a website (e.g. YouTube, Google, GitHub) for a query, in the browser",
    "web_click":                "Click a web page element by text, role, CSS selector",
    "web_type":                 "Type text into a web page input field via Playwright",
    "web_get_state":            "Get current web page content, links, or inputs",
    "web_wait_for":             "Wait for a web element to become visible or hidden",
    "web_scroll":               "Scroll the web page up or down via Playwright",
    "run_shell_command":        "Run a shell command and return stdout and stderr",
    "start_background_process": "Start a long-running background process, returns PID",
    "get_process_logs":         "Read recent output from a managed background process",
    "kill_process":             "Terminate a managed background process by PID",
    "list_files":               "List files and folders in a directory",
    "read_file":                "Read file contents by line range with line numbers",
    "search_files":             "Search for text or regex in LOCAL DISK files under a directory. NOT for websites — use web_search for that.",
    # 1a.8: no 'folder' in create_file's text and no 'file' in create_folder's;
    # embeddings ignore negation, so "not a folder" would pull folder steps in.
    "create_folder":            "Create a new folder or directory at a given path",
    "create_file":              "Create a new file at a given path, optionally with text content. PREFER over launching a text editor.",
    "write_to_file":            "Write or append content to a file",
    "edit_file_by_lines":       "Replace a range of lines in a file",
    "delete_path":              "Send a file or folder to Recycle Bin, confirm must be true",
    "rename_or_move":           "Rename or move a file or folder",
    "download_file":            "Download a file from a URL to a local path",
    "change_directory":         "Change the working directory for subsequent shell commands",
    "open_folder":              "Open a folder in File Explorer to show it to the user, and work inside it in later steps",
    "get_cwd":                  "Get the current working directory",
    "get_system_info":          "Get OS, CPU, memory, and disk usage info",
    "wait":                     "Pause execution, use after launching apps before interacting",
}

# ─────────────────────────────────────────────────────────────────────────────
# TOOL_DETAIL  — full param signatures, injected into the prompt mini-catalog
# ─────────────────────────────────────────────────────────────────────────────
TOOL_DETAIL = {
    "launch_app": (
        'launch_app(app_name: str)\n'
        '  Launch or focus an application.'
    ),
    "terminate_app": (
        'terminate_app(app_name: str | pid: int)\n'
        '  Kill a running application.'
    ),
    "find_window": (
        'find_window(title: str | hwnd: int)\n'
        '  Find an open window by title or handle.'
    ),
    "verify_window": (
        'verify_window(title: str, timeout?: float)\n'
        '  Wait for a window to appear (use after launching apps).'
    ),
    "focus_window": (
        'focus_window(query: str, hwnd?: int)\n'
        '  Bring a window to the foreground.'
    ),
    "minimize_window": (
        'minimize_window(query: str, hwnd?: int)\n'
        '  Minimize a window.'
    ),
    "maximize_window": (
        'maximize_window(query: str, hwnd?: int)\n'
        '  Maximize a window.'
    ),
    "restore_window": (
        'restore_window(query: str, hwnd?: int)\n'
        '  Restore a minimized/maximized window.'
    ),
    "close_window": (
        'close_window(query: str, hwnd?: int)\n'
        '  Close a window.'
    ),
    "find_element": (
        'find_element(query: str, element_type?: str, timeout?: float, cache_as?: str)\n'
        '  Find and cache a UI element without clicking it.'
    ),
    "type_text": (
        'type_text(text: str, element_query?: str, clear_first?: bool, interval?: float)\n'
        '  Type text into current focus or a specific UI element.'
    ),
    "hotkey": (
        'hotkey(keys: list[str], presses?: int, hold_time?: float)\n'
        '  Press a keyboard shortcut. Example: ["ctrl", "c"]'
    ),
    "click": (
        'click(query: str | x: int + y: int, click_type?: "left"|"right"|"double")\n'
        '  Click a UI element by name or at screen coordinates.'
    ),
    "scroll": (
        'scroll(direction: "up"|"down", amount?: int, x?: int, y?: int)\n'
        '  Scroll the mouse wheel.'
    ),
    "web_navigate": (
        'web_navigate(url: str, new_tab?: bool)\n'
        '  Navigate to a URL in the browser via Playwright. Requires CDP on port 9222.'
    ),
    "web_search": (
        'web_search(query: str, site?: str, new_tab?: bool)\n'
        '  Search a website for a query in the browser (default site: google). '
        'Known sites: youtube, google, bing, duckduckgo, amazon, wikipedia, github. '
        'Use this instead of search_files for anything web-related.'
    ),
    "web_click": (
        'web_click(selector: str, selector_type?: "text"|"role"|"placeholder"|"label"|"css"|"xpath"|"testid")\n'
        '  Click a web page element.'
    ),
    "web_type": (
        'web_type(selector: str, text: str, selector_type?: str, clear_first?: bool, submit?: bool)\n'
        '  Type into a web page input field.'
    ),
    "web_get_state": (
        'web_get_state(extract_type?: "text"|"html"|"links"|"inputs"|"structured")\n'
        '  Get current page content, links, or inputs.'
    ),
    "web_wait_for": (
        'web_wait_for(selector: str, selector_type?: str, state?: "visible"|"hidden"|"attached"|"detached", timeout_ms?: int)\n'
        '  Wait for a web element to reach a state.'
    ),
    "web_scroll": (
        'web_scroll(direction: "up"|"down", amount?: int)\n'
        '  Scroll the web page.'
    ),
    "run_shell_command": (
        'run_shell_command(command: str, timeout?: int)\n'
        '  Run a shell command, returns stdout/stderr.'
    ),
    "start_background_process": (
        'start_background_process(command: str)\n'
        '  Start a long-running process in the background. Returns PID.'
    ),
    "get_process_logs": (
        'get_process_logs(pid: int, lines?: int)\n'
        '  Read recent output from a background process.'
    ),
    "kill_process": (
        'kill_process(pid: int)\n'
        '  Terminate a managed background process.'
    ),
    "list_files": (
        'list_files(path: str, recursive?: bool, show_hidden?: bool)\n'
        '  List files and folders in a directory.'
    ),
    "read_file": (
        'read_file(path: str, start_line?: int, max_lines?: int, tail?: bool)\n'
        '  Read file contents with line numbers.'
    ),
    "search_files": (
        'search_files(directory: str, pattern: str, file_glob?: str, is_regex?: bool)\n'
        '  Search for text or regex in LOCAL DISK files under a directory. NOT for websites — use web_search instead.'
    ),
    "create_folder": (
        'create_folder(path: str)\n'
        '  Create a new folder (directory). Use the full absolute path of the new folder. '
        'For a file, use create_file instead.'
    ),
    "create_file": (
        'create_file(path: str, content?: str)\n'
        '  Create a new file, optionally with text content. PREFER over launching a text editor. '
        'Use the full absolute path of the new file. For a folder, use create_folder instead.'
    ),
    "write_to_file": (
        'write_to_file(path: str, content: str, mode?: "write"|"append"|"overwrite")\n'
        '  Write or append content to a file.'
    ),
    "edit_file_by_lines": (
        'edit_file_by_lines(path: str, start_line: int, end_line: int, new_content: str)\n'
        '  Replace a range of lines in a file. Use read_file first to see line numbers.'
    ),
    "delete_path": (
        'delete_path(path: str, confirm: bool)\n'
        '  Send a file or folder to Recycle Bin. confirm must be true.'
    ),
    "rename_or_move": (
        'rename_or_move(source: str, destination: str)\n'
        '  Rename or move a file or folder.'
    ),
    "download_file": (
        'download_file(url: str, destination: str)\n'
        '  Download a file from a URL to a local path.'
    ),
    "change_directory": (
        'change_directory(path: str)\n'
        '  Change the working directory for subsequent shell commands.'
    ),
    "open_folder": (
        'open_folder(path: str)\n'
        '  Open a folder in File Explorer so the user sees it; later steps then work inside it.'
    ),
    "get_cwd": (
        'get_cwd()\n'
        '  Get the current working directory.'
    ),
    "get_system_info": (
        'get_system_info()\n'
        '  Get OS, CPU, memory, and disk usage info.'
    ),
    "wait": (
        'wait(seconds: float, reason?: str)\n'
        '  Pause execution for seconds (more than 0, at most 30). Use after launching apps before interacting.'
    ),
}

# ─────────────────────────────────────────────────────────────────────────────
# TOOL_EXAMPLES  — example step phrasings, embedded alongside the description
# ─────────────────────────────────────────────────────────────────────────────
# Retrieval scores a tool by its best match over its description and these
# examples (see Mei/cognition/tool_ranking.py). Added only where a tool was
# observed missing from the menu; every other tool is scored as before.
# Keep these different from the phrasings in harness/probe_retrieval.py's
# held-out set, or the probe stops measuring generalisation.
TOOL_EXAMPLES = {
    # 2026-11-09: "Navigate to User Desktop" never retrieved change_directory,
    # so the planner abstained or misused create_file_or_folder.
    "change_directory": [
        "Navigate to the Desktop",
        "Go to the Documents directory",
        "Change into the project folder",
        "cd into C:/Projects/Mei",
        "Move into the folder where the next files go",
        "Set the working directory to Downloads",
    ],
    # The user's decision: "open the X folder" shows it AND works there.
    "open_folder": [
        "Open the Downloads folder",
        "Show me the Documents folder",
        "Open my Desktop folder in File Explorer",
        "Open the folder C:/Projects so I can see it",
        "Open the Pictures directory",
    ],
}

# ─────────────────────────────────────────────────────────────────────────────
# DOMAIN_ANCHOR  — guaranteed tool per domain regardless of similarity score
# ─────────────────────────────────────────────────────────────────────────────
# A tuple is a group: one member is forced first (see tool_ranking.resolve_anchor).
DOMAIN_ANCHOR = {
    "app":     "launch_app",
    "window":  "focus_window",
    "web":     "web_navigate",
    "input":   "type_text",
    "file":    ("create_folder", "create_file"),
    "system":  "run_shell_command",
    "utility": "wait",
}


def _domain_anchor(domain: str):
    """The domain's anchor (a name or a group) without the tools policy has
    switched off, or None if nothing is left. system's run_shell_command is
    off by default since 1a.2 (Mei/security/tool_policy.py)."""
    anchor = DOMAIN_ANCHOR.get(domain)
    if isinstance(anchor, (tuple, list)):
        return tuple(t for t in anchor if is_tool_enabled(t)) or None
    return anchor if anchor and is_tool_enabled(anchor) else None


# ─────────────────────────────────────────────────────────────────────────────
# Tool embedding cache  — populated once on first call to _embed_tools()
# ─────────────────────────────────────────────────────────────────────────────
_tool_embeddings: dict = {}
_example_embeddings: dict = {}


def _embed_tools() -> None:
    """Lazy init — embeds all tool descriptions and examples once and caches them."""
    global _tool_embeddings, _example_embeddings
    if _tool_embeddings:
        return
    try:
        from ...memory.graph.embedder import embed
        print("[PromptBuilder] Embedding tool descriptions...")
        for name, desc in TOOL_REGISTRY.items():
            _tool_embeddings[name] = embed(f"{name}: {desc}")
        # Examples are embedded as plain step text (no "name:" prefix), since
        # they stand in for how steps are actually worded.
        _example_embeddings = {name: [embed(ex) for ex in examples]
                               for name, examples in TOOL_EXAMPLES.items()
                               if name in TOOL_REGISTRY}
        print(f"[PromptBuilder] {len(_tool_embeddings)} tool embeddings ready "
              f"({sum(map(len, _example_embeddings.values()))} examples).")
    except Exception as e:
        print(f"[PromptBuilder] Failed to embed tools: {e}")


def retrieval_scores(step_description: str, use_examples: bool = True) -> dict:
    """Similarity of a step to every tool (for diagnostics such as
    harness/probe_retrieval.py). use_examples=False reproduces the
    description-only scoring used before TOOL_EXAMPLES existed."""
    _embed_tools()
    from ...memory.graph.embedder import embed
    return score_tools(embed(step_description), _tool_embeddings,
                       _example_embeddings if use_examples else None)


def _retrieve_tools(step_description: str, domain: str, top_k: int = 5,
                    use_examples: bool = True) -> list:
    """
    Embed step_description and return the top_k most relevant tool names,
    scoring each tool by its best match over its description and its
    TOOL_EXAMPLES, with the domain anchor always at position 0. For the file
    domain's create_folder / create_file group, the one the step's own words
    ask for goes first (Mei/cognition/fs_request.py), else the better-scoring one.
    Tools switched off by policy (1a.2) are never returned, not even as anchor.
    """
    group = _domain_anchor(domain)
    preferred = CREATE_TOOL_FOR_TYPE.get(requested_fs_type_in_text(step_description))

    def _fallback() -> list:
        # Embedding failed: the anchor, plus the rest of its group if it is one.
        first = resolve_anchor(group, preferred) or "wait"
        rest = [t for t in group if t != first] if isinstance(group, (tuple, list)) else []
        return [first] + rest

    _embed_tools()

    if not _tool_embeddings:
        return _fallback()

    try:
        scores = retrieval_scores(step_description, use_examples=use_examples)
        return rank_tools(scores, resolve_anchor(group, preferred, scores), top_k,
                          exclude=disabled_tools())

    except Exception as e:
        print(f"[PromptBuilder] _retrieve_tools failed: {e}")
        return _fallback()


# ─────────────────────────────────────────────────────────────────────────────
# build_step_prompt  — returns (prompt_str, retrieved_tool_names)
# ─────────────────────────────────────────────────────────────────────────────

def _get_env_state(step: IntentStep, context: ExecutionContext) -> str:
      """
      Inject domain-specific environment state into the prompt.
      - system/file: cwd + directory listing + allowed write roots
      - app: running processes matching the step target
      - web/window/input/utility: no injection
      """
      import os
      from pathlib import Path
      domain = step.domain
      lines = []

      if domain in ("system", "file"):
          try:
              home = Path.home()
              desktop = home / "Desktop"
              if not desktop.exists():
                  desktop = home / "OneDrive" / "Desktop"
              lines.append(f"USER HOME: {home}")
              lines.append(f"USER DESKTOP: {desktop}")
              lines.append(f"USER DOWNLOADS: {home / 'Downloads'}")
              
              # Use agent's virtual cwd, not the process cwd
              cwd = context.get_variable("cwd") or os.getcwd()
              try:
                  entries = [
                      e for e in os.listdir(cwd)
                      if not e.startswith('.')
                  ][:15]
                  lines.append(f"CWD: {cwd}")
                  lines.append(f"FILES: {', '.join(entries) if entries else '(empty)'}")
              except PermissionError:
                  lines.append(f"CWD: {cwd} (cannot list files)")
              except FileNotFoundError:
                  lines.append(f"CWD: {cwd} (directory not found)")
          except Exception as e:
              print(f"[EnvState] cwd inspection failed: {e}")

          # Inject allowed write roots from guardrails
          try:
              from ...security.guardrails_manager import get_guardrails
              roots = [str(r) for r in get_guardrails().rules.allowed_write_roots]
              if roots:
                  lines.append(f"ALLOWED WRITE ROOTS (you must write INSIDE these, not to the root itself):")
                  for root in roots:
                      lines.append(f"  - {root}\\<your_filename>")
                  
                  # The description alone can lose the location ("Create a new
                  # folder named X" drops "on the Desktop"), and the fallback
                  # example below then steers the model into roots[0].
                  step_text = " ".join([
                      step.description or "",
                      step.target or "",
                      json.dumps(step.parameters or {}, default=str),
                  ]).lower()
                  # A file-shaped example in a folder prompt nudged the model
                  # towards a file (1a.8).
                  example = "new_folder" if requested_fs_type(step) == FOLDER else "modulo.py"
                  if "desktop" in step_text:
                      lines.append(f"EXAMPLE: {desktop}\\{example}")
                  else:
                      lines.append(f"EXAMPLE: {roots[0]}\\{example}")
                  lines.append("RULE: Always combine a root with the target filename. Never use a root path alone as 'path'.")
          except Exception as e:
              print(f"[EnvState] guardrails inspection failed: {e}")

      elif domain == "app":
          try:
              from ...perception.System.process import get_process_manager
              target = (step.target or "").lower().replace(".exe", "").strip()
              if target:
                  matches = get_process_manager().find_all_processes(target)
                  if matches:
                      proc_list = ", ".join(
                          f"{p.name} (PID {p.pid})" for p in matches[:5]
                      )
                      lines.append(f"RUNNING: {proc_list}")
                  else:
                      lines.append(f"RUNNING: no processes matching '{target}' found")
          except Exception as e:
              print(f"[EnvState] process inspection failed: {e}")

      if not lines:
          return ""
      return "\nENVIRONMENT:\n" + "\n".join(f"  {l}" for l in lines)

def _format_last_observation(last_obs: Any) -> str:
    if not last_obs:
        return ""

    if hasattr(last_obs, "to_prompt_str"):
        summary = last_obs.to_prompt_str()
        if not summary:
            return ""
        return "\nLAST OBSERVATION:\n" + "\n".join(f"  {line}" for line in summary.splitlines())

    if isinstance(last_obs, str):
        return f"\nLAST OBSERVATION:\n  {last_obs}"

    if isinstance(last_obs, dict):
        lines = []
        field_labels = (
            ("foreground_window", "Current window"),
            ("foreground_process", "Current process"),
            ("focused_element", "Focused element"),
            ("target_running", "Target app running"),
        )
        for key, label in field_labels:
            if key in last_obs and last_obs[key] is not None:
                lines.append(f"{label}: {last_obs[key]}")
        if not lines:
            return ""
        return "\nLAST OBSERVATION:\n" + "\n".join(f"  {line}" for line in lines)

    return f"\nLAST OBSERVATION:\n  {last_obs}"

def build_step_prompt(step: IntentStep, context: ExecutionContext) -> tuple:
    """
    Assembles the single-step prompt for the planner LLM.

    Returns:
        (prompt: str, tool_names: list[str])
        tool_names is passed to chat_tool_call for constrained decoding.
    """
    try:
        from ...memory.graph.preference import get_preferences_for_prompt
        pref_str = get_preferences_for_prompt()
    except Exception:
        pref_str = ""

    # ── Retrieve relevant tools ──────────────────────────────────────────────
    retrieved_names = _retrieve_tools(step.description, step.domain, top_k=5)

    # ── Build mini-catalog from retrieved tools only ─────────────────────────
    mini_catalog = "\n".join(
        f"  {TOOL_DETAIL[name]}"
        for name in retrieved_names
        if name in TOOL_DETAIL
    )

    # The no_tool option only exists in per_tool grammar mode; in name_only the
    # prompt stays exactly as before so the two modes can be compared fairly.
    no_tool_rule = ""
    if grammar_mode() == "per_tool":
        mini_catalog += (
            f"\n  {NO_TOOL_ACTION}(reason: str)\n"
            f"  Use ONLY if none of the actions above can perform this step. Give the reason."
        )
        no_tool_rule = (
            f"\n3. If none of the AVAILABLE ACTIONS fits this step, respond with action "
            f'"{NO_TOOL_ACTION}" and a short reason. Never pick an unrelated tool just to answer.'
        )

    obs_block = _format_last_observation(context.get_variable("last_observation"))
        
    # ── Completed steps context ──────────────────────────────────────────────
    completed = context.get_variable("completed_steps", [])
    steps_so_far = ""
    if completed:
        steps_so_far = "\nCOMPLETED STEPS SO FAR:\n" + "\n".join(
            f"  ✓ {s}" for s in completed
        )

    # ── Step target / parameters from intent decomposition ──────────────────
    # The intent model often resolves the concrete value (e.g. the full path)
    # here; without it the planner regenerates it from the description alone.
    step_hints = ""
    if step.target:
        step_hints += f"\nSTEP TARGET: {step.target}"
    if step.parameters:
        step_hints += (
            f"\nSTEP PARAMETERS (from the task breakdown; use these values unless "
            f"they are clearly wrong): {json.dumps(step.parameters, default=str)}"
        )

    cdp_active = context.get_variable("browser_cdp_active", False)
    env_state = _get_env_state(step, context)

    # ── Healing context (injected when recovering from a prior failure) ──────
    heal_ctx = context.get_variable("heal_context")
    heal_block = ""
    if heal_ctx:
        heal_block = f"""
HEALING CONTEXT:
  Original command: {heal_ctx.get('original_command', '')}
  Steps completed before failure:
{heal_ctx.get('succeeded', '  (none)')}
  Failed step: {heal_ctx.get('failed_tool', '')}({heal_ctx.get('failed_params', '')})
  Failure reason: {heal_ctx.get('failure_reason', '')}
  You are now fixing and completing the remaining steps.
"""

    prompt = f"""USER GOAL: {step.description}
EXPECTED OUTCOME: {step.expected_output}{step_hints}
DOMAIN: {step.domain}
ACTIVE WINDOW: {context.get_variable('current_window_title', 'Desktop')}
CURRENT URL: {context.get_variable('current_url', '')}
{obs_block + chr(10) if obs_block else ""}BROWSER CDP ACTIVE: {cdp_active}{env_state}
CWD: {context.get_variable('cwd', '')}
PREFERENCES: {pref_str or 'None'}
LAST ERROR (IF RETRY): {context.get_variable('last_step_error', 'None')}{steps_so_far}{heal_block}
AVAILABLE ACTIONS:
{mini_catalog}

CRITICAL RULES:
1. If BROWSER CDP ACTIVE is True, use web_* tools for browser interactions, not type_text/click.
2. To create a folder or directory, use create_folder. To create a file, use create_file. Use a full absolute path. Do NOT open a text editor.{no_tool_rule}

Select the EXACT single tool call to achieve this step only.
Respond with JSON ONLY: {{"action": "...", "parameters": {{...}}}}
"""

    return prompt, retrieved_names
