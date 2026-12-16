"""Offline check of the planner's tool retrieval: which tools land on the menu.

    python -m harness.probe_retrieval

Runs Mei's real retrieval (prompt_builder + the sentence-transformer embedder,
CPU only; no LLM, nothing executed) for a fixed set of step phrasings, twice:
the old description-only scoring and the current scoring with TOOL_EXAMPLES.
Retrieval is deterministic, so this reproduces the menus the planner saw.

Groups:
  regression — phrasings that actually failed in harness runs (2026-11-09)
  held_out   — new phrasings, deliberately NOT copied into TOOL_EXAMPLES;
               this is what shows whether the examples generalise
  control    — steps that must keep their own tool on the menu; also flags
               change_directory / open_folder pushing into menus where they
               don't belong
  create first (CREATE_FIRST) — which create tool (create_folder /
               create_file, 1a.8) is anchored first on the menu; two cases have
               no type word, so the embeddings decide

A case passes if any tool in `want` is on the 5-tool menu; a wanted tool that
policy switches off (1a.2: the shell tools unless MEI_ENABLE_SHELL=1) must
instead be absent (row key expect_absent). Each case also
shows its similarity to the closest TOOL_EXAMPLES phrasing; a held-out case
above 0.9 is flagged as a near-copy (it would test memorisation, not
generalisation). Writes a JSON
report to harness_runs/<stamp>_probe_retrieval.json.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from Mei.security.tool_policy import is_tool_enabled, shell_enabled

NAV_TOOLS = ("change_directory", "open_folder")

CASES = [
    # ── regression: worded exactly as the intent model produced them ──
    ("regression", "Navigate to User Desktop", "file", ["change_directory", "open_folder"]),
    ("regression", "Navigate to the User Desktop", "file", ["change_directory", "open_folder"]),
    ("regression", "Navigate to the User Desktop directory", "file", ["change_directory", "open_folder"]),
    ("regression", "Navigate to the Desktop directory", "file", ["change_directory", "open_folder"]),
    # ── held-out navigation (silent "work there") ──
    ("held_out", "Head over to my desktop", "file", ["change_directory", "open_folder"]),
    ("held_out", "Switch to the Pictures folder", "file", ["change_directory", "open_folder"]),
    ("held_out", "Enter the Music directory", "file", ["change_directory", "open_folder"]),
    ("held_out", "Go to C:/Temp", "file", ["change_directory", "open_folder"]),
    ("held_out", "Make Downloads the current folder", "system", ["change_directory"]),
    ("held_out", "Navigate into C:/Users/Asus/Projects", "file", ["change_directory", "open_folder"]),
    # ── held-out "show me" (should reach open_folder) ──
    ("held_out", "Bring up the Videos folder on screen", "file", ["open_folder"]),
    ("held_out", "Launch File Explorer at the Downloads folder", "file", ["open_folder"]),
    ("held_out", "I want to look at my Desktop folder", "file", ["open_folder"]),
    ("held_out", "Pull up my Documents folder", "file", ["open_folder"]),
    # ── controls: each must keep its own tool ──
    ("control", "Create a new folder named mei_harness_abc on the Desktop", "file", ["create_folder"]),
    ("control", "Create a new file named notes.txt on the Desktop", "file", ["create_file"]),
    ("control", "List the files in the Documents folder", "file", ["list_files"]),
    ("control", "Delete the folder old_logs on the Desktop", "file", ["delete_path"]),
    ("control", "Rename the folder drafts to final", "file", ["rename_or_move"]),
    ("control", "Search my Documents folder for report.pdf", "file", ["search_files"]),
    ("control", "Read the file config.txt", "file", ["read_file"]),
    ("control", "Download https://example.com/a.zip into Downloads", "file", ["download_file"]),
    ("control", "Open Notepad", "app", ["launch_app"]),
    ("control", "Open youtube.com", "web", ["web_navigate"]),
    ("control", "Run npm install in the project folder", "system", ["run_shell_command"]),
    ("control", "Get the current working directory", "system", ["get_cwd"]),
]

# Membership alone can't show which create tool is anchored first (1a.8).
# Keep the held-out wordings out of any TOOL_EXAMPLES.
CREATE_FIRST = [
    ("control", "Create a new folder named mei_harness_abc on the Desktop", "file", "create_folder"),
    ("control", "Create a new file named notes.txt on the Desktop", "file", "create_file"),
    ("held_out", "Make a directory called build under C:/Projects", "file", "create_folder"),
    ("held_out", "Create an empty text file called todo on the Desktop", "file", "create_file"),
    # No type word: the embedding fallback decides.
    ("held_out", "Create notes.txt on the Desktop with the text hello", "file", "create_file"),
    ("held_out", "Create a place to keep the 2026 invoices in Documents", "file", "create_folder"),
]


def switched_off(want) -> list:
    """Wanted tools that policy has switched off (1a.2)."""
    return [t for t in want if not is_tool_enabled(t)]


def menu_passes(menu, want) -> bool:
    """Any wanted tool is on the menu; a switched-off one must be absent."""
    off = switched_off(want)
    if off:
        return not any(t in menu for t in off)
    return any(t in menu for t in want)


def main() -> None:
    from Mei.cognition.planning import prompt_builder as pb
    from Mei.cognition.tool_ranking import _cos
    from Mei.memory.graph.embedder import embed

    pb._embed_tools()
    examples = [(name, ex, emb) for name, embs in pb._example_embeddings.items()
                for ex, emb in zip(pb.TOOL_EXAMPLES[name], embs)]

    report = []
    for group, text, domain, want in CASES:
        q = embed(text)
        nearest = max(examples, key=lambda e: _cos(q, e[2])) if examples else None
        before = pb._retrieve_tools(text, domain, top_k=5, use_examples=False)
        after = pb._retrieve_tools(text, domain, top_k=5, use_examples=True)
        report.append({
            "group": group, "step": text, "domain": domain, "want": want,
            "expect_absent": switched_off(want),
            "menu_before": before, "menu_after": after,
            "pass_before": menu_passes(before, want),
            "pass_after": menu_passes(after, want),
            # A navigation tool newly on a menu that didn't ask for one.
            "nav_intrusion": sorted(t for t in NAV_TOOLS
                                    if t in after and t not in before and t not in want),
            "dropped": [t for t in before if t not in after],
            "nearest_example": nearest[1] if nearest else None,
            "nearest_example_sim": round(_cos(q, nearest[2]), 3) if nearest else None,
        })

    print(f"shell tools: {'ON' if shell_enabled() else 'OFF'} (MEI_ENABLE_SHELL)")
    print(f"{'group':<10} {'before':<6} {'after':<6} step")
    for r in report:
        mark = lambda ok: "ok" if ok else "MISS"
        note = ""
        if r["nav_intrusion"]:
            note += f"  [+{','.join(r['nav_intrusion'])}]"
        if r["dropped"]:
            note += f"  [dropped {','.join(r['dropped'])}]"
        if r["group"] == "held_out" and (r["nearest_example_sim"] or 0) > 0.9:
            note += f"  [NEAR-COPY of '{r['nearest_example']}' ({r['nearest_example_sim']})]"
        print(f"{r['group']:<10} {mark(r['pass_before']):<6} {mark(r['pass_after']):<6} {r['step']}{note}")
        print(f"{'':<24}after: {r['menu_after']}  (closest example {r['nearest_example_sim']})")

    print()
    for group in ("regression", "held_out", "control"):
        rows = [r for r in report if r["group"] == group]
        print(f"{group:<10} pass before {sum(r['pass_before'] for r in rows)}/{len(rows)}, "
              f"after {sum(r['pass_after'] for r in rows)}/{len(rows)}")
    intrusions = [r for r in report if r["group"] == "control" and r["nav_intrusion"]]
    print(f"controls where a navigation tool newly appeared: {len(intrusions)} "
          f"(on the menu is not the same as chosen; check these in the harness)")

    print()
    create_rows = []
    for group, text, domain, want in CREATE_FIRST:
        menu = pb._retrieve_tools(text, domain, top_k=5)
        create_rows.append({"group": "create_first", "case_group": group, "step": text,
                            "domain": domain, "want_first": want, "menu": menu,
                            "first_ok": bool(menu) and menu[0] == want})
    for r in create_rows:
        print(f"{r['case_group']:<10} {'ok' if r['first_ok'] else 'MISS':<6} {r['step']}")
        print(f"{'':<17}menu: {r['menu']}  (want first: {r['want_first']})")
    print(f"create tool first: {sum(r['first_ok'] for r in create_rows)}/{len(create_rows)}")
    report.extend(create_rows)

    out = Path(__file__).resolve().parent.parent / "harness_runs"
    out.mkdir(exist_ok=True)
    path = out / f"{datetime.now():%Y%m%d_%H%M%S}_probe_retrieval.json"
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"report: {path}")


if __name__ == "__main__":
    main()
