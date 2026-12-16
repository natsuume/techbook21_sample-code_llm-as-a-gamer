"""キャプチャーが止まったことの判定。

最新のフレームが STALE_FRAME_TIMEOUT_S 秒以上古いか、キャプチャーの出力が終わったら止まったとみなす。
起動直後の最初のフレームは、実行の開始 (t = 0) から FIRST_FRAME_TIMEOUT_S 秒まで待つ。
判定は純粋な関数 capture_stop_reason に分け、app.LayersApp の見張りのループが CaptureWatcher.check_once を呼ぶ。
"""

import logging
import subprocess
import threading
from collections.abc import Callable

from switch2_layers.run_clock import RunClock

STALE_FRAME_TIMEOUT_S = 2.0
MAX_RECONNECT_ATTEMPTS = 3
RECONNECT_DELAY_S = 1.0
FIRST_FRAME_TIMEOUT_S = 10.0
REASON_CAPTURE_ENDED = "capture ended"
REASON_NO_FIRST_FRAME = f"no first frame within {FIRST_FRAME_TIMEOUT_S:g} seconds"
REASON_STALE_FRAME = f"no new frame for {STALE_FRAME_TIMEOUT_S:g} seconds"


def capture_stop_reason(
    ended: bool, latest_frame_t: float | None, now_t: float
) -> str | None:
    """キャプチャーが止まったとみなす理由を返す。止まっていなければ None。

    - ended が True なら REASON_CAPTURE_ENDED
    - latest_frame_t が None (まだフレームが無い) で、now_t >= FIRST_FRAME_TIMEOUT_S なら REASON_NO_FIRST_FRAME
    - latest_frame_t があり、now_t - latest_frame_t >= STALE_FRAME_TIMEOUT_S なら REASON_STALE_FRAME
    - どれでもなければ None
    """
    if ended:
        return REASON_CAPTURE_ENDED
    if latest_frame_t is None:
        return REASON_NO_FIRST_FRAME if now_t >= FIRST_FRAME_TIMEOUT_S else None
    if now_t - latest_frame_t >= STALE_FRAME_TIMEOUT_S:
        return REASON_STALE_FRAME
    return None


class CaptureWatcher:
    """キャプチャーを確かめ、止まったと判定した理由を覚える。判定は取り消さない。

    is_ended         キャプチャーの出力が終わっていれば True を返す関数
    latest_frame_t   最後に受け取ったフレームの t を返す関数 (無ければ None)
    clock            今の t を返す時計
    """

    def __init__(
        self,
        is_ended: Callable[[], bool],
        latest_frame_t: Callable[[], float | None],
        clock: RunClock,
    ) -> None:
        """属性を持つ。スレッドは起動しない。"""
        self.is_ended = is_ended
        self.latest_frame_t = latest_frame_t
        self.clock = clock
        self._lock = threading.Lock()
        self._reason: str | None = None

    def check_once(self) -> str | None:
        """capture_stop_reason(is_ended(), latest_frame_t(), clock.now()) を計算し、理由があれば覚えて返す。

        一度理由を覚えたら、以後は計算せずにその理由を返す。止まっていなければ None。
        """
        with self._lock:
            if self._reason is not None:
                return self._reason
            self._reason = capture_stop_reason(
                self.is_ended(), self.latest_frame_t(), self.clock.now()
            )
            return self._reason


class ReconnectingCaptureWatcher:
    """Web 展示の見張り。再接続後の新しいフレームを受信して初めて復旧とする。"""

    def __init__(
        self,
        is_ended: Callable[[], bool],
        latest_frame_t: Callable[[], float | None],
        clock: RunClock,
        restart: Callable[[], None],
        on_attempt: Callable[[int, str, float], None],
        on_restored: Callable[[int, float], None],
    ) -> None:
        self.is_ended = is_ended
        self.latest_frame_t = latest_frame_t
        self.clock = clock
        self.restart = restart
        self.on_attempt = on_attempt
        self.on_restored = on_restored
        self.attempt = 0
        self.opened_at = 0.0
        self.last_error = ""

    def check_once(self) -> str | None:
        now = self.clock.now()
        latest = self.latest_frame_t()
        ended = self.is_ended()
        reason = capture_stop_reason(ended, latest, now)
        if self.attempt:
            if (
                not self.last_error
                and not ended
                and latest is not None
                and latest > self.opened_at
                and reason is None
            ):
                self.on_restored(self.attempt, self.opened_at)
                self.attempt = 0
                return None
            timeout = (
                RECONNECT_DELAY_S if ended or self.last_error else FIRST_FRAME_TIMEOUT_S
            )
            if now - self.opened_at < timeout:
                return None
            reason = self.last_error or (
                REASON_CAPTURE_ENDED if ended else REASON_NO_FIRST_FRAME
            )
            if self.attempt == MAX_RECONNECT_ATTEMPTS:
                return f"映像を再接続できませんでした（{self.attempt} 回）: {reason}"
        if reason is not None:
            self.attempt += 1
            self.on_attempt(self.attempt, reason, now)
            self.last_error = ""
            try:
                self.restart()
            except (OSError, subprocess.SubprocessError, SystemExit) as error:
                # find_ffmpeg は実行ファイルが消えたとき SystemExit を返す。
                self.last_error = str(error) or type(error).__name__
                logging.getLogger(__name__).warning(
                    "capture reconnect failed: %s", self.last_error
                )
            self.opened_at = self.clock.now()
        return None
