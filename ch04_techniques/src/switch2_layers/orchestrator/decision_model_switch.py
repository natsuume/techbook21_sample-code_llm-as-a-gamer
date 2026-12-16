"""ライブモニターの「展示操作」で切り替える判断モデル (Jev か OpenAI Decisions API) の種類と、要求の振り分け。

判断モデルは、委任の行動の選択と安全の監視に使うモデル。選択は試行 (LiveTrial.decision_model) が持ち、
DecisionModelSwitch が要求のたびに読むため、切り替えは次の要求から効く。
"""

from collections.abc import Callable, Mapping, Sequence
from enum import StrEnum

from switch2_layers.surface.decisions_client import API_KEY_ENV as DECISIONS_KEY_ENV
from switch2_layers.surface.jev_client import API_KEY_ENV as JEV_KEY_ENV
from switch2_layers.surface.jev_client import ClosableAsker, JevAnswers, JevImage
from switch2_layers.surface.surface_questions import SurfaceQuestion


class DecisionModelKind(StrEnum):
    """判断モデルの種類。値は /api/decision-model と delegate.jsonl の model に書く文字列。"""

    JEV = "jev"
    DECISIONS = "decisions"


# 画面と主ループへの案内に出す名前
DECISION_MODEL_LABELS: dict[DecisionModelKind, str] = {
    DecisionModelKind.JEV: "Jev",
    DecisionModelKind.DECISIONS: "Decisions API",
}
DECISION_MODEL_KEY_ENVS: dict[DecisionModelKind, str] = {
    DecisionModelKind.JEV: JEV_KEY_ENV,
    DecisionModelKind.DECISIONS: DECISIONS_KEY_ENV,
}


def available_decision_models(
    environ: Mapping[str, str],
) -> tuple[DecisionModelKind, ...]:
    """API キーの環境変数が空でない判断モデルを、DecisionModelKind の順で返す。"""
    return tuple(
        model
        for model in DecisionModelKind
        if environ.get(DECISION_MODEL_KEY_ENVS[model], "").strip()
    )


def decision_model_change_text(model: DecisionModelKind) -> str:
    """判断モデルが model に替わったことを主ループに伝える、次の入力に足す文を返す。

    主ループの変わらない指示と出来事の文は「Jev」と書いてあるため、その読み替えも伝える。
    """
    label = DECISION_MODEL_LABELS[model]
    text = f"\n委任で行動を選ぶモデルは、今から「{label}」です。"
    if model is not DecisionModelKind.JEV:
        text += (
            "指示や出来事の文に「Jev」とあるところは、このモデルのことと読み替えてください。"
            "Jev の選び方の癖の説明は、当てはまらないことがあります。"
        )
    return text + f"状況の説明の文では、このモデルを「{label}」と呼んでください。\n"


class DecisionModelSwitch:
    """要求を、その時点で選ばれている判断モデルに送る (ClosableAsker の実装)。

    askers     判断モデル → 要求の送り先。使えるモデルだけを入れる
    selected   今選ばれている判断モデルを返す関数
    """

    def __init__(
        self,
        askers: Mapping[DecisionModelKind, ClosableAsker],
        selected: Callable[[], DecisionModelKind],
    ) -> None:
        self.askers = askers
        self.selected = selected

    def ask(
        self,
        state: Mapping[str, object],
        questions: Sequence[SurfaceQuestion],
        images: Sequence[JevImage],
    ) -> JevAnswers:
        """選ばれている判断モデルの ask を 1 回呼ぶ。"""
        return self.current().ask(state, questions, images)

    def current(self) -> ClosableAsker:
        """今選ばれている判断モデルの送り先を返す (続けて送る要求を、途中で切り替わっても同じモデルに送るため)。"""
        return self.askers[self.selected()]

    def close(self) -> None:
        """すべての送り先を閉じる。"""
        for asker in self.askers.values():
            asker.close()
