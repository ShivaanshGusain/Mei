from typing import Optional, Dict, Any, List
from datetime import datetime
import time
import json

from .events import EventType, Event, emit, subscribe
from ..action.executor import get_executor
from ..action.context import ExecutionContext

from ..cognition.intent import get_intent_extractor
from ..cognition.planning.microplanner import get_microplanner
from ..cognition.planning.evaluator import check_step, step_evidence, attempt_is_verified
from ..cognition.fs_request import LEGACY_CREATE_TOOL, create_type_mismatch
from ..perception.System.windows import WindowManager
from .config import get_config, ActionResult
from .task import IntentSequence, StepExecutionStatus, IntentStep
from .cancellation import get_cancellation_token
from .state import get_state_machine, AgentState

from ..memory.graph import find_matching_goal, get_procedure
from ..security.permission import USER_DECISION_CODES, strip_model_consent

_pipeline_active: bool = False
_processed_count: int = 0
_last_processed: Optional[str] = None

# ── Gatekeeping thresholds ────────────────────────────────────────────────────
TIER1_CONFIDENCE: float = 0.95
TIER1_STABILITY:  float = 0.75
TIER1_VERIFIED_RATIO: float = 0.75  # of Tier1-eligible replays, how many had real verification evidence
TIER2_CONFIDENCE: float = 0.80
TIER2_STABILITY:  float = 0.50


def _get_tier(confidence: float, stability: float, verified_total: int, verified_reliability: float,
              allow_tier1: bool = False) -> int:
    """
    Gatekeeping matrix:

    Gate 1 (Intent Match): confidence — how well the command matches stored memory.
    Gate 2 (Volatility):   stability  — how safe it is to replay the sequence blind.
    Gate 3 (Verified reliability): an EMA (same decay as `stability_score`) over
        only the attempts where a real domain-specific check confirmed the
        outcome, not just "no error". Deliberately not a lifetime ratio — a
        goal that was reliable for months and then starts failing needs this
        to actually drop, not get outvoted by a large historical numerator.

    Tier 1: confidence ≥ 0.95 AND stability ≥ 0.75 AND verified_reliability ≥ 0.75
            (with at least one verified attempt on record) → full bypass
            Only with allow_tier1 (kuzu.enable_tier1_replay, off by default
            until Phase 5): stored literals can be wrong (F6), so a goal that
            would qualify runs as Tier 2 instead.
    Tier 2: confidence ≥ 0.80 OR  stability ≥ 0.50  → skip intent LLM, planner executes
    Tier 3: everything else                          → full decompose (intent + planner)

    Tier 3 is unreachable with the default bypass_confidence_threshold (0.85):
    find_matching_goal returns only matches above it, and all of them pass
    TIER2_CONFIDENCE (0.80). Left as is until Phase 5 (verify_macro has never
    run in production; fresh decomposition is the fallback).
    """
    if (allow_tier1 and confidence >= TIER1_CONFIDENCE and stability >= TIER1_STABILITY
            and verified_total > 0 and verified_reliability >= TIER1_VERIFIED_RATIO):
        return 1
    if confidence >= TIER2_CONFIDENCE or stability >= TIER2_STABILITY:
        return 2
    return 3


def _normalize_command(text) -> str:
    """A command as the exact-repeat check compares it: only leading, trailing
    and repeated whitespace is ignored. Case and punctuation count, because
    Tier 2 hints replay the stored literals: "type Hello World" must not
    replay as "type hello world"."""
    return " ".join(str(text or "").split())


def _actions_to_intent_steps(actions: list) -> List[IntentStep]:
    """Convert stored Action dicts (from get_procedure) to IntentStep objects."""
    steps = []
    for i, a in enumerate(actions):
        try:
            params = json.loads(a.get("parameters_json", "{}") or "{}")
        except (json.JSONDecodeError, TypeError):
            params = {}
        # Episodes stored before 1a.5 carry delete_path's model-made confirm=true:
        # not consent, so not a STEP PARAMETERS hint either.
        strip_model_consent(a.get("tool_name", ""), params)
        if a.get("tool_name") == LEGACY_CREATE_TOOL and isinstance(params, dict):
            # The stored is_dir was the model's guess (wrong in ~half of folder
            # runs, F5/F6), and create_folder / create_file take no is_dir:
            # don't show it to the planner as a STEP PARAMETERS hint.
            params.pop("is_dir", None)

        steps.append(IntentStep(
            step_id=i + 1,
            description=a.get("step_description") or a.get("tool_name", "unknown"),
            expected_output=a.get("step_expected_output") or "",
            domain=a.get("step_domain") or "unknown",
            target=None,
            parameters=params,
        ))
    return steps


def process_user_command(text: str, context: ExecutionContext) -> bool:
    success = _do_process_user_command(text, context)
    if success:
        from ..core.events import emit, EventType
        emit(EventType.PLAN_COMPLETED, source="Pipeline",
             execution_id=context.get_variable("execution_id", ""),
             duration_ms=context.elapsed_time_ms() if hasattr(context, "elapsed_time_ms") else 0.0,
             success=True)
    return success

def _do_process_user_command(text: str, context: ExecutionContext) -> bool:
    extractor = get_intent_extractor()
    planner   = get_microplanner()
    executor  = get_executor()
    state     = get_state_machine()

    context.mark_command_start()
    context.reset_command_state()
    state.set_state(AgentState.THINKING)

    if not (getattr(get_config(), "kuzu", None) and get_config().kuzu.enable_graph_memory):
        # Graph memory disabled — always decompose
        sequence = extractor.decompose(text)
        if not sequence or not sequence.steps:
            print(f"[Pipeline] Could not decompose: '{text}'")
            state.set_state(AgentState.IDLE)
            return False
        print(f"[Pipeline] Starting execution loop for: {text}")
        state.set_state(AgentState.PLANNING)
        return planner.execute_sequence(sequence, context)

    # ── Phase 1: Memory pre-flight ────────────────────────────────────────────
    # 1a.6: until Phase 5, a remembered goal is used only for a repeat of its
    # own command. Tier 2 prompts show the stored step text and parameters,
    # never the new command, so a similar command (report_2024 vs report_2025)
    # would redo the old one. Only a real False in config turns this off.
    exact_only = getattr(get_config().kuzu, "replay_exact_command_only", True) is not False
    threshold = get_config().kuzu.bypass_confidence_threshold
    if exact_only:
        # 1a-f5 (F9): the embedder lowercases, so "Create a folder ..." and
        # "create a folder ..." tie and the newer one ranks first. An exact
        # repeat among the matches is used before memory gives up.
        wanted = _normalize_command(text)
        candidate = find_matching_goal(
            text, threshold, prefer=lambda goal: _normalize_command(goal.get("raw_command")) == wanted)
    else:
        candidate = find_matching_goal(text, threshold)
    print(f"[Pipeline] Memory lookup: candidate={candidate}")

    if (candidate and exact_only
            and _normalize_command(candidate.get("raw_command")) != _normalize_command(text)):
        print(f"[Pipeline] Memory match is a different command "
              f"({candidate.get('raw_command')!r}); decomposing fresh.")
        candidate = None

    if candidate:
        context.set_variable("matched_goal_id", candidate["id"])
        actions    = get_procedure(candidate["id"])
        confidence = float(candidate.get("confidence", 0.0))
        stability  = float(candidate.get("stability_score") or 0.5)
        verified_total       = int(candidate.get("verified_total_count") or 0)
        verified_reliability = float(candidate.get("verified_reliability") or 0.5)
        # 1a.6: blind replay only when config turns it on (a real True).
        tier1_allowed = getattr(get_config().kuzu, "enable_tier1_replay", False) is True
        tier       = _get_tier(confidence, stability, verified_total, verified_reliability,
                               allow_tier1=tier1_allowed)
        if not tier1_allowed and _get_tier(confidence, stability, verified_total,
                                           verified_reliability, allow_tier1=True) == 1:
            print("[Pipeline] Tier 1 replay is off (kuzu.enable_tier1_replay=false); using Tier 2.")

        print(f"[Pipeline] Memory: confidence={confidence:.4f}, "
              f"stability={stability:.3f}, verified_reliability={verified_reliability:.3f} "
              f"(n={verified_total}) -> TIER {tier}")

        if actions:
            # ── TIER 1: Full bypass — direct execution, no LLM calls ─────────
            if tier == 1:
                emit(EventType.MEMORY_PLAN_FOUND, source="Pipeline",
                     confidence=confidence, tier=1)
                print(f"[Pipeline] TIER 1 — executing {len(actions)} stored step(s) directly.")
                state.set_state(AgentState.EXECUTING)

                intent_steps = _actions_to_intent_steps(actions)
                succeeded    = []   # list of (tool_name, params, result)
                evidences    = []   # step_evidence per succeeded step (1a.6)

                for i, (action, intent_step) in enumerate(zip(actions, intent_steps)):
                    tool_name = action.get("tool_name", "")
                    try:
                        params = json.loads(action.get("parameters_json", "{}") or "{}")
                    except (json.JSONDecodeError, TypeError):
                        params = {}
                    # A stored confirm=true (pre-1a.5) is not consent; the
                    # executor would drop it too, but not before this print.
                    strip_model_consent(tool_name, params)

                    print(f"[Pipeline] Tier1 step {i+1}/{len(actions)}: "
                          f"{tool_name}({params})")

                    # Cancellation check before each direct execution
                    if get_cancellation_token().is_cancelled:
                        emit(EventType.PLAN_FAILED, source="Pipeline", reason="cancelled")
                        state.set_state(AgentState.IDLE)
                        return False

                    # 1a.8: a stored create call whose type contradicts its own
                    # step text (a legacy is_dir guess, F5/F6) is refused before
                    # it writes anything, and goes to heal like any failure.
                    mismatch = create_type_mismatch(intent_step, tool_name, params)
                    result = (ActionResult(success=False, error=mismatch, error_code="type_mismatch")
                              if mismatch else executor.execute_single_action(tool_name, params, context))
                    is_ok, reason, checked = check_step(intent_step, result, context, action=tool_name)

                    if result.success and is_ok:
                        succeeded.append((tool_name, params, result))
                        evidences.append(step_evidence(result, checked, reason))

                        # Keep context current for env_state injection
                        completed = context.get_variable("completed_steps", [])
                        completed.append(f"{tool_name}({params})")
                        context.set_variable("completed_steps", completed)
                        if context.current_window:
                            context.set_variable("current_window_title",
                                                  context.current_window.title)
                        emit(EventType.PLAN_STEP_COMPLETED, source="Pipeline",
                             action=tool_name, parameters=params,
                             method_used=result.method_used or "direct",
                             duration_ms=0, data=result.data)
                    else:
                        # Self-heal: hand failed step + remaining to planner
                        print(f"[Pipeline] Tier 1 step {i+1} failed "
                              f"({reason}). Triggering self-heal.")
                        emit(EventType.PLAN_STEP_FAILED, source="Pipeline",
                             action=tool_name, parameters=params, error=reason)

                        if result.error_code in USER_DECISION_CODES:
                            # 1a.5: the user declined (or could not be asked).
                            # That is no evidence the stored procedure broke,
                            # and healing would only ask again or look for
                            # another way to do it. Stop the command.
                            emit(EventType.PLAN_FAILED, source="Pipeline",
                                 reason=result.error, error=result.error)
                            state.set_state(AgentState.IDLE)
                            return False

                        # A blindly-replayed goal just failed — this MUST count
                        # against its reliability, or a goal that broke (e.g. the
                        # target website changed) keeps its Tier 1 trust forever.
                        try:
                            from ..memory.graph.procedural import update_goal_stats
                            update_goal_stats(
                                candidate["id"], success=False,
                                duration_ms=context.elapsed_time_ms(),
                                verified=attempt_is_verified([], failed=True),
                            )
                        except Exception as e:
                            print(f"[Pipeline] Failed to record Tier 1 failure stats: {e}")

                        remaining = intent_steps[i:]  # include the failed step
                        # Note: no explicit EXECUTING->PLANNING transition here —
                        # it's not in the allowed_transitions graph (self-healing
                        # counts as continuing to execute); heal_from_failure()
                        # hands off into execute_sequence(), which manages its
                        # own EXECUTING/IDLE/ERROR transitions.
                        return planner.heal_from_failure(
                            succeeded_steps=succeeded,
                            failed_step_index=i,
                            failed_tool=tool_name,
                            failed_params=params,
                            failure_reason=reason,
                            remaining_intent_steps=remaining,
                            original_command=text,
                            context=context,
                        )

                # All steps executed successfully — commit episode
                step_records = [
                    {
                        "action":               tool,
                        "parameters":           params,
                        "success":              True,
                        "duration_ms":          0,
                        "data":                 r.data,
                        "method_used":          r.method_used or "direct",
                        "step_description":     s.description,
                        "step_domain":          s.domain,
                        "step_expected_output": s.expected_output,
                        "evidence":             ev,
                    }
                    for (tool, params, r), s, ev in zip(succeeded, intent_steps, evidences)
                ]
                planner._commit_to_graph(
                    IntentSequence(
                        raw_command=text,
                        steps=intent_steps,
                        is_verified_macro=True,
                        source_goal_id=candidate["id"],
                        confidence=confidence,
                    ),
                    step_records,
                    0,
                    context,
                )
                state.set_state(AgentState.IDLE)
                return True

            # ── TIER 2: Skip intent LLM, planner regenerates tool calls ──────
            elif tier == 2:
                emit(EventType.MEMORY_PLAN_FOUND, source="Pipeline",
                     confidence=confidence, tier=2)
                print(f"[Pipeline] TIER 2 — skipping intent LLM, "
                      f"planner executes {len(actions)} stored step(s).")
                intent_steps = _actions_to_intent_steps(actions)
                sequence = IntentSequence(
                    raw_command=text,
                    steps=intent_steps,
                    is_verified_macro=True,
                    source_goal_id=candidate["id"],
                    confidence=confidence,
                )
                print(f"[Pipeline] Starting execution loop for: {text}")
                state.set_state(AgentState.PLANNING)
                return planner.execute_sequence(sequence, context)

            # ── TIER 3 from memory: verify_macro then planner ─────────────────
            else:
                emit(EventType.MEMORY_PLAN_FOUND, source="Pipeline",
                     confidence=confidence, tier=3)
                print(f"[Pipeline] TIER 3 (memory) — running verify_macro.")
                sequence = extractor.verify_macro(text, candidate, actions)
                if sequence:
                    print(f"[Pipeline] Starting execution loop for: {text}")
                    state.set_state(AgentState.PLANNING)
                    return planner.execute_sequence(sequence, context)
                # verify_macro rejected — fall through to decompose
                print(f"[Pipeline] verify_macro rejected macro, decomposing fresh.")

    # ── Phase 2: No memory match or macro rejected — full decompose ───────────
    # Every branch that uses the remembered goal returns above, so it is not used
    # here (verify_macro rejected it, or it had no stored steps). Without this,
    # the new command's outcome was recorded against that goal and its own
    # episode was never stored.
    context.set_variable("matched_goal_id", None)
    emit(EventType.MEMORY_PLAN_NOT_FOUND, source="Pipeline")
    sequence = extractor.decompose(text)

    if not sequence or not sequence.steps:
        print(f"[Pipeline] Could not decompose: '{text}'")
        state.set_state(AgentState.IDLE)
        return False

    print(f"[Pipeline] Starting execution loop for: {text}")
    state.set_state(AgentState.PLANNING)
    return planner.execute_sequence(sequence, context)


def _on_transcription_complete(event: Event) -> None:
    """Called when speech is transcribed to text."""
    global _processed_count, _last_processed

    if not _pipeline_active:
        return

    text = None
    if hasattr(event, 'data') and isinstance(event.data, dict):
        text = event.data.get('text', '').strip()

    if not text:
        return

    if text == _last_processed:
        return
    _last_processed = text

    print(f"\n{'='*50}")
    print(f"[Pipeline] Received: \"{text}\"")
    print(f"{'='*50}")

    executor = get_executor()
    context  = getattr(executor, '_current_context', None)
    if not context:
        context = ExecutionContext.empty()
        from ..memory.working import get_working_memory
        session_id = get_working_memory()._session_id
        if session_id:
            context.set_variable("session_id", session_id)
        executor._current_context = context

    process_user_command(text, context)
    _processed_count += 1


def start_pipeline() -> None:
    """Subscribe to events and start the pipeline.
    
    Models are loaded lazily on first use. The GPU swap mechanism in
    engine.py ensures only one model occupies VRAM at a time, preventing
    OOM crashes on laptops with limited GPU memory.
    """
    global _pipeline_active, _processed_count, _last_processed

    if _pipeline_active:
        print("[Pipeline] Already running.")
        return

    subscribe(EventType.TRANSCRIBE_COMPLETED, _on_transcription_complete)

    _pipeline_active = True
    _processed_count = 0
    _last_processed  = None

    print("[Pipeline] Started: Transcription -> Intent -> MicroPlanner -> Execute")
    print("[Pipeline] Models will load on first use (GPU swap enabled).")


def stop_pipeline() -> None:
    """Stop processing new transcriptions."""
    global _pipeline_active
    _pipeline_active = False
    print(f"[Pipeline] Stopped. Processed {_processed_count} commands this session.")


def get_pipeline_status() -> Dict[str, Any]:
    """Return pipeline health info."""
    return {
        'active':          _pipeline_active,
        'processed_count': _processed_count,
        'last_processed':  _last_processed,
        'intent_parser':   get_intent_extractor() is not None,
        'planner':         get_microplanner() is not None,
    }


def process_text(text: str) -> None:
    if not _pipeline_active:
        print("[Pipeline] Not active. Call start_pipeline() first.")
        return

    event = Event(
        type=EventType.TRANSCRIBE_COMPLETED,
        source='manual',
        data={'text': text}
    )
    _on_transcription_complete(event)


__all__ = [
    'start_pipeline',
    'stop_pipeline',
    'get_pipeline_status',
    'process_text',
    'process_user_command',
]
