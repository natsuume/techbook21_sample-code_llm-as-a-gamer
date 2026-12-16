"""展示用の試行開始時に、主ループが本体の画面で USB の 1P 割り当てを確認する。"""

from switch2_layers.orchestrator.decision_types import (
    Decision,
    DecisionError,
    PressAction,
    WaitAction,
)
from switch2_layers.orchestrator.response_json import read_response_object

CHECK_FORMAT_INSTRUCTION = "\n入力に「ゲーム開始前の USB 1P 確認」の節がある間は、その節の専用の形式 controller_check で答えます。ゲームや委任の手順は確認後に始めます。\n"

CHECK_PROMPT = """## ゲーム開始前の USB 1P 確認
この段階ではゲームの起動・再開・切り替え・委任より先に、最新の画像で USB の割り当てを確かめます。
次に行う操作を一つだけ選び、理由の後の最後の ```json ブロックに {"controller_check":"操作名"} と書いてください。
- ゲームが映っていれば home で HOME に出ます。HOME メニューでは up/down/left/right で下段の「コントローラー」に合わせ、選択中の名前が「コントローラー」のときだけ open_controllers で開きます。
- 「コントローラー」画面の左下の一覧を見ます。いちばん左のコントローラーの下に「USB」が読め、4 つのランプのうち最初の 1 つだけが緑のときだけ usb_first を返します。B で HOME に戻る操作が自動で送られ、その後ゲームの指示が届きます。
- 一覧が空、または USB が左端以外にあるなど、1P が USB でないと確認できた場合は、「持ちかた/順番を変える」を選び、選択を確認して open_order で開きます。
- 順番を変える画面で枠が空なら register で L と R を同時に押します。枠 1 に USB が現れ、A が有効になったら accept_order で確定し、一覧で改めて左端を確かめます。別の機器が枠 1 に入った場合は back で戻ってやり直します。
- 元の画面に戻るには back。画像がない、表示が読めない、または切り替わっている途中なら wait。操作のたびに次の画像を確かめます。"""

_BUTTONS = {
    "home": ("HOME",),
    "back": ("B",),
    "up": ("UP",),
    "down": ("DOWN",),
    "left": ("LEFT",),
    "right": ("RIGHT",),
    "open_controllers": ("A",),
    "open_order": ("A",),
    "register": ("L", "R"),
    "accept_order": ("A",),
    "usb_first": ("B",),
}


def read_system_step(text: str, key: str) -> str | DecisionError:
    """専用の判断形式を確かめ、次のターンで修正できるように誤りの位置を返す。"""
    expected = f'{{"{key}":"状態名"}}'
    try:
        value = read_response_object(text)
    except (ValueError, TypeError, RecursionError) as error:
        return DecisionError((f"{key}: {error}。{expected} の形式で答えてください。",))
    if value.keys() != {key} or not isinstance(value[key], str):
        return DecisionError((f"{key}: {expected} の形式で答えてください。",))
    return value[key]


def read_controller_check(
    text: str, *, has_image: bool
) -> tuple[Decision | DecisionError, bool]:
    """モデルが画像で選んだ手順を本体操作に変換する。完了は一覧で usb_first を観察したときだけ。"""
    step = read_system_step(text, "controller_check")
    if isinstance(step, DecisionError):
        return step, False
    if step == "wait" or not has_image:
        return Decision(actions=(WaitAction(1.0),)), False
    if step not in _BUTTONS:
        return DecisionError(("USB 1P 確認の操作名を指定してください。",)), False
    press = PressAction(
        buttons=_BUTTONS[step], seconds=0.5 if step == "register" else 0.12
    )
    return Decision(actions=(press, WaitAction(1.0))), step == "usb_first"
