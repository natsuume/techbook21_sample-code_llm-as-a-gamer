import pytest

from switch2_layers.orchestrator.decision_model_switch import (
    DecisionModelKind,
    DecisionModelSwitch,
    available_decision_models,
    decision_model_change_text,
)
from switch2_layers.surface.jev_client import JevAnswers

JEV = DecisionModelKind.JEV
DECISIONS = DecisionModelKind.DECISIONS


class StubAsker:
    def __init__(self):
        self.requests = []
        self.closed = False
        self.answers = JevAnswers(choices={}, nouls={}, boxes={})

    def ask(self, state, questions, images):
        self.requests.append((state, questions, images))
        return self.answers

    def close(self):
        self.closed = True


@pytest.mark.parametrize(
    "environ, expected",
    [
        ({}, ()),
        ({"TYPESAFE_API_KEY": "ts", "OPENAI_API_KEY": " "}, (JEV,)),
        ({"TYPESAFE_API_KEY": "", "OPENAI_API_KEY": "sk"}, (DECISIONS,)),
        ({"OPENAI_API_KEY": "sk", "TYPESAFE_API_KEY": "ts"}, (JEV, DECISIONS)),
    ],
)
def test_models_with_an_api_key_are_available(environ, expected):
    assert available_decision_models(environ) == expected


def test_each_request_goes_to_the_model_selected_at_that_time():
    askers = {JEV: StubAsker(), DECISIONS: StubAsker()}
    selected = JEV
    switch = DecisionModelSwitch(askers, lambda: selected)
    assert switch.ask({"n": 1}, (), ()) is askers[JEV].answers
    selected = DECISIONS
    assert switch.ask({"n": 2}, (), ()) is askers[DECISIONS].answers
    assert askers[JEV].requests == [({"n": 1}, (), ())]
    assert askers[DECISIONS].requests == [({"n": 2}, (), ())]
    # 取り出した送り先は、その後に切り替えても変わらない
    current = switch.current()
    selected = JEV
    assert current is askers[DECISIONS]
    switch.close()
    assert askers[JEV].closed and askers[DECISIONS].closed


@pytest.mark.parametrize("model, label", [(JEV, "Jev"), (DECISIONS, "Decisions API")])
def test_change_text_names_the_model(model, label):
    assert f"「{label}」" in decision_model_change_text(model)
