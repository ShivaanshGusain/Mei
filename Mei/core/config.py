from __future__ import annotations
import os
import yaml 
from dataclasses import dataclass, field, asdict
from typing import Optional, List, Dict, Any, Tuple,TYPE_CHECKING, Callable
from pathlib import Path
from datetime import datetime
from enum import Enum
from PIL import Image
if TYPE_CHECKING:
    from .task import Intent, Plan
ROOT_DIR = Path(__file__).parent.parent.parent

VERDICT_REASON_MAX = 120   # characters of a verdict reason shown in the planner prompt


def _short_reason(text, limit: int = VERDICT_REASON_MAX) -> str:
    """A verdict reason in at most `limit` characters, without cutting the verdict.
    The words outside quotes ("is a folder", "exists", "matches") are the verdict,
    so the quoted parts (paths, window titles, URLs) lose their middle first
    ("\u2026"). Only when that is not enough (unpaired quotes, long unquoted text)
    does the whole text lose its middle; its start and end are kept."""
    text = str(text)
    if len(text) <= limit:
        return text

    def middle(s, n):
        if len(s) <= n:
            return s
        head = (n - 1) // 2
        return s[:head] + "\u2026" + s[len(s) - (n - 1 - head):]

    parts = text.split("'")   # odd indexes are quoted when the quotes pair up
    inner = parts[1::2]
    budget = limit - (len(text) - sum(len(q) for q in inner))
    if len(parts) % 2 == 1 and inner and budget >= 8 * len(inner):
        caps, left = {}, budget   # share the budget, shortest quoted part first
        for n, i in enumerate(sorted(range(len(inner)), key=lambda i: len(inner[i]))):
            caps[i] = min(len(inner[i]), left // (len(inner) - n))
            left -= caps[i]
        parts[1::2] = [middle(q, caps[i]) for i, q in enumerate(inner)]
        return "'".join(parts)
    return middle(text, limit)


@dataclass
class Observation:
    """Result of executing a single step — fed back to the planner."""
    action: str = ""
    parameters: Dict[str, Any] = field(default_factory=dict)
    success: bool = False
    result_data: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    method_used: str = ""

    # From _verify ( if handler supports it ) 
    verified: Optional[bool] = None
    verify_confidence: Optional[float] = None  # None: a yes/no step check, no score
    verify_reason: Optional[str] = None
    verify_leaned: Optional[bool] = None  # an unverified verdict's direction; None: unknown

    # Environment Snapshot 
    
    foreground_window: Optional[str] = None
    foreground_process: Optional[str] = None
    
    open_windows: List[str] = field(default_factory=list)
    target_running: Optional[bool] = None # after launch/terminate
    
    # UI State collected only when relevent
    focused_element: Optional[str] = None
    focused_element_type: Optional[str] = None
    focused_element_value: Optional[str] = None

    # Visual only when planner requests
    screen_text: Optional[str] = None
    visible_elements: Optional[List[str]] = None

    def to_prompt_str(self)-> str:
        lines = []
        lines.append(f"Result: {'SUCCESS' if self.success else 'FAILED'}")  
        if self.result_data:
            # The tool verifier's dict is shown as the Verified line below
            # (1a.7); it used to be cut off here or contradict that line.
            shown = {k: v for k, v in self.result_data.items() if k != "verification"}
            if shown:
                lines.append(f"Result data: {dict(list(shown.items())[:3])}")
        if self.error:
            lines.append(f"Error: {self.error}")
        if self.method_used:
            lines.append(f"Method used: {self.method_used}") 
        if self.verified is not None:
            # 1a.7: "yes" / "unverified" (a successful result next to "False"
            # read as a contradiction), with the verifier's real confidence.
            # An unverified verdict says which way the tool leaned.
            head = []
            if not self.verified and self.verify_leaned is not None:
                head.append("leaned yes" if self.verify_leaned else "leaned no")
            if self.verify_confidence is not None:
                head.append(f"confidence {self.verify_confidence:.2f}")
            detail = [", ".join(head)] if head else []
            if self.verify_reason:
                detail.append(_short_reason(self.verify_reason))
            label = "yes" if self.verified else "unverified"
            lines.append(f"Verified: {label}" + (f" ({'; '.join(detail)})" if detail else ""))
        
        if self.foreground_window:
            lines.append(f"Current window: {self.foreground_window}"
                         f"({self.foreground_process})")
        
        if self.open_windows:
            lines.append(f"Open windows: {self.open_windows}")

        if self.target_running is not None:
            lines.append(f"Target app running: {self.target_running}")
        
        if self.focused_element:
            lines.append(f"Focused element: {self.focused_element}"
                         f"[{self.focused_element_type}]"
                         f"[{self.focused_element_value}]")
        
        if self.screen_text:
            lines.append(f"Screen text: {self.screen_text[:200]}")
        if self.visible_elements:
            lines.append(f"Visible elements: {self.visible_elements}")
        return "\n".join(lines)


@dataclass
class ReactStep:
    """A single thought → action → observation turn."""
    thought: str = ""
    action: str = ""
    parameters: Dict[str, Any] = field(default_factory=dict)
    description: str = ""
    done: bool = False
    observation: Optional[Observation] = None

"""——————————————Kuzu Memory——————————————"""


@dataclass
class KuzuMemoryConfig:
    database_path : str = "data/kuzu_memory"
    embedding_model : str = "all-MiniLM-L6-v2"
    bypass_confidence_threshold : float = 0.85
    enable_graph_memory: bool = True
    # Tier 1 = replay stored tool calls with no LLM. Off until Phase 5 (typed
    # slots): stored literals can be wrong (F6, 2026-11-28); a goal that would
    # qualify runs as Tier 2 instead. Only a real `true` turns it on.
    enable_tier1_replay: bool = False
    # Use a remembered goal only for a repeat of its own command (only extra
    # whitespace ignored; case and punctuation count). Tier 2 prompts show the
    # stored step text, never the new command. Only a real `false` turns it off.
    replay_exact_command_only: bool = True


"""——————————————Old Memory——————————————"""

@dataclass
class MemoryConfig:
    """Memory settings"""
    database_path: str = "data/kuzu_memory"
    max_episodic_entries: int = 10000
    similarity_threshold: float = 0.7


"""——————————————WEB——————————————"""

@dataclass
class WebConfig:
    """Web/Browser automation settings"""
    cdp_url: str = "http://127.0.0.1:9222"
    default_timeout_ms: int = 10000 # 10s for navigation
    action_timeout_ms: int = 3000   # 3s for clicks/waits
    headless: bool = False

    max_page_text_length: int = 5000 # truncate web_get_state output
    screenshot_on_state: bool = False# whether web_get_state captures screenshot


"""——————————————System-Shell——————————————"""
@dataclass
class ManagedProcess:
    """A background process tracked by the manager."""
    pid: int
    command: str
    process: 'subprocess.Popen'
    started_at: datetime = field(default_factory=datetime.now)
    log_buffer: 'deque' = field(default_factory=lambda: __import__('collections').deque(maxlen=500))
    _reader_thread: Optional['threading.Thread'] = field(default=None, repr=False)


@dataclass
class AudioConfig:
    """Audio/Speech settings"""
    model_path: str = r'models/whisper-model'
    device: str = "cuda"
    sample_rate: int = 16000
    energy_threshold: int = 0.003
    wake_word: str = "mei"
    #listen_timeout: int = 1 
    phrase_timeout: int = 10
    silence_duration: float = 1
    chunk: int = 1024
    channels: int = 1
    compute_type: str = "int8"
    language: str = 'en'
    beam_size: int = 5
    pre_roll_seconds: float = 2.0

@dataclass
class KnownApps:
    app_dir_file:str = 'known_apps.csv'

@dataclass                                                    
class ProcessInfo:                                            
    pid: int                  
    name: str                 
    path: Optional[str]       
    # exe: str
    status: str               
    memory_info: float
    memory_mb: float        
    cpu_percent: float       
    create_time: Optional[datetime] 

@dataclass
class WindowInfo:
    """Window Information from the OS"""
    hwnd: int
    title: str
    process_name: str
    pid: int
    x: int
    y: int
    width: int
    height: int
    is_visible: bool
    is_minimized: bool
    is_maximized: bool

@dataclass
class TabInfo:
    """Tab/child information ( for browsers, etc)"""
    id: str
    title: str
    url: Optional[str]
    is_active: bool
    parent_hwnd: int
    metadata: Dict[str, Any]

@dataclass
class ExtendedWindowInfo:
    """Window info + deep app data when available"""
    window: WindowInfo
    tabs: List[TabInfo]
    has_deep_access: bool
    app_type: str
    current_state: Dict[str, Any]
    
@dataclass 
class UIElement:
    name: str
    control_type:str
    automation_id: str
    class_name: str
    value: Optional[str]
    is_enabled: bool
    is_focused: bool
    is_visible: bool

    bounding_box: Tuple[int, int, int, int]
    hwnd: int
    depth: int
    _control: Any = None

class ControlType(Enum):
    BUTTON = "Button"
    EDIT = "Edit"
    TEXT = "Text"
    CHECKBOX = 'CheckBox'
    RADIOBUTTON = "RadioButton"
    COMBOBOX = "ComboBox"
    LIST = "List"
    MENU = "Menu"              
    MENUITEM = "MenuItem"      
    TAB = "Tab"                
    TABITEM = "TabItem"        
    TREE = "Tree"              
    TREEITEM = "TreeItem"      
    TOOLBAR = "ToolBar"        
    STATUSBAR = "StatusBar"    
    PANE = "Pane"              
    WINDOW = "Window"          
    DOCUMENT = "Document"      
    HYPERLINK = "Hyperlink"    
    IMAGE = "Image"            
    SLIDER = "Slider"          
    SPINNER = "Spinner"        
    PROGRESSBAR = "ProgressBar"
    GROUP = "Group" 

class EntityType(Enum):
    URL = 'url'
    PATH = 'path'
    TEXT = 'text'
    IP_ADDRESS = 'ip'
    EMAIL = 'email'
    APPLICATION = 'application'
    UNKNOWN = 'unknown'

class ExtractionSource(Enum):
    CLIPBOARD = 'clipboard'
    CONTEXT = 'context'
    USER_PROVIDED = 'user_provided'
    INFERRED = 'inferred'

@dataclass
class ExtractedValue:
    success:bool
    value:Optional[str] = None
    entity_type: EntityType = EntityType.UNKNOWN
    source = ExtractionSource = ExtractionSource.CLIPBOARD
    confidence: float = 0.0
    source_app: Optional[str] = None
    metadata: Dict[str,Any]= field(default_factory=dict)

@dataclass
class Entity: 
    id:Optional[int] = None
    name:str = ""
    canonical_name: str = ""
    entity_type:EntityType = EntityType.UNKNOWN
    value:str = ""
    aliases: List[str] = field(default_factory=list)
    context_app: Optional[str] = None
    source: ExtractionSource = ExtractionSource.CLIPBOARD
    source_app: Optional[str] = None
    created_at: datetime = field(default_factory=datetime.now)
    
@dataclass
class TeachingResult:
    success:bool
    entity:Optional[Entity] = None
    message: str = ""
    needs_confirmation: bool = False
    confirmation_prompt:str = ""
    extracted_value: Optional[ExtractedValue] = None
@dataclass  
class VisualConfig:
    caption_model_name: str = "florence2"
    box_threshold: float = 0.01
    iou_threshold: float = 0.7
    use_local_semantics:bool = True
    detection_confidence_threshold:float = 0.05
    max_elements_per_analysis:int = 100
    enable_gpu: bool = True

    ocr_language:str = 'en'
    screenshot_cache_dir: str = 'data/screenshots'
    max_cache_size_mb: int = 100
    
    ocr_confidence_threshold:float = 0.6
    
    region_around_cursor:List[int] = field(default_factory=lambda:[300,300])

@dataclass
class MonitorInfo:
    index: int
    x:int
    y:int
    width:int
    height:int
    is_primary:bool
    scale_factor: float = 1.0

@dataclass
class Screenshot:
    image:Any
    timestamp: datetime
    region: Tuple[int,int,int,int]
    source: str
    source_hwnd:Optional[int] = None
    monitor_index: Optional[int] = None

@dataclass
class VisualElement:
    id:str
    label:str
    element_type:str
    bounding_box:Tuple[int,int,int,int]
    confidence:float
    center: Tuple[int,int]
    ocr_text: Optional[str] = None
    attributes: Dict[str, Any] = field(default_factory=dict)

@dataclass
class ScreenDiff:
    changed_regions: List[Tuple[int,int,int,int]]
    similarity_score: float
    has_significant_change: bool

@dataclass
class VisualAnalysisResult:
    screenshot: Screenshot
    elements: List[VisualElement]
    text_content: str
    analysis_time_ms: float
    model_used:str
    confidence_threshold: float
    annotated_image: Optional[Image.Image] = None

@dataclass
class LLMConfig:
    """Language Model settings"""
    model_path: str = str(Path(__file__).parent.parent.parent /"models"/"qwen2.5-3b-instruct-q4_k_m.gguf")
    context_length: int = 2500 
    max_tokens: int = 512 
    temperature: float = 0.1
    threads: int = 16
    gpu_layers: int = -1

    """Model path's for intent and planner modules"""
    intent_model_path: str = str(Path(__file__).parent.parent.parent/"models"/"Phi-3.5-mini-instruct.Q5_K_M.gguf")
    planner_model_path: str = str(Path(__file__).parent.parent.parent/"models"/"xLAM-2-1B-fc-r-Q4_0.gguf")

    intent_gpu_layers: int = -1
    intent_context_length: int = 2048
    planner_gpu_layers: int = -1
    planner_context_length: int = 4096

    # Phi (intent) llama.cpp context options. The defaults are llama.cpp's own
    # (f16 KV cache, no flash attention, n_ubatch 512), i.e. today's behaviour.
    # MEI_INTENT_CTX / MEI_INTENT_KV_TYPE / MEI_INTENT_FLASH_ATTN /
    # MEI_INTENT_N_UBATCH override them per process (engine.intent_context_options).
    intent_type_k: str = "f16"
    intent_type_v: str = "f16"
    intent_flash_attn: bool = False
    intent_n_ubatch: int = 512
@dataclass
class ActionResult:
    success:bool
    data: Dict[str,Any]  = field(default_factory= dict)
    error:Optional[str] = None
    method_used: str   = 'unknown'
    error_code: Optional[str]= None       # machine-readable: "permission_denied", "not_found", "timeout", "blocked", etc

@dataclass
class VerifyResult:
    verified: bool
    confidence: float = 1.0  
    reason: Optional[str] = None
    leaned: Optional[bool] = None   # unverified: the way a weak verdict leaned (1a.7)

@dataclass
class GoalVerifyResult:
    achieved: bool
    confidence: float = 0.0
    reason: Optional[str] = None
    evidence: Dict[str, Any] = field(default_factory=dict)

@dataclass
class ElementReference:
    source: str 
    bounding_box: Tuple[int, int, int, int]
    ui_element: Optional[Any] = None 
    visual_element: Optional[Any] = None 
    found_at: datetime = field(default_factory=datetime.now)
    
    def is_stale(self, max_age_seconds: float = 2.0) -> bool:
        age = (datetime.now() - self.found_at).total_seconds()
        return age > max_age_seconds    

@dataclass
class PendingConfirmation:
    plan: 'Plan'
    intent: 'Intent'
    goal_result: GoalVerifyResult
    started_at: datetime
    timeout_seconds: float = 5.0 

@dataclass
class AppHandlerConfig:
    DEFAULT_LAUNCH_WAIT_SECONDS: float = 3.0
    MAX_LAUNCH_WAIT_SECONDS:float = 10.0
    WINDOW_POLL_INTERVAL: float = 0.3
    
@dataclass
class SystemConfig:
    """System integration settings"""
    multi_monitor: bool = True
    virtual_desktops: bool = True
    prefer_accessibility_api: bool = True  

@dataclass
class PendingOperation:
    """Stores state when waiting for user input."""
    operation_type: str                   
    original_command: str                  
    prompt_given: str                      
    options: Optional[List[str]]           
    context: Dict[str, Any]               
    timeout_at: datetime                  
    on_confirm: Optional[Callable]         
    on_clarify: Optional[Callable]         
    on_cancel: Optional[Callable]        

@dataclass
class FocusContext:
    """Current focus state for contextual commands."""
    current_app: Optional[str]           # e.g., "notepad.exe"
    current_app_display: Optional[str]   # e.g., "Notepad"
    current_window: Optional[WindowInfo] # Full window info
    current_window_title: Optional[str]  # Window title
    document_path: Optional[str]         # If editing a file
    app_capabilities: Dict[str, Any]     # What this app can do
    timestamp: datetime                  # When captured
    


@dataclass
class ErrorRecord:
    timestamp: datetime
    error_type: str
    error_message: str
    context: Dict[str, Any]
    severity: str  # "transient", "persistent", "critical"


@dataclass
class AppCapabilities:
    """What an application can do."""
    app_name: str                        # e.g., "notepad.exe"
    display_name: str                    # e.g., "Notepad"
    app_type: str                        # e.g., "text_editor", "browser"
    has_search: bool = False
    search_hotkey: Optional[str] = None  # e.g., "ctrl+f"
    has_tabs: bool = False
    tab_switch_hotkey: Optional[str] = None
    has_undo: bool = False
    undo_hotkey: Optional[str] = None
    supports_clipboard: bool = True
    custom_actions: Dict[str, str] = field(default_factory=dict)
    has_save: bool = False
    
@dataclass
class ConversationTurn:
    """Single exchange in conversation history."""
    timestamp: datetime
    user_input: str
    intent: Optional['Intent'] = None
    task_id: Optional[str] = None
    success: Optional[bool] = None
    agent_response: Optional[str] = None

    def to_dict(self)-> Dict[str,Any]:
        result = {
            'timestamp':self.timestamp.isoformat(),
            'user_input':self.user_input,
            'task_id':self.task_id,
            'success':self.success,
            'agent_response':self.agent_response
        }
        if self.intent:
            result['intent'] = {
                'action':self.intent.action,
                'target':self.intent.target,
                'parameters':self.intent.parameters,
                'confidence':self.intent.confidence
            }
        else:
            result['intent'] = None

        return result
@dataclass
class SessionTask:
    """Task executed during this session."""
    task_id: str
    intent: 'Intent'
    plan_strategy: str
    started_at: datetime
    completed_at: Optional[datetime] = None
    success: Optional[bool] = None
    error: Optional[str] = None
    from_cache: bool = False

    def to_dict(self)->Dict[str,Any]:
        return {
            'task_id':self.task_id,
            'intent':{
                'action':self.intent.action,
                'target':self.intent.target,
                'parameters':self.intent.parameters,
                'confidence':self.intent.confidence,
                'raw_command':self.intent.raw_command
            },
            'plan_strategy':self.plan_strategy,
            'started_at':self.started_at.isoformat(),
            'completed_at':self.completed_at.isoformat() if self.completed_at else None,
            'success': self.success,
            'error':self.error,
            'from_cache':self.from_cache
        }

    @property
    def duration_ms(self)->Optional[float]:
        if self.completed_at is None:
            return None
        delta = self.completed_at - self.started_at
        return delta.total_seconds() *1000
    
@dataclass
class UserCorrection:
    """User corrected our understanding."""
    timestamp: datetime
    original_input: str
    original_intent: 'Intent'
    corrected_input: str
    corrected_intent: 'Intent'
    context: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self)->Dict[str,Any]:
        return {
            'timestamp':self.timestamp.isoformat(),
            'original_input':self.original_input,
            'original_intent':self.original_intent.__dict__ if self.original_intent else None,
            'corrected_input':self.corrected_input,
            'corrected_intent':self.corrected_intent.__dict__ if self.corrected_intent else None,
            'context':self.context
        }

@dataclass
class HistoricalHint:
    message:str
    priority:int
    source:str
    confidence:float = 1.0
    metadata:Dict[str,Any] = field(default_factory=dict)

    def __str__(self)->str:
        return self.message
    
    def to_dict(self)->Dict[str,Any]:
        return {
            'message':self.message,
            'priority':self.priority,
            'source':self.source,
            'confidence':self.confidence,
            'metadata':self.metadata
        }
    
@dataclass
class FailurePattern:
    action:str
    target:Optional[str]
    failure_count: int
    total_count: int
    failure_rate: float
    common_errors:List[str]
    failed_methods:List[str]
    recovery_suggestions:List[Dict[str,Any]]

@dataclass
class SuccessPattern:
    action:str
    target: Optional[str]
    success_count:int
    total_count:int
    success_rate:float
    best_strategy:Optional[str]
    best_method:List[Dict[str,Any]]
    avg_duration_ms:float
    


# @dataclass
# class SafetyConfig:
#     """Safety settings"""
#     confirm_destructive: bool = True  # Confirm before delete, send, etc.
#     blocked_apps: List[str] = field(default_factory=lambda: ["regedit.exe", "cmd.exe"])
#     max_actions_per_minute: int = 60

# @dataclass
# class VerificationConfig:
#     goal_confidence_threshold: float = 0.6
#     step_confidence_threshold: float = 0.5
#     element_staleness_seconds: float = 5.0
#     confirmation_timeout_seconds: float = 5.0

@dataclass
class Config:
    """Main configuration"""
    reactstep: ReactStep = field(default_factory=ReactStep)
    observation: Observation = field(default_factory=Observation)

    # Dynamic tool preferences, set implicitly when the user names a specific
    # choice in a command (e.g. "open Chrome"). Most values are plain strings
    # (e.g. {"browser_id": "brave-9f1a2b3c"}); `manual_browsers` is a
    # {name: path} dict for portable/unregistered browser installs. Lets tool
    # defaults change at runtime without a dedicated config field per tool.
    preferences: Dict[str, Any] = field(default_factory=dict)

    web: WebConfig = field(default_factory=WebConfig)
    
    audio: AudioConfig = field(default_factory=AudioConfig)
    knownapps: KnownApps = field(default_factory= KnownApps)
    llm: LLMConfig = field(default_factory=LLMConfig)
    system: SystemConfig = field(default_factory=SystemConfig)

    # New Memory module 
    kuzu: KuzuMemoryConfig = field(default_factory=KuzuMemoryConfig)
    # Old Memory module
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    
    # safety: SafetyConfig = field(default_factory=SafetyConfig)
    debug: bool = False
    log_level: str = "INFO"
    visual: VisualConfig = field(default_factory=VisualConfig)
    # verification: VerificationConfig = field(default_factory=VerificationConfig)
    root_dir: Path= ROOT_DIR
    
    @classmethod
    def load(cls, path: str = "config.yaml") -> "Config":
        """Load configuration from YAML file."""
        config = cls()
        
        if os.path.exists(path):
            with open(path, 'r') as f:
                data = yaml.safe_load(f) or {}
            
            # Update audio config
            if 'audio' in data:
                for key, value in data['audio'].items():
                    if hasattr(config.audio, key):
                        setattr(config.audio, key, value)
            # Updating known apps config
            if 'knownapps' in data:
                for key, value in data['knownapps'].items():
                    if hasattr(config.knownapps, key):
                        setattr(config.knownapps, key, value)
                    
            # Update llm config
            if 'llm' in data:
                for key, value in data['llm'].items():
                    if hasattr(config.llm, key):
                        setattr(config.llm, key, value)
            
            # Update system config
            if 'system' in data:
                for key, value in data['system'].items():
                    if hasattr(config.system, key):
                        setattr(config.system, key, value)
            
            # Update memory config
            if 'memory' in data:
                for key, value in data['memory'].items():
                    if hasattr(config.memory, key):
                        setattr(config.memory, key, value)
            
            # Update web / kuzu / visual config
            for section in ('web', 'kuzu', 'visual'):
                if isinstance(data.get(section), dict):
                    target = getattr(config, section)
                    for key, value in data[section].items():
                        if hasattr(target, key):
                            setattr(target, key, value)

            # Update dynamic preferences
            if 'preferences' in data and isinstance(data['preferences'], dict):
                config.preferences = dict(data['preferences'])

            config.debug = data.get('debug', False)
            config.log_level = data.get('log_level', 'INFO')
        
        return config
    
    def save(self, path: str = "config.yaml"):
        """Save configuration to YAML file."""
        data = {    
            'audio': {
                'model_path': self.audio.model_path,
                'device': self.audio.device,
                'sample_rate': self.audio.sample_rate,
                'energy_threshold': self.audio.energy_threshold,
                'wake_word': self.audio.wake_word,
                'chunk': self.audio.chunk,
                'channels': self.audio.channels,
                'compute_type': self.audio.compute_type,
                'language': self.audio.language
            }, 
            'knownapps': {
                'app_dir_file': self.knownapps.app_dir_file
            },
            # Every LLMConfig field: the hand-written list dropped
            # intent/planner_context_length and would drop the intent_* options.
            'llm': asdict(self.llm),
            'system': {
                'multi_monitor': self.system.multi_monitor,
                'virtual_desktops': self.system.virtual_desktops,
                'prefer_accessibility_api': self.system.prefer_accessibility_api,
            },
            'memory': {
                'database_path': self.memory.database_path,
                'max_episodic_entries': self.memory.max_episodic_entries,
            },
            'web': asdict(self.web),
            'kuzu': asdict(self.kuzu),
            'visual': asdict(self.visual),
            'preferences': dict(self.preferences),
            'debug': self.debug,
            'log_level': self.log_level,
        }
        
        with open(path, 'w') as f:
            yaml.dump(data, f, default_flow_style=False)


# Global config instance
_config: Optional[Config] = None


def get_config() -> Config:
    """Get the global configuration instance."""
    global _config
    if _config is None:
        _config = Config.load()
    return _config


def init_config(path: str = "config.yaml") -> Config:
    """Initialize configuration from file."""
    global _config
    _config = Config.load(path)
    return _config


# Phase 1a-f6: where Mei's memory database is. Every open of it (the agent's
# connection, the read-only /graph viewer) and /wipe's delete resolve it here:
# MEI_KUZU_DIR when set (not empty), else the config's kuzu.database_path.
# Read on every call and never saved to config.yaml (Config.save writes the
# kuzu section), like MEI_LOG_DIR for the log folder (Mei/core/run_logger.py,
# logs_dir). The tests point both variables into each test's tmp_path
# (tests/conftest.py). harness/mei_runner.py's --kuzu-dir sets MEI_KUZU_DIR
# as well as the config, so it wins over an inherited MEI_KUZU_DIR.
KUZU_DIR_ENV = "MEI_KUZU_DIR"


def kuzu_database_path(config: Optional[Config] = None) -> str:
    """The memory database's path: MEI_KUZU_DIR when set (not empty), else
    kuzu.database_path of `config` (default: the live config)."""
    return os.environ.get(KUZU_DIR_ENV) or (config or get_config()).kuzu.database_path
