"""委任型のローカルWebモニター。実機を使う試行は全タブで一つだけ持つ。"""

from __future__ import annotations

import errno
import json
import logging
import re
import threading
import time
import webbrowser
from collections.abc import Callable
from dataclasses import replace
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote_plus

from switch2_layers.frames.image_encoding import (
    encode_jpeg,
    nv12_to_bgr,
    shrink_to_width,
)
from switch2_layers.notes.note_reader import read_note_bytes
from switch2_layers.orchestrator.claude_session_command import (
    ORCHESTRATOR_EFFORT,
    ORCHESTRATOR_MODEL,
)
from switch2_layers.orchestrator.codex_session_command import DEFAULT_CODEX_MODEL
from switch2_layers.orchestrator.decision_model_switch import (
    DECISION_MODEL_LABELS,
    DecisionModelKind,
)
from switch2_layers.orchestrator.live_exhibit import list_exhibit_notes
from switch2_layers.orchestrator.live_trial import (
    DECISION_HISTORY_SIZE,
    LiveSnapshot,
    LiveTrial,
)
from switch2_layers.orchestrator.live_video import LiveVideo
from switch2_layers.orchestrator.main_agent_choice import (
    AgentKind,
    MainAgentChoice,
    exhibit_models,
)
from switch2_layers.orchestrator.start_mode import START_MODE_INSTRUCTIONS, StartMode
from switch2_layers.orchestrator.turn_input import action_to_json
from switch2_layers.settings import ORCHESTRATOR_EFFORTS

Play = Callable[[str | None, LiveTrial], int]
PREFERRED_PORT = 8766
PLAYER_INSTRUCTION = "Switch 2 のユーザー「AIプレイヤー」でプレイしてください。ユーザー選択画面では必ず「AIプレイヤー」を選んでください。"
ASSETS = Path(__file__).with_name("live_assets")
STATIC = {
    "/monitor.css": ("monitor.css", "text/css; charset=utf-8"),
    "/monitor.js": ("monitor.js", "text/javascript; charset=utf-8"),
}
DEFAULT_MAIN_AGENT = MainAgentChoice(
    AgentKind.CLAUDE, ORCHESTRATOR_MODEL, ORCHESTRATOR_EFFORT
)
logger = logging.getLogger(__name__)


class LiveMonitor:
    """試行番号は開始ごとに増やし、古いタブから届いた開始・終了を区別する。

    decision_models は API キーがある判断モデル (1 つ以上)。先頭を最初の選択にする。
    main_agent は主ループのエージェントの最初の選択、codex_model は --codex-model の値。
    """

    def __init__(
        self,
        instruction: str | None,
        play: Play,
        count_game_overs: bool,
        *,
        decision_models: tuple[DecisionModelKind, ...] = (DecisionModelKind.JEV,),
        main_agent: MainAgentChoice = DEFAULT_MAIN_AGENT,
        codex_model: str = DEFAULT_CODEX_MODEL,
    ):
        self.instruction = instruction or ""
        self.game_name = ""
        self.play = play
        self.count_game_overs = count_game_overs
        self.lock = threading.Lock()
        self.generation = 0
        self.decision_models = decision_models
        self.decision_model = decision_models[0]
        self.main_agent = main_agent
        self.main_agent_models = exhibit_models(codex_model)
        self.adjustments_enabled = False
        self.conditions_enabled = False
        self.execution_conditions_enabled = False
        self.trial: LiveTrial | None = None
        self.worker: threading.Thread | None = None
        # 次のゲームの (初期指示, ソフト名, 始め方)
        self.next_game: tuple[str, str, StartMode] | None = None
        self.ended: float | None = None
        self.closing = False

    def start(
        self,
        generation: int,
        instruction: str,
        game_name: str = "",
        start_mode: StartMode = StartMode.CONTINUE,
    ) -> bool:
        with self.lock:
            if self.closing or self.worker or generation != self.generation:
                return False
            self._start_locked(instruction, game_name, start_mode)
            return True

    def _start_locked(
        self,
        instruction: str,
        game_name: str,
        start_mode: StartMode,
        *,
        skip_controller_check: bool = False,
    ) -> None:
        # 人が書いた初期指示を最後に置く
        lines = [PLAYER_INSTRUCTION, START_MODE_INSTRUCTIONS[start_mode]]
        if instruction.strip():
            if game_name:
                lines.append(f"プレイするソフトは「{game_name}」です。")
            lines.append(instruction)
        elif game_name:
            lines.append(f"「{game_name}」をプレイしてください。")
        trial = LiveTrial(game_name, skip_controller_check=skip_controller_check)
        trial.set_decision_model(self.decision_model)
        trial.main_agent = self.main_agent
        trial.adjustments.set(self.adjustments_enabled)
        trial.set_conditions(self.conditions_enabled)
        trial.set_conditions(self.execution_conditions_enabled, execution=True)
        worker = threading.Thread(
            target=self._run,
            args=("\n\n".join(lines), trial),
            name="delegate-trial",
            daemon=False,
        )
        worker.start()
        self.instruction = instruction
        self.game_name = game_name
        self.trial = trial
        self.ended = None
        self.generation += 1
        self.worker = worker

    def switch(
        self,
        generation: int,
        instruction: str,
        game_name: str,
        start_mode: StartMode = StartMode.CONTINUE,
    ) -> bool:
        return self._request_game_close(
            generation, (instruction, game_name, start_mode)
        )

    def stop(self, generation: int) -> bool:
        return self._request_game_close(generation)

    def set_decision_model(self, generation: int, model: DecisionModelKind) -> bool:
        """API キーが無い判断モデルなら ValueError。"""
        if model not in self.decision_models:
            raise ValueError(f"no API key for the decision model: {model.value}")
        with self.lock:
            if self.closing or generation != self.generation:
                return False
            self.decision_model = model
            if self.trial:
                self.trial.set_decision_model(model)
            return True

    def set_main_agent(
        self, generation: int, agent: AgentKind, model: str, effort: str, fast: bool
    ) -> bool:
        """一覧に無いモデルか、ORCHESTRATOR_EFFORTS に無い effort なら ValueError。

        effort は、エージェントやモデルに依らず同じ一覧から選ぶ。label に effort が入るため、試行中に effort だけを
        変えても、主ループは今のターンの後にセッションを交代する (main_loop._should_rotate)。
        """
        if model not in self.main_agent_models[agent]:
            raise ValueError(f"unknown model for {agent.value}: {model!r}")
        if effort not in ORCHESTRATOR_EFFORTS:
            raise ValueError(f"unknown effort: {effort!r}")
        with self.lock:
            if self.closing or generation != self.generation:
                return False
            self.main_agent = replace(
                self.main_agent, agent=agent, model=model, effort=effort, fast=fast
            )
            if self.trial:
                self.trial.main_agent = self.main_agent
            return True

    def set_adjustments(self, generation: int, enabled: bool) -> bool:
        with self.lock:
            if self.closing or generation != self.generation:
                return False
            self.adjustments_enabled = enabled
            if self.trial:
                self.trial.adjustments.set(enabled)
            return True

    def set_conditions(
        self, generation: int, enabled: bool, *, execution: bool = False
    ) -> bool:
        with self.lock:
            if self.closing or generation != self.generation:
                return False
            if execution:
                self.execution_conditions_enabled = enabled
            else:
                self.conditions_enabled = enabled
            if self.trial:
                self.trial.set_conditions(enabled, execution=execution)
            return True

    def _request_game_close(
        self, generation: int, next_game: tuple[str, str, StartMode] | None = None
    ) -> bool:
        with self.lock:
            if (
                self.closing
                or generation != self.generation
                or not self.worker
                or not self.trial
                or self.trial.close_game_requested.is_set()
                or self.trial.stop_requested.is_set()
                or self.trial.snapshot().safety_alert is not None
            ):
                return False
            self.next_game = next_game
            self.trial.close_game_requested.set()
            return True

    def _run(self, instruction: str, trial: LiveTrial) -> None:
        code = 1
        try:
            code = self.play(instruction, trial)
            if code and not trial.snapshot().reason:
                trial.update(reason=f"終了コード {code}")
        except Exception as error:
            logger.exception("delegate trial failed")
            trial.update(reason=str(error) or type(error).__name__)
        finally:
            with self.lock:
                self.ended = time.monotonic()
                self.worker = None
                next_game = self.next_game
                self.next_game = None
                if (
                    trial.close_game_requested.is_set()
                    and code == 0
                    and not self.closing
                ):
                    if not trial.snapshot().software_closed:
                        trial.update(reason="対象ソフトの終了を確認できませんでした。")
                    elif next_game is None:
                        trial.update(reason="ソフトを終了しました。")
                    else:
                        try:
                            self._start_locked(*next_game, skip_controller_check=True)
                        except RuntimeError as error:
                            trial.update(reason=f"次の試行を開始できません: {error}")

    def review(self, generation: int, alert_id: int, resume: bool) -> bool:
        with self.lock:
            if (
                self.closing
                or generation != self.generation
                or not self.worker
                or not self.trial
            ):
                return False
            if not self.trial.answer_safety_review(alert_id, resume):
                return False
            if not resume:
                self.next_game = None
            return True

    def close(self) -> None:
        with self.lock:
            self.closing = True
            self.next_game = None
            worker = self.worker
            if worker and self.trial:
                self.trial.stop_requested.set()
        if worker:
            worker.join()

    def snapshot(self, generation: int) -> LiveSnapshot | None:
        with self.lock:
            return (
                self.trial.snapshot()
                if self.trial and generation == self.generation
                else None
            )

    def active_trial(self, generation: int) -> LiveTrial | None:
        with self.lock:
            if self.worker and not self.closing and generation == self.generation:
                return self.trial
            return None

    def state(
        self, history_generation: int | None = None, after: int = 0, main_after: int = 0
    ) -> dict[str, object]:
        with self.lock:
            trial = self.trial
            offset = after if history_generation == self.generation else 0
            state, count, history = (
                trial.snapshot_with_history(offset)
                if trial
                else (LiveSnapshot(), 0, [])
            )
            phase = "idle"
            owner = None
            if trial:
                if self.ended is not None:
                    phase = "finished"
                elif (
                    state.safety_alert is not None and not trial.stop_requested.is_set()
                ):
                    phase = "review"
                elif self.next_game is not None:
                    phase = "switching"
                elif (
                    trial.close_game_requested.is_set() or trial.stop_requested.is_set()
                ):
                    phase = "stopping"
                else:
                    phase = "running"
                if (
                    self.worker
                    and not state.controls_paused
                    and not trial.stop_requested.is_set()
                    and (state.delegated or state.turn)
                ):
                    owner = "jev" if state.delegated else "main"
            decision = state.decision
            alert = state.safety_alert if phase == "review" else None
            now = time.monotonic()
            jev_urls = {
                t: f"/trials/{self.generation}/jev-frames/{t:.3f}.jpg"
                for t, _ in state.images
            }
            main_times = {t for t, _ in state.main_images}
            seen_by_main = main_times.union(t for t, _ in state.recent_main_frames)
            main_count, main_history = (
                trial.main_history(
                    main_after if history_generation == self.generation else 0
                )
                if trial
                else (0, [])
            )
            note = state.exhibit_note
            running_agent = state.main_agent or self.main_agent
            return {
                "generation": self.generation,
                "decision_model": self.decision_model,
                "decision_model_label": DECISION_MODEL_LABELS[self.decision_model],
                "available_decision_models": self.decision_models,
                "main_agent": {
                    "agent": self.main_agent.agent,
                    "model": self.main_agent.model,
                    "effort": self.main_agent.effort,
                    "fast": self.main_agent.fast,
                },
                "main_agent_models": self.main_agent_models,
                "main_agent_efforts": ORCHESTRATOR_EFFORTS,
                # 見出しには、表示中の判断をしたセッションの設定を出す
                "main_agent_label": running_agent.label,
                "main_agent_pending": running_agent.label != self.main_agent.label,
                "adjustments_enabled": self.adjustments_enabled,
                "conditions_enabled": self.conditions_enabled,
                "execution_conditions_enabled": self.execution_conditions_enabled,
                "session_number": state.session_number,
                "phase": phase,
                "capture_attempt": state.capture_attempt,
                "safety_alert": {
                    "id": state.safety_alert_id,
                    "frame_t": alert.frame_t,
                    "probabilities": alert.probabilities,
                    "image": f"/trials/{self.generation}/alerts/{state.safety_alert_id}.jpg",
                }
                if alert
                else None,
                "usb_1p_confirmed": state.usb_1p_confirmed,
                "controller_check_pending": state.controller_check_pending,
                "instruction": self.instruction,
                "game_name": self.game_name,
                "next_game_name": self.next_game[1] if self.next_game else None,
                "elapsed": int((self.ended or now) - trial.started) if trial else 0,
                "game_overs": state.game_overs if self.count_game_overs else None,
                "frame_number": state.frame_number,
                "reason": state.reason,
                "owner": owner,
                "main_thinking": bool(self.worker and state.main_thinking),
                "jev_thinking": bool(self.worker and state.jev_thinking),
                "main_thinking_seconds": now - state.main_thinking_since
                if self.worker and state.main_thinking_since is not None
                else None,
                "jev_thinking_seconds": now - state.jev_thinking_since
                if self.worker and state.jev_thinking_since is not None
                else None,
                "main_last_thinking_seconds": state.main_last_thinking_seconds,
                "jev_last_thinking_seconds": state.jev_last_thinking_seconds,
                "message": state.message,
                "genre": state.genre,
                "exhibit_note": {
                    "name": note.name,
                    "modified": note.modified,
                    "lines": note.lines,
                }
                if note
                else None,
                "milestones": state.milestones,
                "main_count": main_count,
                "main_history": main_history,
                "instructions": state.instructions,
                "condition_usage": state.condition_usage,
                "condition_report": {
                    key: report.get(key)
                    for key in (
                        "scores",
                        "values",
                        "options",
                        "executable_options",
                        "error",
                    )
                }
                if (report := state.condition_report) is not None
                else None,
                "changes": state.changes,
                "change_history": state.change_history,
                "macros": {
                    name: [action_to_json(a) for a in actions]
                    for name, actions in state.macros.items()
                },
                "macro_changes": state.macro_changes,
                "macro_descriptions": state.macro_descriptions,
                "adjustable_macros": state.adjustable_macros,
                "timeline": [
                    {
                        "time": t,
                        "url": f"/trials/{self.generation}/frames/{t:.3f}.jpg",
                        "main": t in main_times,
                        "seen_by_main": t in seen_by_main,
                        "jev": t in jev_urls,
                    }
                    for t in sorted(state.timeline_frames())
                ],
                "request_t": state.request_t,
                "decision_count": count,
                "decision_limit": DECISION_HISTORY_SIZE,
                "decision_history": history,
                "images": [{"time": t, "url": url} for t, url in jev_urls.items()],
                "decision": {
                    "action": decision.error or decision.chosen,
                    "handling": decision.handling,
                    "sent": decision.t_sent,
                    "received": decision.t_received,
                }
                if decision
                else None,
            }


class LiveServer(ThreadingHTTPServer):
    allow_reuse_port = False
    daemon_threads = False

    def __init__(self, monitor: LiveMonitor, agent_label: str):
        self.monitor = monitor
        template = (ASSETS / "index.html").read_text(encoding="utf-8")
        self.index_html = template.replace(
            "{{agent_label}}", escape(agent_label)
        ).encode("utf-8")
        # 実行中にファイルが更新されても、再読み込みしたタブに同じ版の画面一式を返す。
        self.assets = {
            path: ((ASSETS / name).read_bytes(), mime)
            for path, (name, mime) in STATIC.items()
        }
        self.preview_lock = threading.Lock()
        self.connections_lock = threading.Lock()
        self.preview_connections: set[str] = set()
        self.preview_tag = ""
        self.preview_jpeg = b""
        self.video: LiveVideo | None = None
        super().__init__(("127.0.0.1", PREFERRED_PORT), LiveHandler)
        self.authority = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.authority}"
        self.video = LiveVideo(monitor.active_trial)

    def server_close(self) -> None:
        super().server_close()
        if self.video:
            self.video.close()

    def server_bind(self) -> None:
        try:
            super().server_bind()
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            self.server_address = ("127.0.0.1", 0)
            super().server_bind()

    def preview(self, generation: int, previous: str | None) -> tuple[int, bytes, str]:
        # 遅い閲覧者の送信と JPEG 変換を分離し、どのタブもその時点の最新の1枚を取る。
        with self.preview_lock:
            state = self.monitor.snapshot(generation)
            if state is None or state.frame is None:
                return 204, b"", ""
            tag = f'"{generation}-{state.frame_number}"'
            if tag == previous:
                return 304, b"", tag
            if tag != self.preview_tag:
                bgr = shrink_to_width(nv12_to_bgr(state.frame), 960)
                self.preview_jpeg = encode_jpeg(bgr, quality=78).jpeg
                self.preview_tag = tag
            return 200, self.preview_jpeg, tag


class LiveHandler(BaseHTTPRequestHandler):
    server: LiveServer
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    timeout = 5

    def log_request(self, *args):
        pass  # 毎フレームのアクセスで試行ログを埋めない。

    def handle_one_request(self):
        # 要求の先頭バイトを待つ間だけは、ブラウザーの未使用接続を静かに閉じる。
        # peek はバイトを消費しない。要求が始まった後のタイムアウトは標準処理で記録する。
        if self.server.monitor.closing:
            self.close_connection = True
            return
        try:
            self.rfile.peek(1)
        except TimeoutError:
            self.close_connection = True
            return
        super().handle_one_request()

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass  # タブが閉じた場合、その接続だけを終える。

    def begin_reply(self, code, mime, length=None, tag=""):
        self.send_response(code)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Content-Type", mime)
        if length is not None and code not in (204, 304):
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
        )
        if tag:
            self.send_header("ETag", tag)
        self.end_headers()

    def reply(self, code, body=b"", mime="text/plain", tag=""):
        self.begin_reply(code, mime, len(body), tag)
        if body:
            self.wfile.write(body)

    def stream_preview(self, generation: int) -> None:
        monitor = self.server.monitor
        trial = monitor.active_trial(generation)
        if trial is None:
            self.reply(404)
            return
        self.close_connection = True
        self.begin_reply(200, "multipart/x-mixed-replace; boundary=preview")
        self.wfile.write(b"--preview")
        while monitor.active_trial(generation) is trial:
            frame_number = trial.snapshot().frame_number
            code, jpeg, _ = self.server.preview(generation, None)
            if code == 204:
                break
            header = (
                f"\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\n\r\n"
            )
            self.wfile.write(header.encode() + jpeg + b"\r\n--preview")
            trial.wait_for_preview(frame_number)
        self.wfile.write(b"--\r\n")

    def serve_notes(self, generation: int, name: str | None) -> None:
        state = self.server.monitor.snapshot(generation)
        if state is None:
            self.reply(404)
            return
        directory = state.notes_dir
        entries = list_exhibit_notes(directory) if directory else []
        if name is None:
            notes = [
                {"name": filename, "modified": modified / 1e9}
                for modified, filename, _, _ in entries
            ]
            self.reply(200, json.dumps(notes).encode(), "application/json")
            return
        if directory and any(filename == name for _, filename, _, _ in entries):
            content = read_note_bytes(directory, name)
            if content is not None:
                self.reply(200, content, "text/plain; charset=utf-8")
                return
        self.reply(404)

    def do_GET(self):
        if self.headers.get("Host") != self.server.authority:
            self.reply(403)
        elif self.path == "/":
            self.reply(200, self.server.index_html, "text/html; charset=utf-8")
        elif self.path in self.server.assets:
            body, mime = self.server.assets[self.path]
            self.reply(200, body, mime)
        elif match := re.fullmatch(
            r"/trials/([0-9]{1,18})/notes(?:\?name=([^&]*))?", self.path
        ):
            name = unquote_plus(match[2]) if match[2] is not None else None
            self.serve_notes(int(match[1]), name)
        elif match := re.fullmatch(
            r"/api/state(?:\?generation=([0-9]{1,18})&after=([0-9]{1,18})(?:&main_after=([0-9]{1,18}))?)?",
            self.path,
        ):
            generation, after, main_after = match.groups()
            state = self.server.monitor.state(
                int(generation) if generation else None,
                int(after or 0),
                int(main_after or 0),
            )
            connection = self.headers.get("X-Preview-Connection")
            if connection:
                with self.server.connections_lock:
                    state["preview_connected"] = (
                        connection in self.server.preview_connections
                    )
            self.reply(
                200,
                json.dumps(state).encode(),
                "application/json",
            )
        elif match := re.fullmatch(
            r"/trials/([0-9]{1,18})/alerts/([0-9]{1,18})\.jpg", self.path
        ):
            state = self.server.monitor.snapshot(int(match[1]))
            if state and state.safety_alert and state.safety_alert_id == int(match[2]):
                self.reply(200, state.safety_alert.jpeg, "image/jpeg")
            else:
                self.reply(404)
        elif match := re.fullmatch(
            r"/trials/([0-9]{1,18})/preview\.mjpg(?:\?connection=([a-f0-9-]{36}))?",
            self.path,
        ):
            connection = match[2]
            if connection:
                with self.server.connections_lock:
                    self.server.preview_connections.add(connection)
            try:
                self.stream_preview(int(match[1]))
            finally:
                if connection:
                    with self.server.connections_lock:
                        self.server.preview_connections.discard(connection)
        elif match := re.fullmatch(r"/trials/([0-9]{1,18})/preview\.jpg", self.path):
            code, jpeg, tag = self.server.preview(
                int(match[1]), self.headers.get("If-None-Match")
            )
            self.reply(code, jpeg, "image/jpeg", tag)
        elif match := re.fullmatch(
            r"/trials/([0-9]{1,18})/(frames|jev-frames)/(-?[0-9]{1,18}\.\d{3})\.jpg",
            self.path,
        ):
            state = self.server.monitor.snapshot(int(match[1]))
            if state is None:
                self.reply(404)
                return
            if match[2] == "jev-frames":
                frames = dict((*state.recent_jev_images, *state.images))
            else:
                frames = state.timeline_frames()
            jpeg = frames.get(float(match[3]))
            if jpeg is None:
                self.reply(404)
            else:
                self.reply(200, jpeg, "image/jpeg")
        else:
            self.reply(404)

    def do_POST(self):
        self.close_connection = True
        if (
            self.headers.get("Host") != self.server.authority
            or self.headers.get("Origin") != self.server.origin
        ):
            self.reply(403)
            return
        if self.path not in (
            "/api/start",
            "/api/switch",
            "/api/stop",
            "/api/review",
            "/api/decision-model",
            "/api/main-agent",
            "/api/adjustments",
            "/api/conditions",
            "/api/execution-conditions",
            "/api/video",
        ):
            self.reply(404)
            return
        if self.headers.get_content_type() != "application/json":
            self.reply(415)
            return
        try:
            size = int(self.headers.get("Content-Length", ""))
            if not 0 < size <= 1024 * 1024:
                self.reply(413)
                return
            data = json.loads(self.rfile.read(size).decode("utf-8"))
            if not isinstance(data, dict) or type(data.get("generation")) is not int:
                raise ValueError
            generation = data["generation"]
            if self.path == "/api/video":
                sdp = data.get("sdp")
                if not isinstance(sdp, str) or not sdp or len(sdp) > 65536:
                    raise ValueError
                try:
                    answer = self.server.video.answer(generation, sdp)
                except TimeoutError:
                    self.reply(503)
                    return
                except Exception:
                    logger.warning("WebRTC offer could not be accepted", exc_info=True)
                    self.reply(400)
                    return
                if answer is None:
                    self.reply(409)
                else:
                    self.reply(
                        200,
                        json.dumps({"type": "answer", "sdp": answer}).encode(),
                        "application/json",
                    )
                return
            if self.path in ("/api/start", "/api/switch"):
                instruction = data.get("instruction")
                game_name = data.get("game_name", "")
                if (
                    not isinstance(instruction, str)
                    or not isinstance(game_name, str)
                    or len(game_name) > 160
                ):
                    raise ValueError
                instruction.encode("utf-8")
                game_name.encode("utf-8")
                game_name = game_name.strip()
                start_mode = StartMode(data.get("start_mode", StartMode.CONTINUE))
                if self.path == "/api/switch":
                    if not game_name:
                        raise ValueError
                    ok = self.server.monitor.switch(
                        generation, instruction, game_name, start_mode
                    )
                else:
                    ok = self.server.monitor.start(
                        generation, instruction, game_name, start_mode
                    )
            elif self.path == "/api/decision-model":
                model = DecisionModelKind(data.get("model"))
                ok = self.server.monitor.set_decision_model(generation, model)
            elif self.path == "/api/main-agent":
                model, fast = data.get("model"), data.get("fast")
                if type(fast) is not bool:
                    raise ValueError
                ok = self.server.monitor.set_main_agent(
                    generation,
                    AgentKind(data.get("agent")),
                    model,
                    data.get("effort"),
                    fast,
                )
            elif self.path in (
                "/api/adjustments",
                "/api/conditions",
                "/api/execution-conditions",
            ):
                enabled = data.get("enabled")
                if type(enabled) is not bool:
                    raise ValueError
                if self.path == "/api/adjustments":
                    ok = self.server.monitor.set_adjustments(generation, enabled)
                else:
                    ok = self.server.monitor.set_conditions(
                        generation,
                        enabled,
                        execution=self.path == "/api/execution-conditions",
                    )
            elif self.path == "/api/review":
                alert_id = data.get("alert_id")
                decision = data.get("decision")
                if type(alert_id) is not int or decision not in ("continue", "stop"):
                    raise ValueError
                ok = self.server.monitor.review(
                    generation, alert_id, decision == "continue"
                )
            else:
                ok = self.server.monitor.stop(generation)
        except (ValueError, RecursionError):
            self.reply(400)
            return
        self.reply(204 if ok else 409)


def open_live_monitor(
    instruction: str | None,
    play: Play,
    count_game_overs: bool,
    *,
    main_agent: MainAgentChoice = DEFAULT_MAIN_AGENT,
    codex_model: str = DEFAULT_CODEX_MODEL,
    decision_models: tuple[DecisionModelKind, ...] = (DecisionModelKind.JEV,),
    adjustments_enabled: bool = False,
    conditions_enabled: bool = False,
    execution_conditions_enabled: bool = False,
) -> int:
    monitor = LiveMonitor(
        instruction,
        play,
        count_game_overs,
        decision_models=decision_models,
        main_agent=main_agent,
        codex_model=codex_model,
    )
    monitor.adjustments_enabled = adjustments_enabled
    monitor.conditions_enabled = conditions_enabled
    monitor.execution_conditions_enabled = execution_conditions_enabled
    try:
        server = LiveServer(monitor, main_agent.label)
    except OSError as error:
        logger.error("ローカルWebモニターを起動できません: %s", error)
        return 1
    with server:
        url = server.origin + "/"
        print(f"委任型ライブモニター: {url} （終了は Ctrl+C）", flush=True)
        try:
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            monitor.close()
    return 0
