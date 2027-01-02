"""A resumed Codex session reports the thread's totals: each run keeps only its own share (T-9's 116 M "run")."""

from ho_core.adapters.codex import CodexAdapter


def test_a_resumed_run_keeps_its_own_share_and_the_running_total():
    legacy = {"input_tokens": 110_675_210, "cached_input_tokens": 108_812_642, "output_tokens": 99_842, "num_turns": 1}
    reported = {"input_tokens": 115_903_563, "cached_input_tokens": 113_935_423, "output_tokens": 104_679, "num_turns": 1}
    own = CodexAdapter.resumed_usage(reported, legacy)
    assert own["input_tokens"] == 5_228_353 and own["output_tokens"] == 4_837
    assert own["session_total"]["input_tokens"] == 115_903_563
    following = CodexAdapter.resumed_usage({"input_tokens": 120_000_000, "output_tokens": 110_000}, own)
    assert following["input_tokens"] == 4_096_437 and following["output_tokens"] == 5_321


def test_usage_without_token_counts_is_left_alone():
    assert CodexAdapter.resumed_usage({"num_turns": 0}, {"input_tokens": 5}) == {"num_turns": 0}
