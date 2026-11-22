from switch2_layers.orchestrator.decision_types import DelegateStart, DelegateUpdate
from switch2_layers.orchestrator.delegate_conditions import Condition, observe
from switch2_layers.orchestrator.delegate_loop import ActiveDelegation


def test_first_sample_asymmetric_streaks_and_unknown():
    rule = Condition("点灯中か", true_streak=3, false_streak=2)
    state = None
    sequence = [
        (0.9, True),
        (0.1, True),
        (0.9, True),
        (0.1, True),
        (0.1, False),
        (0.9, False),
        (0.9, False),
        (0.9, True),
        (0.5, None),
        (None, None),
        (0.1, None),
        (0.1, False),
    ]
    for score, expected in sequence:
        state = observe(rule, score, state)
        assert state.active is expected


def test_updates_keep_history_only_for_unchanged_conditions():
    rule = Condition("表示されているか")
    rules = {"stable": rule, "changed": rule, "removed": rule}
    active = ActiveDelegation(DelegateStart(("目標",), (), (), conditions=rules), 0, 2)
    first = observe(rule, 0.9, None)
    active.condition_history = dict.fromkeys(rules, first)
    active.update(
        DelegateUpdate(conditions={"stable": rule, "changed": Condition("回転中か")})
    )
    assert active.condition_history == {"stable": first}
