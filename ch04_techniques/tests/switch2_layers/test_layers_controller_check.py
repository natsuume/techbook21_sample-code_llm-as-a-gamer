import json

import pytest

from switch2_layers.orchestrator.controller_check import read_controller_check
from switch2_layers.orchestrator.decision_types import (
    Decision,
    DecisionError,
    PressAction,
    WaitAction,
)


@pytest.mark.parametrize(
    ("step", "buttons", "confirmed"),
    [
        ("open_controllers", ("A",), False),
        ("open_order", ("A",), False),
        ("register", ("L", "R"), False),
        ("accept_order", ("A",), False),
        ("usb_first", ("B",), True),
    ],
)
def test_registration_requires_a_separate_visual_confirmation(step, buttons, confirmed):
    text = "```json\n" + json.dumps({"controller_check": step}) + "\n```"
    decision, done = read_controller_check(text, has_image=True)
    assert done is confirmed
    assert isinstance(decision, Decision)
    press, wait = decision.actions
    assert isinstance(press, PressAction) and press.buttons == buttons
    assert isinstance(wait, WaitAction)


def test_confirmation_without_image_waits_without_pressing_buttons():
    decision, done = read_controller_check(
        '```json\n{"controller_check":"usb_first"}\n```', has_image=False
    )
    assert not done
    assert isinstance(decision, Decision)
    assert all(isinstance(action, WaitAction) for action in decision.actions)


def test_repaired_usb_confirmation_still_requires_an_image_and_unique_keys():
    text = '{"controller_check":"usb_first",}'
    assert read_controller_check(text, has_image=True)[1]
    assert not read_controller_check(text, has_image=False)[1]
    error, done = read_controller_check(
        '{"controller_check":"wait","controller_check":"usb_first"}', has_image=True
    )
    assert not done and isinstance(error, DecisionError)
    assert "duplicate key" in error.messages[0]


@pytest.mark.parametrize(
    "body",
    [
        {"controller_check": "usb_first", "actions": []},
        {"controller_check": "A"},
        {"delegate": {"action": "start"}},
    ],
)
def test_regular_play_decisions_are_rejected_until_confirmed(body):
    decision, done = read_controller_check(
        "```json\n" + json.dumps(body) + "\n```", has_image=True
    )
    assert isinstance(decision, DecisionError)
    assert not done
