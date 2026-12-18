import json
from typing import Optional, Dict, Any, List
from datetime import datetime

from ...core.task import IntentSequence, StepExecutionStatus
from ...core.events import emit, EventType
from ...core.cancellation import get_cancellation_token
from ..llm.engine import get_llm_engine
from ..llm.tool_schema import NO_TOOL_ACTION, tool_call_system_prompt
from ..fs_request import create_type_mismatch
from ..verify_step import confirmed_by_previous_step
from ...security.tool_policy import shell_step_refusal
from .prompt_builder import build_step_prompt
from .evaluator import check_step, step_evidence, attempt_is_verified, observation_verdict
from ...action.executor import get_executor
from ...action.context import ExecutionContext
from ...core.state import get_state_machine, AgentState
from ...security.permission import USER_DECISION_CODES

class MicroPlanner:
    def __init__(self):
        self._llm = get_llm_engine("planner")
        self._executor = get_executor()
    def _sanitize_data(self, data: Any) -> Any:
        """Recursively convert non-serializable types to strings."""
        if isinstance(data, dict):
            return {k: self._sanitize_data(v) for k, v in data.items()}
        elif isinstance(data, (list, tuple)):
            return [self._sanitize_data(v) for v in data]
        elif isinstance(data, set):
            return list(data)
        elif isinstance(data, (str, int, float, bool)) or data is None:
            return data
        else:
            return str(data)

    def _report_attempt(self, step, attempt: int, outcome: str, tool_call, tool_names,
                        grammar_used, **extra) -> None:
        """One TOOL_CALL_PROPOSED event per planner attempt, whatever happened to it.

        PLAN_STEP_COMPLETED only covers the winning call; this is what lets the
        harness score first-attempt accuracy, abstentions and blocked calls.
        """
        call = tool_call if isinstance(tool_call, dict) else {}
        emit(EventType.TOOL_CALL_PROPOSED, source="MicroPlanner",
             step_id=step.step_id, step_description=step.description,
             attempt=attempt, outcome=outcome, grammar_mode=grammar_used,
             tool_names=list(tool_names or []),
             action=call.get("action"),
             parameters=self._sanitize_data(call.get("parameters", {})),
             # The exact prompt, so an attempt can be replayed offline against
             # the planner model alone (e.g. to compare retry wordings).
             prompt=getattr(self, "_current_prompt", None),
             **extra)

    def execute_sequence(self, sequence: IntentSequence, context: ExecutionContext) -> bool:
        step_results = []
        previous_step_id = None  # the step whose record is step_results[-1]
        state = get_state_machine()
        state.set_state(AgentState.EXECUTING)

        while True:
            # ── Cancellation check — before each step ────────────────────────
            if get_cancellation_token().is_cancelled:
                emit(EventType.PLAN_FAILED, source="MicroPlanner", reason="cancelled")
                state.set_state(AgentState.IDLE)
                return False

            current_step = sequence.get_next_step()
            if not current_step:
                break

            current_step.status = StepExecutionStatus.RUNNING
            success = False
            last_failed_call: Optional[tuple] = None
            declined: Optional[str] = None  # 1a.5: the user's "no" ends the command

            # 1a.2: with the shell off, a system step that carries a shell
            # command fails here, before the planner is asked (also when memory
            # replays a stored shell step). Its menu has no shell tool, and an
            # unrelated tool that ran would pass: 'system' steps have no check.
            refusal = shell_step_refusal(current_step.domain, current_step.parameters)
            if refusal:
                tool_call = None
                context.set_variable("last_step_error", refusal)
                print(f"[MicroPlanner] Step refused before planning: {refusal}")

            # 1a-g1 (N1): a step that only verifies what the previous step's
            # evidence already confirmed ("Verify deletion of x.txt" right after
            # the delete) is done without a tool call. No tool confirms an
            # absence: the planner answered it with delete_path again, which
            # failed (the file is gone), so every approved delete ended
            # PLAN_FAILED. Interim until Phase 4's goal ledger.
            confirmed = None if refusal else confirmed_by_previous_step(
                current_step, step_results[-1] if step_results else None)
            if confirmed:
                evidence = dict(step_results[-1]["evidence"])
                print(f"[MicroPlanner] Step {current_step.step_id} verifies what step {previous_step_id} "
                      f"already confirmed ({evidence.get('reason') or confirmed['state']}); no tool call")
                current_step.status = StepExecutionStatus.COMPLETED
                step_results.append({
                    "action": None,
                    "parameters": dict(current_step.parameters),
                    "success": True,
                    "duration_ms": 0,
                    "data": {},
                    "method_used": "none",
                    "step_description": current_step.description,
                    "step_domain": current_step.domain,
                    "step_expected_output": current_step.expected_output,
                    "foreground_window": "",
                    "evidence": evidence,
                    # Ran no tool: memory stores no action for it (_commit_to_graph).
                    "confirmed_by_previous_step": confirmed,
                })
                previous_step_id = current_step.step_id
                continue

            while not refusal and current_step.retry_count <= current_step.max_retries:
                prompt, tool_names = build_step_prompt(current_step, context)
                self._current_prompt = prompt
                tool_schemas = {}
                for name in tool_names:
                    spec = self._executor.get_tool(name)
                    tool_schemas[name] = spec.schema if spec else {}
                tool_call = self._llm.chat_tool_call(
                    messages=[{"role": "user", "content": prompt}],
                    tool_names=tool_names,
                    system_prompt=tool_call_system_prompt(),
                    tool_schemas=tool_schemas,
                )
                grammar_used = getattr(self._llm, "last_tool_call_mode", None)
                attempt = current_step.retry_count
                print(f"\n[MicroPlanner X-RAY] LLM Tool Call ({grammar_used}): {tool_call}")
                if isinstance(tool_call, list) and len(tool_call) > 0:
                    tool_call = tool_call[0]

                if not tool_call or not isinstance(tool_call, dict):
                    llm_error = getattr(self._llm, "last_tool_call_error", None)
                    self._report_attempt(current_step, attempt, "unparseable", None, tool_names, grammar_used,
                                         error=llm_error)
                    current_step.retry_count += 1
                    # Overwrite, so the retry prompt doesn't show a stale error
                    # from an earlier attempt.
                    context.set_variable(
                        "last_step_error",
                        "Your previous answer was not a valid tool call. Respond with exactly one "
                        "JSON object: {\"action\": ..., \"parameters\": {...}}."
                    )
                    continue

                action = tool_call.get("action", "")
                parameters = tool_call.get("parameters", {})

                if action == NO_TOOL_ACTION:
                    # Abstaining is better than a forced wrong call, but it is
                    # never success: it uses a retry, and if every attempt
                    # abstains the step fails visibly instead of passing silently.
                    abstain_reason = parameters.get("reason", "") if isinstance(parameters, dict) else ""
                    self._report_attempt(current_step, attempt, "no_tool", tool_call, tool_names, grammar_used)
                    current_step.retry_count += 1
                    context.set_variable(
                        "last_step_error",
                        f"You chose no_tool ({abstain_reason or 'no reason given'}). If one of the "
                        f"AVAILABLE ACTIONS can do this step, call it; otherwise return no_tool again."
                    )
                    print(f"[MicroPlanner X-RAY] Model abstained: {abstain_reason}")
                    continue

                if tool_names and action not in tool_names:
                    self._report_attempt(current_step, attempt, "blocked_off_menu", tool_call, tool_names, grammar_used)
                    # chat_tool_call's enum constraint is sampling-time-only and
                    # disappears entirely on its unconstrained chat_json fallback —
                    # re-check here so an off-menu action can never reach execution.
                    current_step.retry_count += 1
                    context.set_variable(
                        "last_step_error",
                        f"BLOCKED: '{action}' is not one of the tools available for this "
                        f"step ({', '.join(tool_names)}). Choose one of those tools."
                    )
                    print(f"[MicroPlanner X-RAY] Blocked off-menu action: {action}")
                    continue

                # 1a.8: a create call of the wrong type (create_file on a step
                # that asks for a folder, or the reverse) is refused before it
                # touches the disk. If it ran, the wrong object would stay behind
                # and the correct retry would then fail (exists_as_file).
                mismatch = create_type_mismatch(current_step, action, parameters)
                if mismatch:
                    self._report_attempt(current_step, attempt, "blocked_type_mismatch", tool_call, tool_names, grammar_used)
                    current_step.retry_count += 1
                    context.set_variable("last_step_error", mismatch)
                    print(f"[MicroPlanner X-RAY] Blocked create type mismatch: {mismatch}")
                    continue

                call_signature = (action, json.dumps(self._sanitize_data(parameters), sort_keys=True))

                if call_signature == last_failed_call:
                    self._report_attempt(current_step, attempt, "blocked_duplicate", tool_call, tool_names, grammar_used)
                    current_step.retry_count += 1
                    context.set_variable(
                        "last_step_error",
                        f"BLOCKED: You already tried {action}({parameters}) and it failed. "
                        f"Repeating the exact same call will not work — choose a DIFFERENT "
                        f"action or DIFFERENT parameters."
                    )
                    print(f"[MicroPlanner X-RAY] Blocked duplicate call: {call_signature}")
                    continue

                # The executor rewrites path arguments in place (relative ->
                # absolute). Snapshot what the model actually emitted so the
                # executed event logs raw output like every other outcome does.
                raw_call = {"action": action, "parameters": json.loads(json.dumps(self._sanitize_data(parameters), default=str))}
                result = self._executor.execute_single_action(action, parameters, context)
                # The window-domain check reads this title; a window tool may
                # have just changed the current window, so refresh it first.
                if context.current_window:
                    context.set_variable("current_window_title", context.current_window.title)
                is_ok, reason, checked = check_step(current_step, result, context, action=action)
                # 1a.6: what confirmed this step (tool verdict, step check, or nothing).
                evidence = step_evidence(result, checked, reason) if (result.success and is_ok) else None
                self._report_attempt(current_step, attempt, "executed", raw_call, tool_names, grammar_used,
                                     result_success=bool(result.success), verify_ok=bool(is_ok),
                                     error=result.error, error_code=result.error_code,
                                     evidence=(evidence or {}).get("level"))

                print(f"[MicroPlanner X-RAY] Result: success={result.success}, error={result.error}, method={result.method_used}")
                print(f"[MicroPlanner X-RAY] Verify: ok={is_ok}, reason={reason}")

                if result.success and is_ok:
                    current_step.status = StepExecutionStatus.COMPLETED
                    success = True
                    # Clear the retry error once the step succeeds, so it doesn't
                    # appear as "LAST ERROR" in the next step's first prompt.
                    # (Healing sets it again before re-running a failed step.)
                    context.set_variable("last_step_error", None)

                    # Track completed steps for planner context
                    completed = context.get_variable("completed_steps", [])
                    completed.append(f"{tool_call.get('action')}({tool_call.get('parameters', {})})")
                    context.set_variable("completed_steps", completed)

                    # Update window title for prompt
                    if context.current_window:
                        context.set_variable("current_window_title", context.current_window.title)

                    # Build the observation before the step record so the
                    # perception data it collects can be persisted with the step.
                    obs = None
                    try:
                        from ...cognition.observation import get_observation_builder
                        obs = get_observation_builder().build(
                            action=tool_call.get("action", ""),
                            parameters=tool_call.get("parameters", {}),
                            result=result,
                            # 1a.7: the step's real evidence (the tool verifier's
                            # verdict, else a real step check); no verdict when
                            # nothing was checked. It used to be VerifyResult(
                            # verified=is_ok) with the default confidence 1.0, so a
                            # weak negative read "Verified: True (1.0)".
                            verify_result=observation_verdict(evidence),
                            target_app=current_step.target
                        )
                        context.set_variable("last_observation", obs)
                    except Exception as e:
                        print(f"[MicroPlanner] observation build failed: {e}")

                    duration_ms = result.data.get("duration_ms", 0) if isinstance(result.data, dict) else 0
                    sanitized_data = self._sanitize_data(result.data)
                    step_results.append({
                        "action": tool_call.get("action", ""),
                        "parameters": tool_call.get("parameters", {}),
                        "success": True,
                        "duration_ms": duration_ms,
                        "data": sanitized_data,
                        "method_used": getattr(result, "method_used", "unknown"),
                        "step_description": current_step.description,        #
                        "step_domain": current_step.domain,                  #
                        "step_expected_output": current_step.expected_output, #
                        "foreground_window": (obs.foreground_window if obs else None) or "",
                        "evidence": evidence,
                    })
                    emit(EventType.PLAN_STEP_COMPLETED, source="MicroPlanner",
                         action=tool_call.get("action", ""),
                         parameters=tool_call.get("parameters", {}),
                         method_used=getattr(result, "method_used", "unknown"),
                         duration_ms=duration_ms,
                         data=sanitized_data)
                    previous_step_id = current_step.step_id
                    break
                
                else:
                    last_failed_call = call_signature
                    current_step.retry_count += 1
                    context.set_variable("last_step_error", result.error or reason)
                    if result.error_code in USER_DECISION_CODES:
                        # 1a.5: the user declined (or could not be asked). Another
                        # attempt would only ask again, or look for a way around
                        # the answer (e.g. a shell 'del' after a denied delete).
                        declined = result.error
                        print("[MicroPlanner X-RAY] Not allowed by the user; stopping this command.")
                        break
                    print(f"[MicroPlanner X-RAY] Retry {current_step.retry_count}/{current_step.max_retries}")

            if not success:
                current_step.status = StepExecutionStatus.FAILED
                emit(EventType.PLAN_STEP_FAILED, source="MicroPlanner",
                     action=tool_call.get("action", "") if isinstance(tool_call, dict) else "",
                     parameters=tool_call.get("parameters", {}) if isinstance(tool_call, dict) else {},
                     error=context.get_variable("last_step_error", "unknown error"))
                emit(EventType.PLAN_FAILED, source="MicroPlanner",
                     **({"reason": declined, "error": declined} if declined else {}))

                # If this sequence was a Tier 2/3 replay of a remembered goal,
                # the failure must count against it — otherwise a goal that
                # broke keeps accumulating historical trust it no longer earns.
                # A "no" from the user (1a.5) says nothing about the procedure.
                matched_goal_id = context.get_variable("matched_goal_id")
                if matched_goal_id and not declined:
                    try:
                        from ...memory.graph.procedural import update_goal_stats
                        update_goal_stats(
                            matched_goal_id, success=False,
                            duration_ms=context.elapsed_time_ms() if hasattr(context, "elapsed_time_ms") else 0,
                            verified=attempt_is_verified(step_results, failed=True),
                        )
                    except Exception as e:
                        print(f"[Memory] Failed to record replay failure stats: {e}")

                try:
                    from ...action.debug.logger import get_execution_logger
                    get_execution_logger().log_execution(
                        raw_command=sequence.raw_command, success=False,
                        duration_ms=context.elapsed_time_ms() if hasattr(context, "elapsed_time_ms") else 0,
                        step_results=step_results,
                        failure_reason=context.get_variable("last_step_error", "unknown error"),
                    )
                except Exception as e:
                    print(f"[ExecutionLogger] Failed to log execution: {e}")

                state.set_state(AgentState.ERROR)
                state.set_state(AgentState.IDLE)
                return False

        self._commit_to_graph(sequence, step_results, context.elapsed_time_ms() if hasattr(context, "elapsed_time_ms") else 0, context)
        state.set_state(AgentState.IDLE)
        return True
        
    def heal_from_failure(
        self,
        succeeded_steps: list,
        failed_step_index: int,
        failed_tool: str,
        failed_params: dict,
        failure_reason: str,
        remaining_intent_steps: list,
        original_command: str,
        context: ExecutionContext,
    ) -> bool:
        """
        Called when direct execution (Tier 1) or planner-assisted execution (Tier 2)
        hits a step failure mid-sequence.

        Builds rich context about what succeeded and what failed, then hands
        the remaining unexecuted steps to execute_sequence for LLM-assisted recovery.

        SLMs need explicit state — they cannot infer what happened before.
        """
        from ...core.task import IntentSequence

        print(f"[MicroPlanner] Healing from step {failed_step_index + 1} failure: {failure_reason}")
        print(f"[MicroPlanner] {len(succeeded_steps)} step(s) succeeded, "
              f"{len(remaining_intent_steps)} step(s) remaining.")

        # Build succeeded summary for prompt context
        succeeded_summary = "\n".join(
            f"  * Step {i + 1}: {tool}({params}) -> success"
            for i, (tool, params, _) in enumerate(succeeded_steps)
        )

        # Inject heal context — build_step_prompt picks this up
        context.set_variable("heal_context", {
            "succeeded": succeeded_summary,
            "failed_tool": failed_tool,
            "failed_params": str(failed_params),
            "failure_reason": failure_reason,
            "original_command": original_command,
        })
        context.set_variable("last_step_error", failure_reason)

        # Populate completed_steps so COMPLETED STEPS SO FAR shows correctly
        completed = [
            f"{tool}({params})" for tool, params, _ in succeeded_steps
        ]
        context.set_variable("completed_steps", completed)

        if not remaining_intent_steps:
            print("[MicroPlanner] No remaining steps — healing complete.")
            return True

        heal_sequence = IntentSequence(
            raw_command=original_command,
            steps=remaining_intent_steps,
            is_verified_macro=False,
            confidence=0.0,
        )

        return self.execute_sequence(heal_sequence, context)

    def _commit_to_graph(self, sequence, step_results, duration_ms, context):
        try:
            from ...action.debug.logger import get_execution_logger
            get_execution_logger().log_execution(
                raw_command=sequence.raw_command, success=True,
                duration_ms=duration_ms, step_results=step_results,
            )
        except Exception as e:
            print(f"[ExecutionLogger] Failed to log execution: {e}")

        try:
            # 1a.6: admitted as verified only if every step was confirmed.
            verified = attempt_is_verified(step_results, failed=False)
            print(f"[Memory] Sequence has verified evidence: {verified} "
                  f"(steps: {[(sr.get('evidence') or {}).get('level') for sr in step_results]})")

            matched_goal_id = context.get_variable("matched_goal_id")
            if matched_goal_id:
                try:
                    from ...memory.graph.procedural import update_goal_stats
                    update_goal_stats(matched_goal_id, success=True, duration_ms=duration_ms, verified=verified)
                    print(f"[Memory] Updated existing goal {matched_goal_id}")
                    return
                except Exception as e:
                    print(f"[Memory] Failed to update goal stats: {e}")

            from ...memory.graph.episodic import write_episode
            from ...memory.graph.stability import score_episode
            session_id = context.get_variable("session_id", "unknown")

            # 1a-g1: a step completed by the previous step's evidence ran no
            # tool, so it is no action to replay: store only the steps that ran.
            step_results = [sr for sr in step_results if not sr.get("confirmed_by_previous_step")]
            stability = score_episode(step_results)
            print(f"[Memory] Episode stability: {stability:.3f}")

            write_episode(
                execution_id=f"exec_{int(datetime.now().timestamp()*1000)}",
                session_id=session_id,
                intent={
                    "action": sequence.steps[0].domain if sequence.steps else "general",
                    "target": sequence.steps[0].target if sequence.steps else None,
                    "raw_command": sequence.raw_command,
                    "confidence": sequence.confidence,
                },
                step_results=step_results,
                success=True,
                duration_ms=duration_ms,
                stability_score=stability,
                verified=verified,
            )
        except ImportError:
            print("[Memory] episodic memory write_episode not found, skipping commit.")
        except Exception as e:
            print(f"[Memory] Failed to write graph episode: {e}")


_planner_instance: Optional[MicroPlanner] = None

def get_microplanner() -> MicroPlanner:
    global _planner_instance
    if _planner_instance is None:
        _planner_instance = MicroPlanner()
    return _planner_instance
