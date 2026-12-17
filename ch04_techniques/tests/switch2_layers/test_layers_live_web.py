import asyncio
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from http.client import HTTPConnection, RemoteDisconnected
from shutil import copytree
from types import SimpleNamespace

import cv2
import httpx
import numpy as np
import pytest
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

from switch2_layers.orchestrator import live_trial, live_web
from switch2_layers.orchestrator.decision_model_switch import DecisionModelKind
from switch2_layers.orchestrator.decision_types import (
    DelegateChoice,
    DelegateStart,
    PressAction,
    WaitAction,
)
from switch2_layers.orchestrator.delegate_adjustment import read_adjustment
from switch2_layers.orchestrator.delegate_conditions import Condition
from switch2_layers.orchestrator.delegate_record import DelegateRecord
from switch2_layers.orchestrator.live_web import LiveMonitor, LiveServer
from switch2_layers.orchestrator.main_agent_choice import AgentKind, MainAgentChoice
from switch2_layers.orchestrator.start_mode import START_MODE_INSTRUCTIONS, StartMode
from switch2_layers.safety.safety_types import SafetyDetection


@contextmanager
def serve(monitor, agent_label="Codex · test-model · effort low"):
    with LiveServer(monitor, agent_label) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}
        )
        thread.start()
        try:
            with httpx.Client(
                base_url=server.origin,
                headers={"Origin": server.origin},
                trust_env=False,
            ) as client:
                yield client
        finally:
            server.shutdown()
            monitor.close()
            thread.join()


def test_note_browser_lists_current_trial_and_returns_complete_text(tmp_path):
    directory = tmp_path / "notes"
    directory.mkdir()
    ready = threading.Event()

    def play(_, trial):
        trial.update(notes_dir=directory)
        ready.set()
        trial.stop_requested.wait(10)
        return 0

    monitor = LiveMonitor(None, play, False)
    with serve(monitor) as client:
        assert monitor.start(0, "", "展示")
        assert ready.wait(2)
        url = "/trials/1/notes"
        assert client.get(url).json() == []

        name = "攻略/操作 + セーブ&再開.md"
        path = directory / name
        path.parent.mkdir()
        content = "# 操作\n" + "- 選択してセーブ\n" * 10000 + "<b>末尾</b>\n"
        path.write_text(content, encoding="utf-8")
        (directory / "handoff.txt").touch()
        os.utime(path, (100, 100))
        (tmp_path / "outside.md").write_text("private", encoding="utf-8")
        (directory / "secret.md").symlink_to(tmp_path / "outside.md")
        (directory / "binary.jpg").touch()
        entries = client.get(url).json()
        assert [entry["name"] for entry in entries] == ["handoff.txt", name]
        assert entries[1]["modified"] == 100
        assert client.get(url, params={"name": name}).text == content
        empty = client.get(url, params={"name": "handoff.txt"})
        assert empty.status_code == 200 and empty.content == b""
        for hidden in ["../outside.md", "secret.md", "binary.jpg", "missing.md"]:
            assert client.get(url, params={"name": hidden}).status_code == 404
        assert client.get("/trials/0/notes", params={"name": name}).status_code == 404
        path.unlink()
        assert client.get(url, params={"name": name}).status_code == 404


def test_idle_web_connections_close_quietly_but_request_timeouts_are_logged(
    monkeypatch, capsys
):
    monkeypatch.setattr(live_web.LiveHandler, "timeout", 0.2)

    def play(_, trial):
        trial.stop_requested.wait(5)
        return 0

    monitor = LiveMonitor(None, play, False)
    with serve(monitor) as client:
        assert monitor.start(0, "", "展示")
        conn = HTTPConnection(client.base_url.host, client.base_url.port, timeout=3)
        try:
            conn.connect()
            assert conn.sock.recv(1) == b""  # 先に開かれた、まだ要求のない接続
            conn.close()
            conn.request("GET", "/api/state")
            response = conn.getresponse()
            assert response.status == 200
            response.read()
            assert conn.sock.recv(1) == b""  # 応答後の keep-alive
            assert "timed out" not in capsys.readouterr().err
            assert client.get("/api/state").json()["phase"] == "running"

            def timeout_during_preview(*args):
                raise TimeoutError("preview timeout")

            monkeypatch.setattr(LiveServer, "preview", timeout_during_preview)
            conn.close()
            conn.request("GET", "/trials/1/preview.jpg")
            with pytest.raises(RemoteDisconnected):
                conn.getresponse()
            assert "preview timeout" in capsys.readouterr().err
        finally:
            conn.close()


def test_web_tabs_share_one_trial_and_close_waits_for_cleanup():
    started = threading.Event()
    cleaned = threading.Event()
    finish_game_close = threading.Event()
    workers = []

    def play(instruction, trial):
        workers.append((threading.current_thread(), instruction))
        started.set()
        if len(workers) == 1:
            assert trial.close_game_requested.wait(5)
            assert finish_game_close.wait(5)
            assert not trial.stop_requested.is_set()
            assert trial.confirm_software_closed(trial.snapshot().input_revision)
        else:
            assert trial.stop_requested.wait(5)
        trial.update(reason="interrupted")
        cleaned.set()
        return 0

    monitor = LiveMonitor("初期指示", play, True)
    with serve(monitor, "Codex · model<test> · effort high") as client:
        home = client.get("/")
        assert home.status_code == 200
        assert "委任型ライブモニター" in home.text
        assert (
            '<h2 id="main-agent">Codex · model&lt;test&gt; · effort high</h2>'
            in home.text
        )
        for path in ("/monitor.js", "/monitor.css"):
            assert client.get(path).is_success
        assert client.get("/api/state").json()["instruction"] == "初期指示"
        body = {
            "generation": 0,
            "instruction": "最初の試行",
            "game_name": " 展示ゲーム ",
        }
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(
                pool.map(lambda _: client.post("/api/start", json=body), range(2))
            )
        assert sorted(reply.status_code for reply in replies) == [204, 409]
        assert started.wait(2)
        with httpx.Client(base_url=client.base_url, trust_env=False) as tab:
            state = tab.get("/api/state").json()
            assert state["phase"] == "running"
            assert state["instruction"] == "最初の試行"
            assert state["controller_check_pending"]
            assert state["game_name"] == "展示ゲーム"
        assert client.get("/api/state").json()["phase"] == "running"
        assert client.post("/api/stop", json={"generation": 1}).status_code == 204
        state = client.get("/api/state").json()
        assert state["phase"] == "stopping" and state["next_game_name"] is None
        for action in ("start", "switch", "stop"):
            response = client.post(f"/api/{action}", json={**body, "generation": 1})
            assert response.status_code == 409
        finish_game_close.set()
        workers[0][0].join(2)
        state = client.get("/api/state").json()
        assert (
            state["phase"] == "finished" and state["reason"] == "ソフトを終了しました。"
        )
        assert state["generation"] == 1
        assert cleaned.is_set()
        started.clear()
        cleaned.clear()
        assert (
            client.post(
                "/api/start", json={"generation": 1, "instruction": " "}
            ).status_code
            == 204
        )
        assert started.wait(2)
        assert client.get("/api/state").json()["game_name"] == ""
        assert client.get("/api/state").json()["controller_check_pending"]
        assert client.post("/api/stop", json={"generation": 1}).status_code == 409
    assert cleaned.is_set()
    first, second = (instruction for _, instruction in workers)
    assert first.endswith("最初の試行") and "展示ゲーム" in first
    assert live_web.PLAYER_INSTRUCTION in first
    assert second == "\n\n".join(
        [live_web.PLAYER_INSTRUCTION, START_MODE_INSTRUCTIONS[StartMode.CONTINUE]]
    )
    assert not monitor.start(2, "終了後")


def test_reload_rejoins_running_trial_with_matching_page_assets(monkeypatch, tmp_path):
    assets = copytree(live_web.ASSETS, tmp_path / "assets")
    monkeypatch.setattr(live_web, "ASSETS", assets)
    ready = threading.Event()

    def play(_, trial):
        trial.update(session_number=3, delegated=True)
        trial.preview(np.full((12, 16), 128, dtype=np.uint8))
        trial.record_decision(
            DelegateRecord(1, 2, (), None, "jump", "started", None, None)
        )
        ready.set()
        assert trial.stop_requested.wait(5)
        return 0

    monitor = LiveMonitor(None, play, False)
    with serve(monitor) as client:
        pages = {
            url: client.get(url).content for url in ("/", "/monitor.js", "/monitor.css")
        }
        assert client.post(
            "/api/start", json={"generation": 0, "instruction": "", "game_name": "展示"}
        ).is_success
        assert ready.wait(2)
        worker = monitor.worker
        origin = client.base_url
        client.close()
        for filename in ("index.html", "monitor.js", "monitor.css"):
            (assets / filename).write_text("new version", encoding="utf-8")

        with httpx.Client(base_url=origin, trust_env=False) as reloaded:
            assert {url: reloaded.get(url).content for url in pages} == pages
            state = reloaded.get("/api/state").json()
            assert state["generation"] == 1 and state["phase"] == "running"
            assert state["session_number"] == 3 and state["owner"] == "jev"
            assert [row["action"] for row in state["decision_history"]] == ["jump"]
            preview = reloaded.get("/trials/1/preview.jpg")
            assert preview.status_code == 200 and preview.headers["ETag"] == '"1-1"'
            assert monitor.worker is worker and worker.is_alive()


@pytest.mark.parametrize("next_instruction", ["次の指示", "　\n "])
def test_switch_finishes_cleanup_before_playing_next_game(next_instruction):
    cleanup_started = threading.Event()
    finish_cleanup = threading.Event()
    next_started = threading.Event()
    calls = []

    def play(instruction, trial):
        calls.append(instruction)
        if len(calls) == 1:
            assert trial.snapshot().controller_check_pending
            trial.update(usb_1p_confirmed=True, session_number=12)
            assert trial.close_game_requested.wait(3)
            assert not trial.stop_requested.is_set()
            cleanup_started.set()
            assert finish_cleanup.wait(3)
            trial.update(software_closed=True)
            trial.stop_requested.set()
        else:
            assert not trial.snapshot().controller_check_pending
            next_started.set()
            assert trial.stop_requested.wait(3)
        return 0

    monitor = LiveMonitor(None, play, True)
    with serve(monitor) as client:
        body = {"generation": 0, "game_name": "ソフトA", "instruction": ""}
        assert client.post("/api/start", json=body).status_code == 204
        new = {"generation": 1, "game_name": "ソフトB", "instruction": next_instruction}
        assert (
            client.post("/api/switch", json={**new, "game_name": " "}).status_code
            == 400
        )
        assert client.post("/api/switch", json=new).status_code == 204
        assert cleanup_started.wait(2)
        state = client.get("/api/state").json()
        assert state["session_number"] == 12
        assert (state["phase"], state["game_name"], state["next_game_name"]) == (
            "switching",
            "ソフトA",
            "ソフトB",
        )
        for action in ("start", "switch", "stop"):
            assert client.post(f"/api/{action}", json=new).status_code == 409
        assert not next_started.is_set()
        finish_cleanup.set()
        assert next_started.wait(2)
        state = client.get("/api/state").json()
        assert (state["generation"], state["phase"], state["game_name"]) == (
            2,
            "running",
            "ソフトB",
        )
        assert (
            state["instruction"] == next_instruction and state["next_game_name"] is None
        )
        assert not state["usb_1p_confirmed"]
        assert not state["controller_check_pending"]
        assert state["session_number"] is None
        assert client.post("/api/switch", json=new).status_code == 409
    assert len(calls) == 2
    assert all(live_web.PLAYER_INSTRUCTION in instruction for instruction in calls)
    assert "ソフトA" not in calls[1] and "ソフトB" in calls[1]
    assert calls[0].endswith("「ソフトA」をプレイしてください。")
    if next_instruction.strip():
        assert calls[1].endswith(next_instruction)
        assert "「ソフトB」をプレイしてください。" not in calls[1]
    else:
        assert calls[1].endswith("「ソフトB」をプレイしてください。")


def test_failed_cleanup_does_not_start_next_game():
    def play(_, trial):
        assert trial.close_game_requested.wait(3)
        raise RuntimeError("cleanup failed")

    monitor = LiveMonitor(None, play, False)
    assert monitor.start(0, "", "A")
    worker = monitor.worker
    assert monitor.switch(1, "", "B")
    worker.join(2)
    state = monitor.state()
    assert (state["phase"], state["generation"], state["reason"]) == (
        "finished",
        1,
        "cleanup failed",
    )
    assert state["next_game_name"] is None


def test_web_safety_choices_apply_only_to_the_displayed_alert():
    alerts = [threading.Event(), threading.Event()]
    answers = []
    detection = SafetyDetection(
        "unsafe screen: purchase", 31.43, {"purchase": 0.75}, b"detected-frame"
    )

    def play(_, trial):
        for ready in alerts:
            trial.begin_safety_review(detection)
            ready.set()
            answers.append(trial.wait_for_safety_answer(trial.stop_requested))
            if answers[-1] is not True:
                break
            trial.update(safety_alert=None)
        trial.update(reason=detection.reason)
        return 1

    monitor = LiveMonitor(None, play, False)
    with serve(monitor) as client:
        assert client.post(
            "/api/start", json={"generation": 0, "instruction": ""}
        ).is_success
        worker = monitor.worker
        assert alerts[0].wait(2)
        state = client.get("/api/state").json()
        assert state["phase"] == "review" and state["owner"] is None
        alert = state["safety_alert"]
        assert alert["probabilities"] == detection.probabilities
        assert client.get(alert["image"]).content == detection.jpeg
        body = {"generation": 1, "alert_id": alert["id"], "decision": "continue"}
        assert (
            client.post("/api/review", json={**body, "generation": 0}).status_code
            == 409
        )
        assert client.post("/api/review", json=body).is_success
        assert alerts[1].wait(2)
        assert client.get(alert["image"]).status_code == 404
        assert client.post("/api/review", json=body).status_code == 409
        second = client.get("/api/state").json()["safety_alert"]
        assert client.post(
            "/api/review", json={**body, "alert_id": second["id"], "decision": "stop"}
        ).is_success
        worker.join(2)
        assert monitor.state()["phase"] == "finished" and answers == [True, False]


def test_operator_can_end_trial_during_reconnection():
    ready = threading.Event()

    def play(_, trial):
        trial.update(turn="1", delegated=True)
        trial.begin_capture_attempt(2, 15.0)
        ready.set()
        assert trial.close_game_requested.wait(3)
        revision = trial.snapshot().input_revision
        assert not trial.confirm_software_closed(revision)
        trial.update(capture_attempt=0)
        assert trial.confirm_software_closed(revision)
        return 0

    monitor = LiveMonitor(None, play, False)
    with serve(monitor) as client:
        assert client.post(
            "/api/start", json={"generation": 0, "instruction": ""}
        ).is_success
        assert ready.wait(2)
        state = client.get("/api/state").json()
        assert state["phase"] == "running" and state["capture_attempt"] == 2
        assert state["owner"] is None
        worker = monitor.worker
        assert client.post("/api/stop", json={"generation": 1}).is_success
        worker.join(2)
        assert monitor.state()["reason"] == "ソフトを終了しました。"


@pytest.mark.parametrize("switch", [True, False])
def test_successful_worker_exit_requires_confirmed_close(switch):
    def play(_, trial):
        assert trial.close_game_requested.wait(3)
        return 0

    monitor = LiveMonitor(None, play, False)
    assert monitor.start(0, "", "A")
    worker = monitor.worker
    accepted = monitor.switch(1, "", "B") if switch else monitor.stop(1)
    assert accepted
    worker.join(2)
    state = monitor.state()
    assert (state["generation"], state["phase"]) == (1, "finished")
    assert "終了を確認できません" in state["reason"]


def test_thinking_times_and_preview_follow_the_active_trial(monkeypatch):
    ready = threading.Event()
    trials = []
    now = 100.0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(live_trial, "time", clock)
    monkeypatch.setattr(live_web, "time", clock)

    def play(_, trial):
        trials.append(trial)
        trial.update(
            turn="1",
            main_thinking=True,
            delegated=True,
            jev_thinking=True,
            request_t=1.0,
            images=((0.7, b"actual Jev input"),),
        )
        trial.preview(np.full((12, 16), 128, dtype=np.uint8))
        ready.set()
        assert trial.stop_requested.wait(5)
        return 0

    with serve(LiveMonitor(None, play, False)) as client:
        assert client.post(
            "/api/start", json={"generation": 0, "instruction": ""}
        ).is_success
        assert ready.wait(2)
        now += 3.5
        state = client.get("/api/state").json()
        assert state["game_overs"] is None
        assert (
            state["owner"] == "jev" and state["main_thinking"] and state["jev_thinking"]
        )
        assert state["main_thinking_seconds"] == state["jev_thinking_seconds"] == 3.5
        assert state["main_last_thinking_seconds"] is None
        assert state["jev_last_thinking_seconds"] is None
        trials[0].update(delegated=False, jev_thinking=False)
        state = client.get("/api/state").json()
        assert state["owner"] == "main" and state["jev_thinking_seconds"] is None
        assert state["jev_last_thinking_seconds"] == 3.5
        now += 1
        trials[0].update(jev_thinking=True)
        state = client.get("/api/state").json()
        assert (
            state["main_thinking_seconds"] == 4.5 and state["jev_thinking_seconds"] == 0
        )
        # ポーリングの間に次の思考が始まっても、直前の所要時間は試行側に残る。
        now += 0.25
        trials[0].update(jev_thinking=False, main_thinking=False)
        trials[0].update(jev_thinking=True, main_thinking=True)
        state = client.get("/api/state").json()
        assert state["main_last_thinking_seconds"] == 4.75
        assert state["jev_last_thinking_seconds"] == 0.25
        assert state["main_thinking_seconds"] == state["jev_thinking_seconds"] == 0
        image = state["images"][0]
        assert image["time"] == 0.7
        assert client.get(image["url"]).content == b"actual Jev input"

        url = "/trials/1/preview.jpg"
        response = client.get(url)
        assert response.headers["Content-Type"] == "image/jpeg"
        assert cv2.imdecode(
            np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR
        ).shape == (8, 16, 3)
        headers = {"If-None-Match": response.headers["ETag"]}
        assert client.get(url, headers=headers).status_code == 304
        # 表示側が遅れていても、キャプチャーの途中のフレームは待ち行列に残らない。
        for value in (50, 90, 200):
            trials[0].preview(np.full((12, 16), value, dtype=np.uint8))
        response = client.get(url, headers=headers)
        assert response.status_code == 200 and response.headers["ETag"] == '"1-4"'
        assert client.get("/trials/2/preview.jpg").status_code == 204


def test_preview_stream_sends_new_capture_frames_on_one_connection():
    def play(_, trial):
        assert trial.close_game_requested.wait(10)
        assert trial.confirm_software_closed(trial.snapshot().input_revision)
        return 0

    def read_frame(stream):
        assert stream.readline() == b"Content-Type: image/jpeg\r\n"
        length = int(stream.readline().removeprefix(b"Content-Length: "))
        assert stream.readline() == b"\r\n"
        jpeg = stream.read(length)
        assert stream.read(len(b"\r\n--preview")) == b"\r\n--preview"
        return cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_GRAYSCALE)

    monitor = LiveMonitor(None, play, False)
    with serve(monitor) as client:
        assert monitor.start(0, "", "展示")
        trial = monitor.trial
        trial.preview(np.full((12, 16), 50, dtype=np.uint8))
        conn = HTTPConnection(client.base_url.host, client.base_url.port, timeout=3)
        try:
            connection = "84aaa6b2-826a-42c9-8e94-33468cf9d6cf"
            headers = {"X-Preview-Connection": connection}
            conn.request("GET", "/trials/1/preview.mjpg?connection=" + connection)
            stream = conn.getresponse()
            assert stream.headers["Content-Type"] == (
                "multipart/x-mixed-replace; boundary=preview"
            )
            assert stream.readline() == b"--preview\r\n"
            first = read_frame(stream)
            trial.preview(np.full((12, 16), 200, dtype=np.uint8))
            assert stream.readline() == b"\r\n"
            second = read_frame(stream)
            assert first.shape == second.shape == (8, 16)
            assert second.mean() > first.mean()
            state = client.get("/api/state", headers=headers).json()
            assert state["frame_number"] == 2 and state["preview_connected"]
            assert client.get("/trials/2/preview.mjpg").status_code == 404
            assert monitor.stop(1)
            assert stream.read() == b"--\r\n"
            assert not client.get("/api/state", headers=headers).json()[
                "preview_connected"
            ]
        finally:
            conn.close()


def test_webrtc_offer_streams_the_active_trial_and_rejects_stale_generation():
    def play(_, trial):
        frame = np.full((96, 96), 128, np.uint8)
        while not trial.stop_requested.wait(1 / 30):
            trial.preview(frame)
        return 0

    async def receive_video(client):
        peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        try:
            receiver = peer.addTransceiver("video", direction="recvonly").receiver
            await peer.setLocalDescription(await peer.createOffer())
            offer = {"generation": 0, "sdp": peer.localDescription.sdp}
            assert client.post("/api/video", json=offer).status_code == 409
            offer["generation"] = 1
            response = client.post("/api/video", json=offer)
            response.raise_for_status()
            await peer.setRemoteDescription(RTCSessionDescription(**response.json()))
            first = await asyncio.wait_for(receiver.track.recv(), 5)
            second = await asyncio.wait_for(receiver.track.recv(), 5)
            assert (second.width, second.height) == (96, 64)
            assert second.pts > first.pts
        finally:
            await peer.close()

    monitor = LiveMonitor(None, play, False)
    with serve(monitor) as client:
        assert monitor.start(0, "", "映像")
        asyncio.run(receive_video(client))


def test_jev_image_urls_survive_overlapping_requests():
    def play(_, trial):
        trial.stop_requested.wait(5)
        return 0

    monitor = LiveMonitor(None, play, False)
    with serve(monitor) as client:
        assert monitor.start(0, "", "展示")
        trial = monitor.trial
        frames = tuple((float(t), bytes([t])) for t in range(6))
        trial.update(request_t=5.0, images=frames[:5], main_images=((2.0, b"main"),))
        previous = client.get("/api/state").json()["images"]
        # 一覧と JPEG は別の HTTP 要求。画像を取得する前に次の委任要求が始まる。
        trial.update(request_t=6.0, images=frames[1:])
        for image, (_, jpeg) in zip(previous, frames[:5], strict=True):
            response = client.get(image["url"])
            assert response.status_code == 200 and response.content == jpeg
        current = client.get("/api/state").json()["images"]
        assert previous[1:] == current[:-1]
        assert client.get(current[-1]["url"]).content == frames[-1][1]
        other_trial_url = previous[0]["url"].replace("/trials/1/", "/trials/2/")
        assert client.get(other_trial_url).status_code == 404
        for t in range(6, 6 + live_trial.JEV_IMAGE_HISTORY_SIZE):
            trial.update(request_t=float(t), images=((float(t), b"later"),))
        assert client.get(previous[0]["url"]).status_code == 404


def test_local_control_requires_matching_origin_host_and_json():
    monitor = LiveMonitor(None, lambda *args: 0, True)
    with serve(monitor) as client:
        payload = {"generation": 0, "instruction": ""}
        assert (
            client.get("/api/state", headers={"Host": "elsewhere.example"}).status_code
            == 403
        )
        for headers in (
            {"Origin": "http://elsewhere.example"},
            {"Origin": ""},
            {"Host": "elsewhere.example"},
        ):
            assert (
                client.post("/api/start", headers=headers, json=payload).status_code
                == 403
            )
        assert client.post("/api/start", data={"instruction": "no"}).status_code == 415
        assert client.post("/api/start", json=[]).status_code == 400
        assert client.post("/api/start", json={"generation": True}).status_code == 400
        assert client.get("/.env").status_code == 404
        assert client.get("/api/state").json()["phase"] == "idle"


def test_shared_history_pins_latest_inputs_and_exposes_applied_macro_changes():
    ready = threading.Event()

    def play(_, trial):
        trial.preview(np.zeros((12, 16), dtype=np.uint8))
        trial.set_macros({"jump": (), "step": ()})
        trial.set_macros({"step": (WaitAction(1.0),)})
        ready.set()
        trial.stop_requested.wait(5)
        return 0

    monitor = LiveMonitor(None, play, False)
    with serve(monitor) as client:
        assert client.post(
            "/api/start", json={"generation": 0, "instruction": ""}
        ).is_success
        assert ready.wait(2)
        assert client.get("/api/state").json()["timeline"] == []
        trial = monitor.trial
        trial.update(main_images=((1.0, b"pinned"), (9.0, bytes([9]))))
        trial.update(images=((2.0, b"jev"), (9.0, b"high-res")), request_t=10.0)
        state = client.get("/api/state").json()
        frames = {row["time"]: row for row in state["timeline"]}
        assert list(frames) == [1, 2, 9]
        assert frames[9]["main"] and frames[9]["jev"]
        assert frames[1]["main"] and not frames[1]["jev"]
        assert not frames[2]["main"] and frames[2]["jev"]
        for t, jpeg in [(1, b"pinned"), (2, b"jev"), (9, bytes([9]))]:
            assert client.get(frames[t]["url"]).content == jpeg
        assert client.get("/trials/2/frames/9.000.jpg").status_code == 404
        assert state["macros"] == {"step": [{"type": "wait", "seconds": 1.0}]}
        assert state["macro_changes"] == ["削除　jump", "更新　step"]
        assert [row[1:] for row in state["change_history"]] == [
            ["マクロ", "削除　jump"],
            ["マクロ", "更新　step"],
            ["マクロ", "追加　jump"],
            ["マクロ", "追加　step"],
        ]
        trial.update(changes=("+ 注意　段差",))
        log = client.get("/api/state").json()["change_history"]
        assert log[0][1:] == ["指示", "+ 注意　段差"]
        assert log[0][0] >= log[1][0] >= 0 and log[1:] == state["change_history"]
        for batch in ((11, 12, 13, 14, 15), (16, 17, 18, 19, 20), (20, 21, 22)):
            trial.update(images=tuple((float(t), bytes([t])) for t in batch))
        frames = {
            row["time"]: row for row in client.get("/api/state").json()["timeline"]
        }
        assert list(frames) == [1, 9, *range(11, 23)]
        assert [t for t, row in frames.items() if row["jev"]] == [20, 21, 22]
        assert [t for t, row in frames.items() if row["main"]] == [1, 9]
        assert client.get(frames[11]["url"]).content == bytes([11])
        assert client.get("/trials/1/frames/10.000.jpg").status_code == 404


def test_decision_history_returns_all_new_results_and_ignores_old_trial_cursor():
    def play(_, trial):
        trial.stop_requested.wait(5)
        return 0

    monitor = LiveMonitor(None, play, False)
    with serve(monitor) as client:
        assert monitor.start(0, "", "展示")
        trial = monitor.trial
        trial.update(macro_descriptions={"jump": "障害物を飛び越える"})
        trial.set_macros({"jump": (), "pause": (WaitAction(1.0),)})
        for action in ("pause", "jump", "none"):
            trial.record_decision(
                DelegateRecord(1, 2, (), None, action, "continued", None, None)
            )
        trial.update(macro_descriptions={"jump": "その場でジャンプ"})
        trial.set_macros({})
        first = client.get("/api/state").json()["decision_history"][0]
        assert first["actions"] == [{"type": "wait", "seconds": 1.0}]
        state = client.get("/api/state?generation=1&after=1").json()
        assert state["decision_count"] == 3
        assert [row["action"] for row in state["decision_history"]] == ["jump", "none"]
        assert [row["description"] for row in state["decision_history"]] == [
            "障害物を飛び越える",
            None,
        ]
        assert (
            client.get("/api/state?generation=1&after=3").json()["decision_history"]
            == []
        )
        assert (
            len(
                client.get("/api/state?generation=0&after=3").json()["decision_history"]
            )
            == 3
        )


def test_history_stays_bounded_across_six_hours_and_resumes_from_absolute_cursor():
    trial = live_trial.LiveTrial()
    for i in range(6 * 3600 * 2):
        trial.record_decision(
            DelegateRecord(i / 2, i / 2, (), None, "move", "started", None, None)
        )
    _, count, retained = trial.snapshot_with_history(0)
    assert count == 43200
    assert len(retained) == live_trial.DECISION_HISTORY_SIZE
    assert retained[0]["sent"] == (count - len(retained)) / 2
    assert trial.snapshot_with_history(500)[2] == retained
    assert trial.snapshot_with_history(count - 3)[2] == retained[-3:]
    assert trial.snapshot_with_history(count)[2] == []


def test_monitor_prefers_the_same_port_and_falls_back_while_it_is_occupied(monkeypatch):
    monitor = LiveMonitor(None, lambda *_: 0, False)
    monkeypatch.setattr(live_web, "PREFERRED_PORT", 0)
    with LiveServer(monitor, "Codex") as first:
        port = first.server_port
        monkeypatch.setattr(live_web, "PREFERRED_PORT", port)
        with LiveServer(monitor, "Codex") as fallback:
            assert fallback.server_port != port
            assert fallback.origin == f"http://127.0.0.1:{fallback.server_port}"
    with LiveServer(monitor, "Codex") as restarted:
        assert restarted.origin == f"http://127.0.0.1:{port}"


def test_interrupt_waits_for_trial_cleanup(monkeypatch):
    cleaned = threading.Event()

    def play(_, trial):
        if trial.stop_requested.wait(2):
            cleaned.set()
        return 0

    def interrupt(server):
        assert server.monitor.start(0, "test")
        raise KeyboardInterrupt

    monkeypatch.setattr(LiveServer, "serve_forever", interrupt)
    monkeypatch.setattr(live_web.webbrowser, "open", lambda url: False)
    assert live_web.open_live_monitor(None, play, True) == 0
    assert cleaned.is_set()


def test_web_adjustment_switch_defaults_off_and_is_shared_between_tabs():
    def play(_, trial):
        trial.stop_requested.wait(5)
        return 0

    monitor = LiveMonitor(None, play, False)
    with serve(monitor) as client:
        assert not client.get("/api/state").json()["adjustments_enabled"]
        assert client.post(
            "/api/adjustments", json={"generation": 0, "enabled": True}
        ).is_success
        assert monitor.start(0, "", "展示")
        trial = monitor.trial
        assert trial.adjustments.enabled
        assert (
            client.post(
                "/api/adjustments", json={"generation": 0, "enabled": False}
            ).status_code
            == 409
        )
        assert (
            client.post(
                "/api/adjustments", json={"generation": 1, "enabled": "false"}
            ).status_code
            == 400
        )
        assert client.post(
            "/api/adjustments", json={"generation": 1, "enabled": False}
        ).is_success
        assert not trial.adjustments.enabled
        assert not client.get("/api/state").json()["adjustments_enabled"]


def test_condition_filter_switch_can_change_before_and_during_a_trial():
    monitor = LiveMonitor(None, lambda _, trial: trial.stop_requested.wait(5), False)
    with serve(monitor) as client:
        assert not client.get("/api/state").json()["conditions_enabled"]
        assert client.post(
            "/api/conditions", json={"generation": 0, "enabled": True}
        ).is_success
        assert monitor.start(0, "", "展示")
        assert monitor.trial.conditions_enabled
        assert not monitor.trial.execution_conditions_enabled
        assert (
            client.post(
                "/api/execution-conditions", json={"generation": 0, "enabled": True}
            ).status_code
            == 409
        )
        assert client.post(
            "/api/execution-conditions", json={"generation": 1, "enabled": True}
        ).is_success
        assert monitor.trial.execution_conditions_enabled
        assert (
            client.post(
                "/api/conditions", json={"generation": 0, "enabled": False}
            ).status_code
            == 409
        )
        assert client.post(
            "/api/conditions", json={"generation": 1, "enabled": False}
        ).is_success
        assert not monitor.trial.conditions_enabled
        state = client.get("/api/state").json()
        assert not state["conditions_enabled"] and state["execution_conditions_enabled"]
        assert client.post(
            "/api/execution-conditions", json={"generation": 1, "enabled": False}
        ).is_success
        assert not monitor.trial.execution_conditions_enabled


def test_decision_model_is_shared_between_tabs_and_kept_for_the_next_trial():
    def play(_, trial):
        trial.stop_requested.wait(5)
        return 0

    models = (DecisionModelKind.JEV, DecisionModelKind.DECISIONS)
    monitor = LiveMonitor(None, play, False, decision_models=models)
    with serve(monitor) as client:

        def select(generation, model):
            body = {"generation": generation, "model": model}
            return client.post("/api/decision-model", json=body).status_code

        state = client.get("/api/state").json()
        assert state["decision_model"] == "jev"
        assert state["decision_model_label"] == "Jev"
        assert state["available_decision_models"] == ["jev", "decisions"]
        assert select(0, "decisions") == 204
        assert monitor.start(0, "", "展示")
        trial = monitor.trial
        assert trial.decision_model is DecisionModelKind.DECISIONS
        state = client.get("/api/state").json()
        assert state["decision_model"] == "decisions"
        assert state["decision_model_label"] == "Decisions API"
        assert select(0, "jev") == 409
        assert select(1, "unknown") == 400
        assert select(1, "jev") == 204
        assert trial.decision_model is DecisionModelKind.JEV
        # 切り替えの要求は、試行の開始・終了の要求として扱われない
        assert client.get("/api/state").json()["phase"] == "running"


def test_conditions_of_the_delegation_and_their_latest_results_are_shown():
    monitor = LiveMonitor(None, lambda _, trial: trial.stop_requested.wait(5), False)
    conditions = {"chip": Condition("チップがあるか"), "full": Condition("満タンか")}
    choices = (
        DelegateChoice("slash", "斬る", when={"chip": True}),
        DelegateChoice("reload", "補充する", when={"chip": False, "full": True}),
        DelegateChoice("fire", "撃つ", execute_when={"full": False}),
    )
    report = {
        "scores": {"chip": 0.1, "full": 0.9},
        "values": {"chip": False, "full": True},
        "options": ["none", "reload", "fire", "return_control"],
        "executable_options": ["none", "reload", "return_control"],
        "preferred": "fire",
        "usage": {"input_tokens": 1},
    }
    started = DelegateRecord(
        1.0, 1.5, (1.0,), {}, "reload", "started", None, None, conditions=report
    )
    with serve(monitor) as client:
        assert monitor.start(0, "", "展示")
        trial = monitor.trial
        state = client.get("/api/state").json()
        assert state["condition_usage"] == [0, 0]
        assert state["condition_report"] is None

        trial.set_instructions(
            DelegateStart(("進む",), (), choices, conditions=conditions)
        )
        state = client.get("/api/state").json()
        assert "条件　chip　チップがあるか" in state["instructions"]
        rule = "〔候補にする条件: chip 不成立・full 成立〕"
        assert f"行動　reload　補充する{rule}" in state["instructions"]
        assert "行動　fire　撃つ〔実行する条件: full 不成立〕" in state["instructions"]
        assert "+ 条件　full　満タンか" in state["changes"]
        assert state["condition_usage"] == [2, 1]
        assert state["condition_report"] is None

        # 使わなかった応答の判定は出さない
        trial.record_decision(replace(started, handling="ignored"))
        assert client.get("/api/state").json()["condition_report"] is None
        trial.record_decision(started)
        trial.record_decision(
            DelegateRecord(2.0, 2.5, (2.0,), {}, "reload", "started", None, None)
        )
        state = client.get("/api/state").json()
        shown = {
            key: report[key] for key in report if key not in ("preferred", "usage")
        }
        assert state["condition_report"] == {**shown, "error": None}
        history = [row["promoted_from"] for row in state["decision_history"]]
        assert history == ["fire", "fire", None]

        # 同じ指示で委任し直したときと、設定を変えたときも、前の判定を消す
        same = DelegateStart(("進む",), (), choices, conditions=conditions)
        for change in (
            lambda: trial.set_instructions(same),
            lambda: trial.set_conditions(True),
            lambda: trial.set_decision_model(DecisionModelKind.DECISIONS),
        ):
            trial.record_decision(started)
            assert trial.snapshot().condition_report is not None
            change()
            assert trial.snapshot().condition_report is None

        # 指示が変わったら、前の指示での判定を消す
        trial.record_decision(started)
        trial.set_instructions(DelegateStart(("戻る",), (), choices[:1]))
        state = client.get("/api/state").json()
        assert state["condition_usage"] == [1, 0]
        assert state["condition_report"] is None


def test_start_mode_of_the_form_reaches_the_agent_and_is_not_carried_over():
    instructions = []

    def play(instruction, trial):
        instructions.append(instruction)
        assert trial.close_game_requested.wait(5)
        assert trial.confirm_software_closed(trial.snapshot().input_revision)
        return 0

    monitor = LiveMonitor(None, play, False)
    with serve(monitor) as client:

        def request(path, generation, **fields):
            body = {"generation": generation, "instruction": "", "game_name": "展示"}
            return client.post(path, json={**body, **fields}).status_code

        def wait_for_trial(generation):
            deadline = time.monotonic() + 5
            while len(instructions) < generation and time.monotonic() < deadline:
                time.sleep(0.01)

        assert request("/api/start", 0, start_mode="erase") == 400
        assert request("/api/start", 0, start_mode="new_keep") == 204
        wait_for_trial(1)
        assert request("/api/switch", 1, start_mode="new_overwrite") == 204
        wait_for_trial(2)
        assert request("/api/switch", 2) == 204
        wait_for_trial(3)
        assert client.post("/api/stop", json={"generation": 3}).status_code == 204
    modes = (StartMode.NEW_KEEP, StartMode.NEW_OVERWRITE, StartMode.CONTINUE)
    for instruction, mode in zip(instructions, modes, strict=True):
        assert "「展示」をプレイしてください。" in instruction
        for other, text in START_MODE_INSTRUCTIONS.items():
            assert (text in instruction) == (other is mode)


def test_main_agent_is_shared_between_tabs_and_kept_for_the_next_trial():
    codex = MainAgentChoice(AgentKind.CODEX, "gpt-6.2-sol", "medium")
    monitor = LiveMonitor(
        None, lambda _, trial: trial.stop_requested.wait(5), False, main_agent=codex
    )
    with serve(monitor) as client:

        def select(generation, **body):
            return client.post(
                "/api/main-agent", json={"generation": generation, **body}
            ).status_code

        state = client.get("/api/state").json()
        assert state["main_agent"] == {
            "agent": "codex",
            "model": "gpt-6.2-sol",
            "effort": "medium",
            "fast": True,
        }
        assert state["main_agent_label"] == "Codex · gpt-6.2-sol · effort medium · Fast"
        assert "claude-opus-5-5" in state["main_agent_models"]["claude"]
        assert state["main_agent_efforts"] == ["low", "medium", "high", "xhigh", "max"]
        assert not state["main_agent_pending"]

        codex_body = {"model": "gpt-6.3-astra", "effort": "medium", "fast": False}
        assert select(0, agent="codex", **codex_body) == 204
        assert monitor.start(0, "", "展示")
        trial = monitor.trial
        assert trial.main_agent.label == "Codex · gpt-6.3-astra · effort medium"
        trial.update(main_agent=trial.main_agent)  # 主ループがセッションを始めた

        claude = {
            "agent": "claude",
            "model": "claude-sonnet-5-5",
            "effort": "medium",
            "fast": False,
        }
        assert select(0, **claude) == 409
        for wrong in (
            {"agent": "gemini"},
            {"model": "gpt-6.2-sol"},
            {"model": None},
            {"fast": "true"},
            {"effort": "ultra"},
            {"effort": None},
        ):
            assert select(1, **{**claude, **wrong}) == 400
        assert select(1, **claude) == 204
        assert (
            trial.main_agent.label == "Claude Code · claude-sonnet-5-5 · effort medium"
        )
        # 見出しは、次のセッションが始まるまで、今のセッションのもの
        state = client.get("/api/state").json()
        assert state["main_agent"]["agent"] == "claude"
        assert state["main_agent_label"] == "Codex · gpt-6.3-astra · effort medium"
        assert state["main_agent_pending"] and state["phase"] == "running"
        trial.update(main_agent=trial.main_agent)
        state = client.get("/api/state").json()
        assert state["main_agent_label"].startswith("Claude Code")
        assert not state["main_agent_pending"]

        # effort だけを変えても、今のターンの後に交代する
        assert select(1, **{**claude, "effort": "high"}) == 204
        assert trial.main_agent.label == "Claude Code · claude-sonnet-5-5 · effort high"
        state = client.get("/api/state").json()
        assert state["main_agent"]["effort"] == "high"
        assert state["main_agent_pending"]


def test_switching_the_decision_model_keeps_the_model_of_past_decisions():
    models = (DecisionModelKind.JEV, DecisionModelKind.DECISIONS)
    monitor = LiveMonitor(
        None,
        lambda _, trial: trial.stop_requested.wait(5),
        False,
        decision_models=models,
    )
    with serve(monitor) as client:
        assert monitor.start(0, "", "展示")
        trial = monitor.trial
        trial.update(jev_thinking=True, request_t=1.0, images=((1.0, b"jpeg"),))
        trial.update(jev_thinking=False)
        trial.record_decision(
            DelegateRecord(
                1.0, 1.2, (1.0,), None, "attack", "started", None, None, model="jev"
            )
        )
        trial.update(jev_thinking=True, request_t=2.0, images=((2.0, b"jpeg"),))
        assert client.post(
            "/api/decision-model", json={"generation": 1, "model": "decisions"}
        ).is_success
        # 切り替え前に送った要求の応答が、切り替えた後に返る
        trial.update(jev_thinking=False)
        state = client.get("/api/state").json()
        assert state["decision_model_label"] == "Decisions API"
        assert [row["model"] for row in state["decision_history"]] == ["jev"]
        # 前のモデルに渡した画像と思考時間を、切り替え後のモデルのものとして出さない
        assert state["images"] == []
        assert not state["jev_thinking"]
        assert state["jev_last_thinking_seconds"] is None


@pytest.mark.parametrize("only", list(DecisionModelKind))
def test_decision_model_without_an_api_key_cannot_be_selected(only):
    monitor = LiveMonitor(None, lambda *_: 0, False, decision_models=(only,))
    with serve(monitor) as client:
        for model in DecisionModelKind:
            reply = client.post(
                "/api/decision-model", json={"generation": 0, "model": model.value}
            )
            assert reply.status_code == (204 if model is only else 400)
        state = client.get("/api/state").json()
        assert state["decision_model"] == only.value
        assert state["available_decision_models"] == [only.value]


def test_macro_badges_follow_choice_updates_and_macro_deletion():
    def play(_, trial):
        trial.stop_requested.wait(5)
        return 0

    monitor = LiveMonitor(None, play, False)
    with serve(monitor) as client:
        assert monitor.start(0, "", "展示")
        trial = monitor.trial
        macros = {
            "align": (PressAction(buttons=("A",)),),
            "jump": (PressAction(buttons=("B",)),),
        }
        trial.set_macros(macros)
        adjust = read_adjustment(
            {
                "groups": [
                    [
                        {"label": "短く", "seconds": 0.1},
                        {"label": "長く", "seconds": 0.4},
                    ]
                ]
            }
        )
        align = DelegateChoice("align", "位置合わせ")
        adjustable = DelegateChoice("align", "位置合わせ", adjust)
        jump = DelegateChoice("jump", "ジャンプ")

        def badges():
            return client.get("/api/state").json()["adjustable_macros"]

        for choices, expected in (
            ((adjustable, jump), ["align"]),
            ((align, jump), []),
            ((adjustable, jump), ["align"]),
            ((jump,), []),
            ((adjustable,), ["align"]),
        ):
            trial.set_instructions(DelegateStart(("進む",), (), choices))
            assert badges() == expected
        trial.set_macros({"jump": macros["jump"]})
        trial.set_macros(macros)
        assert badges() == []


def test_direct_history_cursor_limits_and_game_switch(tmp_path):
    from switch2_layers.orchestrator.live_exhibit import ExhibitNotes
    from switch2_layers.pad_action import PadAction
    from switch2_layers.records.operation_log import OperationEvent

    def play(_, trial):
        trial.close_game_requested.wait(5)
        trial.confirm_software_closed(0)
        return 0

    monitor = LiveMonitor(None, play, False)
    monitor.start(0, "", "ゲームA")
    with serve(monitor) as client:
        trial = monitor.trial
        for turn in range(1, 204):
            trial.begin_main_turn(1, turn, "左へ進む")
            for source, ok in (
                ("orchestrator", True),
                ("delegate", True),
                ("orchestrator", False),
                ("orchestrator", True),
            ):
                trial.record_operation(
                    OperationEvent(source, PadAction(held={"LEFT"}), ok)
                )
            trial.record_operation(OperationEvent("orchestrator", PadAction(), True))
            trial.finish_main_turn()
        note = tmp_path / "handoff.md"
        note.write_text("# 攻略\n- 階段を発見")
        trial.update(genre="ターン制", exhibit_note=ExhibitNotes().read(tmp_path))
        state = client.get("/api/state").json()
        assert state["exhibit_note"]["lines"] == ["階段を発見"]
        trial.update(main_images=((1.0, b"main-1"),))
        trial.update(images=((1.0, b"jev-1"), (2.0, b"jev-2")))
        trial.update(main_images=((3.0, b"main-3"),))
        timeline = client.get("/api/state").json()["timeline"]
        assert [f["time"] for f in timeline if f["seen_by_main"]] == [1, 3]
        assert client.get(timeline[0]["url"]).content == b"main-1"
        assert state["exhibit_note"]["modified"] == pytest.approx(
            note.stat().st_mtime, abs=0.001, rel=0
        )
        assert state["main_history"][0]["turn"] == 4
        assert state["main_history"][-1]["inputs"] == [["←", 2]]
        assert not client.get("/api/state?generation=1&after=0&main_after=203").json()[
            "main_history"
        ]
        assert (
            len(
                client.get("/api/state?generation=1&after=0&main_after=201").json()[
                    "main_history"
                ]
            )
            == 2
        )
        assert monitor.switch(1, "", "ゲームB")
        for _ in range(100):
            state = client.get("/api/state?generation=1&after=0&main_after=203").json()
            if state["generation"] == 2:
                break
            threading.Event().wait(0.01)
        assert state["game_name"] == "ゲームB"
        assert (
            not state["genre"]
            and not state["main_history"]
            and not state["exhibit_note"]
        )
        monitor.stop(2)


def test_exhibit_notes_limit_and_deleted_file(tmp_path):
    from switch2_layers.orchestrator.live_exhibit import ExhibitNotes

    directory = tmp_path / "notes"
    directory.mkdir()
    (tmp_path / "outside.md").write_text("外部")
    (directory / "outside.md").symlink_to(tmp_path / "outside.md")
    (directory / "空.md").write_text("# 見出し")
    notes = ExhibitNotes()
    assert notes.read(directory) is None
    file = directory / "探索.md"
    file.write_text("# 探索\n- 東口\n- 通路\n- 階段\n- 罠")
    note = notes.read(directory)
    assert note.lines == ("東口", "通路", "階段") and notes.read(directory) is note
    file.write_text("新しい階で道具を発見")
    assert notes.read(directory).lines == ("新しい階で道具を発見",)
    file.unlink()
    assert notes.read(directory) is None
