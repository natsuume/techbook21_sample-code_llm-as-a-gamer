"""委任マクロの1入力を、主ループが定義した候補だけで調整する。"""

import math
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from switch2_remote.controller_state import DPAD_DIRECTIONS

from switch2_layers.buttons import allowed_buttons
from switch2_layers.hardware.pad_output import MAX_HOLD_SECONDS
from switch2_layers.orchestrator.decision_types import Action, PressAction, StickName
from switch2_layers.orchestrator.json_values import seconds_problem
from switch2_layers.surface.surface_questions import (
    Choice,
    QuestionKind,
    QuestionType,
    SurfaceQuestion,
)

DIRECTIONS = {
    "left": (-1, 0),
    "right": (1, 0),
    "up": (0, 1),
    "down": (0, -1),
    "up_left": (-1, 1),
    "up_right": (1, 1),
    "down_left": (-1, -1),
    "down_right": (1, -1),
}
INSTRUCTIONS = """
Jev の入力調整が有効です。リアルタイムの探索も委任できます。
委任の開始・更新時に、現在の画面とタスクを見て、delegate.choices の行動ごとに固定操作か多段操作かを選んでください。
どちらも name に登録済みのマクロを指定します。固定操作では adjust を省き、Jev が選んだマクロをそのまま実行します。
多段操作では adjust を指定し、Jev がその行動を選んだ後に、最新画面を見て実行する入力を選びます。
委任中は update で choices を置き換え、同じ行動でも方式を切り替えられます。
adjust.index はマクロ内で調整する press の位置です（操作列の先頭が0）。例として、目標が自分の左右どちらかにあるときに横位置を合わせる行動なら、次のように書けます。
{"index":0,"stick":"left","groups":[
[{"label":"目標が自分より左なら左へ","direction":"left"},{"label":"目標が自分より右なら右へ","direction":"right"}],
[{"label":"横のずれが自分の横幅以内なら弱く短く","strength":0.4,"seconds":0.1},{"label":"横のずれが自分の横幅を超えたら強く長く","strength":1,"seconds":0.2}]]}
groups は1〜4組で、各組は1〜12候補です。Jev は複数候補のある各組から1つずつ選びます。
各組の label には、元の行動を選ぶ場面の範囲で、その組の候補がちょうど1つに決まるよう、最新画面で見分けられる条件を書きます。
1候補だけの組はその値を使います。少なくとも1組には2候補以上を指定してください。同一グループの候補に同じ項目を指定し、
グループ間では項目を重ねません。direction は up/down/left/right と up_left 等の斜め、strength は0より大きく1以下。
stick は left（既定）または right。direction/strength の調整には元の press でそのスティックを倒してください。
buttons は同時押しのボタン名の配列、seconds は押下秒数です。省いた項目は元の入力を使います。
"""


class AdjustmentSwitch:
    """切り替えと操作送信を同じロックで直列化し、停止時は実行ループを起こす。"""

    def __init__(self, enabled: bool = False) -> None:
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.enabled = enabled
        self.revision = 0

    def set(self, enabled: bool) -> None:
        with self.lock:
            if self.enabled != enabled:
                self.enabled = enabled
                self.revision += 1
                self.wake.set()


@dataclass(frozen=True)
class InputOption:
    label: str
    direction: str | None = None
    strength: float | None = None
    seconds: float | None = None
    buttons: tuple[str, ...] | None = None

    def as_json(self) -> dict[str, object]:
        values = {k: v for k, v in vars(self).items() if v is not None}
        if self.buttons is not None:
            values["buttons"] = list(self.buttons)
        return values


@dataclass(frozen=True)
class InputAdjustment:
    index: int
    stick: StickName
    groups: tuple[tuple[InputOption, ...], ...]

    def as_json(self) -> dict[str, object]:
        return {
            "index": self.index,
            "stick": self.stick,
            "groups": [[o.as_json() for o in group] for group in self.groups],
        }

    def target(self, macro: Sequence[Action]) -> PressAction:
        if self.index >= len(macro) or not isinstance(
            base := macro[self.index], PressAction
        ):
            raise ValueError("index must identify a press in the fallback macro")
        for group in self.groups:
            for option in group:
                if (option.direction or option.strength is not None) and not any(
                    base.sticks.get(self.stick, (0, 0))
                ):
                    raise ValueError(
                        "stick adjustment needs a non-neutral fallback stick"
                    )
                if option.buttons == () and not base.sticks:
                    raise ValueError(
                        "an option would leave the press without buttons or sticks"
                    )
        return base

    def questions(self) -> list[SurfaceQuestion]:
        return [
            SurfaceQuestion(
                name=f"adjust_{i}",
                instructions=f"frames の最新画像で action を実行するために adjustment.groups[{i}] のどの入力を使うか。",
                kind=QuestionKind.DELEGATE,
                target="",
                question_type=QuestionType.CHOICE,
                choices=tuple(
                    Choice(f"v{j}", option.label) for j, option in enumerate(group)
                ),
            )
            for i, group in enumerate(self.groups)
            if len(group) > 1
        ]

    def resolve(
        self, base: PressAction, answers: Mapping[str, Mapping[str, float]]
    ) -> tuple[PressAction, tuple[str, ...]]:
        labels = []
        direction, strength = None, None
        buttons, seconds = base.buttons, base.seconds
        for i, group in enumerate(self.groups):
            option = group[0]
            if len(group) > 1:
                scores = answers.get(f"adjust_{i}", {})
                keys = [f"v{j}" for j in range(len(group))]
                if set(scores) != set(keys) or any(
                    seconds_problem(scores[k], 1, True) for k in keys
                ):
                    raise ValueError(f"invalid Jev choice probabilities for adjust_{i}")
                option = group[max(range(len(group)), key=lambda j: scores[keys[j]])]
            labels.append(option.label)
            if option.buttons is not None:
                buttons = option.buttons
            if option.seconds is not None:
                seconds = option.seconds
            direction = option.direction or direction
            strength = option.strength or strength
        sticks = dict(base.sticks)
        if direction or strength is not None:
            xy = sticks[self.stick]
            magnitude = strength or min(1.0, math.hypot(*xy))
            x, y = DIRECTIONS[direction] if direction else xy
            scale = magnitude / math.hypot(x, y)
            sticks[self.stick] = (x * scale, y * scale)
        return replace(base, buttons=buttons, sticks=sticks, seconds=seconds), tuple(
            labels
        )


def read_adjustment(raw: object) -> InputAdjustment:
    if not isinstance(raw, dict) or set(raw) - {"index", "stick", "groups"}:
        raise ValueError("expected index, stick and groups")
    index, stick, groups = (
        raw.get("index", 0),
        raw.get("stick", "left"),
        raw.get("groups"),
    )
    if type(index) is not int or index < 0 or stick not in ("left", "right"):
        raise ValueError("invalid press index or stick")
    if not isinstance(groups, list) or not 1 <= len(groups) <= 4:
        raise ValueError("expected 1 to 4 input groups")
    used = set()
    parsed = []
    for i, group in enumerate(groups):
        if not isinstance(group, list) or not 1 <= len(group) <= 12:
            raise ValueError(f"groups[{i}] needs 1 to 12 alternatives")
        options = []
        fields = None
        labels = set()
        for item in group:
            if not isinstance(item, dict):
                raise TypeError("each alternative must be an object")
            keys = set(item) - {"label"}
            if (
                not keys
                or keys - {"buttons", "seconds", "direction", "strength"}
                or keys & used
            ):
                raise ValueError("unknown, empty or overlapping adjustment fields")
            if fields is not None and fields != keys:
                raise ValueError("alternatives in a group must set the same fields")
            fields = keys
            label = item.get("label")
            if not isinstance(label, str) or not label.strip() or label in labels:
                raise ValueError("each alternative needs a distinct non-empty label")
            labels.add(label)
            if "direction" in keys and item["direction"] not in tuple(DIRECTIONS):
                raise ValueError("invalid stick direction")
            for key, maximum in (("strength", 1), ("seconds", MAX_HOLD_SECONDS)):
                if key in keys and seconds_problem(item[key], maximum, False):
                    raise ValueError(f"invalid {key}")
            values = dict(item)
            if "buttons" in keys:
                buttons = item["buttons"]
                if isinstance(buttons, str):
                    buttons = [buttons]
                if (
                    not isinstance(buttons, list)
                    or not all(
                        isinstance(b, str) and b in allowed_buttons() for b in buttons
                    )
                    or len(set(buttons)) != len(buttons)
                    or len(set(buttons).intersection(DPAD_DIRECTIONS)) > 1
                ):
                    raise ValueError("invalid delegate button combination")
                values["buttons"] = tuple(buttons)
            options.append(InputOption(**values))
        used.update(fields)
        parsed.append(tuple(options))
    if all(len(group) == 1 for group in parsed):
        raise ValueError(
            "provide at least one group with alternatives, or put the fixed inputs in the macro's press"
        )
    return InputAdjustment(index, stick, tuple(parsed))
