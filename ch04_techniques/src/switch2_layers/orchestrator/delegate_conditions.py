"""委任中の画像で共有条件を一括判定し、今回提示するマクロを決める。"""

import re
from collections.abc import Mapping
from dataclasses import dataclass

from switch2_layers.error_text import describe_exception
from switch2_layers.orchestrator.monitor_loop import MonitorAsker
from switch2_layers.surface.jev_client import JevError, JevImage
from switch2_layers.surface.surface_questions import (
    QuestionKind,
    QuestionType,
    SurfaceQuestion,
)


def condition_instructions(presentation: bool, execution: bool) -> str:
    if not (presentation or execution):
        return "\nJev の提示条件と実行条件はオフです。\n"
    lines = [
        '実際の画面で確認できる目印は delegate.conditions に定義できます。例: {"ready":{"question":"画面右上の READY が点灯しているか"}}。',
        "行動選択のたびに最新画像1枚で全条件をまとめて判定します。戦術の優先順位は行動選択に任せます。",
    ]
    if presentation:
        lines.append(
            '提示条件が有効です。choices の "when":{"ready":true} は条件成立時だけ候補を提示します。'
        )
    else:
        lines.append("提示条件 when はオフです。")
    if execution:
        lines.append(
            '実行条件が有効です。choices の "execute_when":{"ready":true} は候補を提示し、条件が不成立・不明なら同じ応答から実行可能な候補を繰り上げます。'
        )
    else:
        lines.append("実行条件 execute_when はオフです。")
    lines.append(
        "各欄は省略可。false は偽を要求し、複数条件はすべて一致が必要です。条件は共有できます。初回は即時反映、以降は true_streak と false_streak（各既定1）で連続回数を指定できます。conditions は更新時に全体を置換、省略時は引き継ぎます。"
    )
    return "\n" + "\n".join(lines) + "\n"


@dataclass(frozen=True)
class Condition:
    question: str
    true_streak: int = 1
    false_streak: int = 1

    def as_json(self) -> dict[str, object]:
        return {
            "question": self.question,
            "true_streak": self.true_streak,
            "false_streak": self.false_streak,
        }


def read_conditions(raw: object) -> dict[str, Condition]:
    if not isinstance(raw, dict):
        raise TypeError("must be an object")
    rules = {}
    for name, spec in raw.items():
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]*", name):
            raise ValueError(f"invalid condition name: {name!r}")
        if not isinstance(spec, dict) or spec.keys() - {
            "question",
            "true_streak",
            "false_streak",
        }:
            raise ValueError(f"{name}: expected question and optional streaks")
        question = spec.get("question")
        if not isinstance(question, str) or not question.strip():
            raise ValueError(f"{name}.question must be a non-empty string")
        counts = [spec.get(key, 1) for key in ("true_streak", "false_streak")]
        if any(type(n) is not int or n < 1 for n in counts):
            raise ValueError(f"{name}: streaks must be positive integers")
        rules[name] = Condition(question, *counts)
    return rules


@dataclass(frozen=True)
class Observation:
    active: bool | None
    last: bool | None
    count: int


def matches_conditions(
    required: Mapping[str, bool], observations: Mapping[str, Observation]
) -> bool:
    return all(observations[name].active is value for name, value in required.items())


def observe(
    rule: Condition, score: float | None, previous: Observation | None
) -> Observation:
    if score is None or score == 0.5:
        return Observation(None, None, 0)
    value = score > 0.5
    count = previous.count + 1 if previous and previous.last == value else 1
    needed = rule.true_streak if value else rule.false_streak
    active = value if previous is None or count >= needed else previous.active
    return Observation(active, value, min(count, needed))


def evaluate_conditions(
    asker: MonitorAsker,
    rules: Mapping[str, Condition],
    history: Mapping[str, Observation],
    image: JevImage,
) -> tuple[dict[str, Observation], dict[str, object]]:
    questions = [
        SurfaceQuestion(
            name, rule.question, QuestionKind.DELEGATE, "", QuestionType.NOUL
        )
        for name, rule in rules.items()
    ]
    report: dict[str, object] = {}
    try:
        answers = asker.ask({"image": image.reference}, questions, [image])
        scores = answers.nouls
        report["usage"] = answers.usage
    except (JevError, OSError) as error:
        scores = {}
        report["error"] = describe_exception(error)
    states = {
        name: observe(rule, scores.get(name), history.get(name))
        for name, rule in rules.items()
    }
    report["scores"] = dict(scores)
    report["values"] = {name: state.active for name, state in states.items()}
    return states, report
