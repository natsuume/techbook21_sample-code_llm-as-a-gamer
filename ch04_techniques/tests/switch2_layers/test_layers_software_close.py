import json

import pytest

from switch2_layers.orchestrator.decision_types import DecisionError
from switch2_layers.orchestrator.software_close import SoftwareClose


def read(close, step, *, has_image=True):
    text = "```json\n" + json.dumps({"software_close": step}) + "\n```"
    return close.read(text, has_image=has_image)


@pytest.mark.parametrize("step", ["close_selected", "unidentified", "closed"])
def test_software_close_needs_a_matching_screen(step):
    decision, done = read(SoftwareClose(), step, has_image=step != "closed")
    assert isinstance(decision, DecisionError) and not done


def test_only_confirms_its_own_dialog_and_then_requires_home_observation():
    close = SoftwareClose()
    assert read(close, "target_running")[0].actions[0].buttons == ("X",)
    assert not read(close, "closed")[1]
    read(close, "back")
    assert isinstance(read(close, "close_selected")[0], DecisionError)
    read(close, "target_running")
    read(close, "right")
    decision, done = read(close, "close_selected")
    assert decision.actions[0].buttons == ("A",) and not done
    assert isinstance(read(close, "close_selected")[0], DecisionError)
    assert read(close, "closed")[1]


def test_already_closed_game_requires_no_button_press():
    decision, done = read(SoftwareClose(), "closed")
    assert done and not decision.actions


def test_repaired_close_step_requires_prior_target_confirmation():
    close = SoftwareClose()
    text = '```JSON\n{"software_close":"close_selected",}'
    assert isinstance(close.read(text, has_image=True)[0], DecisionError)
    read(close, "target_running")
    assert close.read(text, has_image=True)[0].actions[0].buttons == ("A",)
