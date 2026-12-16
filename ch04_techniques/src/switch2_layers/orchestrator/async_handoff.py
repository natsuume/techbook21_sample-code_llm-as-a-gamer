"""バックグラウンドの旧セッションと、ターン境界での引き継ぎの受け渡し。"""

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from switch2_layers.file_io import write_text_atomic
from switch2_layers.notes.note_reader import read_note_text
from switch2_layers.orchestrator.main_loop_session import (
    AssistantText,
    ContextUsage,
    MainLoopSession,
    SessionEnded,
    TurnResult,
)
from switch2_layers.orchestrator.orchestrator_instructions import HANDOFF_NOTE
from switch2_layers.orchestrator.response_json import (
    read_response_object,
    split_response,
)
from switch2_layers.orchestrator.session_record import (
    SessionEndReason,
    SessionRecordWriter,
    TurnKind,
    TurnOutcome,
    TurnRecord,
    last_json_block,
)

logger = logging.getLogger(__name__)
HANDOFF_PROMPT = (
    "このセッションのプレイは終了しました。次の担当者向けに、ここまでの会話だけから"
    "目標、確認できたこと、効かなかった操作、監視・委任・マクロの意図を簡潔にまとめてください。"
    "ツールの呼び出し、ファイルの読み書き、ゲーム操作は行わないでください。"
    "引き継ぎの本文を応答に直接書き、最後に空の JSON オブジェクト {} を "
    "```json ブロックで付けてください。本文の保存はホストが行います。"
)
MAX_SUMMARY_CHARS = 6000
POLL_SECONDS = 0.05


@dataclass
class HandoffResult:
    outcome: TurnOutcome
    summary: str = ""
    error: str | None = None
    returncode: int | None = None


class BackgroundHandoff:
    """start 成功後は、read・close を含め旧ストリームをこのワーカーだけが扱う。"""

    def __init__(
        self,
        stream: MainLoopSession,
        timeout: float,
        grace: float,
        clock: Callable[[], float],
        usage_tokens: int,
        stop: threading.Event,
    ):
        self.stream = stream
        self.grace = grace
        self.clock = clock
        self.started = clock()
        self.deadline = time.monotonic() + timeout
        self.usage_tokens = usage_tokens
        self.last_text = ""
        self.t_result: float | None = None
        self.cancel = threading.Event()
        self.run_stop = stop
        self.result = HandoffResult(TurnOutcome.STOPPED)
        self.thread = threading.Thread(target=self._run, name="orchestrator-handoff")

    def _request(self) -> HandoffResult:
        if self.cancel.is_set() or self.run_stop.is_set():
            return HandoffResult(TurnOutcome.STOPPED)
        pending = self.stream.send_turn_in_background(HANDOFF_PROMPT, ())
        written = False
        while not (self.cancel.is_set() or self.run_stop.is_set()):
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                return HandoffResult(TurnOutcome.TIMEOUT)
            poll = min(POLL_SECONDS, remaining)
            if not written:
                written = pending.wait(poll)
                if written is False:
                    return HandoffResult(
                        TurnOutcome.EXITED, error="引き継ぎ依頼の送信失敗"
                    )
                continue
            event = self.stream.read(poll)
            if isinstance(event, AssistantText):
                self.last_text = event.text
            elif isinstance(event, ContextUsage):
                self.usage_tokens = event.tokens
            elif isinstance(event, SessionEnded):
                return HandoffResult(TurnOutcome.EXITED)
            elif isinstance(event, TurnResult):
                self.t_result = self.clock()
                if event.is_error:
                    return HandoffResult(TurnOutcome.ERROR_RESULT)
                try:
                    value = read_response_object(self.last_text)
                    summary = split_response(self.last_text).explanation
                    if value not in ({}, {"actions": []}) or not summary:
                        raise ValueError("引き継ぎには本文と操作のない JSON が必要です")
                    summary = summary[:MAX_SUMMARY_CHARS]
                    summary.encode("utf-8")
                except (TypeError, ValueError) as error:
                    return HandoffResult(TurnOutcome.INVALID, error=str(error))
                return HandoffResult(TurnOutcome.HANDOFF, summary=summary)
        return HandoffResult(TurnOutcome.STOPPED)

    def _run(self) -> None:
        try:
            self.result = self._request()
        except Exception as error:
            self.result = HandoffResult(TurnOutcome.ERROR_RESULT, error=str(error))
            logger.warning("background handoff failed", exc_info=True)
        finally:
            try:
                self.result.returncode = self.stream.close(self.grace)
            except Exception as error:
                self.result.error = str(error)
                logger.warning("closing the retired session failed", exc_info=True)

    def stop(self) -> None:
        self.cancel.set()
        self.thread.join()


@dataclass(frozen=True)
class _Retired:
    number: int
    turn_count: int
    completed_turns: int
    job: BackgroundHandoff


class AsyncHandoffs:
    """試行ごとに1つ。公開メソッドはすべて主ループから呼び、バックグラウンドの応答を操作経路に通さない。"""

    def __init__(
        self,
        notes_dir: Path,
        clock: Callable[[], float],
        timeout: float,
        grace: float,
        records: SessionRecordWriter,
        write_session_end: Callable[
            [int, SessionEndReason, int, int | None, int, str | None], None
        ],
    ) -> None:
        self._notes_dir = notes_dir
        self._clock = clock
        self._timeout = timeout
        self._grace = grace
        self._records = records
        self._write_session_end = write_session_end
        self._retired: _Retired | None = None
        self._latest_rotation = 0
        self._handoff_baseline = ""
        self._recent: deque[str] = deque(maxlen=4)

    def remember(
        self, session: int, turn: int, seconds: float, comment: str, response: str
    ) -> None:
        parts = split_response(response)
        detail = comment or parts.explanation or parts.candidate or "操作なし"
        self._recent.append(f"- S{session} T{turn} ({seconds:g}秒): {detail[:500]}")

    def opening_context(self) -> str:
        if not self._latest_rotation or not self._recent:
            return ""
        return (
            "\n## 直近の判断（古い順。現在の画面で結果を確認）\n"
            + "\n".join(self._recent)
            + "\n"
        )

    @property
    def writing(self) -> bool:
        """前のセッションが、まだ引き継ぎを書いているなら True。"""
        return self._retired is not None and self._retired.job.thread.is_alive()

    def close(self) -> None:
        if self._retired is not None:
            self._retired.job.stop()
            self.collect()

    def start(
        self,
        number: int,
        stream: MainLoopSession,
        turn_count: int,
        completed_turns: int,
        usage_tokens: int,
        stop: threading.Event,
    ) -> bool:
        """所有権を引き取れば True。False の場合、呼び出し元が旧ストリームを閉じる。"""
        self.collect()
        self._latest_rotation = number
        if self._retired is not None:
            # 要約待ちのセッションを積み上げない。次の入力には直近の判断を渡す。
            self._retired.job.cancel.set()
            logger.info(
                "skipping background handoff for session %s: worker busy",
                number,
            )
        else:
            self._handoff_baseline = read_note_text(self._notes_dir, HANDOFF_NOTE)
            job = BackgroundHandoff(
                stream,
                self._timeout,
                self._grace,
                self._clock,
                usage_tokens,
                stop,
            )
            try:
                job.thread.start()
            except RuntimeError:
                logger.warning("could not start background handoff", exc_info=True)
            else:
                self._retired = _Retired(number, turn_count, completed_turns, job)
                return True
        return False

    def collect(self) -> str:
        """完了した旧セッションを主スレッドで記録し、最新の交代についてだけ本文を公開する。"""
        if self._retired is None:
            return ""
        retired = self._retired
        job = retired.job
        if job.thread.is_alive():
            return ""
        self._retired = None
        result = job.result
        self._records.write_turn(
            TurnRecord(
                session=retired.number,
                turn=retired.turn_count + 1,
                kind=TurnKind.HANDOFF,
                t_wait_start=job.started,
                t_sent=job.started,
                t_result=job.t_result,
                input_text=HANDOFF_PROMPT,
                images=(),
                response_json=last_json_block(job.last_text),
                errors=(result.error,) if result.error else None,
                outcome=result.outcome,
                usage_tokens=job.usage_tokens,
            )
        )
        self._write_session_end(
            retired.number,
            SessionEndReason.ROTATE,
            job.usage_tokens,
            result.returncode,
            retired.completed_turns
            + (result.outcome in (TurnOutcome.HANDOFF, TurnOutcome.INVALID)),
            result.error,
        )
        if not result.summary or retired.number != self._latest_rotation:
            return ""
        text = f"セッション {retired.number} 終了時点の引き継ぎ\n{result.summary}"
        try:
            directory = self._notes_dir
            if directory.is_symlink():
                raise OSError("notes directory is a symlink")
            if read_note_text(directory, HANDOFF_NOTE) != self._handoff_baseline:
                # 現担当がこの交代以降に書いたメモを優先する。
                return ""
            write_text_atomic(directory / HANDOFF_NOTE, text + "\n")
        except OSError:
            logger.warning("could not save background handoff", exc_info=True)
        return text
