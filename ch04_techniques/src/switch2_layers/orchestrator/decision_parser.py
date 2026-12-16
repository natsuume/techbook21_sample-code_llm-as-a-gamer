"""主ループの Claude Code の応答の本文から、最後の ```json のコードブロックを読み、Decision にする。I/O を持たない。

コードブロック:
    response_json が最後の判断を取り出し、表記を補正する。応答の途中で切れた JSON や重複キーは誤り。
JSON の形 (どのキーも省ける。どの object も、ここに無いキーがあれば誤り):
    {
      "actions": [<操作>, ...],
      "macros": {"set": {<名前>: [<操作>, ...], ...}, "delete": [<名前>, ...]},
      "monitor": {"action": "create", "name": <文字列>, "cases": [<条件>, ...]} | {"action": "stop"} | null
    }
    操作:
        {"type": "press", "buttons": [<ボタン名>, ...], "sticks": {"left": {"x": 数, "y": 数}, "right": {...}},
         "seconds": 数}                                  buttons・sticks・seconds はどれも省ける (下の規則)
        {"type": "wait", "seconds": 数}
        {"type": "procedure", "name": <手順の名前>, "args": {<引数の名前>: 値, ...}}
        {"type": "macro", "name": <マクロの名前>}
    条件:
        {"condition": <文字列>, "actions": [<操作>, ...], "repeat": "every" | "once"}
--mode delegate の JSON の形 (parse_decision の delegate に DelegateContext を渡したとき。monitor の代わりに delegate):
    {
      "actions": [<操作>, ...],
      "macros": {"set": {...}, "delete": [...]},
      "delegate": {"action": "start", "tasks": [<文>, ...], "cautions": [<文>, ...], "choices": [<行動>, ...]}
                | {"action": "update", "tasks": [...], "cautions": [...], "choices": [...]}
                | {"action": "stop"} | null
    }
    両モードとも、macros が名前から操作列への表だけで、set と delete を含まなければ、macros.set として読む。
    行動:
        {"name": <マクロの名前>, "description": <文>}
    start と update の tasks・cautions・choices は、どれも省ける。start で省いたキーは前の委任 (DelegateContext.previous)
    の値で埋め、update で省いたキーは変えない (DelegateUpdate の None)。delegate の null は None (委任を変えない)。
    none_description は start と update で指定できる。省略時は前の説明を引き継ぎ、初回は既定の説明を使う。
    委任中でも、委任を始める前でもない (DelegateContext.active が False) ときの update と stop は誤りにせず、そのまま
    DelegateUpdate・DelegateStop にする (JSON を書く間に委任が終わっていることがあるため。当てるかどうかは
    orchestrator_controller が決める)。update と stop の値の規則は、委任中かに依らず確かめる。
    delegate を渡さないとき (--mode orchestrator) は、最上位の delegate は知らないキーの誤り。渡したときは、最上位の
    monitor が知らないキーの誤り。
誤りにするもの:
    - 判断候補が無い、表記を補正しても最後の候補を JSON として読めない
      (json.loads の NaN・Infinity・-Infinity と、1e999 のように float で無限大になる数は読めるが、下の秒数・スティックの
      規則で誤りになる)、最上位が object でない
    - object に知らないキーがある。値の型が違う (actions・buttons・cases・delete が配列でない、sticks・args・set が
      object でない、名前や文が文字列でない、数が int か float でない (bool も誤り) など)。actions と macros は null も誤り
    - type が press・wait・procedure・macro のどれでもない (type が無いときも誤り)
    - buttons に BUTTON_ORDER (switch2_remote.controller_state) に無い名前がある (大文字小文字を区別する)。押せない
      ボタン (HOME など) は誤りにしない (実行のときに PadOutput.apply が外し、主ループに知らせる)
    - 1 つの press の buttons に、十字キー (UP・RIGHT・DOWN・LEFT) が 2 つ以上ある
    - press に buttons も sticks も無い (空の配列と空の object は、無いものとして扱う)
    - press と wait の seconds が 0 以下・nan・無限大、または MAX_ACTION_SECONDS を超える。wait には seconds が要る
    - sticks のキーが left・right でない。スティックの値に x か y が無い。x か y が -1〜1 の外 (nan・無限大を含む)、
      または math.hypot(x, y) が 1 を超える
    - 秒数とスティックの値に、float に収まらない大きな整数がある (有限の数でない、または範囲の外として扱う)
    - procedure の name が procedures.PROCEDURE_NAMES に無い、または args が手順の引数に合わない
      (procedures.procedure_argument_errors)
    - macro の name が、この JSON の macros を当てた後の登録に無い。当てた後の登録は、registered_macros に
      macros.set の名前を足し、macros.delete の名前を除いたもの (set と delete の両方にある名前は、除いた側になる。
      macro_registry.MacroRegistry.apply_changes と同じ順)。actions と monitor の条件の actions の両方で確かめる
    - macros.set のマクロの操作の列に macro がある (マクロの中からマクロは呼べない)
    - monitor の action が create・stop のどちらでもない。stop に action のほかのキーがある
    - monitor の create で、name が無い、cases が 0 個か MAX_MONITOR_CASES 個を超える、条件の文が空か空白だけ、
      repeat が every・once のどちらでもない (repeat が無いときも誤り)
委任の指示の誤り (delegate に DelegateContext を渡したとき):
    - delegate が object でも null でもない。action が無いか、start・update・stop のどれでもない。stop に action の
      ほかのキーがある。start・update に action・tasks・cautions・choices・none_description のほかのキーがある。
      none_description が文字列でないか、空か空白だけ
    - 委任中 (DelegateContext.active) に start を書いた (委任中でないときの update と stop は誤りにしない)
    - start で tasks・cautions・choices のどれかを省いたのに、前の委任 (DelegateContext.previous) が無い
    - tasks が配列でないか、要素が 1〜MAX_DELEGATE_TASKS 個でない。cautions が配列でないか、要素が
      0〜MAX_DELEGATE_CAUTIONS 個でない。tasks・cautions の要素が文字列でないか、空か空白だけ
    - choices が配列でないか、要素が 1〜MAX_DELEGATE_CHOICES 個でない。行動が object でない、name か description が
      無いか文字列でない、知らないキーがある、description が空か空白だけ
    - 行動の name が、この JSON の macros を当てた後の登録に無い (actions の macro と同じ照らし方)、
      delegate_questions.RESERVED_OPTION_NAMES の名前、同じ choices の前の行動と同じ名前、または HOME を押すマクロ
      (マクロの操作の列を action_executor.expand_actions で展開した列に、buttons に HOME を含む press がある。マクロの
      操作の列は、この JSON の macros.set にあればそれ、無ければ DelegateContext.macros のもの)
    - start で省いて前の委任から使う choices の行動が、この JSON の macros を当てた後の登録に無いか、HOME を押す
      マクロ。委任中の update で省いて今の委任から使う choices の行動が、この JSON の macros を当てた後の登録に無い
      (HOME を押すかは、下の macros.set の規則で確かめる。委任中でないときの update で省いた choices は確かめない)
    - 委任中 (DelegateContext.active。委任を始める前を含む) に、macros.set で、委任の行動のマクロを HOME を押す
      操作の列にした (その操作の列を action_executor.expand_actions で展開した列に、buttons に HOME を含む press が
      ある)。委任の行動は、この JSON の update が choices を書いていればその choices、そうでなければ今の委任
      (DelegateContext.previous) の choices。delegate のキーの有無と値に依らず確かめる (delegate が無い・null・
      choices を省いた update・stop のどれでも誤り。stop で委任を終える JSON でも誤り)。委任の行動に使っていない
      マクロは、HOME を押す列でも登録できる
    - 委任中に、今の委任 (DelegateContext.previous) の choices の name を macros.delete に書いた (同じ JSON に update
      や stop があっても誤り)
値の直し方:
    PressAction.buttons は pad_action.sort_buttons の順 (重複を除く)、スティックの値と秒数は float にする。
    seconds を省いた press は seconds=None (短押し)。procedure の args は JSON の値のまま入れる。
    JSON に無いキーは、Decision の既定値 (空の actions・空の macros・監視と委任の指示なし) にする。monitor と
    delegate の null も None。tasks・cautions・choices の文と名前は書かれたまま (前後の空白も残す) 入れる。
誤りの説明:
    見つけた誤りをすべて、1 つずつ別の文にして DecisionError.messages に入れる。値の型が違うときは、その値の中は
    確かめない。キーや値についての誤りは `<パス>: <説明>` の形にする。パスは最上位のキーから `.<キー>` と
    `[<位置>]` (0 始まり) でたどる (例: `actions[1].buttons[0]`、`macros.set.next_message[0].type`、
    `monitor.cases[2].condition`)。誤りごとのパスは次のとおり:
        値の誤り・知らないキー               その値 (キー) のパス
        要るキーが無い                       そのキーのパス (例: type の無い操作は `actions[0].type`)
        press に buttons も sticks も無い     その操作のパス (`actions[0]`)
        十字キーが 2 つ以上                   buttons のパス (`actions[0].buttons`)
        スティックの長さが 1 を超える          そのスティックのパス (`actions[0].sticks.left`)
        条件の数が 0 個か上限を超える          cases のパス (`monitor.cases`)
        登録に無いマクロ                      その操作の name のパス (`actions[0].name`)
        マクロの中の macro                    その操作の type のパス (`macros.set.next_message[0].type`)
        手順の引数                           args の下のパス (`actions[0].args.count`。args が object でなければ
                                             `actions[0].args`)
        委任の指示の形の誤り                  その値のパス (`delegate`・`delegate.action`・`delegate.tasks[0]`・
                                             `delegate.choices[1].description` など)
        委任中の start                        `delegate.action`
        前の委任が無いのに省いたキー          そのキーのパス (例: `delegate.tasks`)
        tasks・cautions・choices の数         その配列のパス (例: `delegate.choices`)
        行動の name の誤り (登録に無い・予約の名前・重複・HOME を押すマクロ)
                                             その行動の name のパス (`delegate.choices[1].name`)
        省いて前の委任か今の委任から使う choices の誤り
                                             `delegate.choices`
        委任中に、委任の行動のマクロを HOME を押す操作の列にする
                                             そのマクロの macros.set のパス (`macros.set.<名前>`)
        委任中の行動のマクロを消す            その名前のパス (`macros.delete[0]`)
    判断候補が無い・JSON として読めない・最上位が object でないときは、パスを
    付けない文にする。読み取りの中で想定外の例外が出たときも、例外を外に出さず、UNEXPECTED_ERROR_MESSAGE に
    例外の説明を足した、パスを付けない文 1 つの誤りにする。
    説明の文は英語にする。
"""

import logging
import math
from collections.abc import Collection, Mapping

from switch2_remote.controller_state import BUTTON_ORDER, DPAD_DIRECTIONS

from switch2_layers.buttons import HOME_BUTTON
from switch2_layers.error_text import describe_exception
from switch2_layers.hardware.pad_output import MAX_HOLD_SECONDS
from switch2_layers.orchestrator.action_executor import expand_actions
from switch2_layers.orchestrator.decision_types import (
    NONE_OPTION_DESCRIPTION,
    Action,
    Decision,
    DecisionError,
    DelegateChoice,
    DelegateContext,
    DelegateInstruction,
    DelegateStart,
    DelegateStop,
    DelegateUpdate,
    MacroAction,
    MonitorCase,
    MonitorCreate,
    MonitorStop,
    PressAction,
    ProcedureAction,
    RepeatMode,
    StickName,
    WaitAction,
)
from switch2_layers.orchestrator.delegate_adjustment import read_adjustment
from switch2_layers.orchestrator.delegate_conditions import Condition, read_conditions
from switch2_layers.orchestrator.delegate_questions import RESERVED_OPTION_NAMES
from switch2_layers.orchestrator.json_values import (
    finite_float,
    is_number,
    seconds_problem,
)
from switch2_layers.orchestrator.procedures import (
    PROCEDURE_NAMES,
    procedure_argument_errors,
)
from switch2_layers.orchestrator.response_json import (
    read_response_object,
    split_response,
)
from switch2_layers.pad_action import sort_buttons

# logging を設定しなければ、WARNING 以上は標準エラー出力に書かれる
logger = logging.getLogger(__name__)

# 最上位のキー
TOP_LEVEL_KEYS: tuple[str, ...] = ("actions", "macros", "monitor")
# --mode delegate の最上位のキー (parse_decision の delegate に DelegateContext を渡したとき)
DELEGATE_TOP_LEVEL_KEYS: tuple[str, ...] = ("actions", "macros", "delegate")
# delegate の action
DELEGATE_START = "start"
DELEGATE_UPDATE = "update"
DELEGATE_STOP = "stop"
# 委任の行動 (choices)・タスク (tasks)・注意事項 (cautions) の数の上限。tasks は 1 個以上、cautions は 0 個でもよい
MAX_DELEGATE_CHOICES = 12
MAX_DELEGATE_TASKS = 10
MAX_DELEGATE_CAUTIONS = 10
# 操作の type
ACTION_TYPES: tuple[str, ...] = ("press", "wait", "procedure", "macro")
# press と wait の seconds の上限 (秒)。hardware.pad_output.MAX_HOLD_SECONDS と同じ
MAX_ACTION_SECONDS = MAX_HOLD_SECONDS
# 監視の条件の数の上限
MAX_MONITOR_CASES = 8
# monitor の action
MONITOR_CREATE = "create"
MONITOR_STOP = "stop"
# 監視の条件の repeat
REPEAT_MODES: tuple[str, ...] = ("every", "once")

# 操作の type ごとの、使えるキー
_ACTION_KEYS: dict[str, tuple[str, ...]] = {
    "press": ("type", "buttons", "sticks", "seconds"),
    "wait": ("type", "seconds"),
    "procedure": ("type", "name", "args"),
    "macro": ("type", "name"),
}
_MACROS_KEYS = ("set", "delete")
_MONITOR_CREATE_KEYS = ("action", "name", "cases")
_MONITOR_STOP_KEYS = ("action",)
_CASE_KEYS = ("condition", "actions", "repeat")
_DELEGATE_VALUE_KEYS = (
    "action",
    "tasks",
    "cautions",
    "choices",
    "none_description",
    "conditions",
)
_DELEGATE_STOP_KEYS = ("action",)
_DELEGATE_CHOICE_KEYS = ("name", "description", "adjust", "when", "execute_when")
_STICK_AXES = ("x", "y")
UNEXPECTED_ERROR_MESSAGE = "unexpected error while reading the decision"


def find_last_json_block(text: str) -> str | None:
    """最後の閉じたブロックの中身を返す。"""
    return split_response(text).last_closed_block


def has_unclosed_json_block_at_end(text: str) -> bool:
    """応答の最後の JSON ブロックに閉じ行がないかを返す。"""
    return split_response(text).unclosed


def parse_decision(
    text: str,
    registered_macros: Collection[str] = frozenset(),
    delegate: DelegateContext | None = None,
) -> Decision | DecisionError:
    """応答の本文 text の最後の ```json のコードブロックを読み、モジュールの docstring の規則で確かめた結果を返す。

    registered_macros は、今登録しているマクロの名前 (OrchestratorController.macro_names() の値)。macro の name を、
    これにこの JSON の macros を当てた後の登録と照らす。省くと、登録が空として照らす (この JSON の macros.set で
    登録する名前だけを呼べる)。
    delegate は --mode delegate のときの今の委任の状態 (OrchestratorController.delegate_context() の値)。渡すと、
    最上位のキーを DELEGATE_TOP_LEVEL_KEYS にして委任の指示を読み、渡さなければ (--mode orchestrator) TOP_LEVEL_KEYS
    にして監視の指示を読む。
    誤りが 1 つでもあれば DecisionError を返し、Decision は返さない (操作・マクロ・監視・委任のどれも変えないため)。
    例外は出さない (どんな text でも Decision か DecisionError を返す)。
    """
    try:
        value = read_response_object(text)
    except (ValueError, TypeError, RecursionError) as error:
        return DecisionError((f"invalid decision JSON: {error}",))
    reader = (
        _DecisionReader(frozenset(registered_macros))
        if delegate is None
        else _DelegateDecisionReader(frozenset(registered_macros), delegate)
    )
    try:
        decision = reader.read(value)
    except Exception as error:
        # どんな本文でも例外を出さない契約のため、読み取りの想定外の失敗も誤りとして返す
        logger.warning("unexpected error while reading a decision", exc_info=True)
        return DecisionError(
            (f"{UNEXPECTED_ERROR_MESSAGE}: {describe_exception(error)}",)
        )
    if reader.errors:
        return DecisionError(tuple(reader.errors))
    return decision


class _DecisionReader:
    """JSON の object を、モジュールの docstring の規則で確かめながら Decision にする。誤りは errors に溜める。"""

    def __init__(self, registered_macros: frozenset[str]) -> None:
        self.registered_macros = registered_macros
        self.errors: list[str] = []
        # この JSON の macros を当てた後に呼べるマクロの名前 (read の中で決める)
        self.available_macros: frozenset[str] = registered_macros

    def error(self, path: str, message: str) -> None:
        self.errors.append(f"{path}: {message}")

    def reject_unknown_keys(
        self, value: Mapping[str, object], allowed: tuple[str, ...], prefix: str
    ) -> None:
        """value の allowed に無いキーを、`<prefix><キー>` のパスの誤りにする。"""
        for key in value:
            if key not in allowed:
                self.error(
                    f"{prefix}{key}", f"unknown key; allowed keys: {', '.join(allowed)}"
                )

    def read(self, value: Mapping[str, object]) -> Decision:
        self.reject_unknown_keys(value, TOP_LEVEL_KEYS, "")
        set_value, delete_names = self.read_macro_names(value)
        self.available_macros = (
            self.registered_macros | frozenset(set_value or {})
        ) - frozenset(delete_names)
        macros_set: dict[str, tuple[Action, ...]] = {}
        if set_value is not None:
            for name, actions in set_value.items():
                macros_set[name] = self.read_actions(
                    actions, f"macros.set.{name}", in_macro=True
                )
        actions: tuple[Action, ...] = ()
        if "actions" in value:
            actions = self.read_actions(value["actions"], "actions", in_macro=False)
        monitor = self.read_monitor(value)
        return Decision(
            actions=actions,
            macros_set=macros_set,
            macros_delete=tuple(delete_names),
            monitor=monitor,
        )

    def read_macro_names(
        self, value: Mapping[str, object]
    ) -> tuple[dict[str, object] | None, list[str]]:
        """macros を確かめ、set の object (無いか誤りなら None) と delete の名前の並びを返す。"""
        if "macros" not in value:
            return None, []
        macros = value["macros"]
        if not isinstance(macros, dict):
            self.error("macros", "must be an object")
            return None, []
        if (
            macros
            and macros.keys().isdisjoint(_MACROS_KEYS)
            and all(
                isinstance(actions, list)
                or isinstance(actions, dict)
                and "type" in actions
                for actions in macros.values()
            )
        ):
            return macros, []
        self.reject_unknown_keys(macros, _MACROS_KEYS, "macros.")
        set_value: dict[str, object] | None = None
        if "set" in macros:
            if isinstance(macros["set"], dict):
                set_value = macros["set"]
            else:
                self.error("macros.set", "must be an object of macro names")
        delete_names: list[str] = []
        if "delete" in macros:
            raw_delete = macros["delete"]
            if not isinstance(raw_delete, list):
                self.error("macros.delete", "must be an array of macro names")
            else:
                for index, name in enumerate(raw_delete):
                    if isinstance(name, str):
                        delete_names.append(name)
                    else:
                        self.error(f"macros.delete[{index}]", "must be a string")
        return set_value, delete_names

    def read_actions(
        self, value: object, path: str, *, in_macro: bool
    ) -> tuple[Action, ...]:
        if isinstance(value, dict) and "type" in value:
            value = [value]
        if not isinstance(value, list):
            self.error(path, "must be an array of actions")
            return ()
        actions: list[Action] = []
        for index, item in enumerate(value):
            action = self.read_action(item, f"{path}[{index}]", in_macro=in_macro)
            if action is not None:
                actions.append(action)
        return tuple(actions)

    def read_action(self, value: object, path: str, *, in_macro: bool) -> Action | None:
        if not isinstance(value, dict):
            self.error(path, "must be an object")
            return None
        if "type" not in value:
            self.error(f"{path}.type", "missing")
            return None
        action_type = value["type"]
        if not isinstance(action_type, str) or action_type not in ACTION_TYPES:
            self.error(f"{path}.type", f"must be one of {', '.join(ACTION_TYPES)}")
            return None
        self.reject_unknown_keys(value, _ACTION_KEYS[action_type], f"{path}.")
        if action_type == "press":
            return self.read_press(value, path)
        if action_type == "wait":
            return self.read_wait(value, path)
        if action_type == "procedure":
            return self.read_procedure(value, path)
        return self.read_macro_call(value, path, in_macro=in_macro)

    def read_seconds(self, value: object, path: str) -> float | None:
        problem = seconds_problem(value, MAX_ACTION_SECONDS, allow_zero=False)
        if problem is not None or not is_number(value):
            self.error(path, problem or "must be a number")
            return None
        return float(value)

    def read_press(self, value: Mapping[str, object], path: str) -> PressAction | None:
        buttons: tuple[str, ...] = ()
        has_buttons = False
        if "buttons" in value:
            raw_buttons = value["buttons"]
            has_buttons = not isinstance(raw_buttons, list) or bool(raw_buttons)
            buttons = self.read_buttons(raw_buttons, f"{path}.buttons")
        sticks: dict[StickName, tuple[float, float]] = {}
        has_sticks = False
        if "sticks" in value:
            raw_sticks = value["sticks"]
            has_sticks = not isinstance(raw_sticks, dict) or bool(raw_sticks)
            sticks = self.read_sticks(raw_sticks, f"{path}.sticks")
        if not has_buttons and not has_sticks:
            self.error(path, "press needs buttons or sticks")
        seconds: float | None = None
        if "seconds" in value:
            seconds = self.read_seconds(value["seconds"], f"{path}.seconds")
        return PressAction(buttons=buttons, sticks=sticks, seconds=seconds)

    def read_buttons(self, value: object, path: str) -> tuple[str, ...]:
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            self.error(path, "must be an array of button names")
            return ()
        names: list[str] = []
        for index, name in enumerate(value):
            if not isinstance(name, str):
                self.error(f"{path}[{index}]", "must be a string")
            elif name not in BUTTON_ORDER:
                self.error(f"{path}[{index}]", f"unknown button {name!r}")
            else:
                names.append(name)
        directions = {name for name in names if name in DPAD_DIRECTIONS}
        if len(directions) >= 2:
            self.error(path, "must not have two or more d-pad directions")
        return tuple(sort_buttons(names))

    def read_sticks(
        self, value: object, path: str
    ) -> dict[StickName, tuple[float, float]]:
        if not isinstance(value, dict):
            self.error(path, "must be an object of left and right")
            return {}
        sticks: dict[StickName, tuple[float, float]] = {}
        for key, stick_value in value.items():
            stick_path = f"{path}.{key}"
            if key == "left" or key == "right":
                position = self.read_stick(stick_value, stick_path)
                if position is not None:
                    sticks[key] = position
            else:
                self.error(stick_path, "unknown stick (must be left or right)")
        return sticks

    def read_stick(self, value: object, path: str) -> tuple[float, float] | None:
        if not isinstance(value, dict):
            self.error(path, "must be an object with x and y")
            return None
        self.reject_unknown_keys(value, _STICK_AXES, f"{path}.")
        coordinates: list[float] = []
        for axis in _STICK_AXES:
            axis_path = f"{path}.{axis}"
            if axis not in value:
                self.error(axis_path, "missing")
                continue
            coordinate = value[axis]
            if not is_number(coordinate):
                self.error(axis_path, "must be a number")
                continue
            # float に収まらない大きな整数は、範囲の外として扱う
            number = finite_float(coordinate)
            if number is None or not -1.0 <= number <= 1.0:
                self.error(axis_path, "must be between -1 and 1")
                continue
            coordinates.append(number)
        if len(coordinates) != len(_STICK_AXES):
            return None
        x, y = coordinates
        if math.hypot(x, y) > 1.0:
            self.error(path, "the length of (x, y) must be 1 or less")
            return None
        return (x, y)

    def read_wait(self, value: Mapping[str, object], path: str) -> WaitAction | None:
        if "seconds" not in value:
            self.error(f"{path}.seconds", "missing")
            return None
        seconds = self.read_seconds(value["seconds"], f"{path}.seconds")
        return None if seconds is None else WaitAction(seconds=seconds)

    def read_procedure(
        self, value: Mapping[str, object], path: str
    ) -> ProcedureAction | None:
        name = value.get("name")
        if not isinstance(name, str) or name not in PROCEDURE_NAMES:
            self.error(f"{path}.name", f"must be one of {', '.join(PROCEDURE_NAMES)}")
            return None
        if "args" not in value:
            self.error(f"{path}.args", "missing")
            return None
        args = value["args"]
        if not isinstance(args, dict):
            self.error(f"{path}.args", "must be an object")
            return None
        for message in procedure_argument_errors(name, args):
            self.errors.append(f"{path}.args.{message}")
        return ProcedureAction(name=name, args=dict(args))

    def read_macro_call(
        self, value: Mapping[str, object], path: str, *, in_macro: bool
    ) -> MacroAction | None:
        if in_macro:
            self.error(f"{path}.type", "a macro cannot call a macro")
            return None
        if "name" not in value:
            self.error(f"{path}.name", "missing")
            return None
        name = value["name"]
        if not isinstance(name, str):
            self.error(f"{path}.name", "must be a string")
            return None
        if name not in self.available_macros:
            self.error(f"{path}.name", f"macro {name!r} is not registered")
            return None
        return MacroAction(name=name)

    def read_monitor(
        self, value: Mapping[str, object]
    ) -> MonitorCreate | MonitorStop | None:
        monitor = value.get("monitor")
        if monitor is None:
            return None
        if not isinstance(monitor, dict):
            self.error("monitor", "must be an object or null")
            return None
        if "action" not in monitor:
            self.error("monitor.action", "missing")
            return None
        action = monitor["action"]
        if action == MONITOR_STOP:
            self.reject_unknown_keys(monitor, _MONITOR_STOP_KEYS, "monitor.")
            return MonitorStop()
        if action != MONITOR_CREATE:
            self.error("monitor.action", f"must be {MONITOR_CREATE} or {MONITOR_STOP}")
            return None
        self.reject_unknown_keys(monitor, _MONITOR_CREATE_KEYS, "monitor.")
        name = monitor.get("name")
        if "name" not in monitor:
            self.error("monitor.name", "missing")
        elif not isinstance(name, str):
            self.error("monitor.name", "must be a string")
        cases = self.read_cases(monitor)
        if not isinstance(name, str):
            return None
        return MonitorCreate(name=name, cases=cases)

    def read_cases(self, monitor: Mapping[str, object]) -> tuple[MonitorCase, ...]:
        if "cases" not in monitor:
            self.error("monitor.cases", "missing")
            return ()
        raw_cases = monitor["cases"]
        if not isinstance(raw_cases, list):
            self.error("monitor.cases", "must be an array of cases")
            return ()
        if not 1 <= len(raw_cases) <= MAX_MONITOR_CASES:
            self.error("monitor.cases", f"must have 1 to {MAX_MONITOR_CASES} cases")
        cases: list[MonitorCase] = []
        for index, raw_case in enumerate(raw_cases):
            case = self.read_case(raw_case, f"monitor.cases[{index}]")
            if case is not None:
                cases.append(case)
        return tuple(cases)

    def read_case(self, value: object, path: str) -> MonitorCase | None:
        if not isinstance(value, dict):
            self.error(path, "must be an object")
            return None
        self.reject_unknown_keys(value, _CASE_KEYS, f"{path}.")
        condition = value.get("condition")
        if "condition" not in value:
            self.error(f"{path}.condition", "missing")
        elif not isinstance(condition, str):
            self.error(f"{path}.condition", "must be a string")
        elif not condition.strip():
            self.error(f"{path}.condition", "must not be empty")
        actions: tuple[Action, ...] = ()
        if "actions" in value:
            actions = self.read_actions(
                value["actions"], f"{path}.actions", in_macro=False
            )
        else:
            self.error(f"{path}.actions", "missing")
        repeat = value.get("repeat")
        repeat_mode: RepeatMode | None = None
        if "repeat" not in value:
            self.error(f"{path}.repeat", "missing")
        elif repeat == "every" or repeat == "once":
            repeat_mode = repeat
        else:
            self.error(f"{path}.repeat", f"must be one of {', '.join(REPEAT_MODES)}")
        if not isinstance(condition, str) or repeat_mode is None:
            return None
        return MonitorCase(condition=condition, actions=actions, repeat=repeat_mode)


def _presses_home(actions: tuple[Action, ...]) -> bool:
    """マクロの操作の列 actions を action_executor.expand_actions で展開した列に、buttons に HOME を含む press が
    あれば True を返す。

    展開できない列 (引数の誤った手順や、マクロの中の macro。どちらも別の誤りとして返す) は False にする。
    """
    try:
        expanded = expand_actions(actions, {})
    except (ValueError, TypeError, KeyError):
        return False
    return any(
        HOME_BUTTON in action.buttons
        for action in expanded
        if isinstance(action, PressAction)
    )


class _DelegateDecisionReader(_DecisionReader):
    """--mode delegate の JSON の object を、モジュールの docstring の規則で確かめながら Decision にする。

    最上位のキーを DELEGATE_TOP_LEVEL_KEYS にし、monitor の代わりに delegate を読む。操作とマクロの読み方は
    _DecisionReader と同じ。
    """

    def __init__(
        self, registered_macros: frozenset[str], context: DelegateContext
    ) -> None:
        super().__init__(registered_macros)
        self.context = context
        # この JSON の macros.set を読んだ値 (read の中で決める)
        self.macros_set: dict[str, tuple[Action, ...]] = {}

    def read(self, value: Mapping[str, object]) -> Decision:
        self.reject_unknown_keys(value, DELEGATE_TOP_LEVEL_KEYS, "")
        set_value, delete_names = self.read_macro_names(value)
        self.available_macros = (
            self.registered_macros | frozenset(set_value or {})
        ) - frozenset(delete_names)
        if set_value is not None:
            for name, actions in set_value.items():
                self.macros_set[name] = self.read_actions(
                    actions, f"macros.set.{name}", in_macro=True
                )
        actions: tuple[Action, ...] = ()
        if "actions" in value:
            actions = self.read_actions(value["actions"], "actions", in_macro=False)
        delegate = self.read_delegate(value)
        if self.context.active:
            self.check_macros_of_the_delegation(value, delegate)
        if isinstance(delegate, DelegateStart) or (
            isinstance(delegate, DelegateUpdate) and delegate.choices is not None
        ):
            choices = delegate.choices
        elif (
            self.context.active
            and self.context.previous
            and not isinstance(delegate, DelegateStop)
        ):
            choices = self.context.previous.choices
        else:
            choices = ()
        for choice in choices:
            if choice.adjust is not None:
                try:
                    choice.adjust.target(self.macro_body(choice.name) or ())
                except ValueError as error:
                    self.error(f"delegate.choices.{choice.name}.adjust", str(error))
        return Decision(
            actions=actions,
            macros_set=dict(self.macros_set),
            macros_delete=tuple(delete_names),
            delegate=delegate,
        )

    def macro_body(self, name: str) -> tuple[Action, ...] | None:
        """この JSON の macros を当てた後の、マクロ name の操作の列 (macros.set にあればそれ、無ければ今の登録)。"""
        if name in self.macros_set:
            return self.macros_set[name]
        body = self.context.macros.get(name)
        return None if body is None else tuple(body)

    def read_delegate(self, value: Mapping[str, object]) -> DelegateInstruction | None:
        raw = value.get("delegate")
        if raw is None:
            return None
        if not isinstance(raw, dict):
            self.error("delegate", "must be an object or null")
            return None
        if "action" not in raw:
            self.error("delegate.action", "missing")
            return None
        action = raw["action"]
        if action == DELEGATE_STOP:
            self.reject_unknown_keys(raw, _DELEGATE_STOP_KEYS, "delegate.")
            return DelegateStop()
        if action != DELEGATE_START and action != DELEGATE_UPDATE:
            self.error(
                "delegate.action",
                f"must be one of {DELEGATE_START}, {DELEGATE_UPDATE}, {DELEGATE_STOP}",
            )
            return None
        self.reject_unknown_keys(raw, _DELEGATE_VALUE_KEYS, "delegate.")
        if action == DELEGATE_START and self.context.active:
            self.error(
                "delegate.action",
                "start is not allowed while delegating (use update to change it)",
            )
        tasks = self.read_texts(raw, "tasks", 1, MAX_DELEGATE_TASKS)
        cautions = self.read_texts(raw, "cautions", 0, MAX_DELEGATE_CAUTIONS)
        choices = self.read_choices(raw)
        previous = self.context.previous
        rules = previous.conditions if previous else {}
        if "conditions" in raw:
            try:
                rules = read_conditions(raw["conditions"])
            except (TypeError, ValueError) as error:
                self.error("delegate.conditions", str(error))
                return None
        effective_choices = (
            choices if choices is not None else (previous.choices if previous else ())
        )
        for choice in effective_choices:
            for field, required in (
                ("when", choice.when),
                ("execute_when", choice.execute_when),
            ):
                for missing in sorted(required.keys() - rules.keys()):
                    self.error(
                        "delegate.choices",
                        f"{choice.name}.{field}: unknown condition {missing!r}",
                    )
        none_description = None
        if "none_description" in raw:
            description = raw["none_description"]
            if not isinstance(description, str) or not description.strip():
                self.error("delegate.none_description", "must be a non-empty string")
                return None
            none_description = description
        if action == DELEGATE_UPDATE:
            return DelegateUpdate(
                tasks=tasks,
                cautions=cautions,
                choices=choices,
                none_description=none_description,
                conditions=rules if "conditions" in raw else None,
            )
        return self.complete_start(
            raw, tasks, cautions, choices, none_description, rules
        )

    def complete_start(
        self,
        raw: Mapping[str, object],
        tasks: tuple[str, ...] | None,
        cautions: tuple[str, ...] | None,
        choices: tuple[DelegateChoice, ...] | None,
        none_description: str | None,
        rules: Mapping[str, Condition],
    ) -> DelegateStart | None:
        """start の省いたキーを前の委任の値で埋める。前の委任が無いのに省いたキーは誤りにする。"""
        previous = self.context.previous
        for key in ("tasks", "cautions", "choices"):
            if key not in raw and previous is None:
                self.error(
                    f"delegate.{key}", "missing (there is no previous delegation)"
                )
        if previous is not None:
            if "choices" not in raw:
                self.check_choices_in_use(previous.choices, "previous choice")
            tasks = previous.tasks if "tasks" not in raw else tasks
            cautions = previous.cautions if "cautions" not in raw else cautions
            choices = previous.choices if "choices" not in raw else choices
            if none_description is None:
                none_description = previous.none_description
        if tasks is None or cautions is None or choices is None:
            return None
        return DelegateStart(
            tasks=tasks,
            cautions=cautions,
            choices=choices,
            none_description=none_description or NONE_OPTION_DESCRIPTION,
            conditions=rules,
        )

    def check_choices_in_use(
        self, choices: tuple[DelegateChoice, ...], label: str
    ) -> None:
        """省いて前の委任から使う choices の行動が、登録にあり HOME を押さないことを確かめる (誤りは delegate.choices)。"""
        for choice in choices:
            if choice.name not in self.available_macros:
                self.error(
                    "delegate.choices", f"{label} {choice.name!r} is not registered"
                )
                continue
            body = self.macro_body(choice.name)
            if body is not None and _presses_home(body):
                self.error("delegate.choices", f"{label} {choice.name!r} presses HOME")

    def read_texts(
        self, raw: Mapping[str, object], key: str, minimum: int, maximum: int
    ) -> tuple[str, ...] | None:
        """tasks か cautions を読む。キーが無ければ None。"""
        if key not in raw:
            return None
        path = f"delegate.{key}"
        items = raw[key]
        if not isinstance(items, list):
            self.error(path, "must be an array of strings")
            return None
        if not minimum <= len(items) <= maximum:
            self.error(path, f"must have {minimum} to {maximum} items")
        texts: list[str] = []
        for index, item in enumerate(items):
            if not isinstance(item, str):
                self.error(f"{path}[{index}]", "must be a string")
            elif not item.strip():
                self.error(f"{path}[{index}]", "must not be empty")
            else:
                texts.append(item)
        return tuple(texts)

    def read_choices(
        self, raw: Mapping[str, object]
    ) -> tuple[DelegateChoice, ...] | None:
        """choices を読む。キーが無ければ None。"""
        if "choices" not in raw:
            return None
        path = "delegate.choices"
        items = raw["choices"]
        if not isinstance(items, list):
            self.error(path, "must be an array of choices")
            return None
        if not 1 <= len(items) <= MAX_DELEGATE_CHOICES:
            self.error(path, f"must have 1 to {MAX_DELEGATE_CHOICES} choices")
        seen: set[str] = set()
        choices: list[DelegateChoice] = []
        for index, item in enumerate(items):
            item_path = f"{path}[{index}]"
            if not isinstance(item, dict):
                self.error(item_path, "must be an object")
                continue
            self.reject_unknown_keys(item, _DELEGATE_CHOICE_KEYS, f"{item_path}.")
            name = self.read_choice_name(item, item_path, seen)
            description = item.get("description")
            if "description" not in item:
                self.error(f"{item_path}.description", "missing")
            elif not isinstance(description, str):
                self.error(f"{item_path}.description", "must be a string")
            elif not description.strip():
                self.error(f"{item_path}.description", "must not be empty")
            if name is not None and isinstance(description, str):
                adjust = None
                if "adjust" in item:
                    try:
                        adjust = read_adjustment(item["adjust"])
                    except (TypeError, ValueError) as error:
                        self.error(f"{item_path}.adjust", str(error))
                when = self.read_choice_conditions(item, item_path, "when")
                execute_when = self.read_choice_conditions(
                    item, item_path, "execute_when"
                )
                choices.append(
                    DelegateChoice(name, description, adjust, when, execute_when)
                )
        return tuple(choices)

    def read_choice_conditions(
        self, item: Mapping[str, object], path: str, field: str
    ) -> dict[str, bool]:
        required = item.get(field, {})
        if isinstance(required, dict) and all(
            type(v) is bool for v in required.values()
        ):
            return required
        self.error(f"{path}.{field}", "must map condition names to booleans")
        return {}

    def read_choice_name(
        self, item: Mapping[str, object], item_path: str, seen: set[str]
    ) -> str | None:
        """行動の name を確かめる (モジュールの docstring の「行動の name の誤り」)。文字列なら返す。"""
        path = f"{item_path}.name"
        if "name" not in item:
            self.error(path, "missing")
            return None
        name = item["name"]
        if not isinstance(name, str):
            self.error(path, "must be a string")
            return None
        if name in RESERVED_OPTION_NAMES:
            self.error(path, f"{name!r} is a reserved option name")
        elif name in seen:
            self.error(path, f"choice {name!r} appears twice")
        elif name not in self.available_macros:
            self.error(path, f"macro {name!r} is not registered")
        else:
            body = self.macro_body(name)
            if body is not None and _presses_home(body):
                self.error(path, f"macro {name!r} presses HOME")
        seen.add(name)
        return name

    def check_macros_of_the_delegation(
        self, value: Mapping[str, object], delegate: DelegateInstruction | None
    ) -> None:
        """委任中に、委任の行動のマクロを消すことと、HOME を押す操作の列に置き換えることを誤りにする。

        委任中の update が choices を省いたときは、今の委任の choices が登録にあることも確かめる。
        """
        previous = self.context.previous
        current_names = (
            frozenset() if previous is None else {c.name for c in previous.choices}
        )
        for index, name in self.raw_delete_names(value):
            if name in current_names:
                self.error(
                    f"macros.delete[{index}]",
                    f"macro {name!r} is used by the delegate choices",
                )
        delegation_names = set(current_names)
        if isinstance(delegate, DelegateUpdate) and delegate.choices is not None:
            delegation_names = {choice.name for choice in delegate.choices}
        for name, body in self.macros_set.items():
            if name in delegation_names and _presses_home(body):
                self.error(
                    f"macros.set.{name}",
                    "a macro used by the delegate choices must not press HOME",
                )
        if (
            isinstance(delegate, DelegateUpdate)
            and delegate.choices is None
            and previous is not None
        ):
            for choice in previous.choices:
                if choice.name not in self.available_macros:
                    self.error(
                        "delegate.choices",
                        f"current choice {choice.name!r} is not registered",
                    )

    @staticmethod
    def raw_delete_names(value: Mapping[str, object]) -> list[tuple[int, str]]:
        """macros.delete の、文字列の名前とその位置の並び (形の誤りは read_macro_names が返す)。"""
        macros = value.get("macros")
        if not isinstance(macros, dict):
            return []
        names = macros.get("delete")
        if not isinstance(names, list):
            return []
        return [
            (index, name) for index, name in enumerate(names) if isinstance(name, str)
        ]
