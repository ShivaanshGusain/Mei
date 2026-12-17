import time
from typing import Dict, Any, Optional, List, Type, Tuple, Callable
from datetime import datetime

from ..core.config import ActionResult, VerifyResult, get_config
from ..core.events import EventType, Event, emit, subscribe, get_event_bus
from ..cognition.observation import get_observation_builder
from ..core.state import AgentState, get_state_machine

from .context import ExecutionContext
from .toolspec import ToolSpec
 
from .debug.logger import get_execution_logger

# from .handlers.window import get_window_handlers
# from .handlers.app import get_app_handlers
# from .handlers.input import get_input_handlers
# from .handlers.navigation import get_navigation_handlers
# from .handlers.utility import get_util_handers

from .handlers import register_all_tools #[TODO]
from ..security.tool_policy import tool_disabled_message, disabled_tools
from ..security.permission import USER_DECISION_CODES, gate_call, strip_model_consent
from ..core.run_logger import print_logged


DEFAULT_STEP_DELAY = 0.1
MAX_PLAN_DURATION = 300.0

LOG_VERIFICATION_FAILURES = True
VERIFY_STEPS = True

class PlanExecutor:
    def __init__(self, auto_subscribe: bool = True):
        # self._handlers: Dict[str, ActionHandler] = {} 
        # self._register_all_handlers()

        #[UPDATE] Keeping the above line of code as comments

        self._tools: Dict[str, ToolSpec] = {}
        self._is_executing = False
        self._current_context: Optional[ExecutionContext] = None
        self._task_queue = __import__('queue').Queue()

        self._logger = get_execution_logger()
        self._state_machine = get_state_machine()
        self._config = get_config()
        
        # Avoid circular import by doing this inside the method or initializing lazily
        from .handlers import register_all_tools
        register_all_tools(self)
        
        from ..cognition.planning.prompt_builder import TOOL_REGISTRY
        missing = set(TOOL_REGISTRY) - set(self._tools)
        if missing:
            print(f"[WARNING] Tools in catalog but not registered: {missing}")
            for ghost in missing:
                TOOL_REGISTRY.pop(ghost, None)

        # Phase 1a.2: registered, but off (not on menus, refused below).
        off = sorted(disabled_tools() & set(self._tools))
        if off:
            print(f"[Executor] Off unless MEI_ENABLE_SHELL=1: {', '.join(off)}")

        if auto_subscribe:
            self.start()
    """
    def _register_all_handlers(self)->None:
        all_handlers = []
        try:
            all_handlers.extend(get_window_handlers())
        except Exception as e:
            print(f"Failed to load window handlers: {e}")
        
        try:
            all_handlers.extend(get_app_handlers())
        except Exception as e:
            print(f"Failed to load app handlers: {e}")
        
        try:
            all_handlers.extend(get_input_handlers())
        except Exception as e:
            print(f"Failed to load input handlers: {e}")

        try:
            all_handlers.extend(get_navigation_handlers())
        except Exception as e:
            print(f"Failed to load navigation handlers: {e}")
        
        try:
            all_handlers.extend(get_util_handers())
        except Exception as e:
            print(f"Failed to load utility handlers: {e}")

        for handler in all_handlers:
            action_name = handler.action_name
            if action_name in self._handlers:
                print(f"Duplicate handler for '{action_name}'")
            self._handlers[action_name] = handler
        
        print(f"Registered {len(self._handlers)} handlers")
        for name in sorted(self._handlers.keys()):
            print(f" - {name}")

    def register_handler(self, handler: ActionHandler)->None:
        
        action_name = handler.action_name
        self._handlers[action_name] = handler
        print(f"Registered handler: {action_name}")
    """
    
    def register(self, name: str, impl: Callable, domain: str, *,
                 schema: Dict[str,Any] = None,
                 validate_fn: Callable = None,
                 verify_fn: Callable = None,
                 requires_screen: bool = False,
                 requires_browser: bool = False,
                 requires_window: bool = False,
                 requires_ui_tree: bool = False,
                 cost: int = 1,
                 supports_verification: bool = True,
                 description: str = "") -> None:
        """Builds a ToolSpec from args and store it."""
        spec = ToolSpec(
            name = name,
            domain= domain,
            impl=impl,
            schema=schema or {},
            validate_fn=validate_fn,
            verify_fn=verify_fn,
            requires_screen=requires_screen,
            requires_browser=requires_browser,
            requires_window=requires_window,
            requires_ui_tree=requires_ui_tree,
            cost=cost,
            description=description,
            supports_verification=supports_verification
        )
        if name in self._tools:
            print(f"Overwriting tool '{name}'")
        self._tools[name] = spec
        print(f"Registered tool: {name} [{domain}]")

    
    """
    def get_handler(self, action_name:str)->Optional[ActionHandler]:
        return self._handlers.get(action_name)
    """
    def get_tool(self, name: str) -> Optional[ToolSpec]:
        return self._tools.get(name)
    
    """Addition"""
    def list_tools(self)->List[Dict[str,Any]]:
        """Expose tool metadata for the planner's context window."""
        return[
            {
                "name": t.name,
                "domain":t.domain,
                "description":t.description,
                "schema":t.schema,
                "cost":t.cost,
                "supports_verification":t.supports_verification,
            }
            for t in self._tools.values()
        ]
    
    def list_actions(self)->List[str]:
        # return list(self._handlers.keys())
        return list(self._tools.keys())
    
    def start(self)->None:
        print("Started executor")
    
    def stop(self)->None:
        self._is_executing = False
        print("Stopped")



    def execute_single_action(self, action:str, parameters: Dict[str, Any], context: Optional[ExecutionContext] = None)->ActionResult:
        # handler = self.get_handler(action)
        # if not handler:
        
        tool = self.get_tool(action)
        if not tool:
            return ActionResult(
                success= False,
                error = f"No handler for action: {action}"
            )

        # Phase 1a.2: a tool switched off by policy is refused here, before any
        # path rewriting or validation. The planner's menu already omits it, but
        # Tier-1 memory replays (pipeline.py) call this with stored tool names.
        disabled = tool_disabled_message(action)
        if disabled:
            return ActionResult(success=False, error=disabled,
                                error_code="tool_disabled", method_used="policy")

        # Phase 1a.5: a "confirm" written by the model is never consent. Drop it
        # in place, so it is not validated, run with, or stored for replay
        # (the planner stores this same dict).
        strip_model_consent(action, parameters)
        
        PATH_KEYS = ("path", "target_path", "destination", "source", "directory")
        for key in PATH_KEYS:
            if key in parameters and isinstance(parameters[key], str):
                from pathlib import Path
                raw = parameters[key]
                p = Path(raw)
                if not p.is_absolute():
                    parts = p.parts
                    if parts and parts[0].lower() in {"desktop", "documents", "downloads", "pictures", "music", "videos"}:
                        home = Path.home()
                        candidate = home / Path(*parts)
                        onedrive = home / "OneDrive" / Path(*parts)
                        if onedrive.parent.exists() and onedrive.exists():
                            p = onedrive
                        else:
                            p = candidate
                    elif context is not None and context.get_variable("cwd"):
                        # change_directory only sets this virtual cwd (it never
                        # os.chdir()s); without it a relative path would land in
                        # the process cwd, i.e. Mei's own folder.
                        p = Path(context.get_variable("cwd")) / p
                parameters[key] = str(p.expanduser().resolve())

        # is_valid, error = handler.validate(parameters)
        if tool.validate_fn:
            is_valid, error = tool.validate_fn(parameters)
        else:
            is_valid, error = True, None

        if not is_valid:
            return ActionResult(
                success=False,
                error = f"Validation failed: {error}"
            )
        
        # If no external context was provided, create a minimal one
        if context is None:
            context = ExecutionContext.empty()

        # Phase 1a.5: a destructive call runs only after the user allowed this
        # exact call. Asked after path resolution and validation, so the user
        # sees the real target and is never asked about an invalid call. With
        # no confirmer (headless, harness) it is refused and never runs.
        refusal = gate_call(action, parameters, cwd=context.get_variable("cwd"),
                            notify=_emit_permission_event)
        if refusal is not None:
            if refusal.error_code not in USER_DECISION_CODES:
                # Refused without asking (protected_process). Asked calls are
                # logged with their decision by _emit_permission_event.
                try:
                    print_logged(f"[PermissionGate] {action}: {refusal.error_code}")
                except Exception:
                    pass
            return ActionResult(success=False, error=refusal.error, error_code=refusal.error_code,
                                data=refusal.data, method_used="permission_gate")

        try:
            # return handler.execute(parameters,context)
            result = tool.impl(parameters,context)
        except Exception as e:
            return ActionResult(
                success=False,
                error = f"Exception: {str(e)}"
            )
        # Phase 0.5: the tool's own verify_fn (never called before). A confident
        # negative fails the step; a crash or weak negative is only recorded.
        from .verification import apply_tool_verification
        return apply_tool_verification(tool.verify_fn, parameters, context, result)
        
    def get_current_context(self)->Optional[ExecutionContext]:
        return self._current_context
    

    @property
    def is_executing(self)->bool:
        return self._is_executing
    
def _emit_permission_event(event_name: str, **data) -> None:
    try:
        emit(EventType[event_name], source="PermissionGate", **data)
    finally:
        if event_name == "CONFIRMATION_RECEIVED":
            # Phase 1a-f3: every decision on an asked call (approved, denied,
            # timeout, cancelled, unavailable, stale, ...) goes to the run log
            # with what it was about; the trace pane keeps no record. After the
            # event, and never raising: a console that can't print the path
            # (cp1252) must not cost the event. print_logged also writes the
            # line straight to the run log when stdout no longer tees into it
            # (the TUI exiting while this worker finishes the call).
            try:
                print_logged(permission_decision_line(data))
            except Exception:
                pass


def permission_decision_line(data: Dict[str, Any]) -> str:
    """The run-log line for one CONFIRMATION_RECEIVED:
    '[PermissionGate] <tool>: <decision> (<error_code>) | <summary> | request <id>',
    without '(<error_code>)' for an approval. The error code is the one the
    refusal lines before 1a-f3 showed, so a grep for it still finds them."""
    summary = " ".join(str(data.get("summary", "")).splitlines())
    decision, code = data.get("decision"), data.get("error_code")
    outcome = f"{decision} ({code})" if code else f"{decision}"
    return f"[PermissionGate] {data.get('action')}: {outcome} | {summary} | request {data.get('request_id')}"

_executor_instance:Optional[PlanExecutor] = None


def get_executor(auto_subscribe:bool = True)-> PlanExecutor:
    global _executor_instance
    if _executor_instance is None:
        _executor_instance = PlanExecutor(auto_subscribe=auto_subscribe)
    return _executor_instance

__all__ = [
    'PlanExecutor',
    'get_executor',
]
