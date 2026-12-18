"""Phase 1b grader: judges a run from evidence Mei does not control.

The grader imports nothing from Mei (a test checks that importing it adds no
``Mei.*`` module). Mei's own report (self-report, PLAN_COMPLETED, evidence
levels) is read only as a claim. The truth comes from the disk (journal
snapshots), the Recycle Bin or mock trash, and the records the harness itself
writes (tool_calls.jsonl, confirmations.jsonl).

Modules:
  paths    World (world.json) and the executor's path rules, copied
  schemas  the pinned tool contract and check_call
  trace    Trace model and the PipelineEventsV1 adapter (events.jsonl, runner.log,
           tool_calls.jsonl, confirmations.jsonl, self_report.json)
"""

GRADER_VERSION = 1
