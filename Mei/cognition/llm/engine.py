""" Computation cost check """
import tracemalloc
try:
    import pynvml
    pynvml.nvmlInit()
    VRAM_TRACKING = True
except ImportError:
    VRAM_TRACKING = False
    print("pynvml not installed. Skipping VRAM tracking.")

# Start tracking System RAM immediately when the module loads
tracemalloc.start()
#---------------------

from llama_cpp import Llama, LogitsProcessorList
from llama_cpp.llama_grammar import LlamaGrammar

from ...core.config import get_config
from ...core.events import emit, subscribe, EventType
from .tool_schema import build_tool_call_schema, grammar_mode
from .json_stream import first_json_value_end
from typing import List, Dict, Optional, Any, Union

import threading
import json
import os
import sys
import ctypes
import logging
import importlib


# ── llama.cpp and the console (Phase 1a-f1) ──────────────────────────────────
# With verbose=False, llama-cpp-python 0.3.4 wraps backend init and EVERY model
# load in _utils.suppress_stdout_stderr (llama.py:201, _internals.py:50), which
# os.dup2()s NUL onto fds 1 and 2 for the whole process (_utils.py:37-38).
# Textual's output thread keeps writing the screen to sys.__stdout__ (fd 1);
# on Windows that write fails with WinError 1, the thread dies and the TUI
# freezes for good (F5, logs/run_20261216_131231.log). So Mei makes that
# context manager a no-op, once, at import, and routes llama.cpp's own log
# (llama_log_set) through Python logging to sys.stderr, which is the run
# logger's tee (run log + trace pane in the TUI, console + run log headless).
# verbose=False still keeps llama-cpp-python's Python-level prints quiet.
# Accepted side effect: llama.cpp C code that writes straight to fd 2 on an
# error path, bypassing llama_log_set (e.g. gguf_init_from_file's "invalid
# magic characters" for a file that is not a GGUF; seen with 0.3.4's CPU
# build), now reaches the console (in the TUI, over the screen Textual draws)
# instead of NUL. Error paths only, and Mei's own "Failed to load model [...]"
# line, printed to sys.stdout, still reaches the run log.
_llama_log = logging.getLogger("Mei.llama_cpp")

# ggml_log_level of the vendored llama.cpp (site-packages/include/ggml.h:560):
# NONE 0, DEBUG 1, INFO 2, WARN 3, ERROR 4, CONT 5 (continues the previous
# message). llama_cpp/_logger.py maps an older enum (INFO 1 .. DEBUG 4), so its
# own callback shows WARN lines but hides ERROR lines when not verbose.
_GGML_LOG_LEVELS = {0: logging.INFO, 1: logging.DEBUG, 2: logging.INFO,
                    3: logging.WARNING, 4: logging.ERROR}
_GGML_LOG_CONT = 5


def _llm_verbose() -> bool:
    """MEI_LLM_VERBOSE=1: llama.cpp prints its buffer sizes, graph splits and
    per-call timings (experiments only; noisy). Read per model load."""
    return os.environ.get("MEI_LLM_VERBOSE") == "1"


# llama.cpp seeds are uint32.
_SEED_MAX = 0xFFFFFFFF


def _llm_seed(environ=None) -> Optional[int]:
    """MEI_LLM_SEED: the sampling seed of every model Mei loads (Phase 1b-09;
    the harness's --seed/--seeds set it for a run). Read per model load.
    Unset or blank: None, and Llama() is called exactly as before (its own
    default seed). An integer 0..4294967295 is passed as Llama(seed=) and
    reported in LLM_LOADED. Anything else raises ValueError naming the
    variable: a mistyped seed must fail the load, not run unseeded (as for
    MEI_INTENT_*).

    Why a seed matters: llama-cpp-python 0.3.4 draws each call's sampling seed
    from random.Random(<the model's seed>) (llama.py _create_completion), so a
    fresh process repeats itself under any one seed; different seeds need this
    variable. In 0.3.4, Llama(seed=0) means its default seed (``seed or
    LLAMA_DEFAULT_SEED``), so seed 0 samples as an unseeded run does."""
    env = os.environ if environ is None else environ
    raw = env.get("MEI_LLM_SEED")
    if raw is None or not raw.strip():
        return None
    try:
        seed = int(raw.strip())
    except ValueError:
        seed = None
    if seed is None or not 0 <= seed <= _SEED_MAX:
        raise ValueError(f"MEI_LLM_SEED={raw!r}: use a whole number from 0 to {_SEED_MAX}")
    return seed


class _StderrNow(logging.Handler):
    """Writes a record to whatever sys.stderr is at that moment (like logging's
    last-resort handler): the run logger's tee, never a file descriptor."""
    _mei_llama_stderr = True   # marks the one handler Mei adds to _llama_log

    def emit(self, record) -> None:
        try:
            sys.stderr.write(self.format(record) + "\n")
        except Exception:
            pass


class _LlamaLogRouter:
    """llama.cpp's log callback: joins the pieces C sends into lines and logs
    each line on _llama_log at its llama.cpp level (MEI_LLM_VERBOSE=1: all of
    them; otherwise warnings and errors)."""

    def __init__(self, logger: logging.Logger):
        self._logger = logger
        self._lock = threading.Lock()
        self._buf = ""
        self._level = logging.INFO

    def __call__(self, level, text, user_data) -> None:
        # Called from C: an exception can't propagate (ctypes would print it).
        try:
            self.feed(level, text)
        except Exception:
            pass

    def feed(self, level: int, text) -> None:
        if isinstance(text, bytes):
            text = text.decode("utf-8", errors="replace")
        lines = []
        with self._lock:
            if level != _GGML_LOG_CONT:
                if self._buf:            # a new message ends an unfinished line
                    lines.append((self._level, self._buf))
                    self._buf = ""
                self._level = _GGML_LOG_LEVELS.get(level, logging.INFO)
            self._buf += text or ""
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                lines.append((self._level, line))
        for lvl, line in lines:
            if line.strip():
                self._logger.log(lvl, line.rstrip())

    def flush(self) -> None:
        """Log a line C left unfinished (called after each model load)."""
        with self._lock:
            line, self._buf = self._buf, ""
        if line.strip():
            self._logger.log(self._level, line.rstrip())


def _no_fd_swap_enter(self):
    return self


def _no_fd_swap_exit(self, *exc_info):
    return None   # never swallows an exception


def _guard_llama_fds(utils_mod, *users) -> bool:
    """Make utils_mod.suppress_stdout_stderr a no-op for every module that uses
    it. False (nothing patched) when the library no longer looks like 0.3.4:
    the class is gone, or a module that loads models (llama, _internals) no
    longer uses that very class."""
    cls = getattr(utils_mod, "suppress_stdout_stderr", None)
    if not isinstance(cls, type) or not callable(getattr(cls, "__enter__", None)):
        return False
    if not users or any(getattr(m, "suppress_stdout_stderr", None) is not cls for m in users):
        return False
    cls.__enter__ = _no_fd_swap_enter
    cls.__exit__ = _no_fd_swap_exit
    return True


def _install_llama_output_guard():
    """Once per process (idempotent): stop llama-cpp-python from swapping the
    console's file descriptors and route llama.cpp's log to _llama_log.
    Returns (fds guarded, the router or None)."""
    if not any(getattr(h, "_mei_llama_stderr", False) for h in _llama_log.handlers):
        _llama_log.addHandler(_StderrNow())
    _llama_log.propagate = False          # the TUI's root handler would repeat it
    _llama_log.setLevel(logging.DEBUG if _llm_verbose() else logging.WARNING)

    lib = sys.modules.get("llama_cpp")   # imported above (a stub in some tests)
    try:
        guarded = _guard_llama_fds(importlib.import_module("llama_cpp._utils"),
                                   importlib.import_module("llama_cpp.llama"),
                                   importlib.import_module("llama_cpp._internals"))
        why = "_utils.suppress_stdout_stderr is missing or not the one llama.py and _internals.py use"
    except Exception as e:                # a stub llama_cpp, another package layout
        guarded, why = False, f"{type(e).__name__}: {e}"
    if not guarded:
        _llama_log.warning("[LLMEngine] can't stop llama-cpp-python %s from redirecting stdout/stderr (%s); "
                           "models load with verbose=True instead",
                           getattr(lib, "__version__", "?"), why)
    try:
        # Kept on the llama_cpp module as well as here: llama.cpp holds a raw
        # pointer to the callback, which must outlive any re-import of this module.
        router = getattr(lib, "_mei_log_router", None)
        if router is None:
            router = _LlamaLogRouter(_llama_log)
            callback = lib.llama_log_callback(router)
            lib.llama_log_set(callback, ctypes.c_void_p(0))
            lib._mei_log_router, lib._mei_log_callback = router, callback
    except Exception as e:
        router = None
        _llama_log.warning("[LLMEngine] llama.cpp's log stays with llama-cpp-python's own callback "
                           "(prints to sys.stderr): %s: %s", type(e).__name__, e)
    return guarded, router


# True: llama-cpp-python can't swap fds 1/2 any more, so models load with
# verbose=False. False (another library version, or a stub): verbose=True.
_LLAMA_FDS_GUARDED, _llama_log_router = _install_llama_output_guard()
_llama_log_callback = getattr(sys.modules.get("llama_cpp"), "_mei_log_callback", None)


def _flush_llama_log() -> None:
    if _llama_log_router is not None:
        _llama_log_router.flush()


# KV-cache element types Mei accepts for Phi: ggml_type ids for Llama(type_k=,
# type_v=) (llama_cpp.GGML_TYPE_F16 = 1, GGML_TYPE_Q8_0 = 8 in 0.3.4). Literal
# ints, not imports: tests/test_json_stream.py runs this module against a stub
# llama_cpp that has no GGML_TYPE_* names.
_KV_TYPES = {"f16": 1, "q8_0": 8}
_BOOL_STRINGS = {"1": True, "true": True, "0": False, "false": False}


def intent_context_options(llm_cfg, environ=None) -> Dict[str, Any]:
    """Phi's llama.cpp context options: config.yaml (llm.intent_context_length,
    intent_type_k, intent_type_v, intent_flash_attn, intent_n_ubatch),
    overridden per process by MEI_INTENT_CTX, MEI_INTENT_KV_TYPE ("q8_0" = K
    and V, "q8_0,f16" = K,V), MEI_INTENT_FLASH_ATTN (0/1) and
    MEI_INTENT_N_UBATCH. The overrides are for A/B runs: they are read here, at
    load time, and never written into config (Config.save cannot persist them).
    An empty variable counts as unset.

    Raises ValueError naming the bad setting: a mistyped A/B arm must fail the
    load, not silently run the baseline (unlike grammar_mode(), which falls
    back). n_ctx above 4096 is allowed but changes Phi's numerics (LongRoPE
    factors past rope.scaling.original_context_length = 4096).
    """
    env = os.environ if environ is None else environ

    def setting(var, cfg_key):
        """(value, its name): the environment variable if set, else llm.<cfg_key>."""
        raw = env.get(var)
        if raw is not None and raw.strip():
            return raw.strip().lower(), var
        return getattr(llm_cfg, cfg_key), f"llm.{cfg_key}"

    def as_int(value, name):
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, str):
            try:
                return int(value.strip())
            except ValueError:
                pass
        raise ValueError(f"{name}={value!r} is not an integer")

    def as_flag(value, name):
        if isinstance(value, bool):
            return value
        key = str(value).strip().lower()
        if key not in _BOOL_STRINGS:
            raise ValueError(f"{name}={value!r}: use 0 or 1 (false or true)")
        return _BOOL_STRINGS[key]

    n_ctx, ctx_src = setting("MEI_INTENT_CTX", "intent_context_length")
    n_ctx = as_int(n_ctx, ctx_src)
    n_ubatch, ubatch_src = setting("MEI_INTENT_N_UBATCH", "intent_n_ubatch")
    n_ubatch = as_int(n_ubatch, ubatch_src)
    flash_attn, fa_src = setting("MEI_INTENT_FLASH_ATTN", "intent_flash_attn")
    flash_attn = as_flag(flash_attn, fa_src)

    kv_raw = (env.get("MEI_INTENT_KV_TYPE") or "").strip().lower()
    if kv_raw:
        parts = [x.strip() for x in kv_raw.split(",")]
        if len(parts) == 1:
            parts = parts * 2
        if len(parts) != 2:
            raise ValueError(f"MEI_INTENT_KV_TYPE={kv_raw!r}: use 'f16', 'q8_0' or '<k>,<v>'")
        type_k, type_v, kv_src = parts[0], parts[1], "MEI_INTENT_KV_TYPE"
    else:
        type_k = str(llm_cfg.intent_type_k).strip().lower()
        type_v = str(llm_cfg.intent_type_v).strip().lower()
        kv_src = "llm.intent_type_k/intent_type_v"

    for t in (type_k, type_v):
        if t not in _KV_TYPES:
            raise ValueError(f"{kv_src}: KV type {t!r} not supported; use one of {sorted(_KV_TYPES)}")
    if type_v != "f16" and not flash_attn:
        raise ValueError(f"{kv_src}: a quantized V cache ({type_v}) needs flash attention "
                         "(llama.cpp: 'V cache quantization requires flash_attn'); "
                         "set MEI_INTENT_FLASH_ATTN=1 or llm.intent_flash_attn: true")
    if n_ctx < 512:
        raise ValueError(f"{ctx_src}={n_ctx}: intent n_ctx must be at least 512 "
                         "(the intent prompt alone is ~1,100 tokens)")
    if not 1 <= n_ubatch <= 512:
        raise ValueError(f"{ubatch_src}={n_ubatch}: intent n_ubatch must be 1..512 "
                         "(Llama's n_batch is 512 and caps it)")
    return {"n_ctx": n_ctx, "type_k": type_k, "type_v": type_v,
            "flash_attn": flash_attn, "n_ubatch": n_ubatch}


def _llama_context_kwargs(opts: Dict[str, Any]) -> Dict[str, Any]:
    """Llama() keyword arguments for the context options above (only those given)."""
    kw = {"n_ctx": opts["n_ctx"]}
    if "type_k" in opts:
        kw.update(type_k=_KV_TYPES[opts["type_k"]], type_v=_KV_TYPES[opts["type_v"]],
                  flash_attn=opts["flash_attn"], n_ubatch=opts["n_ubatch"])
    return kw


def _effective_n_ctx(model, requested: int) -> int:
    """The context size llama.cpp actually created (Llama.n_ctx()). It can be
    larger than the request: llama.cpp 0.3.4 pads n_ctx to a multiple of 32,
    or of 256 with flash attention, and sizes the KV cache and the overflow
    check by the padded value. Falls back to the request when the model can't
    tell (test fakes)."""
    try:
        n = model.n_ctx()
    except Exception:
        return requested
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else requested


# chat()'s last_chat_error when the model did not load; chat_json does not
# retry it (same text as chat_tool_call's last_tool_call_error).
_LOAD_FAILED = "model failed to load"


class LLMEngine:
    
    def __init__(self, model_path: str, name: str = 'default', config=None, **kwargs):
        self._name = name
        self._model_path = model_path
        # config: an explicit Config (tests/test_json_stop_live.py loads the
        # repo's config.yaml); Mei itself uses the global one.
        self.config = config if config is not None else get_config()
        self._model = None
        self._model_loaded = False
        self._load_lock = threading.Lock()
        # Set by chat_tool_call: which grammar mode produced the last answer,
        # and why the last call returned None (if it did).
        self.last_tool_call_mode: Optional[str] = None
        self.last_tool_call_error: Optional[str] = None
        # Set by chat: why the last call returned "" (None if it did not fail).
        self.last_chat_error: Optional[str] = None

        self._context_length = self.config.llm.context_length
        self._max_tokens = self.config.llm.max_tokens
        self._temperature = self.config.llm.temperature
        self._threads = self.config.llm.threads
        
        if self._name == "intent":
            self._gpu_layers = self.config.llm.intent_gpu_layers
            self._context_length = self.config.llm.intent_context_length
        elif self._name == "planner":
            self._gpu_layers = self.config.llm.planner_gpu_layers
            self._context_length = self.config.llm.planner_context_length
        else:
            self._gpu_layers = self.config.llm.gpu_layers
    
    def _context_options(self) -> Dict[str, Any]:
        """This engine's llama.cpp context options. Only Phi ("intent") has
        more than n_ctx; ValueError for a bad MEI_INTENT_* / llm.intent_* value."""
        if self._name == "intent":
            return intent_context_options(self.config.llm)
        return {"n_ctx": self._context_length}

    def _llama_kwargs(self, ctx_opts: Dict[str, Any], seed: Optional[int] = None) -> Dict[str, Any]:
        """Every keyword argument _load_model passes to Llama(). Shared with
        tests/test_json_stop_live.py, so its live load cannot drift from Mei's.
        seed (MEI_LLM_SEED) is passed only when set: unset, the call is the
        same as before the hook."""
        kw = dict(
            model_path=self._model_path,
            n_gpu_layers=self._gpu_layers,
            n_threads=self._threads,
            # MEI_LLM_VERBOSE=1: llama.cpp prints its buffer sizes, graph
            # splits and per-call timings (experiments only; noisy).
            # verbose=False would redirect fds 1/2 if the guard above failed.
            verbose=_llm_verbose() or not _LLAMA_FDS_GUARDED,
            **_llama_context_kwargs(ctx_opts),
        )
        if seed is not None:
            kw["seed"] = seed
        return kw

    def _load_model(self)->bool:
        if self._model_loaded:
            return True
        
        with self._load_lock:
            if self._model_loaded:
                return True
            try:
                # Resolve the context options before swapping anything out, so
                # a bad MEI_INTENT_* value fails without evicting the other model.
                ctx_opts = self._context_options()
                seed = _llm_seed()    # likewise a bad MEI_LLM_SEED
                seeded = {} if seed is None else {"seed": seed}

                # Swap out any other GPU-resident model first
                if self._gpu_layers != 0:
                    _ensure_gpu_exclusive(self._name)

                print(f"Loading Model [{self._name}]: {self._model_path} (GPU Layers: {self._gpu_layers}, "
                      + ", ".join(f"{k} {v}" for k, v in {**ctx_opts, **seeded}.items()) + ")")
                emit(event_type=EventType.LLM_LOADING, source=f"LLMEngine_{self._name}")

                _llama_log.setLevel(logging.DEBUG if _llm_verbose() else logging.WARNING)
                try:
                    self._model = Llama(**self._llama_kwargs(ctx_opts, seed))
                finally:
                    _flush_llama_log()

                self._model_loaded = True
                # Report the n_ctx llama.cpp really uses (it pads the request),
                # and the request too when the two differ.
                requested = ctx_opts["n_ctx"]
                ctx_opts = dict(ctx_opts, n_ctx=_effective_n_ctx(self._model, requested))
                note = ""
                if ctx_opts["n_ctx"] != requested:
                    ctx_opts["requested_n_ctx"] = requested
                    note = f" (n_ctx {ctx_opts['n_ctx']}: llama.cpp padded the requested {requested})"
                print(f"Model [{self._name}] Loaded Successfully{note}")
                emit(EventType.LLM_LOADED, source=f"LLMEngine_{self._name}",
                     n_gpu_layers=self._gpu_layers, **ctx_opts, **seeded)
                return True

            except Exception as e:
                print(f"Failed to load model [{self._name}]: {e}")
                emit(event_type=EventType.ERROR, source=f"LLMEngine_{self._name}", error=str(e), operation="load_model")
                return False
        
    def complete(self, prompt: str, max_tokens: int = None, temperature: float = None, stop: List[str] = None) -> str:
        
        if not self._load_model():
            return ""
        
        max_tokens = max_tokens or self._max_tokens
        temperature = temperature or self._temperature
        stop = stop or []

        try:
            output = self._model(
                prompt=prompt,
                max_tokens=max_tokens,
                temperature=temperature,
                stop=stop,
                echo=False
            )
            return output["choices"][0]['text'].strip()
        except Exception as e:
            emit(EventType.ERROR, source=f"LLMEngine_{self._name}", error=str(e), operation="complete")
            print(f"[{self._name}] chat() failed: {e}")
            return ""
        
    def chat(self, messages: List[Dict[str, str]], system_prompt: str = None, max_tokens: int = None, temperature: float = None,
             stop_at_json_end: bool = False)-> str:
        self.last_chat_error = None
        if not self._load_model():
            self.last_chat_error = _LOAD_FAILED
            return ""
        
        full_messages = []
        if system_prompt:
            full_messages.append({
                "role": "system",
                "content": system_prompt
            })

        full_messages.extend(messages)
        max_tokens = max_tokens or self._max_tokens
        temperature = temperature or self._temperature

        try:
            if stop_at_json_end:
                return self._chat_until_json_end(full_messages, max_tokens, temperature)
            output = self._model.create_chat_completion(
                messages=full_messages,
                max_tokens=max_tokens,
                temperature=temperature
            )

            return output["choices"][0]['message']['content'].strip()
        except Exception as e:
            self.last_chat_error = f"{type(e).__name__}: {e}"
            emit(EventType.ERROR, source=f"LLMEngine_{self._name}", error=str(e), operation="chat")
            print(f"[{self._name}] chat() failed: {e}")
            return ""
    
    def _chat_until_json_end(self, full_messages, max_tokens, temperature) -> str:
        """Generate the reply, ending it as soon as its JSON value is complete.

        A logits processor watches the generated tokens. Once the JSON value that
        starts at the first '[' or '{' is complete (json_stream.py), it forces the
        end-of-sequence token, so the model ends its reply there. This runs inside
        the normal, non-streaming call: the tokens and the text decoding are
        exactly those of a full generation, which only skips what the model would
        have written after the JSON. If the processor never fires (no JSON, or
        the library ignored it), the reply runs to its normal end, as before.
        """
        model = self._model
        state = {"prompt_len": None, "done": False}

        def stop_after_json(input_ids, scores):
            n = len(input_ids)
            if state["prompt_len"] is None:
                state["prompt_len"] = n          # first call: the prompt alone
                return scores
            if not state["done"] and n > state["prompt_len"]:
                last = model.detokenize([int(input_ids[-1])])
                if b"]" in last or b"}" in last:  # a value can only close on a bracket
                    generated = [int(tok) for tok in input_ids[state["prompt_len"]:]]
                    text = model.detokenize(generated).decode("utf-8", errors="ignore")
                    state["done"] = first_json_value_end(text) is not None
            if not state["done"]:
                return scores
            eos = model.token_eos()
            try:
                forced = scores.copy()
                forced.fill(float("-inf"))
            except AttributeError:               # plain sequences (tests)
                forced = [float("-inf")] * len(scores)
            forced[eos] = 0.0
            return forced

        output = model.create_chat_completion(
            messages=full_messages,
            max_tokens=max_tokens,
            temperature=temperature,
            logits_processor=LogitsProcessorList([stop_after_json]),
        )
        choice = output["choices"][0]
        text = choice["message"]["content"]
        if state["done"]:
            print(f"[{self._name}] JSON complete after {first_json_value_end(text)} chars; stopped generation early")
        elif choice.get("finish_reason") == "length" and first_json_value_end(text) is None:
            # llama-cpp-python silently lowers max_tokens to what n_ctx leaves
            # after the prompt (llama.py _create_completion), so this is either
            # limit. Nothing else reports the cut: chat_json may even salvage
            # the first complete object inside it (a cut decomposition array
            # becomes a one-step plan), so it goes into the event stream
            # (events.jsonl, the TUI trace) as well as runner.log.
            msg = f"reply hit the token limit after {len(text)} chars before its JSON closed"
            print(f"[{self._name}] {msg}")
            emit(EventType.ERROR, source=f"LLMEngine_{self._name}", error=msg,
                 operation="chat", reason="length")
        return text.strip()

    def chat_json(self, messages: List[Dict[str, str]], system_prompt: str = None, max_retries: int = 2)->Optional[Union[Dict, List]]:
        json_system = system_prompt if system_prompt else ""
        if "json" not in json_system.lower():
            json_system += "\n\n Respond with valid JSON only. No other text."
        
        for attempt in range(max_retries + 1):
            response = self.chat(messages, json_system, temperature=self._temperature, stop_at_json_end=True)

            if not response:
                # A retry would fail the same way, so stop instead of repeating
                # the identical error: the same prompt cannot fit the context
                # window, and a model that failed to load (a bad MEI_INTENT_*
                # value, or a Llama() failure that would reload the weights each
                # time) fails again. getattr: tests build engines with
                # object.__new__ and patch chat.
                err = getattr(self, "last_chat_error", None) or ""
                if err == _LOAD_FAILED or "exceed context window" in err:
                    break
                continue
        
            try:
                return json.loads(response)
            except json.JSONDecodeError:
                json_str = self._extract_json(response)
                if json_str:
                    try:
                        print(json_str)
                        return json.loads(json_str)
                    except:
                        print(f"[{self._name}] chat() failed: {json.JSONDecodeError}")
                        pass
            print("[LLM] ",response)
            if attempt < max_retries:
                messages = messages + [
                    {"role": "assistant", "content": response},
                    {"role": "user", "content": "This was not valid JSON. Please respond with ONLY a JSON object, no other text."}
                ]

        emit(EventType.ERROR, source=f"LLMEngine_{self._name}", error="Failed to get valid JSON", operation="chat_json")
        print(f"[{self._name}] chat() failed: Failed to get valid JSON")
        return None
    
    def chat_tool_call(
        self,
        messages: List[Dict[str, str]],
        tool_names: List[str],
        system_prompt: str = None,
        tool_schemas: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Optional[Dict]:
        """
        Constrained JSON generation for one tool call.

        Grammar mode comes from MEI_TOOL_GRAMMAR (see tool_schema.py):
          per_tool  — tool name AND that tool's arguments are constrained,
                      plus a no_tool option (default)
          name_only — only the tool name is constrained (original behaviour)
          off       — no grammar, plain chat_json
        per_tool degrades to name_only, then chat_json, if the grammar fails.
        The mode that actually produced the answer is left in
        self.last_tool_call_mode so callers can log silent degradation.
        """
        # Reset per call so a failed load never leaves the previous call's mode.
        self.last_tool_call_mode = None
        self.last_tool_call_error = None
        if not self._load_model():
            self.last_tool_call_error = "model failed to load"
            return None

        requested = grammar_mode()
        chain = {"per_tool": ["per_tool", "name_only"], "name_only": ["name_only"], "off": []}[requested]

        full_messages = []
        if system_prompt:
            full_messages.append({"role": "system", "content": system_prompt})
        full_messages.extend(messages)

        for mode in chain:
            schema = build_tool_call_schema(
                tool_names, tool_schemas, mode=mode,
                allow_no_tool=(requested == "per_tool"),
            )
            try:
                # Build the grammar here rather than via response_format:
                # llama-cpp-python silently swaps an unconvertible schema for
                # plain JSON there, which would leave per_tool unenforced while
                # still reporting it. Building it ourselves makes that raise,
                # so the chain falls through to the next mode honestly.
                grammar = LlamaGrammar.from_json_schema(json.dumps(schema), verbose=False)
            except Exception as e:
                print(f"[{self._name}] chat_tool_call: {mode} grammar failed to build: {e}")
                continue

            # Only a grammar that fails to build degrades to the next mode.
            # A generation that fails (cut off at max_tokens, invalid JSON,
            # runtime error) is not a grammar problem: rerunning it under a
            # weaker grammar would cost another full generation and record the
            # wrong mode. Return None so the planner counts it as unparseable.
            self.last_tool_call_mode = mode
            try:
                output = self._model.create_chat_completion(
                    messages=full_messages,
                    max_tokens=self._max_tokens,
                    temperature=self._temperature,
                    grammar=grammar,
                )
                raw = output["choices"][0]["message"]["content"].strip()
                result = json.loads(raw)
            except Exception as e:
                self.last_tool_call_error = f"{type(e).__name__}: {e}"
                print(f"[{self._name}] chat_tool_call ({mode}) generation failed: {e}")
                return None
            print(f"[{self._name}] chat_tool_call ({mode}): action={result.get('action') if isinstance(result, dict) else None}")
            return result

        self.last_tool_call_mode = "off" if requested == "off" else "fallback_chat_json"
        return self.chat_json(messages=messages, system_prompt=system_prompt, max_retries=1)

    def _extract_json(self,text:str)->Optional[str]:
        """Return the first complete JSON value (object OR array) embedded in text.

        Models often wrap JSON in ```json fences or add commentary after it.
        The old brace-counter only looked for '{', so an array response was cut
        down to its first element (silently dropping every later step), and a
        brace inside a string broke the count. raw_decode parses exactly one
        value and ignores whatever follows it.
        """
        decoder = json.JSONDecoder()
        for i, char in enumerate(text):
            if char in "[{":
                try:
                    _, end = decoder.raw_decode(text, i)
                    return text[i:end]
                except json.JSONDecodeError:
                    continue
        return None
    
    def is_loaded(self) -> bool:
        return self._model_loaded
    
    def preload(self)->bool:
        return self._load_model()
    
    def unload(self)->None:
        if self._model is not None:
            del self._model
            self._model = None
            self._model_loaded = False

            import gc
            gc.collect()
            
            emit(EventType.LLM_UNLOADED, source = "LLMEngine")

    """ ------------------Memory check------------------"""        
    def print_memory_usage(self) -> None:
        """Calculates and prints the peak RAM and current VRAM usage."""
        current_ram, peak_ram = tracemalloc.get_traced_memory()
        
        print("\n" + "=" * 40)
        print(f"💻 MEMORY CONSUMPTION REPORT [{self._name}]")
        print("=" * 40)
        print(f"Peak System RAM: {peak_ram / (1024 * 1024):.2f} MB")
        
        if VRAM_TRACKING:
            try:
                # Get handle for the first GPU (index 0)
                gpu_handle = pynvml.nvmlDeviceGetHandleByIndex(0) 
                memory_info = pynvml.nvmlDeviceGetMemoryInfo(gpu_handle)
                print(f"Total GPU VRAM Used: {memory_info.used / (1024 * 1024):.2f} MB")
            except Exception as e:
                print(f"Failed to read VRAM: {e}")
        print("=" * 40 + "\n")
# _engine_instance:Optional[LLMEngine] = None

_engines: Dict[str, LLMEngine] = {}
_gpu_residents: Dict[str, Any] = {}   # non-LLMEngine GPU consumers, e.g. VisualAnalyzer
_swap_lock = threading.Lock()
_active_gpu_engine: Optional[str] = None   # name of the engine currently loaded on GPU


def register_gpu_resident(name: str, resident: Any) -> None:
    """
    Let a non-LLMEngine GPU consumer (VisualAnalyzer's YOLO+Florence2) share
    the same one-model-at-a-time VRAM policy as the LLM engines. `resident`
    just needs `.is_loaded()` and `.unload()` methods.

    Without this, the visual fallback's models stayed GPU-resident forever
    once loaded — nothing ever evicted them, so they permanently ate into the
    same 4GB budget the LLM engines swap in and out of, causing fragmentation
    and OOM hangs on smaller GPUs.
    """
    _gpu_residents[name] = resident


def _ensure_gpu_exclusive(requester_name: str) -> None:
    """Unload any other GPU-resident model before `requester_name` loads.

    On a 4 GB laptop GPU the Phi-3.5 intent model (2.6 GB weights + 2.3 GB
    KV-cache) already saturates VRAM.  Loading a second model simultaneously
    causes a native crash.  This function enforces a strict one-model-at-a-time
    policy: it unloads whatever is currently resident before the new model loads.
    """
    global _active_gpu_engine

    with _swap_lock:
        if _active_gpu_engine and _active_gpu_engine != requester_name:
            other = _engines.get(_active_gpu_engine) or _gpu_residents.get(_active_gpu_engine)
            if other and other.is_loaded():
                print(f"[LLMEngine] Swapping out '{_active_gpu_engine}' "
                      f"to make room for '{requester_name}'")
                other.unload()
        _active_gpu_engine = requester_name


def get_llm_engine(name: str = "default")->LLMEngine:
    global _engines

    if name not in _engines:
        config = get_config()
        if name == "intent":
            path = config.llm.intent_model_path
        elif name == "planner":
            path = config.llm.planner_model_path
        else:
            path = config.llm.model_path
        _engines[name] = LLMEngine(model_path=path, name=name)

    return _engines[name]

