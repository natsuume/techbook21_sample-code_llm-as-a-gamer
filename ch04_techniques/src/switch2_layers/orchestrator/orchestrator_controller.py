"""Orchestrator 型の操作の実行と監視 (OrchestratorController)。主ループ (Claude Code) の Decision を当て、操作の列と
「画面の条件 → 操作」の Jev の監視を 1 つのループ (run) で動かす。

2 つの型を持つ。OrchestratorSettings.delegate が None なら監視型 (--mode orchestrator。このモジュールの docstring の
「委任型」の節より前に書いた動き)、None でなければ委任型 (--mode delegate。「委任型」の節)。
主ループのスレッドは、parse_decision の結果を apply で渡し、前のターンの操作の列が終わるのを main_actions_run で
確かめてから、次の入力を作るときに take_events で出来事を取り出す。
apply・take_events・main_actions_run・macro_names・delegate_context・set_started はどのスレッドから呼んでもよい
(状態は 1 つのロックの中で変える)。
PadOutput への送信と orchestrator/monitor.jsonl への書き込みは、run のループのスレッドだけが行う。Jev への要求は、
ループが別のスレッドで送る (要求の応答を待つ間も、主ループの操作をすぐ始めるため)。

apply (decision_parser.parse_decision を通った Decision を受け取る):
    1. マクロの呼び出しを確かめる: decision.actions と、monitor が MonitorCreate ならその条件の actions にある
       MacroAction の名前が、MacroRegistry.names_after(decision.macros_set, decision.macros_delete) に無ければ、
       何も変えずに ValueError を出す (parse_decision に今の登録 (macro_names) を渡していれば起きない)
    2. マクロ: MacroRegistry.apply_changes(macros_set, macros_delete)
    3. 監視: MonitorCreate なら今の監視を止めて、新しい監視を作る (条件の操作の列は、2 の後のマクロで今展開する)。
       新しい監視には、1 から始まる連番の世代を振る (同じ内容の監視を作り直したときも新しい番号。monitor_loop の
       「監視の世代」)。MonitorStop なら今の監視を止める。None なら変えない。止めた監視の操作の列は捨てる (次の回りで
       中立に戻す)。止めた監視の MonitorEnd は知らせに入れない
    4. 操作: decision.actions が空なら何もしない (実行中の操作の列も止めない。main_actions_run も変えない)。空でなければ、
       主ループの操作の残りの数 (実行中の操作と、まだ始めていない操作を含む) を捨てた操作の数に足し、actions を
       expand_actions で展開した列を次の回りで始める主ループの列にする (残りの操作の数は、この時点で新しい列の数になる)。
       main_actions_run は、apply が戻る前に、この新しい列の時刻 (どれもまだ None) に置き換える
    PadOutput には送らない。
run のループの 1 回の回り (stop が立つまで繰り返す。1〜4 を済ませてから 5 で待つ):
    1. set_started の後なら、apply の変更を送信に当てる: 主ループの新しい列があれば、実行中の列 (主ループか監視) を
       捨てて、新しい列を始める。監視を止めたか置き換えたなら、その監視の操作の列を捨てる。列を捨てるときは、
       実行中の列があったときだけ PadOutput.neutral で中立に戻す (ActionExecutor.cancel。列が無ければ何も送らない)。
       set_started の前は何も送らない (受け付けた列は持っておき、set_started の後の回りで始める)
    2. 返った Jev の応答を処理する (下の「監視」)
    3. 実行中の列を、clock の今の時刻まで進める (ActionExecutor.advance)
    4. 監視の要求を出せるなら、別のスレッド (daemon) で monitor_loop.ask_monitor を 1 回呼ぶ。そのスレッドの中で
       例外 (Exception。画像の作成の失敗など、jev_client.JevError 以外を含む) が出たら、error を
       error_text.describe_exception(例外) にした失敗の結果 (MonitorRequestResult) に変えてループに返す (スレッドの外に
       例外を出さない)。結果を返したら、例外のときも含めて必ず「返っていない要求」の状態を消す
    5. parts.wait(wake, timeout) を 1 回呼んで待つ。timeout は settings.poll_interval_s 以下。wake は apply・
       set_started・Jev の応答が返ったときに立て、待ち終えたら下ろす
    stop が立ったら、PadOutput.neutral で中立に戻して戻る。返っていない Jev の要求は待たない (後で返った応答は、
    記録も判定もしない)。
監視:
    要求を出せるのは、次のすべてに当たるとき:
        - set_started の後で、監視があり、主ループの操作の残りが無く、監視の操作の列を実行していない
        - 出力が止まっていない (ActionExecutor.output_stopped が False。PadOutput.stop_output の後は、操作を
          送ろうとする前でも、要求を送らない)
        - 返っていない要求が無い (同時に送る要求は 1 つまで。監視を置き換えた後も、前の監視の要求が返るまで次を送らない)
        - latest_frame() がフレームを返し、そのフレームの時刻 (CapturedFrame.t) が、最後に操作を離した時刻
          (ActionExecutor.last_release_t。主ループの操作と監視の操作の両方) に MONITOR_FRAME_SETTLE_S を足した時刻
          (ミリ秒に丸めた値) より後である。まだ何も離していなければ、時刻は問わない。後のフレームが無ければ、届くまで要求を送らない
          (キャプチャーとゲームの反応の遅れの分、操作の前の画面が映ったフレームで問い、every の条件を二重に実行
          しないため)
    前の応答を処理した回りのうちに、出せるなら次の要求を送る。要求には、その時点の監視の世代を付ける。
    応答の処理:
        - orchestrator/monitor.jsonl に 1 行書く (monitor_record。hit は下で操作を始めた条件)
        - 要求を送った監視の世代 (MonitorRequestResult.generation) が今の監視の世代と違えば (止めたか置き換えた。
          同じ内容の監視を作り直した場合を含む)、ほかに何もしない (当たりにも失敗の回数にも入れない)
        - 失敗 (MonitorRequestResult.error がある。要求のスレッドの例外を変えた結果を含む): ActiveMonitor.record_failure。
          MonitorEnd が返ったら監視を止め、知らせに入れる (実行全体は止めない)
        - 答えがあった: ActiveMonitor.record_answer (失敗の回数を 0 に戻す)。要求を送った後に、空でない actions を
          apply で受け付けていれば、ほかに何もしない (操作の前の画面への答えで操作しない)。当たった条件があれば、
          条件の操作の列 (ActiveMonitor.operations_of。展開した後の列) を監視の列 (source が monitor) として始め、
          その場で 1 回進める (ActionExecutor.advance)。押す操作を 1 つも送らないうちに出力の停止が分かったら
          (ActionExecutor.stopped_before_sending。列を始める時点で止まっていたときと、最初の押す操作が
          OutputStoppedError で拒まれたとき)、当たりに数えず、monitor.jsonl の hit も null にする。始められたら、
          その条件の CaseHit の回数を 1 足す。展開した後の列が空なら (条件の actions が空のときと、展開すると空に
          なるマクロのとき)、列を始めない。その時点で出力が止まっていれば (ActionExecutor.output_stopped)、
          空でない列と同じく当たりに数えず、hit も null にする。止まっていなければ、CaseHit の回数を 1 足し、
          その場で次の「実行し終えた」の扱いをする
        - 監視の列を最後まで実行し終えたら、ActiveMonitor.case_finished。MonitorEnd が返ったら (once の条件) 監視を
          止め、知らせに入れる。主ループの列か監視の停止・置き換えで途中で捨てた列は、実行し終えたことにしない
    出力の停止と当たりの記録:
        当たりは、上の確かめを通って列を受け付けた時点で数え、hit にも書く。受け付けた後に出力が止まり、送れなかった
        列も当たりのまま残す (列の最初の操作が wait か、押し直しの間を待つ押下で、最初の進めでは何も送らなかったとき
        と、空の列の確かめの直後に止まったとき)。この列は最後まで実行しないので、case_finished も MonitorEnd も無い。
        stop_output は別のスレッドから、どの確かめと送信の間にも入るため、確かめを足しても食い違いは無くせない。
        停止の後は要求を送らないので、記録と実際の送信が食い違うのは、停止 1 回につき多くても 1 回の当たりだけ
主ループの操作の列の時刻 (main_actions_run。orchestrator_events.MainActionsRun):
    最後に apply で受け付けた空でない actions の列 1 つについて、次の時刻を持つ (時刻は clock.now() の値)。
        started_t    run のループの回りの 1 でその列を始めた時刻 (ActionExecutor.start を呼んだ時刻。出力が止まっていて
                     始められなかったときも、その時刻)
        released_t   その列の押す操作を離した時刻と、その列を途中で捨てたときに中立に戻した時刻のうち、最後のもの
                     (ActionExecutor の last_release_t のうち、その列を始めた後に、その列が離したもの。列を始めるときに
                     前の列 (監視の列など) を捨てて中立に戻した時刻は含めない)
        ended_t      その列を最後まで実行し終えた回り (ActionExecutor.take_finished_owner が orchestrator を返した回り) の
                     clock.now()、またはその列を途中で捨てた時刻 (出力が止まったときなど)。展開した列が空なら started_t と
                     同じ時刻
    監視の列 (source が monitor) は、どの時刻も変えない (主ループは監視の操作の終わりを待たない)。
take_events:
    前回の呼び出し以降の case_hits・monitor_ends・discarded_action_count・blocked_buttons (主ループと監視の両方の操作で
    外したボタン) を返して空にし、running・remaining_action_count・macros・monitor は呼んだ時点の値を返す
    (orchestrator_events.OrchestratorEvents の欄の説明)。
    case_hits は、監視の世代と条件の位置の組ごとに 1 つにまとめる。同じ名前の監視でも、世代が違えば別の CaseHit に
    する。CaseHit の condition と actions は、当たった世代の監視の条件のもの。
操作の記録:
    PadOutput.apply の source に、主ループの列なら orchestrator、監視の列なら monitor、委任の行動の列なら delegate を
    渡す (action_executor の「操作の記録」)。operations.jsonl の行は、PadOutput の on_operation (run では
    OperationLog.write) が 1 回の送信につき 1 行書く。このクラスは記録の関数を受け取らず、operations.jsonl に行を
    書かない。
委任型 (OrchestratorSettings.delegate があるとき):
    run のループが委任のループ (orchestrator.delegate_loop) で、監視は使わない (decision.monitor が None でなければ、
    apply は何も変えずに ValueError を出す。delegate を渡した parse_decision が先に誤りにする)。主ループの列の扱い
    (始め方・main_actions_run の時刻) とマクロの扱いは監視型と同じ。作るときに、OrchestratorParts の latest_frames・
    buffered_frames・run_log が None なら ValueError にする。
    委任の状態 (ロックの中で持つ):
        委任なし        委任を始めていないか、終えた
        始める前        start を受け付け、主ループの列の終わりを待っている (DelegationStatus.active は True、
                        started_t は None)
        委任中          delegate_loop.ActiveDelegation を持つ
        前の委任の値    いちばん新しい委任の値 (DelegateContext.previous と DelegationStatus.values に使う)
    apply (監視型の apply の 1〜4 のうち、3 (監視) の代わりに次を行い、4 (操作) では委任中かを確かめる。委任中かは、
    この decision の delegate を当てる前の状態で決める):
        - マクロの呼び出しの確かめ (1) は、委任の行動 (start・update の choices) の名前も含める
        - この apply の前から委任中か始める前なら、空でない actions を列にせずに捨て、捨てた操作の数 (JSON の
          actions の要素の数) を delegate_discarded_action_count に足し、main_actions_run を None にする (主ループは
          待たずに次の入力を作る)。delegate の stop を同じ JSON で書いても、actions は捨てる。この apply の前に
          委任していなければ、start と同じ JSON の actions も監視型と同じく受け付ける (その列が終わってから委任を始める)
        - DelegateStart: 前の委任の値を start の値にし、始める前にする。始めたときの actions が空なら、その apply の後の
          最初の回りで委任を始める。空でなければ、その主ループの列が終わった回り (最後まで実行し終えたか、途中で
          捨てたか) で始める
        - DelegateUpdate: 委任中ならその値を置き換え (ActiveDelegation.update)、始める前なら始める値を置き換える。
          前の委任の値も置き換える。委任の通し番号を 1 進める。実行中の行動は止めない
        - DelegateStop: 委任中なら操作権を返す (理由 main_stop、detail delegate_loop.MAIN_STOP_DETAIL、回数は
          ActiveDelegation.chosen_counts と failure_count)。始める前なら、
          委任を始めずに取り消す (delegate_start も delegate_end も書かず、出来事にも入れない)
        - 委任中でも始める前でもないときの update と stop (主ループが JSON を書く間か、読んだ後に、Jev の返却や失敗で
          委任が終わっていたときに起きる): 委任を変えない (前の委任の値も通し番号も変えず、delegate_start・delegate_end
          も書かない)。同じ JSON の macros と actions は、監視型と同じく当てる (委任していないので actions は捨てず、
          主ループの列にして main_actions_run もその列のものにする)。当てなかった delegate の action の名前 ("update"
          か "stop") を、一度だけの出来事として delegate_skipped_actions に足す
        - 委任中か始める前の start は、何もしない (parse_decision が委任中かを確かめて誤りにし、委任が始まるのは apply
          からだけなので、起きない)
        - 委任の行動に使っているマクロの置き換え (macros.set) は、次に Jev がその行動を選んだときから使う。HOME を
          押す操作の列への置き換えは、parse_decision が誤りにする (この apply には届かない)
    委任を始める (run のループの回りの 1 で): ActiveDelegation(値, 今の時刻, settings.delegate.max_errors) を作り、委任の
        通し番号を 1 進め、run.jsonl に delegate_start {"tasks", "cautions", "choices": [{"name", "description"}, ...]}
        を書く。出力が止まっていれば (ActionExecutor.output_stopped) 始めない
    委任の要求 (run のループの回りの 4 で、監視の要求の代わりに): 次のすべてに当たるとき、別のスレッド (daemon) で
        delegate_loop.ask_delegate を 1 回呼ぶ (そのスレッドの例外の扱いは監視の要求と同じ。結果は失敗の
        DelegateRequestResult に変える。その option_names は、送ろうとした値の delegate_option_names(choices))。
        要求には、その時点の委任の通し番号と、ActiveDelegation の値と直近の行動を渡す
        - 委任中で、出力が止まっていない。返っていない要求が無い (同時に送る要求は 1 つまで)
        - 委任を始めてから最初の要求か、前の要求の t_received から settings.delegate.request_interval_s 秒たった
        - delegate_loop.select_delegate_frames(latest_frames(), buffered_frames()) が 1 枚以上のフレームを返す
        主ループの列や行動の列を実行している間も送る (フレームの新しさの条件は無い)
    返った委任の要求の処理 (run のループの回りの 2 で、監視の代わりに。1 つごとに delegate.jsonl に 1 行書く
    (delegate_record。handling は下の処理)):
        delegate.jsonl の行の chosen は、どの結果 (ignored・失敗・答え) でも、確率があれば
        delegate_questions.choose_option(結果の probabilities, 結果の option_names) で決める (その要求で送った選択肢の
        名前で決め、今の委任の選択肢の名前は使わない。要求を送った後に update で choices を置き換えていても、応答の
        確率に無い名前で選ばない)。確率が無ければ null
        - 要求を送ったときの委任の通し番号が今の番号と違う (委任中でなくなったとき、update で値を置き換えたときを
          含む): ignored。ほかに何もしない (委任は続ける)
        - 失敗 (error がある): ActiveDelegation.record_failure。DelegateEnd が返ったら操作権を返し (理由 errors。実行全体は
          止めない) returned、返らなければ continued
        - 答えがあった: ActiveDelegation.record_answer(確率, 今の時刻) (通し番号が今と同じなので、結果の option_names と
          今の委任の選択肢の名前は同じ)。start_action があれば、実行中の行動の列を捨てて
          (ActionExecutor.start が中立に戻す)、そのマクロを今のマクロで展開した列 (action_executor.expand_actions) を
          委任の行動の列 (source が delegate) として始め、その場で 1 回進めて started。end があれば操作権を返して
          (理由 jev_return) returned。どちらも無ければ continued (実行中の行動の列はそのまま続ける)
    操作権を返す (理由 jev_return・main_stop・errors): 委任の行動の列を実行していれば捨てて中立に戻し
        (ActionExecutor.cancel。apply の stop で返したときは、送信を run のループのスレッドだけで行うため、次の回りの
        1 で捨てる)、ActiveDelegation を捨て、委任の通し番号を 1 進め、DelegateEnd を出来事に入れ、run.jsonl に
        delegate_end {"reason", "detail", "chosen_counts", "failures"} を書く。chosen_counts は DelegateEnd.chosen_counts
        を {名前: 回数} の object にしたもの (キーは同じ順)、failures は DelegateEnd.failure_count。前の委任の値は残す
    委任で Jev が選んだ回数: ActiveDelegation.record_answer と record_failure を呼んだ要求 (返った委任の要求の処理の
        handling が ignored でないもの) だけを数える (orchestrator_events.DelegateEnd の chosen_counts・failure_count)
    stop が立って run が戻るときに委任中なら、run.jsonl に delegate_end {"reason": "stop", "detail":
        delegate_loop.RUN_STOP_DETAIL, "chosen_counts", "failures"} (回数は ActiveDelegation.chosen_counts と
        failure_count) を書く (出来事には入れない)
    take_events: 監視型の値に加えて、前回の取り出し以降の delegate_ends・delegate_discarded_action_count・
        delegate_skipped_actions を返して空にし、
        delegation に取り出した時点の委任の状況 (委任中なら ActiveDelegation.status、始める前なら active が True で
        started_t・last_pick が None、return_streak が 0 の値、委任なしなら active が False で values が前の委任の値の
        値) を入れる。監視型では delegation は None
    委任の行動の列は main_actions_run の時刻を変えない。主ループの新しい列を始めるときは、実行中の委任の行動の列も
    捨てる (委任中は主ループの列を受け付けないので、起きるのは委任を終えた後の列だけ)。
"""

import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from switch2_layers.error_text import describe_exception
from switch2_layers.frames.frame_buffer import CapturedFrame
from switch2_layers.frames.image_encoding import DEFAULT_JPEG_QUALITY
from switch2_layers.frames.latest_frames import LatestFrame
from switch2_layers.hardware.pad_output import PadOutput
from switch2_layers.orchestrator.action_executor import (
    ActionExecutor,
    PrimitiveAction,
    expand_actions,
)
from switch2_layers.orchestrator.decision_model_switch import DecisionModelSwitch
from switch2_layers.orchestrator.decision_types import (
    Action,
    Decision,
    DelegateContext,
    DelegateInstruction,
    DelegateStart,
    DelegateUpdate,
    MacroAction,
    MonitorCreate,
)
from switch2_layers.orchestrator.delegate_adjustment import AdjustmentSwitch
from switch2_layers.orchestrator.delegate_conditions import Observation
from switch2_layers.orchestrator.delegate_loop import (
    MAIN_STOP_DETAIL,
    RUN_STOP_DETAIL,
    ActiveDelegation,
    AdjustmentRequest,
    AdjustmentResult,
    DelegateHandling,
    DelegateRequestResult,
    DelegateSettings,
    apply_delegate_update,
    ask_adjustment,
    ask_delegate,
    select_delegate_frames,
)
from switch2_layers.orchestrator.delegate_questions import (
    choose_option,
    delegate_option_names,
)
from switch2_layers.orchestrator.delegate_record import DelegateLog, DelegateRecord
from switch2_layers.orchestrator.live_trial import LiveTrial
from switch2_layers.orchestrator.macro_registry import MacroRegistry
from switch2_layers.orchestrator.monitor_loop import (
    ActiveMonitor,
    MonitorAsker,
    MonitorRequestResult,
    ask_monitor,
)
from switch2_layers.orchestrator.monitor_record import MonitorLog, MonitorRecord
from switch2_layers.orchestrator.orchestrator_events import (
    CaseHit,
    DelegateEnd,
    DelegatePick,
    DelegateSkippedAction,
    DelegationStatus,
    MainActionsRun,
    MonitorEnd,
    OrchestratorEvents,
)
from switch2_layers.orchestrator.turn_input import action_to_json
from switch2_layers.pad_action import sort_buttons
from switch2_layers.records.run_log import (
    EVENT_DELEGATE_END,
    EVENT_DELEGATE_START,
    RunLog,
)
from switch2_layers.run_clock import RunClock, round_to_milliseconds
from switch2_layers.run_directory import RunPaths
from switch2_layers.safety.safety_monitor import SAFETY_IMAGE_WIDTH
from switch2_layers.safety.safety_types import SafetyDetection
from switch2_layers.surface.jev_client import new_asset_reference

# logging を設定しなければ、WARNING 以上は標準エラー出力に書かれる
logger = logging.getLogger(__name__)

# 監視の当たりのしきい値の既定値 (--monitor-threshold)
DEFAULT_MONITOR_THRESHOLD = 0.5
# 監視の Jev の失敗が続いたら監視を止める回数の既定値 (--max-monitor-errors)
DEFAULT_MAX_MONITOR_ERRORS = 5
# run のループが 1 回の回りで待つ秒数の上限 (操作の秒数の期限と、apply・stop を確かめ直す間隔)
POLL_INTERVAL_S = 0.01
# 操作を離してから、監視の要求に使うフレームを撮るまでに置く最小の間 (秒)。キャプチャーの遅れとゲームが操作に
# 反応して画面を変えるまでの遅れを見込む値で、実機では測っていない
MONITOR_FRAME_SETTLE_S = 0.3


def wait_for_wake(wake: threading.Event, timeout: float) -> None:
    """run のループの待ちの既定 (OrchestratorParts.wait): wake が立つか timeout 秒たつまで待つ (wake.wait(timeout))。"""
    wake.wait(timeout)


@dataclass(frozen=True)
class OrchestratorParts:
    """OrchestratorController が使う部品。

    pad_output       操作の送信 (ボタンの制限を含む。押せるボタンの集合と、operations.jsonl に書く on_operation は
                     作った側が決める)
    jev              監視 (委任型では委任) の要求の送り先 (surface.jev_client.JevClient と同じ ask を持つもの)
    latest_frame     キャプチャーの最新のフレームを返す関数 (run では FrameBuffer.latest)。まだ無ければ None
    clock            実行の経過秒の時計。操作の秒数と monitor.jsonl・delegate.jsonl の時刻に使う (PadOutput の clock と
                     同じ monotonic から作る)
    paths            実行ディレクトリー (orchestrator/monitor.jsonl か orchestrator/delegate.jsonl に書く)
    wait             run のループが回りの最後に待つ関数 (wake, timeout を受け取る)。既定 wait_for_wake。
                     テストでは、回りの数を数える関数を渡せる
    make_reference   画像の参照文字列を作る関数 (既定 jev_client.new_asset_reference。呼ぶたびに異なる文字列を返す)
    latest_frames    frames/latest/ の最新の一定間隔のフレームを新しい順に返す関数 (run では LatestFrames.snapshot)。
                     委任型だけで使い、委任型では要る
    buffered_frames  キャプチャーの元のフレームを古い順に返す関数 (run では FrameBuffer.frames)。委任型だけで使い、
                     委任型では要る
    run_log          run.jsonl (delegate_start・delegate_end を書く)。委任型だけで使い、委任型では要る
    """

    pad_output: PadOutput
    jev: MonitorAsker
    latest_frame: Callable[[], CapturedFrame | None]
    clock: RunClock
    paths: RunPaths
    wait: Callable[[threading.Event, float], None] = wait_for_wake
    make_reference: Callable[[], str] = new_asset_reference
    latest_frames: Callable[[], Sequence[LatestFrame]] | None = None
    buffered_frames: Callable[[], Sequence[CapturedFrame]] | None = None
    run_log: RunLog | None = None
    live: LiveTrial | None = None


@dataclass(frozen=True)
class OrchestratorSettings:
    """OrchestratorController の設定。

    monitor_threshold    監視の当たりのしきい値 (--monitor-threshold。0 より大きく 1 未満)。委任型では使わない
    max_monitor_errors   監視の Jev の失敗がこの回数続いたら監視を止める (--max-monitor-errors。1 以上)。委任型では
                         使わない
    poll_interval_s      run のループが 1 回の回りで待つ秒数の上限
    image_width          監視に送る画像の幅の上限 (安全の監視と同じ)
    jpeg_quality         監視に送る画像の JPEG の品質
    delegate             委任のループの設定。None (既定) なら監視型、None でなければ委任型
    """

    monitor_threshold: float
    max_monitor_errors: int
    poll_interval_s: float = POLL_INTERVAL_S
    image_width: int = SAFETY_IMAGE_WIDTH
    jpeg_quality: int = DEFAULT_JPEG_QUALITY
    delegate: DelegateSettings | None = None


@dataclass
class _CaseHitCount:
    """監視の世代と条件の位置の組 1 つの、前回の取り出し以降に当たった回数 (CaseHit の元)。"""

    monitor: str
    case_index: int
    condition: str
    actions: tuple[Action, ...]
    count: int


@dataclass(frozen=True)
class _ReturnedRequest:
    """返った監視の要求 1 つ。

    result          要求の結果
    actions_serial  要求を送ったときの、空でない actions を受け付けた回数 (送った後に受け付けたかを見分ける)
    """

    result: MonitorRequestResult
    actions_serial: int


class OrchestratorController:
    """主ループの Decision を当て、操作の列と監視を run のループで動かす (モジュールの docstring)。"""

    def __init__(
        self, parts: OrchestratorParts, settings: OrchestratorSettings
    ) -> None:
        """マクロも監視も委任も操作の列も無く、set_started の前の状態で作る。レポートは送らず、スレッドも起動しない。

        委任型 (settings.delegate が None でない) で、parts の latest_frames・buffered_frames・run_log のどれかが None
        なら ValueError。
        """
        if settings.delegate is not None and (
            parts.latest_frames is None
            or parts.buffered_frames is None
            or parts.run_log is None
        ):
            raise ValueError(
                "the delegate mode needs latest_frames, buffered_frames and run_log"
            )
        self._parts = parts
        self._settings = settings
        # 下の状態は、すべてこのロックの中で読み書きする (run のループの 1 回の回りは、ロックを持ったまま行う)
        self._adjustments = (
            parts.live.adjustments
            if parts.live
            else AdjustmentSwitch(
                bool(settings.delegate and settings.delegate.adjustments_enabled)
            )
        )
        self._lock = self._adjustments.lock
        self._condition_revision = 0
        self._condition_history_revision = 0
        self._wake = self._adjustments.wake
        self._macros = MacroRegistry()
        self._executor = ActionExecutor(parts.pad_output, parts.clock)
        self._monitor_log = MonitorLog(parts.paths.orchestrator_monitor_log)
        self._started = False
        self._closing_game = False
        self._release_for_close = False
        self._run_called = False
        # run が戻った後は、返った要求を記録しない
        self._closed = False
        self._monitor: ActiveMonitor | None = None
        self._next_generation = 1
        # apply が受け付け、次の回りで始める主ループの列。無ければ None
        self._pending_main: tuple[PrimitiveAction, ...] | None = None
        # 空でない actions を受け付けた回数
        self._actions_serial = 0
        # 最後に受け付けた主ループの空でない actions の列の時刻 (main_actions_run)。まだ受け付けていなければ None
        self._main_run: MainActionsRun | None = None
        # 実行中の監視の列の (世代, 条件の位置)。監視の列を実行していなければ None
        self._running_case: tuple[int, int] | None = None
        # 止めたか置き換えた監視の列を、次の回りで捨てる
        self._discard_monitor_operations = False
        self._request_in_flight = False
        self._returned: list[_ReturnedRequest] = []
        # 主ループへの知らせ (take_events で取り出す)
        self._case_hits: dict[tuple[int, int], _CaseHitCount] = {}
        self._monitor_ends: list[MonitorEnd] = []
        self._discarded = 0
        self._blocked: set[str] = set()
        # --- 委任型だけで使う状態 (モジュールの docstring の「委任型」) ---
        self._delegate_log = DelegateLog(parts.paths.orchestrator_delegate_log)
        # 委任中の状態。委任中でなければ None
        self._delegation: ActiveDelegation | None = None
        # start を受け付け、始めるのを待っている委任の値。無ければ None
        self._pending_delegation: DelegateStart | None = None
        # 始めるのを待っている委任が、同じ apply で受け付けた主ループの列の終わりを待つなら True
        self._pending_waits_for_main = False
        # いちばん新しい委任の値 (DelegateContext.previous と DelegationStatus.values)
        self._previous_values: DelegateStart | None = None
        # 委任の通し番号 (delegate_loop の「委任の通し番号」)
        self._delegate_serial = 0
        # 今の委任で送った要求の数と、最後に受け取った要求の t_received
        self._delegate_requests_sent = 0
        self._last_delegate_received_t: float | None = None
        self._delegate_in_flight = False
        self._delegate_returned: list[DelegateRequestResult] = []
        self._adjustment_job: AdjustmentRequest | None = None
        self._adjustment_returns: list[tuple[AdjustmentRequest, AdjustmentResult]] = []
        self._adjusted_run: AdjustmentRequest | None = None
        # apply の stop で操作権を返したときに、次の回りで委任の行動の列を捨てる
        self._discard_delegate_operations = False
        # 主ループへの知らせ (take_events で取り出す)
        self._delegate_ends: list[DelegateEnd] = []
        self._delegate_discarded = 0
        self._delegate_skipped: list[DelegateSkippedAction] = []

    @property
    def _delegate_mode(self) -> bool:
        """委任型 (OrchestratorSettings.delegate がある) なら True。"""
        return self._settings.delegate is not None

    def _cancel_inputs_locked(self) -> None:
        self._discarded += self._main_remaining_locked()
        self._executor.cancel()
        self._pending_main = None
        self._main_run = None
        self._pending_delegation = None
        self._pending_waits_for_main = False
        self._delegate_serial += 1

    def capture_reconnecting(self, attempt: int, reason: str, since: float) -> None:
        live = self._parts.live
        assert live is not None
        with self._lock:
            self._cancel_inputs_locked()
            live.begin_capture_attempt(attempt, since)
            self._write_run_log_locked(
                "capture_reconnect", attempt=attempt, reason=reason
            )

    def capture_restored(self, attempt: int, opened_at: float) -> None:
        live = self._parts.live
        assert live is not None
        with self._lock:
            live.update(capture_attempt=0, capture_since=opened_at)
            self._write_run_log_locked("capture_restored", attempt=attempt)
        self._wake.set()

    def review_safety(self, detection: SafetyDetection, stop: threading.Event) -> bool:
        live = self._parts.live
        if live is None or stop.is_set():
            return False
        with self._lock:
            self._cancel_inputs_locked()
            alert_id = live.begin_safety_review(detection)
        resume = live.wait_for_safety_answer(stop)
        with self._lock:
            if resume is not None:
                self._write_run_log_locked(
                    "safety_review",
                    alert_id=alert_id,
                    frame_t=detection.frame_t,
                    reason=detection.reason,
                    decision="continue" if resume else "stop",
                )
            if resume and not stop.is_set() and not live.stop_requested.is_set():
                live.update(safety_alert=None)
                self._wake.set()
                return True
            return False

    def apply(
        self,
        decision: Decision,
        *,
        closing_game: bool = False,
        input_revision: int = 0,
    ) -> bool:
        """decision のマクロ・監視 (委任型では委任)・操作を、この順に当てる (モジュールの docstring の apply)。

        登録に無いマクロを呼んでいれば、何も変えずに ValueError を出す。委任型で decision.monitor が None でなければ、
        何も変えずに ValueError を出す。
        """
        with self._lock:
            if self._parts.live is not None:
                state = self._parts.live.snapshot()
                if state.controls_paused or state.input_revision != input_revision:
                    return False
            self._begin_game_close_locked()
            if closing_game != self._closing_game:
                return False
            if self._delegate_mode and decision.monitor is not None:
                raise ValueError("the delegate mode does not use the monitor")
            # 1: 確かめと展開を、何も変える前に済ませる
            self._check_macro_calls_locked(decision)
            macros_after = self._macros.snapshot()
            macros_after.update(decision.macros_set)
            for name in decision.macros_delete:
                macros_after.pop(name, None)
            # 委任中か始める前なら、主ループの actions は列にせずに捨てる (この decision の delegate を当てる前の状態)
            delegating_before = self._delegate_mode and (
                self._delegation is not None or self._pending_delegation is not None
            )
            main_operations = (
                expand_actions(decision.actions, macros_after)
                if decision.actions and not delegating_before
                else None
            )
            new_monitor: ActiveMonitor | None = None
            if isinstance(decision.monitor, MonitorCreate):
                new_monitor = ActiveMonitor(
                    decision.monitor,
                    self._next_generation,
                    [
                        expand_actions(case.actions, macros_after)
                        for case in decision.monitor.cases
                    ],
                    self._settings.monitor_threshold,
                    self._settings.max_monitor_errors,
                )
            # 2: マクロ
            if (
                self._adjustment_job
                and self._adjustment_job.choice.name in decision.macros_set
            ):
                self._clear_adjustment_locked()
            self._macros.apply_changes(decision.macros_set, decision.macros_delete)
            if self._parts.live is not None and (
                decision.macros_set or decision.macros_delete
            ):
                self._parts.live.set_macros(self._macros.snapshot())
            # 3: 監視
            if decision.monitor is not None:
                self._stop_monitor_locked()
            if new_monitor is not None:
                self._monitor = new_monitor
                self._next_generation += 1
            # 3 (委任型): 委任
            if self._delegate_mode and decision.delegate is not None:
                self._apply_delegate_locked(
                    decision.delegate, waits_for_main=main_operations is not None
                )
            # 4: 操作
            if delegating_before and decision.actions:
                self._delegate_discarded += len(decision.actions)
                # 主ループが待つ列は無い (待たずに次の入力を作る)
                self._main_run = None
            if main_operations is not None:
                self._discarded += self._main_remaining_locked()
                self._pending_main = main_operations
                self._actions_serial += 1
                # 新しい列の時刻 (まだ始めていない)。前の列の時刻は捨てる
                self._main_run = MainActionsRun(
                    started_t=None, released_t=None, ended_t=None
                )
        self._wake.set()
        return True

    def take_events(self) -> OrchestratorEvents:
        """前回の呼び出し以降に起きたことと、今のマクロと監視の一覧を返す (モジュールの docstring の take_events)。"""
        with self._lock:
            remaining = self._main_remaining_locked()
            events = OrchestratorEvents(
                case_hits=tuple(
                    CaseHit(
                        monitor=hit.monitor,
                        case_index=hit.case_index,
                        condition=hit.condition,
                        count=hit.count,
                        actions=hit.actions,
                    )
                    for hit in self._case_hits.values()
                ),
                monitor_ends=tuple(self._monitor_ends),
                discarded_action_count=self._discarded,
                blocked_buttons=tuple(sort_buttons(self._blocked)),
                running=remaining > 0,
                remaining_action_count=remaining,
                macros=self._macros.snapshot(),
                monitor=None if self._monitor is None else self._monitor.monitor,
                delegate_ends=tuple(self._delegate_ends),
                delegate_discarded_action_count=self._delegate_discarded,
                delegate_skipped_actions=tuple(self._delegate_skipped),
                delegation=self._delegation_status_locked(),
            )
            self._case_hits = {}
            self._monitor_ends = []
            self._discarded = 0
            self._blocked = set()
            self._delegate_ends = []
            self._delegate_discarded = 0
            self._delegate_skipped = []
            return events

    def main_actions_run(self) -> MainActionsRun | None:
        """最後に apply で受け付けた、主ループの空でない actions の操作の列の時刻を返す (モジュールの docstring の
        「主ループの操作の列の時刻」)。まだ受け付けていなければ None。出来事は取り出さない (何度呼んでもよい)。
        """
        with self._lock:
            return self._main_run

    def macro_names(self) -> frozenset[str]:
        """今登録しているマクロの名前の集合を返す。出来事は取り出さない。

        decision_parser.parse_decision の registered_macros に渡す。
        """
        with self._lock:
            return self._macros.names()

    def delegate_context(self) -> DelegateContext:
        """今の委任の状態を返す (decision_parser.parse_decision の delegate に渡す)。出来事は取り出さない。

        active は委任中か始める前なら True、previous は前の委任の値 (モジュールの docstring の「委任の状態」)、macros は
        今登録しているマクロ (MacroRegistry.snapshot)。監視型では、active が False で previous が None の値を返す。
        """
        with self._lock:
            return DelegateContext(
                active=self._delegation is not None
                or self._pending_delegation is not None,
                previous=self._previous_values,
                macros=self._macros.snapshot(),
            )

    def set_started(self) -> None:
        """実行を始めるときの安全の確かめが通ったことを伝える。これより前は、操作も監視の要求も送らない。

        2 回目以降の呼び出しは何もしない。
        """
        with self._lock:
            self._started = True
        self._wake.set()

    def run(self, stop: threading.Event) -> None:
        """操作の実行と監視のループ (モジュールの docstring の run)。stop が立ったら、押下状態を中立に戻して戻る。

        ループの中の想定外の例外 (monitor.jsonl の追記の失敗など) は、PadOutput.neutral で中立に戻してから、そのまま
        外に出す (組み立てる側が全体を止める)。1 つの OrchestratorController で 1 回だけ呼ぶ (2 回目は RuntimeError)。
        """
        with self._lock:
            if self._run_called:
                raise RuntimeError("OrchestratorController.run can be called only once")
            self._run_called = True
        try:
            while not stop.is_set():
                # 回りの途中で立った wake は残し、次の待ちをすぐ終える
                self._wake.clear()
                with self._lock:
                    self._run_round_locked()
                if stop.is_set():
                    break
                self._parts.wait(self._wake, self._settings.poll_interval_s)
            # stop が立って戻るときに委任中なら、委任の終わり (理由 stop) を run.jsonl に書く
            with self._lock:
                self._end_delegation_at_stop_locked()
        finally:
            with self._lock:
                self._closed = True
            self._parts.pad_output.neutral()

    # --- run のループの 1 回の回り (呼び出し側がロックを持つ) ---

    def _begin_game_close_locked(self) -> None:
        live = self._parts.live
        if self._closing_game or live is None or not live.close_game_requested.is_set():
            return
        self._closing_game = True
        self._release_for_close = True
        self._pending_main = None
        self._main_run = None
        self._pending_delegation = None
        self._monitor = None
        self._end_delegation_at_stop_locked()

    def _run_round_locked(self) -> None:
        """モジュールの docstring の「run のループの 1 回の回り」の 1〜4 を行う。"""
        live = self._parts.live
        if live and self._condition_revision != live.condition_revision:
            self._condition_revision = live.condition_revision
            self._delegate_serial += 1
        if live and self._condition_history_revision != live.condition_history_revision:
            self._condition_history_revision = live.condition_history_revision
            if self._delegation:
                self._delegation.condition_history = {}
        self._check_adjustments_locked()
        if self._parts.live is not None and self._parts.live.snapshot().controls_paused:
            return
        self._begin_game_close_locked()
        if self._release_for_close:
            self._executor.cancel()
            self._release_for_close = False
        if self._started:
            self._apply_pending_changes_locked()
            if self._delegate_mode:
                self._apply_pending_delegate_changes_locked()
        self._handle_returned_requests_locked()
        if self._delegate_mode:
            self._handle_returned_delegate_requests_locked()
            self._finish_adjustment_locked()
        if not self._started:
            return
        # 主ループの列の時刻 (released_t) には、主ループの列を進めている間に離した時刻だけを入れる
        main_was_running = self._executor.owner == "orchestrator"
        release_t_before = self._executor.last_release_t
        self._executor.advance()
        self._blocked.update(self._executor.take_blocked_buttons())
        finished_owner = self._executor.take_finished_owner()
        self._update_main_run_locked(main_was_running, release_t_before)
        if finished_owner == "monitor":
            self._finish_running_case_locked()
        if self._delegate_mode:
            self._start_delegate_request_if_possible_locked()
        else:
            self._start_request_if_possible_locked()

    def _apply_pending_changes_locked(self) -> None:
        """apply が受け付けた変更を送信に当てる (回りの 1)。"""
        if self._discard_monitor_operations:
            self._discard_monitor_operations = False
            if self._executor.owner == "monitor":
                self._executor.cancel()
        if self._pending_main is not None:
            if self._executor.owner == "monitor":
                self._running_case = None
            started_t = self._parts.clock.now()
            self._executor.start(self._pending_main, "orchestrator")
            self._pending_main = None
            # 展開した列が空か、出力が止まっていて始められなかったら、始めた時刻に終わったものとする
            ended_t = None if self._executor.owner == "orchestrator" else started_t
            self._main_run = MainActionsRun(
                started_t=started_t, released_t=None, ended_t=ended_t
            )

    def _update_main_run_locked(
        self, main_was_running: bool, release_t_before: float | None
    ) -> None:
        """回りの 3 (advance) の後に、始めた主ループの列の released_t と ended_t を進める (モジュールの docstring の
        「主ループの操作の列の時刻」)。

        main_was_running は advance の前に主ループの列を実行していたか、release_t_before は advance の前の
        ActionExecutor.last_release_t。主ループの列を進める advance で last_release_t が変わったら、それを released_t に
        する (列を始めるときに前の列を捨てて中立に戻した時刻と、監視の列が離した時刻は入れない)。主ループの列を
        持たなくなったら (最後まで実行し終えたか、出力が止まって捨てたか)、今の時刻を ended_t にする。
        """
        run = self._main_run
        if run is None or run.started_t is None or run.ended_t is not None:
            return
        released_t = run.released_t
        release_t_after = self._executor.last_release_t
        if main_was_running and release_t_after != release_t_before:
            released_t = release_t_after
        ended_t = (
            None if self._executor.owner == "orchestrator" else self._parts.clock.now()
        )
        if (released_t, ended_t) != (run.released_t, run.ended_t):
            self._main_run = MainActionsRun(
                started_t=run.started_t, released_t=released_t, ended_t=ended_t
            )

    def _handle_returned_requests_locked(self) -> None:
        """返った監視の要求を処理し、1 つごとに monitor.jsonl に 1 行書く (回りの 2)。"""
        returned, self._returned = self._returned, []
        for request in returned:
            result = request.result
            hit = self._judge_result_locked(request)
            self._monitor_log.write(
                MonitorRecord(
                    t_sent=result.t_sent,
                    t_received=result.t_received,
                    monitor=result.monitor.name,
                    frame_t=result.frame_t,
                    probabilities=result.probabilities,
                    hit=hit,
                    usage=result.usage,
                    error=result.error,
                )
            )

    def _judge_result_locked(self, request: _ReturnedRequest) -> int | None:
        """要求の結果で失敗の回数と当たりを決め、当たった条件の操作を始める。操作を始めた条件の位置を返す。"""
        monitor = self._monitor
        result = request.result
        if monitor is None or monitor.generation != result.generation:
            return None
        if result.error is not None or result.probabilities is None:
            end = monitor.record_failure(
                result.error or "jev returned no probabilities"
            )
            if end is not None:
                self._end_monitor_locked(end)
            return None
        case_index = monitor.record_answer(result.probabilities)
        if case_index is None or request.actions_serial != self._actions_serial:
            return None
        operations = monitor.operations_of(case_index)
        if not operations:
            # 列を始める時点で出力が止まっていたら、空でない列と同じく当たりに数えない
            if self._executor.output_stopped:
                return None
            self._count_case_hit_locked(monitor, case_index)
            self._case_done_locked(monitor, case_index)
            return case_index
        # 列を始めてすぐ 1 回進め、押す操作を 1 つも送らないうちに出力の停止が分かったら当たりに数えない
        self._executor.start(operations, "monitor")
        self._executor.advance()
        if self._executor.stopped_before_sending:
            return None
        self._count_case_hit_locked(monitor, case_index)
        self._running_case = (monitor.generation, case_index)
        return case_index

    def _count_case_hit_locked(self, monitor: ActiveMonitor, case_index: int) -> None:
        """監視の世代と条件の位置の組の、当たった回数を 1 足す。"""
        key = (monitor.generation, case_index)
        hit = self._case_hits.get(key)
        if hit is not None:
            hit.count += 1
            return
        case = monitor.monitor.cases[case_index]
        self._case_hits[key] = _CaseHitCount(
            monitor=monitor.monitor.name,
            case_index=case_index,
            condition=case.condition,
            actions=case.actions,
            count=1,
        )

    def _finish_running_case_locked(self) -> None:
        """監視の列を最後まで実行し終えたときの扱い (回りの 3 の後)。"""
        running = self._running_case
        self._running_case = None
        monitor = self._monitor
        if running is None or monitor is None or monitor.generation != running[0]:
            return
        self._case_done_locked(monitor, running[1])

    def _case_done_locked(self, monitor: ActiveMonitor, case_index: int) -> None:
        """条件 case_index の実行を終えたことを記録し、once の条件なら監視を終える。"""
        end = monitor.case_finished(case_index)
        if end is not None:
            self._end_monitor_locked(end)

    def _end_monitor_locked(self, end: MonitorEnd) -> None:
        """今の監視を終え、終わったことを知らせに入れる。"""
        self._monitor_ends.append(end)
        self._monitor = None
        self._running_case = None

    def _stop_monitor_locked(self) -> None:
        """今の監視を止める (MonitorEnd は入れない)。監視の列を実行中なら、次の回りで捨てる。"""
        if self._monitor is None:
            return
        self._monitor = None
        if self._running_case is not None:
            self._running_case = None
            self._discard_monitor_operations = True

    def _start_request_if_possible_locked(self) -> None:
        """要求を出せるなら、別のスレッドで監視の要求を 1 回送る (回りの 4)。"""
        monitor = self._monitor
        if monitor is None or self._request_in_flight or self._executor.output_stopped:
            return
        if self._pending_main is not None or self._executor.remaining_count > 0:
            return
        frame = self._parts.latest_frame()
        if frame is None:
            return
        last_release_t = self._executor.last_release_t
        # 時刻はどちらもミリ秒に丸めた値なので、足した値も丸めてから比べる (丸めないと、float の和が
        # ミリ秒の境界よりわずかに小さくなり、境界ちょうどのフレームで問うことがある)
        if last_release_t is not None and frame.t <= round_to_milliseconds(
            last_release_t + MONITOR_FRAME_SETTLE_S
        ):
            return
        self._request_in_flight = True
        thread = threading.Thread(
            target=self._send_request,
            args=(monitor.monitor, monitor.generation, frame, self._actions_serial),
            name="orchestrator-monitor-request",
            daemon=True,
        )
        try:
            thread.start()
        except BaseException:
            self._request_in_flight = False
            raise

    def _send_request(
        self,
        monitor: MonitorCreate,
        generation: int,
        frame: CapturedFrame,
        actions_serial: int,
    ) -> None:
        """監視の要求を 1 回送り、結果をループに返す (要求のスレッドの本体)。"""
        result: MonitorRequestResult | None = None
        try:
            result = ask_monitor(
                self._parts.jev,
                monitor,
                generation,
                frame,
                self._parts.clock,
                self._settings.image_width,
                self._settings.jpeg_quality,
                self._parts.make_reference,
            )
        except Exception as error:
            logger.debug("monitor request thread failed", exc_info=True)
            now = self._parts.clock.now()
            result = MonitorRequestResult(
                monitor=monitor,
                generation=generation,
                frame_t=frame.t,
                t_sent=now,
                t_received=now,
                probabilities=None,
                usage=None,
                error=describe_exception(error),
            )
        finally:
            with self._lock:
                self._request_in_flight = False
                if result is not None and not self._closed:
                    self._returned.append(_ReturnedRequest(result, actions_serial))
            self._wake.set()

    # --- apply と take_events の下請け (呼び出し側がロックを持つ) ---

    def _check_macro_calls_locked(self, decision: Decision) -> None:
        """decision が呼ぶマクロが、decision の macros を当てた後の登録にあることを確かめる。無ければ ValueError。"""
        available = self._macros.names_after(
            decision.macros_set, decision.macros_delete
        )
        actions = list(decision.actions)
        if isinstance(decision.monitor, MonitorCreate):
            for case in decision.monitor.cases:
                actions.extend(case.actions)
        names = {action.name for action in actions if isinstance(action, MacroAction)}
        delegate = decision.delegate
        if (
            isinstance(delegate, DelegateStart | DelegateUpdate)
            and delegate.choices is not None
        ):
            names.update(choice.name for choice in delegate.choices)
        missing = sorted(name for name in names if name not in available)
        if missing:
            raise ValueError(f"macro is not registered: {', '.join(missing)}")

    def _main_remaining_locked(self) -> int:
        """主ループの列の残りの操作の数 (実行中の操作と、まだ始めていない列を含む)。"""
        if self._pending_main is not None:
            return len(self._pending_main)
        if self._executor.owner == "orchestrator":
            return self._executor.remaining_count
        return 0

    # --- 委任型 (呼び出し側がロックを持つ) ---

    def _apply_delegate_locked(
        self, instruction: DelegateInstruction, waits_for_main: bool
    ) -> None:
        """apply の委任の指示を当てる (モジュールの docstring の「委任型」の apply)。

        waits_for_main は、同じ apply で主ループの列を受け付けたなら True (start はその列の終わりを待つ)。
        """
        delegation = self._delegation
        pending = self._pending_delegation
        if isinstance(instruction, DelegateStart):
            # 委任中か始める前の start は起きない (parse_decision が誤りにする)
            if delegation is not None or pending is not None:
                return
            if self._parts.live is not None:
                self._parts.live.set_instructions(instruction)
            self._previous_values = instruction
            self._pending_delegation = instruction
            self._pending_waits_for_main = waits_for_main
            return
        if isinstance(instruction, DelegateUpdate):
            if delegation is not None:
                delegation.update(instruction)
                self._previous_values = delegation.values
            elif pending is not None:
                self._pending_delegation = apply_delegate_update(pending, instruction)
                self._previous_values = self._pending_delegation
            else:
                self._delegate_skipped.append("update")
                return
            if self._parts.live is not None:
                self._parts.live.set_instructions(self._previous_values)
            self._delegate_serial += 1
            return
        # DelegateStop
        if delegation is not None:
            self._return_control_locked(
                DelegateEnd(
                    reason="main_stop",
                    detail=MAIN_STOP_DETAIL,
                    chosen_counts=delegation.chosen_counts(),
                    failure_count=delegation.failure_count,
                ),
                from_loop=False,
            )
        elif pending is not None:
            # 始める前なら、始めずに取り消す (delegate_start も delegate_end も書かない)
            self._pending_delegation = None
        else:
            self._delegate_skipped.append("stop")

    def _return_control_locked(self, end: DelegateEnd, from_loop: bool) -> None:
        """委任を終えて操作権を主ループに返す (モジュールの docstring の「操作権を返す」)。

        from_loop が True なら (run のループのスレッドから)、委任の行動の列をその場で捨てて中立に戻す。False なら
        (apply から)、次の回りで捨てる。
        """
        self._delegation = None
        self._delegate_serial += 1
        self._delegate_ends.append(end)
        self._write_delegate_end_locked(
            end.reason, end.detail, end.chosen_counts, end.failure_count
        )
        if from_loop:
            if self._executor.owner == "delegate":
                self._executor.cancel()
        else:
            self._discard_delegate_operations = True

    def _write_run_log_locked(self, event: str, **fields: object) -> None:
        """run.jsonl に 1 行書く (委任型では OrchestratorParts.run_log がある)。"""
        run_log = self._parts.run_log
        if run_log is not None:
            run_log.write(event, **fields)

    def _write_delegate_end_locked(
        self,
        reason: str,
        detail: str,
        chosen_counts: Sequence[tuple[str, int]],
        failure_count: int,
    ) -> None:
        """run.jsonl に delegate_end {"reason", "detail", "chosen_counts": {名前: 回数, ...}, "failures"} を書く
        (chosen_counts の object のキーは chosen_counts の順)。"""
        if self._parts.live is not None:
            self._parts.live.update(delegated=False)
        self._write_run_log_locked(
            EVENT_DELEGATE_END,
            reason=reason,
            detail=detail,
            chosen_counts=dict(chosen_counts),
            failures=failure_count,
        )

    def _apply_pending_delegate_changes_locked(self) -> None:
        """回りの 1 (委任型): apply の stop で返した委任の行動の列を捨て、始めるのを待っている委任を始める。"""
        if self._discard_delegate_operations:
            self._discard_delegate_operations = False
            if self._executor.owner == "delegate":
                self._executor.cancel()
        values = self._pending_delegation
        if values is None:
            return
        if self._pending_waits_for_main:
            # 同じ apply で受け付けた主ループの列が終わるまで待つ
            if self._pending_main is not None:
                return
            run = self._main_run
            if run is not None and run.ended_t is None:
                return
        if self._executor.output_stopped:
            return
        delegate_settings = self._settings.delegate
        if delegate_settings is None:
            return
        self._pending_delegation = None
        self._delegation = ActiveDelegation(
            values, self._parts.clock.now(), delegate_settings.max_errors
        )
        self._delegate_serial += 1
        self._delegate_requests_sent = 0
        if self._parts.live is not None:
            self._parts.live.update(delegated=True)
        self._write_run_log_locked(
            EVENT_DELEGATE_START,
            tasks=list(values.tasks),
            cautions=list(values.cautions),
            choices=[choice.as_json() for choice in values.choices],
            none_description=values.none_description,
            **(
                {"conditions": {k: v.as_json() for k, v in values.conditions.items()}}
                if values.conditions
                else {}
            ),
        )

    def _start_delegate_request_if_possible_locked(self) -> None:
        """回りの 4 (委任型): 要求を出せるなら、別のスレッドで委任の要求を 1 回送る。"""
        delegation = self._delegation
        delegate_settings = self._settings.delegate
        if (
            delegation is None
            or delegate_settings is None
            or self._delegate_in_flight
            or self._adjustment_job is not None
            or self._executor.output_stopped
        ):
            return
        last_received = self._last_delegate_received_t
        if self._delegate_requests_sent > 0 and last_received is not None:
            next_t = round_to_milliseconds(
                last_received + delegate_settings.request_interval_s
            )
            if self._parts.clock.now() < next_t:
                return
        latest_frames = self._parts.latest_frames
        buffered_frames = self._parts.buffered_frames
        if latest_frames is None or buffered_frames is None:
            return
        frames = select_delegate_frames(latest_frames(), buffered_frames())
        if not frames:
            return
        self._delegate_in_flight = True
        self._delegate_requests_sent += 1
        switches = self._parts.live or delegate_settings
        presentation = switches.conditions_enabled
        execution = switches.execution_conditions_enabled
        asker = self._parts.jev
        if isinstance(asker, DecisionModelSwitch):
            # 条件の判定と行動の選択を、記録する model と同じモデルに送る
            asker = asker.current()
        thread = threading.Thread(
            target=self._send_delegate_request,
            args=(
                asker,
                delegation.values,
                delegation.recent_picks(),
                tuple(frames),
                self._delegate_serial,
                delegate_settings,
                delegation.condition_history if presentation or execution else None,
                presentation,
                execution,
                self._parts.live.decision_model if self._parts.live else None,
            ),
            name="orchestrator-delegate-request",
            daemon=True,
        )
        try:
            thread.start()
        except BaseException:
            self._delegate_in_flight = False
            raise

    def _send_delegate_request(
        self,
        asker: MonitorAsker,
        values: DelegateStart,
        recent_picks: tuple[DelegatePick, ...],
        frames: tuple[CapturedFrame, ...],
        serial: int,
        delegate_settings: DelegateSettings,
        condition_history: Mapping[str, Observation] | None,
        presentation: bool,
        execution: bool,
        model: str | None,
    ) -> None:
        """委任の要求を 1 回送り、結果をループに返す (要求のスレッドの本体)。"""
        result: DelegateRequestResult | None = None
        try:
            result = ask_delegate(
                asker,
                values,
                recent_picks,
                frames,
                serial,
                self._parts.clock,
                delegate_settings.image_width,
                delegate_settings.jpeg_quality,
                self._parts.make_reference,
                self._parts.live,
                condition_history,
                filter_presentation=presentation,
                filter_execution=execution,
            )
        except Exception as error:
            logger.debug("delegate request thread failed", exc_info=True)
            now = self._parts.clock.now()
            result = DelegateRequestResult(
                serial=serial,
                frame_ts=tuple(frame.t for frame in frames),
                option_names=delegate_option_names(values.choices),
                t_sent=now,
                t_received=now,
                probabilities=None,
                usage=None,
                error=describe_exception(error),
            )
        finally:
            with self._lock:
                self._delegate_in_flight = False
                if result is not None and not self._closed:
                    self._delegate_returned.append(replace(result, model=model))
            self._wake.set()

    def _handle_returned_delegate_requests_locked(self) -> None:
        """回りの 2 (委任型): 返った委任の要求を処理し、1 つごとに delegate.jsonl に 1 行書く。"""
        returned, self._delegate_returned = self._delegate_returned, []
        for result in returned:
            self._last_delegate_received_t = result.t_received
            chosen = (
                None
                if result.probabilities is None
                else choose_option(result.probabilities, result.eligible_names)
            )
            handling = self._judge_delegate_result_locked(result)
            record = DelegateRecord(
                t_sent=result.t_sent,
                t_received=result.t_received,
                frame_ts=result.frame_ts,
                probabilities=result.probabilities,
                chosen=chosen,
                handling=handling,
                usage=result.usage,
                error=result.error,
                conditions=result.condition_report,
                model=result.model,
            )
            self._delegate_log.write(record)
            if self._parts.live is not None:
                self._parts.live.record_decision(record)

    def _judge_delegate_result_locked(
        self, result: DelegateRequestResult
    ) -> DelegateHandling:
        """委任の要求の結果で、行動を始めるか、続けるか、操作権を返すかを決めて行い、行った処理を返す。"""
        delegation = self._delegation
        if delegation is None or result.serial != self._delegate_serial:
            return "ignored"
        if result.condition_states is not None:
            delegation.condition_history = result.condition_states
        if result.error is not None or result.probabilities is None:
            end = delegation.record_failure(
                result.error or "jev returned no probabilities"
            )
            if end is None:
                return "continued"
            self._return_control_locked(end, from_loop=True)
            return "returned"
        if self._adjustments.enabled:
            chosen = choose_option(result.probabilities, result.eligible_names)
            choice = next(
                (c for c in delegation.values.choices if c.name == chosen and c.adjust),
                None,
            )
            if choice:
                macro = self._macros.get(chosen)
                assert macro is not None
                if self._executor.owner == "delegate":
                    self._executor.cancel()
                self._adjusted_run = None
                job = AdjustmentRequest(
                    result, choice, macro, self._adjustments.revision
                )
                self._adjustment_job = job
                buffered_frames = self._parts.buffered_frames
                assert buffered_frames is not None
                frames = buffered_frames()[-1:]
                threading.Thread(
                    target=self._send_adjustment,
                    args=(job, delegation.values, delegation.recent_picks(), frames),
                    name="delegate-input-adjustment",
                    daemon=True,
                ).start()
                return "adjusting"
        answer = delegation.record_answer(
            result.probabilities, self._parts.clock.now(), result.eligible_names
        )
        if answer.start_action is not None:
            macros = self._macros.snapshot()
            operations = expand_actions((MacroAction(answer.start_action),), macros)
            self._adjusted_run = None
            self._executor.start(operations, "delegate")
            self._executor.advance()
            return "started"
        if answer.end is not None:
            self._return_control_locked(answer.end, from_loop=True)
            return "returned"
        return "continued"

    def _adjustment_current_locked(self, job: AdjustmentRequest) -> bool:
        live = self._parts.live
        return (
            not self._closed
            and self._delegation is not None
            and job.selection.serial == self._delegate_serial
            and self._adjustments.enabled
            and job.revision == self._adjustments.revision
            and self._macros.get(job.choice.name) == job.macro
            and not (
                live
                and (
                    live.close_game_requested.is_set()
                    or live.stop_requested.is_set()
                    or live.snapshot().controls_paused
                )
            )
        )

    def _clear_adjustment_locked(self) -> None:
        self._adjustment_job = None
        if self._parts.live:
            self._parts.live.update(jev_thinking=False)

    def _check_adjustments_locked(self) -> None:
        if self._adjustment_job and not self._adjustment_current_locked(
            self._adjustment_job
        ):
            self._clear_adjustment_locked()
        if self._adjusted_run and not self._adjustment_current_locked(
            self._adjusted_run
        ):
            if self._executor.owner == "delegate":
                self._executor.cancel()
            self._adjusted_run = None

    def _send_adjustment(
        self,
        job: AdjustmentRequest,
        values: DelegateStart,
        recent_picks: tuple[DelegatePick, ...],
        frames: Sequence[CapturedFrame],
    ) -> None:
        def publish(sent, images):
            with self._lock:
                if (
                    self._adjustment_job is not job
                    or not self._adjustment_current_locked(job)
                ):
                    return False
                if self._parts.live:
                    self._parts.live.update(
                        jev_thinking=True, request_t=sent, images=images
                    )
                return True

        settings = self._settings.delegate
        assert settings is not None
        result = ask_adjustment(
            job,
            self._parts.jev,
            values,
            recent_picks,
            frames,
            settings,
            self._parts.clock,
            self._parts.make_reference,
            publish,
        )
        with self._lock:
            if not self._closed and result is not None:
                self._adjustment_returns.append((job, result))
            self._wake.set()

    def _finish_adjustment_locked(self) -> None:
        returned, self._adjustment_returns = self._adjustment_returns, []
        for job, result in returned:
            handling = self._apply_adjustment_locked(job, result)
            record = DelegateRecord(
                result.t_sent,
                result.t_received,
                result.frame_ts,
                None,
                job.choice.name,
                handling,
                result.usage,
                result.error,
                {
                    "selection_t": job.selection.t_sent,
                    "labels": list(result.labels),
                    "input": action_to_json(result.press)
                    if result.press is not None
                    else None,
                },
                model=job.selection.model,
            )
            self._delegate_log.write(record)
            if self._parts.live:
                self._parts.live.record_decision(record)

    def _apply_adjustment_locked(
        self, job: AdjustmentRequest, result: AdjustmentResult
    ) -> DelegateHandling:
        if self._adjustment_job is not job:
            return "ignored"
        self._clear_adjustment_locked()
        delegation = self._delegation
        if delegation is None or not self._adjustment_current_locked(job):
            return "ignored"
        self._last_delegate_received_t = result.t_received
        handling: DelegateHandling = "continued"
        if result.press is None:
            end = delegation.record_failure(result.error or "missing adjusted press")
            if end:
                self._return_control_locked(end, from_loop=True)
                handling = "returned"
        else:
            assert (
                job.choice.adjust is not None
                and job.selection.probabilities is not None
            )
            delegation.record_answer(
                job.selection.probabilities,
                self._parts.clock.now(),
                job.selection.eligible_names,
            )
            actions = list(job.macro)
            actions[job.choice.adjust.index] = result.press
            self._executor.start(expand_actions(actions, {}), "delegate")
            self._adjusted_run = job
            self._executor.advance()
            handling = "started"
        return handling

    def _delegation_status_locked(self) -> DelegationStatus | None:
        """take_events の delegation (モジュールの docstring の take_events)。監視型では None。"""
        if not self._delegate_mode:
            return None
        if self._delegation is not None:
            return self._delegation.status()
        if self._pending_delegation is not None:
            return DelegationStatus(
                active=True,
                started_t=None,
                values=self._pending_delegation,
                last_pick=None,
                return_streak=0,
            )
        return DelegationStatus(
            active=False,
            started_t=None,
            values=self._previous_values,
            last_pick=None,
            return_streak=0,
        )

    def _end_delegation_at_stop_locked(self) -> None:
        """stop が立って run が戻るときに委任中なら、委任を終え、run.jsonl に delegate_end (理由 stop。その委任の
        選んだ回数と失敗の回数を含む) を書く。"""
        delegation = self._delegation
        if delegation is None:
            return
        self._delegation = None
        self._delegate_serial += 1
        self._write_delegate_end_locked(
            "stop",
            RUN_STOP_DETAIL,
            delegation.chosen_counts(),
            delegation.failure_count,
        )
