"""The batch summary records which Phase 1p arm (MEI_INTENT_*, MEI_LLM_VERBOSE) a batch ran."""
from harness.run import llm_env


def test_llm_env_keeps_only_the_phi_knobs():
    env = {"MEI_INTENT_KV_TYPE": "q8_0", "MEI_INTENT_FLASH_ATTN": "1", "MEI_LLM_VERBOSE": "1",
           "MEI_TOOL_GRAMMAR": "per_tool", "PATH": "/usr/bin", "MEI_LIVE_TESTS": "1"}
    assert llm_env(env) == {"MEI_INTENT_FLASH_ATTN": "1", "MEI_INTENT_KV_TYPE": "q8_0", "MEI_LLM_VERBOSE": "1"}
    assert list(llm_env(env)) == sorted(llm_env(env))


def test_llm_env_is_empty_for_the_baseline_arm():
    assert llm_env({"PATH": "/usr/bin"}) == {}
