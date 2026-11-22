"""展示でプレイしたソフトを、HOME の表示を確かめながら終了する。"""

from switch2_layers.orchestrator.controller_check import read_system_step
from switch2_layers.orchestrator.decision_types import (
    Decision,
    DecisionError,
    PressAction,
    WaitAction,
)

CLOSE_FORMAT_INSTRUCTION = "\n入力に「対象ソフトの終了」の節があるときは、その節の software_close 形式で答えます。\n"

_BUTTONS = {
    "game": "HOME",
    "back": "B",
    "up": "UP",
    "down": "DOWN",
    "left": "LEFT",
    "right": "RIGHT",
    "target_running": "X",
    "close_selected": "A",
}


class SoftwareClose:
    def __init__(self) -> None:
        self.awaiting_confirmation = False

    def prompt(self, game_name: str) -> str:
        target = (
            f"対象は「{game_name}」。"
            if game_name
            else "対象は現在プレイ中のソフト。HOME の「プレイ中」の絵でタイトルを読み、終了後も同じタイトルを確認します。"
        )
        return f"""
## 対象ソフトの終了
{target}プレイを終え、最新の画像で確認した状態を最後の ```json ブロックに {{"software_close":"状態名"}} と書きます。
- ゲーム画面なら game (HOME)。コントローラー画面、一覧やユーザー選択なら back (B) で HOME に戻ります。
- HOME では対象ソフトの絵を選ぶ方向を up/down/left/right で指定します。
- 対象の名前と「プレイ中」、右下の「X ソフトをおわる」が確認できれば target_running (X)。
- 対象に X を送って終了確認を待っているか: {"はい" if self.awaiting_confirmation else "いいえ"}。送った後の終了確認で「終了する」が選択中なら close_selected (A)。
  「キャンセル」が選択中なら right。今回 X を送っていない確認画面なら back。
- HOME で対象ソフトを選び、名前が一致し、その絵に「プレイ中」が付いていないことが見えたら closed。起動前だった場合も同じです。
- 別のソフトがプレイ中、または対象を特定できない場合は unidentified。画面の遷移中は wait。"""

    def read(
        self, text: str, *, has_image: bool
    ) -> tuple[Decision | DecisionError, bool]:
        step = read_system_step(text, "software_close")
        if not has_image:
            return DecisionError(("ソフトの終了を確認する画像がありません。",)), False
        if isinstance(step, DecisionError):
            return step, False
        if step == "wait":
            return Decision(actions=(WaitAction(1.0),)), False
        if step == "closed" and not self.awaiting_confirmation:
            return Decision(actions=()), True
        if step == "unidentified":
            return DecisionError(("終了対象のソフトを特定できません。",)), False
        if step not in _BUTTONS or (
            step == "close_selected" and not self.awaiting_confirmation
        ):
            return DecisionError(
                ("終了手順と最新の画像に合う状態名を指定してください。",)
            ), False
        if step != "right":
            self.awaiting_confirmation = step == "target_running"
        press = PressAction(buttons=(_BUTTONS[step],), seconds=0.12)
        return Decision(actions=(press, WaitAction(1.0))), False
