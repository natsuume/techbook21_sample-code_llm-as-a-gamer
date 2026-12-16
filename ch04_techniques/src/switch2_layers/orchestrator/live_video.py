"""展示用の WebRTC 映像。キャプチャーの最新値を読み、タブごとに独立して配信する。"""

import asyncio
import threading
from collections.abc import Callable
from fractions import Fraction

from aiortc import (
    RTCConfiguration,
    RTCPeerConnection,
    RTCSessionDescription,
    VideoStreamTrack,
)
from aiortc.mediastreams import MediaStreamError
from av import VideoFrame

from switch2_layers.orchestrator.live_trial import LiveTrial


class PreviewTrack(VideoStreamTrack):
    def __init__(self, trial: LiveTrial):
        super().__init__()
        self.trial = trial
        self.started = asyncio.get_running_loop().time()
        self.next_frame = self.started
        self.previous = 0

    async def recv(self) -> VideoFrame:
        loop = asyncio.get_running_loop()
        while self.readyState == "live":
            await asyncio.sleep(max(0, self.next_frame - loop.time()))
            now = loop.time()
            self.next_frame = max(self.next_frame + 1 / 30, now)
            snapshot = self.trial.snapshot()
            if snapshot.frame is None or snapshot.frame_number == self.previous:
                continue
            self.previous = snapshot.frame_number
            frame = VideoFrame.from_ndarray(snapshot.frame, format="nv12")
            width = min(frame.width, 960)
            height = 2 * round(frame.height * width / frame.width / 2)
            frame = frame.reformat(width=width, height=height, format="yuv420p")
            frame.pts = round((now - self.started) * 90000)
            frame.time_base = Fraction(1, 90000)
            return frame
        raise MediaStreamError


class LiveVideo:
    def __init__(self, active_trial: Callable[[int], LiveTrial | None]):
        self.active_trial = active_trial
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._run, name="exhibit-webrtc")
        self.thread.start()
        self.ready.wait()

    def _run(self) -> None:
        asyncio.run(self._serve())

    async def _serve(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.stopping = asyncio.Event()
        async with asyncio.TaskGroup() as self.sessions:
            self.ready.set()
            await self.stopping.wait()

    def close(self) -> None:
        if self.thread.is_alive():
            self.loop.call_soon_threadsafe(self.stopping.set)
            self.thread.join()

    def answer(self, generation: int, sdp: str) -> str | None:
        future = asyncio.run_coroutine_threadsafe(
            self._answer(generation, sdp), self.loop
        )
        try:
            return future.result(timeout=10)
        except TimeoutError:
            future.cancel()
            raise

    async def _answer(self, generation: int, sdp: str) -> str | None:
        trial = self.active_trial(generation)
        if trial is None:
            return None
        peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        try:
            await peer.setRemoteDescription(
                RTCSessionDescription(sdp=sdp, type="offer")
            )
            transceivers = peer.getTransceivers()
            if len(transceivers) != 1 or transceivers[0].kind != "video":
                raise ValueError("a video offer is required")
            peer.addTrack(PreviewTrack(trial))
            transceivers[0].direction = "sendonly"
            await peer.setLocalDescription(await peer.createAnswer())
            answer = peer.localDescription.sdp
        except BaseException:
            await peer.close()
            raise
        self.sessions.create_task(self._retire_peer(peer, generation, trial))
        return answer

    async def _retire_peer(
        self, peer: RTCPeerConnection, generation: int, trial: LiveTrial
    ) -> None:
        # タブが応答を受け取る前に閉じた場合や、試行が切り替わった場合も解放する。
        deadline = self.loop.time() + 15
        try:
            while not self.stopping.is_set() and self.active_trial(generation) is trial:
                if peer.connectionState in ("closed", "failed"):
                    break
                if peer.connectionState != "connected" and self.loop.time() > deadline:
                    break
                await asyncio.sleep(1)
        finally:
            await peer.close()
