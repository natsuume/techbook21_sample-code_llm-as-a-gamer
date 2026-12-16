"""委任型の試行 1 回分の表示状態。ワーカーは最新値を渡し、モニターがスナップショットを読む。"""

from __future__ import annotations

import difflib
import threading
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from itertools import islice
from typing import TYPE_CHECKING

import numpy as np

from switch2_layers.orchestrator.decision_model_switch import DecisionModelKind
from switch2_layers.orchestrator.decision_types import (
    Action,
    DelegateChoice,
    DelegateStart,
)
from switch2_layers.orchestrator.delegate_adjustment import AdjustmentSwitch
from switch2_layers.orchestrator.live_exhibit import ExhibitNote, input_label
from switch2_layers.orchestrator.main_agent_choice import MainAgentChoice
from switch2_layers.orchestrator.turn_input import action_to_json
from switch2_layers.records.operation_log import OperationEvent
from switch2_layers.safety.safety_types import SafetyDetection

if TYPE_CHECKING:
    from pathlib import Path

    from switch2_layers.orchestrator.delegate_record import DelegateRecord

FRAME_HISTORY_SIZE = 12
JEV_IMAGE_HISTORY_SIZE = (
    64  # 次の要求が始まった後も、配信中の Jev 用 JPEG を取得できるようにする。
)
CHANGE_HISTORY_SIZE = 48
DECISION_HISTORY_SIZE = 200
FrameBatch = tuple[tuple[float, bytes], ...]


@dataclass(frozen=True, eq=False)
class LiveSnapshot:
    input_revision: int = 0
    capture_attempt: int = 0
    capture_since: float | None = None
    safety_alert_id: int = 0
    safety_alert: SafetyDetection | None = None
    usb_1p_confirmed: bool = False
    skip_controller_check: bool = False
    software_closed: bool = False
    frame: np.ndarray | None = None
    frame_number: int = 0
    delegated: bool = False
    main_thinking: bool = False
    jev_thinking: bool = False
    main_thinking_since: float | None = None
    jev_thinking_since: float | None = None
    main_last_thinking_seconds: float | None = None
    jev_last_thinking_seconds: float | None = None
    reason: str = ""
    session_number: int | None = None
    main_agent: MainAgentChoice | None = None  # 今のセッションを始めたときの設定
    turn: str = ""
    message: str = ""
    genre: str = ""
    exhibit_note: ExhibitNote | None = None
    notes_dir: Path | None = None
    milestones: tuple[tuple[float, str], ...] = ()
    instructions: tuple[str, ...] = ()
    changes: tuple[str, ...] = ()
    macros: dict[str, tuple[Action, ...]] = field(default_factory=dict)
    macro_descriptions: dict[str, str] = field(default_factory=dict)
    adjustable_macros: tuple[str, ...] = ()
    # 条件付き候補 (when) と実行条件 (execute_when) を使う行動の数
    condition_usage: tuple[int, int] = (0, 0)
    # 今の指示での直近の条件判定 (DelegateRecord.conditions)。まだ判定していなければ None
    condition_report: Mapping[str, object] | None = None
    macro_changes: tuple[str, ...] = ()
    change_history: tuple[tuple[float, str, str], ...] = ()
    recent_frames: FrameBatch = ()
    recent_main_frames: FrameBatch = ()
    recent_jev_images: FrameBatch = ()
    main_images: FrameBatch = ()
    images: FrameBatch = ()
    request_t: float | None = None
    decision: DelegateRecord | None = None
    game_overs: int = 0

    @property
    def controller_check_pending(self) -> bool:
        return not (self.usb_1p_confirmed or self.skip_controller_check)

    @property
    def controls_paused(self) -> bool:
        return self.safety_alert is not None or self.capture_attempt > 0

    def timeline_frames(self) -> dict[float, bytes]:
        """入力履歴に両モデルの直近の要求を加え、同じ撮影時刻を1枚にまとめる。"""
        return dict(
            (
                *self.images,
                *self.recent_frames,
                *self.recent_main_frames,
                *self.main_images,
            )
        )


def condition_rule_text(choice: DelegateChoice) -> str:
    """行動 choice が使う条件を、指示の行の末尾に付ける文にする。条件を使わなければ空文字列。"""
    return "".join(
        f"〔{title}: "
        + "・".join(
            f"{name} {'成立' if expected else '不成立'}"
            for name, expected in required.items()
        )
        + "〕"
        for title, required in (
            ("候補にする条件", choice.when),
            ("実行する条件", choice.execute_when),
        )
        if required
    )


class LiveTrial:
    def __init__(
        self, game_name: str = "", *, skip_controller_check: bool = False
    ) -> None:
        self.game_name = game_name
        self.adjustments = AdjustmentSwitch()
        self.decision_model = DecisionModelKind.JEV
        # 選ばれている主ループのエージェント。主ループがターンの終わりに読み、今のセッションと違えば入れ替える。
        # None なら起動引数の設定を使う
        self.main_agent: MainAgentChoice | None = None
        self.conditions_enabled = False
        self.execution_conditions_enabled = False
        self.condition_revision = 0
        self.condition_history_revision = 0
        self._lock = threading.Lock()
        self._review = threading.Condition(self._lock)
        self._preview_ready = threading.Condition(self._lock)
        self._resume: bool | None = None
        self._state = LiveSnapshot(skip_controller_check=skip_controller_check)
        self._decision_history: deque[dict[str, object]] = deque(
            maxlen=DECISION_HISTORY_SIZE
        )
        self._decision_count = 0
        self._main_history: deque[dict[str, object]] = deque(
            maxlen=DECISION_HISTORY_SIZE
        )
        self._main_count = 0
        self._main_turn: tuple[int, int, str] | None = None
        self._sent_inputs: list[tuple[str, int]] = []
        self._omitted_inputs = 0
        self.started = time.monotonic()
        self._game_over_screen = False
        self.stop_requested = threading.Event()
        self.close_game_requested = threading.Event()

    def snapshot(self) -> LiveSnapshot:
        with self._lock:
            return self._state

    def begin_safety_review(self, detection: SafetyDetection) -> int:
        with self._review:
            alert_id = self._state.safety_alert_id + 1
            self._resume = None
            self._state = replace(
                self._state,
                safety_alert_id=alert_id,
                safety_alert=detection,
                input_revision=self._state.input_revision + 1,
            )
            return alert_id

    def answer_safety_review(self, alert_id: int, resume: bool) -> bool:
        with self._review:
            if (
                self._state.safety_alert is None
                or self._state.safety_alert_id != alert_id
                or self._resume is not None
                or self.stop_requested.is_set()
            ):
                return False
            self._resume = resume
            self._review.notify_all()
            return True

    def wait_for_safety_answer(self, stop: threading.Event) -> bool | None:
        with self._review:
            while self._resume is None:
                if stop.is_set() or self.stop_requested.is_set():
                    return None
                self._review.wait(0.1)
            return self._resume

    def begin_capture_attempt(self, attempt: int, since: float) -> None:
        with self._lock:
            self._state = replace(
                self._state,
                capture_attempt=attempt,
                capture_since=since,
                input_revision=self._state.input_revision + 1,
            )

    def confirm_software_closed(self, input_revision: int) -> bool:
        with self._lock:
            if (
                self._state.controls_paused
                or self._state.input_revision != input_revision
            ):
                return False
            self._state = replace(self._state, software_closed=True)
            self.stop_requested.set()
            return True

    def update(
        self,
        *,
        images: FrameBatch | None = None,
        main_images: FrameBatch | None = None,
        changes: tuple[str, ...] | None = None,
        macro_changes: tuple[str, ...] | None = None,
        **fields: object,
    ) -> None:
        with self._lock:
            if changes is not None:
                fields["changes"] = changes
            if macro_changes is not None:
                fields["macro_changes"] = macro_changes
            if changes or macro_changes:
                elapsed = round(time.monotonic() - self.started, 1)
                entries = tuple(
                    (elapsed, kind, line)
                    for kind, lines in (("指示", changes), ("マクロ", macro_changes))
                    for line in lines or ()
                )
                fields["change_history"] = (entries + self._state.change_history)[
                    :CHANGE_HISTORY_SIZE
                ]
            if images is not None or main_images is not None:
                history = dict(self._state.recent_frames)
                if images is not None:
                    fields["images"] = images
                    jev_history = dict(self._state.recent_jev_images)
                    jev_history.update(images)
                    fields["recent_jev_images"] = tuple(
                        sorted(jev_history.items())[-JEV_IMAGE_HISTORY_SIZE:]
                    )
                    history.update(images)
                if main_images is not None:
                    fields["main_images"] = main_images
                    history.update(main_images)
                recent = tuple(sorted(history.items())[-FRAME_HISTORY_SIZE:])
                fields["recent_frames"] = recent
                main_history = dict(self._state.recent_main_frames)
                main_history.update(self._state.main_images)
                main_history.update(main_images or ())
                fields["recent_main_frames"] = tuple(
                    (t, main_history[t]) for t, _ in recent if t in main_history
                )
            for agent in ("main", "jev"):
                flag = f"{agent}_thinking"
                if flag in fields and fields[flag] != getattr(self._state, flag):
                    now = time.monotonic()
                    since = getattr(self._state, f"{flag}_since")
                    if not fields[flag] and since is not None:
                        fields[f"{agent}_last_thinking_seconds"] = now - since
                    fields[f"{flag}_since"] = now if fields[flag] else None
            self._state = replace(self._state, **fields)

    def preview(self, frame: np.ndarray) -> None:
        with self._preview_ready:
            self._state = replace(
                self._state, frame=frame, frame_number=self._state.frame_number + 1
            )
            self._preview_ready.notify_all()

    def wait_for_preview(self, previous: int) -> None:
        with self._preview_ready:
            self._preview_ready.wait_for(
                lambda: self._state.frame_number != previous, timeout=1
            )

    def record_decision(self, record: DelegateRecord) -> None:
        with self._lock:
            name = record.chosen if not record.error else None
            description = self._state.macro_descriptions.get(name) if name else None
            if record.handling == "adjusting":
                description = "入力を調整中"
            elif record.adjustment and record.handling == "ignored":
                description = "調整結果を破棄"
            elif record.adjustment and record.adjustment.get("labels"):
                description = "・".join(record.adjustment["labels"])
            actions = self._state.macros.get(name) if name and not description else None
            report = record.conditions or {}
            preferred = report.get("preferred")
            self._decision_history.append(
                {
                    "action": record.error or record.chosen,
                    "description": description,
                    "actions": [action_to_json(a) for a in actions]
                    if actions is not None
                    else None,
                    "handling": record.handling,
                    # 実行条件で繰り上げたときだけ、繰り上げる前の選択
                    "promoted_from": preferred if preferred != name else None,
                    "model": record.model,
                    "sent": record.t_sent,
                    "received": record.t_received,
                }
            )
            self._state = replace(self._state, decision=record)
            if record.conditions is not None and record.handling != "ignored":
                self._state = replace(self._state, condition_report=record.conditions)
            self._decision_count += 1

    def begin_main_turn(self, session: int, turn: int, comment: str) -> None:
        with self._lock:
            self._main_turn = (session, turn, comment[:800])
            self._sent_inputs.clear()
            self._omitted_inputs = 0

    def record_operation(self, event: OperationEvent) -> None:
        if event.source != "orchestrator" or not event.ok:
            return
        label = input_label(event.action)
        if not label:
            return
        with self._lock:
            if self._main_turn is None:
                return
            if self._omitted_inputs:
                self._omitted_inputs += 1
            elif self._sent_inputs and self._sent_inputs[-1][0] == label:
                self._sent_inputs[-1] = (label, self._sent_inputs[-1][1] + 1)
            elif len(self._sent_inputs) < 32:
                self._sent_inputs.append((label, 1))
            else:
                self._omitted_inputs = 1

    def finish_main_turn(self) -> None:
        with self._lock:
            if self._main_turn is None:
                return
            session, turn, comment = self._main_turn
            self._main_history.append(
                {
                    "session": session,
                    "turn": turn,
                    "comment": comment,
                    "inputs": tuple(self._sent_inputs),
                    "omitted": self._omitted_inputs,
                }
            )
            self._main_count += 1
            self._main_turn = None

    def main_history(self, after: int) -> tuple[int, list[dict[str, object]]]:
        with self._lock:
            oldest = self._main_count - len(self._main_history)
            offset = after - oldest if oldest <= after <= self._main_count else 0
            return self._main_count, list(islice(self._main_history, offset, None))

    def record_milestone(self, seconds: float, text: str) -> None:
        with self._lock:
            history = self._state.milestones
            if not history or history[0][1] != text:
                self._state = replace(
                    self._state, milestones=((seconds, text), *history[:11])
                )

    def snapshot_with_history(
        self, after: int
    ) -> tuple[LiveSnapshot, int, list[dict[str, object]]]:
        with self._lock:
            size = self._decision_count
            oldest = size - len(self._decision_history)
            offset = after - oldest if oldest <= after <= size else 0
            return self._state, size, list(islice(self._decision_history, offset, None))

    def set_macros(self, macros: dict[str, tuple[Action, ...]]) -> None:
        state = self.snapshot()
        previous = state.macros
        if macros != previous:
            changes = []
            for name in sorted(macros.keys() | previous.keys()):
                if name not in previous:
                    changes.append(f"追加　{name}")
                elif name not in macros:
                    changes.append(f"削除　{name}")
                elif macros[name] != previous[name]:
                    changes.append(f"更新　{name}")
            self.update(
                macros=macros,
                adjustable_macros=tuple(
                    name for name in state.adjustable_macros if name in macros
                ),
                macro_changes=tuple(changes),
                macro_descriptions={
                    name: desc
                    for name, desc in state.macro_descriptions.items()
                    if name in macros
                },
            )

    def observe_game_over(self, probability: float) -> None:
        if self.stop_requested.is_set():
            return
        with self._lock:
            if probability >= 0.8 and not self._game_over_screen:
                self._game_over_screen = True
                self._state = replace(
                    self._state, game_overs=self._state.game_overs + 1
                )
            elif probability <= 0.2:
                self._game_over_screen = False

    def set_decision_model(self, model: DecisionModelKind) -> None:
        """次の要求から使う判断モデルを替える。切り替え前に送った委任の要求の応答は使わない。"""
        with self.adjustments.lock:
            if self.decision_model is model:
                return
            self.decision_model = model
            # controller が委任の通し番号を進め、前の番号の応答を ignored にする
            self.condition_revision += 1
            self.adjustments.wake.set()
        # 前のモデルに渡した画像と思考時間を、替えた後のモデルのものとして画面に出さない
        self.update(jev_thinking=False)
        self.update(images=(), jev_last_thinking_seconds=None, condition_report=None)

    def set_conditions(self, enabled: bool, *, execution: bool = False) -> None:
        with self.adjustments.lock:
            old = (
                self.execution_conditions_enabled
                if execution
                else self.conditions_enabled
            )
            if old == enabled:
                return
            if execution:
                self.execution_conditions_enabled = enabled
            else:
                self.conditions_enabled = enabled
            if not (self.conditions_enabled or self.execution_conditions_enabled):
                self.condition_history_revision += 1
            self.condition_revision += 1
            self.adjustments.wake.set()
        # 前の設定での判定を、今の結果として出さない
        self.update(condition_report=None)

    def set_instructions(self, values: DelegateStart) -> None:
        # 前の委任や前の指示での判定を、今の結果として出さない
        self.update(condition_report=None)
        lines = (
            # 判定の様子がスクロールせずに見えるよう、条件を先頭に置く
            *(
                f"条件　{name}　{condition.question}"
                for name, condition in values.conditions.items()
            ),
            *(f"タスク　{line}" for line in values.tasks),
            *(f"注意　{line}" for line in values.cautions),
            f"待機　{values.none_description}",
            *(
                f"行動　{choice.name}　{choice.description}{condition_rule_text(choice)}"
                for choice in values.choices
            ),
        )
        # 委任指示の変更元は controller だけ。差分の計算中も映像は更新できる。
        state = self.snapshot()
        previous = state.instructions
        descriptions = dict(state.macro_descriptions)
        descriptions.update(
            (c.name, c.description) for c in values.choices if c.description.strip()
        )
        adjustable = tuple(c.name for c in values.choices if c.adjust is not None)
        if previous != lines:
            changes = tuple(
                line
                for line in difflib.ndiff(previous, lines)
                if line.startswith(("+ ", "- "))
            )
            self.update(
                instructions=lines,
                condition_usage=(
                    sum(bool(choice.when) for choice in values.choices),
                    sum(bool(choice.execute_when) for choice in values.choices),
                ),
                changes=changes,
                macro_descriptions=descriptions,
                adjustable_macros=adjustable,
            )
        elif (
            descriptions != state.macro_descriptions
            or adjustable != state.adjustable_macros
        ):
            self.update(macro_descriptions=descriptions, adjustable_macros=adjustable)
