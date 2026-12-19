"""Regression coverage for occurrence-aware tool-call/result pairing."""

from hermes_tameru_plugin.tool_pairing import pair_tool_results


def _assistant(command):
    return {"role": "assistant", "tool_calls": [{"id": "dup", "type": "function", "function": {"name": "terminal", "arguments": command}}]}


def test_an_unanswered_id_repeated_by_a_later_turn_belongs_to_the_retry():
    rows = [
        _assistant('{"command":"cat missing"}'),
        _assistant('{"command":"cat found"}'),
        {"role": "tool", "tool_call_id": "dup", "tool_name": "terminal", "content": "found"},
    ]
    assert pair_tool_results(rows)[2] == ("terminal", '{"command":"cat found"}')
