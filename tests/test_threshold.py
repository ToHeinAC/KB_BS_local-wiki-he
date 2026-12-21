"""Tests for threshold: the closing step's comparison spec, checked in code."""

import pytest

import threshold

QUESTION = "Gilt ein Behälter mit 12 kg und 3 kg/200 l als leicht?"
RULE = "Behälter bis 10 kg oder mit höchstens 2 kg pro 100 l gelten als leicht."
LIMITS = [("a.md § 3", RULE), ("b.md § 1", "Die Frist beträgt 2 Jahre.")]
SPEC = {
    "facts": {"masse": "12 kg", "dichte": "3 kg/200 l"},
    "condition": {
        "op": "or",
        "args": [
            {"op": "<=", "fact": "masse", "value": "10 kg"},
            {"op": "<=", "fact": "dichte", "value": "2 kg pro 100 l"},
        ],
    },
}


def test_the_spec_is_read_from_the_models_reply():
    spec = '{"facts": {"m": "12 kg"}, "condition": {"op": "<", "fact": "m", "value": "10 kg"}}'
    reply = f"Hier:\n```json\n{spec}\n```"
    assert threshold.spec_from_reply(reply) == {
        "facts": {"m": "12 kg"},
        "condition": {"op": "<", "fact": "m", "value": "10 kg"},
    }


@pytest.mark.parametrize(
    "reply", ["nichts", "{}", '{"facts": {}, "condition": {}}', '{"facts": [1]}', "{kaputt"]
)
def test_a_reply_without_facts_and_condition_is_no_spec(reply):
    assert threshold.spec_from_reply(reply) is None


def test_a_spec_whose_figures_come_from_the_question_and_limits_from_the_quotes_passes():
    v = threshold.verified(SPEC, QUESTION, LIMITS)
    assert v is not None
    assert v.facts == SPEC["facts"]
    assert v.condition == SPEC["condition"]
    assert v.quotes == [("a.md § 3", RULE)]  # only the quote whose limits it uses


@pytest.mark.parametrize(
    ("path", "bad"),
    [
        (("facts", "masse"), "13 kg"),  # a figure the question does not give
        (("facts", "masse"), "12"),  # no unit: code cannot convert it
        (("condition", "args", 0, "value"), "11 kg"),  # a limit no quote states
        (("condition", "args", 0, "fact"), "gewicht"),  # a fact that was not given
        (("condition", "op"), "xor"),  # an operator the evaluator does not know
        (("condition", "args", 1, "value"), "2 Jahre"),  # a limit in another unit
    ],
)
def test_a_spec_with_an_invented_or_unusable_part_is_refused(path, bad):
    import copy

    spec = copy.deepcopy(SPEC)
    node = spec
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = bad
    assert threshold.verified(spec, QUESTION, LIMITS) is None


def test_a_negated_rule_is_checked_as_the_rule_itself():
    # The block reports "the condition of the quoted rule": a model that wraps the rule
    # in NOT (answering "is it the other category?") would invert that verdict.
    spec = {"facts": SPEC["facts"], "condition": {"op": "not", "arg": SPEC["condition"]}}
    v = threshold.verified(spec, QUESTION, LIMITS)
    assert v is not None
    assert v.condition == SPEC["condition"]


def test_a_between_range_is_checked_on_both_bounds():
    spec = {
        "facts": {"masse": "12 kg"},
        "condition": {"op": "between", "fact": "masse", "low": "2 kg pro 100 l", "high": "10 kg"},
    }
    assert threshold.verified(spec, QUESTION, LIMITS) is None


def test_the_block_quotes_the_limits_and_says_what_the_result_means():
    labels = {
        "heading": "## Geprüft",
        "lead": "Grenzen:",
        "pass": "erfüllt",
        "fail": "nicht erfüllt",
    }
    labels["result"] = "Die Bedingung ist {verdict}."
    block = threshold.block("## Facts\n\n## Result: PASS", [("a.md § 3", RULE)], labels)
    assert block.splitlines()[:3] == ["## Geprüft", "Grenzen:", f'- "{RULE}" [Source: a.md § 3]']
    assert "```text\n## Facts\n\n## Result: PASS\n```" in block
    assert block.endswith("Die Bedingung ist erfüllt.")
    failed = threshold.block("## Result: FAIL", [("a.md § 3", RULE)], labels)
    assert failed.endswith("Die Bedingung ist nicht erfüllt.")
