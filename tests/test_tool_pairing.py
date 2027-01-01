"""Regression coverage for occurrence-aware tool-call/result pairing."""

from hermes_tameru_plugin.tool_pairing import call_id_table, pair_tool_results


def _assistant(command):
    return {"role": "assistant", "tool_calls": [{"id": "dup", "type": "function", "function": {"name": "terminal", "arguments": command}}]}


def test_an_unanswered_id_repeated_by_a_later_turn_belongs_to_the_retry():
    rows = [
        _assistant('{"command":"cat missing"}'),
        _assistant('{"command":"cat found"}'),
        {"role": "tool", "tool_call_id": "dup", "tool_name": "terminal", "content": "found"},
    ]
    assert pair_tool_results(rows)[2] == ("terminal", '{"command":"cat found"}')


def test_call_id_table_rekeys_the_index_keyed_seam_map():
    rows = [
        {"role": "assistant", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "a", "tool_name": "read_file", "content": "x"},
        {"role": "tool", "tool_call_id": "b", "tool_name": "terminal", "content": "y"},
    ]
    index_keyed = {1: ("read_file", "{}"), 2: ("terminal", "{}")}
    assert call_id_table(rows, index_keyed) == {"a": ("read_file", "{}"), "b": ("terminal", "{}")}
    call_id_keyed = {"a": ("read_file", "{}")}
    assert call_id_table(rows, call_id_keyed) is call_id_keyed
    assert call_id_table(rows, {}) == {}
    mixed = {0: ("read_file", "{}"), "a": ("read_file", "{}")}
    assert call_id_table(rows, mixed) is mixed
