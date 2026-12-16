import time
from typing import Dict, Any, Tuple, Optional

from ...core.config import ActionResult, VerifyResult, AppHandlerConfig
from ...core.task import ActionHandler

from ...perception.System.process import get_process_manager
from ...perception.System.windows import get_window_manager
from ...perception.System.applibrary import get_app_library

from ..context import ExecutionContext

import difflib
import urllib.request
import json

def _resolve_app_name(raw_name: str, process_manager) -> str:
    """
    Resolves conversational LLM app names (e.g. 'Brave Browser', 'Notepad app')
    to known registered/executable names (e.g. 'brave', 'notepad').
    """
    raw_lower = raw_name.lower().strip()
    
    # 1. Strip common LLM conversational filler words
    for suffix in [" browser", " application", " app", ".exe"]:
        raw_lower = raw_lower.replace(suffix, "").strip()

    # 2. Get list of available known app keys from process_manager / app_library
    known_apps: list[str] = []
    if hasattr(process_manager, "get_known_apps"):
        known_apps = list(process_manager.get_known_apps().keys())
    elif hasattr(process_manager, "_apps"):
        known_apps = list(process_manager._apps.keys())
    elif hasattr(process_manager, "app_library") and hasattr(process_manager.app_library, "get_all"):
        known_apps = [app.executable_name.replace(".exe", "").lower() for app in process_manager.app_library.get_all()]

    if not known_apps:
        return raw_lower  # Fallback to cleaned name if app list is inaccessible

    # TIER 1: Exact match
    for app in known_apps:
        if raw_lower == app.lower().replace(".exe", ""):
            return app

    # TIER 2: Substring containment (e.g. 'brave' in 'brave browser')
    for app in known_apps:
        clean_app = app.lower().replace(".exe", "")
        if clean_app in raw_lower or raw_lower in clean_app:
            return app

    # TIER 3: Levenshtein distance (catches typos, e.g. 'notpad' -> 'notepad')
    clean_known = {app.lower().replace(".exe", ""): app for app in known_apps}
    matches = difflib.get_close_matches(raw_lower, list(clean_known.keys()), n=1, cutoff=0.6)
    if matches:
        matched_app = clean_known[matches[0]]
        print(f"[AppHandler] Fuzzy matched '{raw_name}' -> '{matched_app}'")
        return matched_app

    return raw_lower

def _launch_app_wait_for_window(pid: int, app_name: str)-> Optional['WindowInfo']:

    window_manager = get_window_manager()
    process_manager = get_process_manager()
    start_time = time.time()
    timeout = AppHandlerConfig.DEFAULT_LAUNCH_WAIT_SECONDS
    while (time.time()-start_time)<timeout:
        window = window_manager.get_window_by_pid(pid)
        if window:
            return window
        if not process_manager.is_running_pid(pid):
            fallback = window_manager.find_window(app_name)
            if fallback:
                return fallback
        time.sleep(AppHandlerConfig.WINDOW_POLL_INTERVAL)
    return None

def launch_app_validate(params: Dict[str,Any])-> Tuple[bool,Optional[str]]:
    if 'app_name' not in params:
        return (False, "Missing required parameter: 'app_name'")
    app_name = params['app_name']
    if app_name is None or str(app_name).strip() == "":
        return (False, "Parameter 'app_name' cannot be empty")
    return (True, None)

def launch_app_execute(params: Dict[str,Any], context: ExecutionContext)-> ActionResult:
    try:
        app_name = str(params['app_name']).strip()
        process_manager = get_process_manager()

        app_name = _resolve_app_name(app_name, process_manager)
        is_browser = get_app_library().guess_category(app_name) == "browser"
        print(f"[AppHandler] app_name='{app_name}', is_browser={is_browser}")

        browser_record = None
        if is_browser:
            from .web.session import get_browser_manager, resolve_browser
            manager = get_browser_manager()

            if manager.connect(app_name):
                record = manager.active_browser
                app_name = record.exe_name.replace(".exe", "")
                print(f"[AppHandler] CDP path: connected to '{record.display_name}'")

                # Find the existing browser window and attach it to context
                window_manager = get_window_manager()
                browser_window = None
                try:
                    active_page = manager.get_active_page()
                    if active_page:
                        cdp_title = active_page.title()
                        if cdp_title:
                            browser_window = window_manager.find_window(cdp_title)
                except Exception:
                    pass

                if not browser_window:
                    browser_window = window_manager.find_window(app_name)

                if browser_window:
                    window_manager.focus_window(browser_window.hwnd)
                    context.set_current_window(browser_window)
                    print(f"[AppHandler] CDP: attached window '{browser_window.title}' (hwnd={browser_window.hwnd})")
                else:
                    print(f"[AppHandler] CDP: WARNING - no window found for '{app_name}'")

                context.set_variable("browser_cdp_active", True)
                context.set_variable("launched_app", app_name)
                return ActionResult(
                    success=True,
                    data={
                        "app_name": app_name,
                        "already_running": True,
                        "cdp_active": True,
                        "hwnd": browser_window.hwnd if browser_window else None,
                        "title": browser_window.title if browser_window else None,
                        "pid": browser_window.pid if browser_window else None
                    },
                    method_used="cdp_session"
                )

            # CDP session unavailable (browser not resolvable, or not CDP-capable,
            # or the CDP launch itself failed) — fall through to a plain process
            # launch. Prefer whichever browser the resolver did manage to identify
            # so we launch the right one rather than reinterpreting the raw name.
            browser_record, _ = resolve_browser(app_name)
            if browser_record:
                app_name = browser_record.exe_name.replace(".exe", "")
            print(f"[AppHandler] CDP path unavailable for '{app_name}' — falling back to plain process launch")

        wait_for_window = params.get('wait_for_window', True)
        focus_if_running = params.get('focus_if_running', True)
        
        process_manager = get_process_manager()
        window_manager = get_window_manager()

        app_name = _resolve_app_name(app_name, process_manager)
        print(f"[AppHandler] Resolved name: '{app_name}'")
        
        is_running = process_manager.is_running(app_name)
        print(f"[AppHandler] is_running={is_running}")
        if is_running and focus_if_running:
            window = window_manager.find_window(app_name)
            print(f"[AppHandler] find_window result: {window.title if window else None}")
            if window:
                success = window_manager.focus_window(window.hwnd)
                if success:
                    context.set_current_window(window)
                    context.set_variable('launch_app', app_name)
                    return ActionResult(
                        success=True,
                        data={
                            'app_name':app_name,
                            'already_running':True,
                            'focus_existing':True,
                            'hwnd':window.hwnd,
                            'title':window.title,
                            'pid':window.pid
                        },
                        method_used="process_manager"
                    )
        pid = process_manager.launch(app_name)
        if pid is None and browser_record is not None:
            # process_manager only knows apps listed in known_apps.csv — the
            # catalog already verified this browser's real path, so launch it
            # directly rather than failing just because it isn't in that list.
            try:
                import subprocess
                existing = {p.pid for p in process_manager.find_all_processes(app_name)}
                subprocess.Popen([browser_record.exe_path], shell=False, start_new_session=True)
                time.sleep(1)
                for proc in process_manager.find_all_processes(app_name):
                    if proc.pid not in existing:
                        pid = proc.pid
                        break
            except Exception as e:
                print(f"[AppHandler] Direct browser launch failed: {e}")
        print(f"[AppHandler] Launched pid={pid}")
        if pid is None:
            return ActionResult(
                success = False,
                error = f"Failed to launch '{app_name}'.\n App may not be installed or path not found",
                method_used="process_manager"
            )
        context.set_variable('launched_app', app_name)
        context.set_variable('launched_pid', pid)
        
        window = None
        if wait_for_window:
                window = _launch_app_wait_for_window(pid, app_name)        
        print(f"[AppHandler] Window after wait: {window.title if window else None}")
        if window:
            window_manager.focus_window(window.hwnd)
            context.set_current_window(window)

        return ActionResult(
            success = True,
            data = {
                'app_name':app_name,
                'pid':pid,
                'already_running': False,
                'window_found': window is not None,
                'hwnd': window.hwnd if window else None,
                'title': window.title if window else None
            },
            method_used="process_manager"
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return ActionResult(
            success=False,
            error=f"Exception Launching app: {str(e)}",
            method_used="process_manager"
        )

def launch_app_verify(params: Dict[str,Any], context: ExecutionContext, result: ActionResult)-> VerifyResult:
    app_name = result.data.get('app_name') if result.data else None
    pid = result.data.get('pid') if result.data else None
    if not app_name:
        app_name = params.get('app_name')
    if not app_name:
        return VerifyResult(
            verified=False,
            confidence=0.9,
            reason="No app_name to verify"
        )

    try:
        window_manager = get_window_manager()
        process_manager = get_process_manager()

        if pid:
            win_by_pid = window_manager.get_window_by_pid(pid)
            if win_by_pid:
                return VerifyResult(
                    verified=True,
                    confidence= 1.0,
                    reason= f"Confirmed window for PID {pid}"
                    )
            
        window = window_manager.find_window(app_name)
        if window:
            return VerifyResult(
                verified= True, 
                confidence=0.9,
                reason= f"Found window matching '{app_name}'"
                )

        if process_manager.is_running(app_name):
            # A process without a window isn't a verified launch (tray apps,
            # a window still opening). Recorded as unverified; not blocking.
            return VerifyResult(
                verified= False,
                confidence= 0.6,
                reason= f"Process '{app_name}' is running but no window was found"
                )

        return VerifyResult(verified= False, 
                            confidence=0.9,
                            reason= f"No process or window found for '{app_name}'"
                            )

    except Exception as e:
        return VerifyResult(
            verified=False,
            confidence= 0.5,
            reason= f"Verification error: {str(e)}"
            )        

"""
class LaunchAppHandler(ActionHandler):

    @property
    def action_name(self)->str:
        return "launch_app"
    
    @property
    def supports_verification(self)->bool:
        return True
    
    def validate(self, params:Dict[str,Any])->Tuple[bool, Optional[str]]:
        if 'app_name' not in params:
            return (False, "Missing required parameter: 'app_name'")
        
        app_name = params['app_name']
        if app_name is None or str(app_name).strip() == "":
            return (False, "Params 'app_name' cannot be empty")
        
        if 'wait_for_window' in params:
            if not isinstance(params['wait_for_window'], bool):
                pass
        return (True, None)
    
    def execute(self, params: Dict[str, Any],context:ExecutionContext)->ActionResult:
        try:
            app_name = str(params['app_name']).strip()
            wait_for_window = params.get('wait_for_window', True)
            focus_if_running = params.get('focus_if_running', True)
            
            process_manager = get_process_manager()
            window_manager = get_window_manager()

            is_running = process_manager.is_running(app_name)
            if is_running and focus_if_running:
                window = window_manager.find_window(app_name)
                if window:
                    success = window_manager.focus_window(window.hwnd)
                    if success:
                        context.set_current_window(window)
                        context.set_variable('launch_app', app_name)
                        return ActionResult(
                            success=True,
                            data={
                                'app_name':app_name,
                                'already_running':True,
                                'focus_existing':True,
                                'hwnd':window.hwnd,
                                'title':window.title,
                                'pid':window.pid
                            },
                            method_used="process_manager"
                        )
            pid = process_manager.launch(app_name)
            if pid is None:
                return ActionResult(
                    success = False,
                    error = f"Failed to launch '{app_name}'.\n App may not be installed or path not found",
                    method_used="process_manager"
                )
            context.set_variable('launched_app', app_name)
            context.set_variable('launched_pid', pid)
            
            window = None
            if wait_for_window:
                    window = self._wait_for_window(pid, app_name)        
            if window:
                window_manager.focus_window(window.hwnd)
                context.set_current_window(window)

            return ActionResult(
                success = True,
                data = {
                    'app_name':app_name,
                    'pid':pid,
                    'already_running': False,
                    'window_found': window is not None,
                    'hwnd': window.hwnd if window else None,
                    'title': window.title if window else None
                },
                method_used="process_manager"
            )
        except Exception as e:
            return ActionResult(
                success=False,
                error=f"Exception Launching app: {str(e)}",
                method_used="process_manager"
            )

    
    def _wait_for_window(self, pid:int,app_name:str)->Optional['WindowInfo']:
        window_manager = get_window_manager()
        process_manager = get_process_manager()
        start_time = time.time()
        timeout = AppHandlerConfig.DEFAULT_LAUNCH_WAIT_SECONDS
        while (time.time()-start_time)<timeout:
            window =window_manager.get_window_by_pid(pid)
            if window:
                return window
            if not process_manager.is_running_pid(pid):
                fallback_win = window_manager.find_window(app_name)
                if fallback_win:
                    return fallback_win
            time.sleep(AppHandlerConfig.WINDOW_POLL_INTERVAL)
        return None
    
    def verify(self, params: Dict[str, Any], context: ExecutionContext, result: ActionResult)->VerifyResult:
        app_name = result.data.get('app_name') if result.data else None
        pid = result.data.get('pid') if result.data else None
        if not app_name:
            app_name = params.get('app_name')
        if not app_name:
            return VerifyResult(
                verified=False,
                confidence=0.9,
                reason="No app_name to verify"
            )
    
        try:
            window_manager = get_window_manager()
            process_manager = get_process_manager()

            if pid:
                win_by_pid = window_manager.get_window_by_pid(pid)
                if win_by_pid:
                    return VerifyResult(
                        verified=True,
                        confidence= 1.0,
                        reason= f"Confirmed window for PID {pid}"
                        )
                
            window = window_manager.find_window(app_name)
            if window:
                return VerifyResult(
                    verified= True, 
                    confidence=0.9,
                    reason= f"Found window matching '{app_name}'"
                    )

            if process_manager.is_running(app_name):
                return VerifyResult(
                    verified= True,
                    confidence= 0.7, 
                    reason= f"Process '{app_name}' is running"
                    )

            return VerifyResult(verified= False, 
                                confidence=0.9,
                                reason= f"No process or window found for '{app_name}'"
                                )

        except Exception as e:
            return VerifyResult(
                verified=False,
                confidence= 0.5,
                reason= f"Verification error: {str(e)}"
                )        
"""      
LAUNCH_APP_SCHEMA = {
    # wait_for_window / focus_if_running are still read by launch_app_execute
    # (default True) but are not offered to the model: TOOL_DETAIL doesn't show
    # them, and turning either off only breaks later steps.
    "app_name":      {"type": "str", "required": True, "description": "Name of the application to launch"},
}

TERMINATE_APP_SCHEMA = {
    # Either one (terminate_app_validate). Requiring both made the grammar force
    # an invented pid, and a pid is acted on before app_name.
    "app_name": {"type": "str", "required": False, "description": "Name of the application to terminate" },
    "pid"     : {"type": "int", "required": False, "description": "Process id, only if it is known exactly"}
}

def terminate_app_validate(params: Dict[str, Any])-> Tuple[bool, Optional[str]]:
        has_app_name = 'app_name' in params
        has_pid = 'pid' in params

        if not has_app_name and not has_pid:
            return(False, "Missing required parameters: 'app_name' or 'pid'")
        
        if has_app_name:
            app_name = params['app_name']
            if app_name is None or str(app_name).strip() == "":
                return (False, "Parameter 'app_name' cannot be empty")
        
        if has_pid:
            try:
                pid = int(params['pid'])
                if pid <=0:
                    return ( False, "Parameter 'pid' must be positive")
            except( ValueError, TypeError):
                return (False, "Parameter 'pid' bust be a valid integer'")
        return (True, None)

def terminate_app_execute(params: Dict[str,Any], context: ExecutionContext)-> ActionResult:
    try:
            process_manager = get_process_manager()
            pid = params.get('pid')
            app_name = params.get('app_name')

            if pid is not None:
                try:
                    pid = int(pid)
                    if context.current_window and context.current_window.pid == pid:
                        context.set_current_window(None)
                        
                    process = process_manager.get_process_by_pid(pid)
                    process_name = process.name if process else "unknown"

                    if process_manager.terminate(pid):
                        return ActionResult(
                            success=True, 
                            data={'terminated_by': 'pid', 'pid': pid, 'process_name': process_name}, 
                            method_used='process_manager'
                        )
                    else:
                        return ActionResult(
                            success=False, 
                            error=f"Failed to terminate process {pid}", 
                            method_used="process_manager"
                        )
                except ValueError:
                    pass

            if app_name:
                app_name = str(app_name).strip()
                
                if not process_manager.is_running(app_name):
                    return ActionResult(
                        success=True,
                        data={
                            'terminated_by': 'app_name',
                            'app_name': app_name,
                            'already_not_running': True,
                            'count': 0
                        },
                        method_used='process_manager'
                    )

                should_clear_window = False
                if context.current_window:
                    current_process = context.current_window.process_name.lower()
                    target_app = app_name.lower()
                    
                    if target_app in current_process:
                        should_clear_window = True

                terminated_count = process_manager.terminate_by_name(app_name)
                
                if terminated_count > 0:
                    if should_clear_window:
                        context.set_current_window(None)
                    
                    return ActionResult(
                        success=True,
                        data={
                            'terminated_by': "app_name",
                            'app_name': app_name,
                            'count': terminated_count
                        },
                        method_used='process_manager'
                    )
                else:
                    return ActionResult(
                        success=False,
                        error=f"Failed to terminate app: {app_name}",
                        method_used="process_manager"
                    )

            return ActionResult(
                success=False, 
                error=f"No valid target (pid or app_name) provided", 
                method_used="process_manager"
            )

    except Exception as e:
        return ActionResult(
            success=False,
            error=f"Exception terminating app: {str(e)}",
            method_used="process_manager"
        )
    
def terminate_app_verify(params: Dict[str, Any], context: ExecutionContext, result: ActionResult)-> VerifyResult:
    if result.data and result.data.get("already_not_running"):
        return VerifyResult(
            verified=True,
            confidence=0.95,
            reason="App was already not running"
        )
    # Poll instead of a fixed 0.8 s sleep on every terminate: stop as soon as
    # the process is gone, or after 1 s, then run the checks below.
    _pm = get_process_manager()
    _data = result.data or {}
    _pid = _data.get("pid") or params.get("pid")
    _name = _data.get("app_name") or params.get("app_name")
    _deadline = time.time() + 1.0
    while (_pid or _name) and time.time() < _deadline:
        try:
            if _pid:
                import psutil
                if not psutil.pid_exists(int(_pid)):
                    break
            elif not _pm.is_running(_name):
                break
        except Exception:
            break
        time.sleep(0.1)
    process_manager = get_process_manager()
    try:
        app_name = None
        pid = None
        if result.data:
            app_name = result.data.get("app_name")
            pid = result.data.get("pid")
        if not app_name and not pid:
            app_name = params.get("app_name")
            pid = params.get("pid")
        
        if pid:
            process = process_manager.get_process_by_pid(int(pid))
            if process is None:
                return VerifyResult(
                    verified=True,
                    confidence=0.95,
                    reason=f"Process {pid} no longer exists"
                )
            else:
                return VerifyResult(
                    verified=False,
                    confidence=0.90,
                    reason=f"Process {pid} still running"
                )
        
        if app_name:
            is_running = process_manager.is_running(app_name)
            if not is_running:
                return VerifyResult(
                    verified=True,
                    confidence=0.95,
                    reason=f"App '{app_name}' is no longer running"
                )
            else:
                return VerifyResult(
                    verified=False,
                    confidence=0.90,
                    reason=f"App '{app_name}' is still running"
                )
        return VerifyResult(
            verified=False,
            confidence=0.5,
            reason="No app_name or pid to verify"
        )
    except Exception as e:
        return VerifyResult(
            verified=False,
            confidence=0.5,
            reason = f"Verification error: {str(e)}"
        )
"""
class TerminateAppHandler(ActionHandler):

    @property
    def action_name(self)->str:
        return 'terminate_app'

    @property
    def supports_verification(self)->bool:
        return True
    
    def validate(self, params:Dict[str, Any])->Tuple[bool, Optional[str]]:
        has_app_name = 'app_name' in params
        has_pid = 'pid' in params

        if not has_app_name and not has_pid:
            return (False, "missing required parameters: 'app_name' or 'pid'")
        
        if has_app_name:
            app_name = params['app_name']
            if app_name is None or str(app_name).strip() == "":
                return (False, "Parameter 'app_name' cannot be empty'")
        
        if has_pid:
            try:
                pid = int(params['pid'])
                if pid <=0:
                    return ( False, "Parameter 'pid' must be positive")
            except( ValueError, TypeError):
                return (False, "Parameter 'pid' bust be a valid integer'")
        
        return (True, None)

    def execute(self, params: Dict[str, Any], context: ExecutionContext) -> ActionResult:
        try:
            process_manager = get_process_manager()
            pid = params.get('pid')
            app_name = params.get('app_name')

            if pid is not None:
                try:
                    pid = int(pid)
                    if context.current_window and context.current_window.pid == pid:
                        context.set_current_window(None)
                        
                    process = process_manager.get_process_by_pid(pid)
                    process_name = process.name if process else "unknown"

                    if process_manager.terminate(pid):
                        return ActionResult(
                            success=True, 
                            data={'terminated_by': 'pid', 'pid': pid, 'process_name': process_name}, 
                            method_used='process_manager'
                        )
                    else:
                        return ActionResult(
                            success=False, 
                            error=f"Failed to terminate process {pid}", 
                            method_used="process_manager"
                        )
                except ValueError:
                    pass

            if app_name:
                app_name = str(app_name).strip()
                
                if not process_manager.is_running(app_name):
                    return ActionResult(
                        success=True,
                        data={
                            'terminated_by': 'app_name',
                            'app_name': app_name,
                            'already_not_running': True,
                            'count': 0
                        },
                        method_used='process_manager'
                    )

                should_clear_window = False
                if context.current_window:
                    current_process = context.current_window.process_name.lower()
                    target_app = app_name.lower()
                    
                    if target_app in current_process:
                        should_clear_window = True

                terminated_count = process_manager.terminate_by_name(app_name)
                
                if terminated_count > 0:
                    if should_clear_window:
                        context.set_current_window(None)
                    
                    return ActionResult(
                        success=True,
                        data={
                            'terminated_by': "app_name",
                            'app_name': app_name,
                            'count': terminated_count
                        },
                        method_used='process_manager'
                    )
                else:
                    return ActionResult(
                        success=False,
                        error=f"Failed to terminate app: {app_name}",
                        method_used="process_manager"
                    )

            return ActionResult(
                success=False, 
                error=f"No valid target (pid or app_name) provided", 
                method_used="process_manager"
            )

        except Exception as e:
            return ActionResult(
                success=False,
                error=f"Exception terminating app: {str(e)}",
                method_used="process_manager"
            )
    def verify(self, params:Dict[str,Any], context:ExecutionContext, result:ActionResult)->VerifyResult:
        time.sleep(0.5)
        if result.data and result.data.get("already_not_running"):
            return VerifyResult(
                verified=True,
                confidence=0.95,
                reason="App was already not running"
            )
        time.sleep(0.3)
        process_manager = get_process_manager()
        try:
            app_name = None
            pid = None
            if result.data:
                app_name = result.data.get("app_name")
                pid = result.data.get("pid")
            if not app_name and not pid:
                app_name = params.get("app_name")
                pid = params.get("pid")
            
            if pid:
                process = process_manager.get_process_by_pid(int(pid))
                if process is None:
                    return VerifyResult(
                        verified=True,
                        confidence=0.95,
                        reason=f"Process {pid} no longer exists"
                    )
                else:
                    return VerifyResult(
                        verified=False,
                        confidence=0.90,
                        reason=f"Process {pid} still running"
                    )
            
            if app_name:
                is_running = process_manager.is_running(app_name)
                if not is_running:
                    return VerifyResult(
                        verified=True,
                        confidence=0.95,
                        reason=f"App '{app_name}' is no longer running"
                    )
                else:
                    return VerifyResult(
                        verified=False,
                        confidence=0.90,
                        reason=f"App '{app_name}' is still running"
                    )
            return VerifyResult(
                verified=False,
                confidence=0.5,
                reason="No app_name or pid to verify"
            )
        except Exception as e:
            return VerifyResult(
                verified=False,
                confidence=0.5,
                reason = f"Verification error: {str(e)}"
            )


APP_HANDLERS = [
    #LaunchAppHandler,
    # TerminateAppHandler 
]


def get_app_handlers()->list:
    return [handler_class() for handler_class in APP_HANDLERS]

"""

def register_app_tools(executor):
    """Register all app-domain tools with the executor."""
    executor.register(
        name="launch_app",
        impl=launch_app_execute,
        domain="app",
        schema=LAUNCH_APP_SCHEMA,
        validate_fn=launch_app_validate,
        verify_fn=launch_app_verify,
        cost=3,
        description="Launch an application or focus it if already running",
    )
    executor.register(
        name="terminate_app",
        impl=terminate_app_execute,
        domain="app",
        schema=TERMINATE_APP_SCHEMA,
        validate_fn=terminate_app_validate,
        verify_fn=terminate_app_verify,
        cost=2,
        description="Terminate a running application by name or PID",
    )

if __name__ == "__main__":                                                
    """                                                                   
    Test app handlers.                                                    
                                                                          
    This test will:                                                       
    1. Launch Notepad                                                     
    2. Verify it's running                                                
    3. Terminate it                                                       
    4. Verify it's gone                                                   
    """                                                                   
    import time                                                           
    from ...core.task import Plan, Intent                                
    from ...action.context import ExecutionContext                       
                                                                          
    print("=" * 60)                                                       
    print("APP HANDLERS TEST")                                            
    print("=" * 60)                                                       
                                                                          
    # Create minimal context for testing                                  
    dummy_intent = Intent(                                                
        action="test",                                                    
        target="apps",                                                    
        raw_command="testing app handlers"                                
    )                                                                     
    dummy_plan = Plan(steps=[], strategy="test")                          
    context = ExecutionContext(dummy_plan, dummy_intent)                  
                                                                          
    # ─────────────────────────────────────────────────────────────────   
    # TEST 1: LaunchAppHandler - Validation                               
    # ─────────────────────────────────────────────────────────────────   
    print("\nTEST 1: LaunchAppHandler - Validation")                      
    print("-" * 40)                                                       
                                                                          
    launch_handler = LaunchAppHandler()                                   
    print(f"  action_name: {launch_handler.action_name}")                 
    print(f"  supports_verification: {launch_handler.supports_verification}")
                                                                          
    # Missing app_name                                                    
    is_valid, error = launch_handler.validate({})                         
    print(f"  validate({{}}): valid={is_valid}, error={error}")           
    assert not is_valid                                                   
                                                                          
    # Empty app_name                                                      
    is_valid, error = launch_handler.validate({"app_name": ""})           
    print(f"  validate({{app_name:''}}): valid={is_valid}")               
    assert not is_valid                                                   
                                                                          
    # Valid app_name                                                      
    is_valid, error = launch_handler.validate({"app_name": "brave"})    
    print(f"  validate({{app_name:'notepad'}}): valid={is_valid}")        
    assert is_valid                                                       
                                                                          
    # ─────────────────────────────────────────────────────────────────   
    # TEST 2: LaunchAppHandler - Execute                                  
    # ─────────────────────────────────────────────────────────────────   
    print("\nTEST 2: LaunchAppHandler - Execute")                         
    print("-" * 40)                                                       
                                                                          
    result = launch_handler.execute({"app_name": "brave"}, context)     
    print(f"  execute result: success={result.success}")                  
    if result.success:                                                    
        print(f"    app_name: {result.data.get('app_name')}")             
        print(f"    pid: {result.data.get('pid')}")                       
        print(f"    already_running: {result.data.get('already_running')}")
        print(f"    window_found: {result.data.get('window_found')}")     
        print(f"    hwnd: {result.data.get('hwnd')}")                     
        print(f"    title: {result.data.get('title')}")                   
        print(f"    context.current_window: {context.current_window is not None}")
        print(f"    context.variables['launched_app']: {context.get_variable('launched_app')}")
                                                                          
        # Verify                                                          
        verify = launch_handler.verify({"app_name": "brave"}, context, result)
        print(f"  verify: verified={verify.verified}, confidence={verify.confidence}")
        print(f"    reason: {verify.reason}")                             
    else:                                                                 
        print(f"    error: {result.error}")                               
                                                                          
    time.sleep(1)                                                         
                                                                          
    # ─────────────────────────────────────────────────────────────────   
    # TEST 3: LaunchAppHandler - Already Running                          
    # ─────────────────────────────────────────────────────────────────   
    print("\nTEST 3: LaunchAppHandler - Already Running")                 
    print("-" * 40)                                                       
                                                                          
    result = launch_handler.execute({"app_name": "brave"}, context)     
    print(f"  execute result: success={result.success}")                  
    print(f"    already_running: {result.data.get('already_running')}")   
    print(f"    focused_existing: {result.data.get('focused_existing')}")  
                                                                          
    time.sleep(1)                                                         
                                                                          
    # ─────────────────────────────────────────────────────────────────   
    # TEST 4: TerminateAppHandler - Validation                            
    # ─────────────────────────────────────────────────────────────────   
    print("\nTEST 4: TerminateAppHandler - Validation")                   
    print("-" * 40)                                                       
                                                                          
    terminate_handler = TerminateAppHandler()                             
    print(f"  action_name: {terminate_handler.action_name}")              
                                                                          
    # Missing both params                                                 
    is_valid, error = terminate_handler.validate({})                      
    print(f"  validate({{}}): valid={is_valid}")                          
    assert not is_valid                                                   
                                                                          
    # Valid app_name                                                      
    is_valid, error = terminate_handler.validate({"app_name": "brave"}) 
    print(f"  validate({{app_name:'brave'}}): valid={is_valid}")        
    assert is_valid                                                       
                                                                          
    # Valid pid                                                           
    is_valid, error = terminate_handler.validate({"pid": 12345})          
    print(f"  validate({{pid:12345}}): valid={is_valid}")                 
    assert is_valid                                                       
                                                                          
    # Invalid pid                                                         
    is_valid, error = terminate_handler.validate({"pid": "not_a_number"}) 
    print(f"  validate({{pid:'not_a_number'}}): valid={is_valid}")        
    assert not is_valid                                                   
                                                                          
    # ─────────────────────────────────────────────────────────────────   
    # TEST 5: TerminateAppHandler - Execute                               
    # ─────────────────────────────────────────────────────────────────   
    print("\nTEST 5: TerminateAppHandler - Execute")                      
    print("-" * 40)                                                       
                                                                          
    print("  (About to terminate notepad)")                               
    result = terminate_handler.execute({"app_name": "brave"}, context)  
    print(f"  execute result: success={result.success}")                  
    if result.success:                                                    
        print(f"    terminated_by: {result.data.get('terminated_by')}")   
        print(f"    count: {result.data.get('count')}")                   
        print(f"    context.current_window cleared: {context.current_window is None}")
                                                                          
        # Verify                                                          
        verify = terminate_handler.verify({"app_name": "brave"}, context, result)
        print(f"  verify: verified={verify.verified}, confidence={verify.confidence}")
        print(f"    reason: {verify.reason}")                             
    else:                                                                 
        print(f"    error: {result.error}")                               
                                                                          
    # ─────────────────────────────────────────────────────────────────   
    # TEST 6: TerminateAppHandler - Already Not Running                   
    # ─────────────────────────────────────────────────────────────────   
    print("\nTEST 6: TerminateAppHandler - Already Not Running")          
    print("-" * 40)                                                       
                                                                          
    result = terminate_handler.execute({"app_name": "brave"}, context)  
    print(f"  execute result: success={result.success}")                  
    print(f"    already_not_running: {result.data.get('already_not_running')}")
                                                                          
    # ─────────────────────────────────────────────────────────────────   
    # TEST 7: Error cases                                                 
    # ─────────────────────────────────────────────────────────────────   
    print("\nTEST 7: Error Cases")                                        
    print("-" * 40)                                                       
                                                                          
    # Non-existent app                                                    
    result = launch_handler.execute({"app_name": "nonexistent_app_xyz"}, context)
    print(f"  launch non-existent: success={result.success}")             
    print(f"    error: {result.error}")                                   
                                                                          
    # ─────────────────────────────────────────────────────────────────   
    # TEST 8: get_app_handlers()                                          
    # ─────────────────────────────────────────────────────────────────   
    print("\nTEST 8: Handler Registration")                               
    print("-" * 40)                                                       
                                                                          
    handlers = get_app_handlers()                                         
    print(f"  Total app handlers: {len(handlers)}")                       
    for h in handlers:                                                    
        print(f"    - {h.action_name} (verify: {h.supports_verification})")
                                                                          
    print("\n" + "=" * 60)                                                
    print("APP HANDLERS TEST COMPLETE")                                   
    print("=" * 60)                                                       
