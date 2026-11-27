"""Run a tool's own verify_fn after it reports success (Phase 0.5, 2026-11-27).

Eleven tools register a verify_fn (7 window, 2 app, 2 web), and until now the
executor never called any of them, so a tool's word was final. This module is
the single place that applies them, with a policy chosen so that a buggy or
uncertain verifier can't break a step that really worked:

- A verifier can turn a success into a failure only when it is confident
  (confidence >= BLOCKING_CONFIDENCE), e.g. "window is not minimized".
- A verifier that raises, or returns a weak negative, is recorded in
  result.data["verification"] but never blocks.
- MEI_TOOL_VERIFY=0 switches verification off (for A/B harness runs).

Kept free of Windows imports so the policy can be unit-tested anywhere.
"""
from __future__ import annotations

import os
from typing import Any, Callable, Optional
from urllib.parse import urlparse

BLOCKING_CONFIDENCE = 0.85


def tool_verification_enabled() -> bool:
    return os.environ.get("MEI_TOOL_VERIFY", "1") != "0"


def apply_tool_verification(verify_fn: Optional[Callable], params: dict, context: Any, result: Any) -> Any:
    """Verify a successful result with the tool's verify_fn; return the (possibly failed) result."""
    if verify_fn is None or not getattr(result, "success", False) or not tool_verification_enabled():
        return result
    if result.data is None:
        result.data = {}
    try:
        vr = verify_fn(params, context, result)
    except Exception as e:  # a broken verifier must never fail a working step
        result.data["verification"] = {"verified": None, "confidence": 0.0,
                                       "reason": f"verifier raised {type(e).__name__}: {e}"}
        return result
    verified, confidence = bool(vr.verified), float(vr.confidence)
    result.data["verification"] = {"verified": verified, "confidence": confidence, "reason": vr.reason}
    if not verified and confidence >= BLOCKING_CONFIDENCE:
        result.success = False
        result.error = f"Verification failed: {vr.reason}"
        result.error_code = "verify_failed"
    return result


def _host(url: str) -> str:
    url = (url or "").strip().lower()
    if "://" not in url:
        url = "http://" + url
    host = urlparse(url).hostname or ""
    return host[4:] if host.startswith("www.") else host


def same_site(final_url: str, target: str) -> bool:
    """Whether a loaded page is on the site that was requested.

    Lenient on purpose: subdomains and paths match ("youtube.com" vs
    "m.youtube.com/watch"), so only a load that clearly went elsewhere fails.
    """
    got, want = _host(final_url), _host(target)
    if not got or not want:
        return False
    return got == want or got.endswith("." + want) or want.endswith("." + got)


_NOT_A_PAGE = ("about:blank", "about:newtab", "chrome://newtab", "chrome://new-tab-page",
               "edge://newtab", "brave://newtab", "chrome-error://", "edge-error://", "about:neterror")


def page_loaded(final_url: str) -> bool:
    """A real page loaded: not empty, blank, a new-tab page or a browser error page."""
    url = (final_url or "").strip().lower()
    return bool(url) and not any(url.startswith(p) for p in _NOT_A_PAGE)
