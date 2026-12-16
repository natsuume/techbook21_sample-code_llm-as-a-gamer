"""直接操作の展示に使う公開コメント、ゲーム全体の進行方式、攻略メモ。"""

import re
from dataclasses import dataclass
from pathlib import Path

from switch2_layers.notes.note_reader import resolve_note_file
from switch2_layers.orchestrator.turn_input import list_note_files
from switch2_layers.pad_action import PadAction, sort_buttons

GENRE_PROMPT = (
    "展示用に、ソフト名・初期指示・画面からゲーム全体の主な進行方式を推定できたら、"
    "説明文の前に「展示ジャンル：ターン制」「展示ジャンル：リアルタイム」「展示ジャンル：混合」"
    "のいずれかを独立した行に書いてください。不明なら省略してください。"
    "メニューなど一時的な場面は分類の根拠に含めません。"
)
MILESTONE_PROMPT = (
    "新しい階への到達・初発見・戦闘終了など、画面で確認できた節目があるときだけ、"
    "説明文の前に「節目：」に続けてその出来事を一行で記してください。"
)


def public_comment(explanation: str) -> tuple[str, str, str]:
    genre = milestone = ""
    lines = []
    for line in explanation.splitlines():
        match = re.fullmatch(r"(展示ジャンル|節目)\s*[:：]\s*(.*)", line.strip())
        if not match:
            lines.append(line)
            continue
        tag, value = match.groups()
        if tag == "展示ジャンル":
            if value in ("ターン制", "リアルタイム", "混合"):
                genre = value
        else:
            milestone = value[:240]
    return "\n".join(lines).strip(), genre, milestone


def input_label(action: PadAction) -> str:
    buttons = {"UP": "↑", "DOWN": "↓", "LEFT": "←", "RIGHT": "→"}
    labels = [buttons.get(b, b) for b in sort_buttons(action.held | action.taps)]
    for name, (x, y) in (("L", action.left_stick), ("R", action.right_stick)):
        if x or y:
            labels.append(f"{name}スティック({x:g}, {y:g})")
    return "＋".join(labels)


@dataclass(frozen=True)
class ExhibitNote:
    name: str
    modified: float
    lines: tuple[str, ...]


def list_exhibit_notes(
    directory: Path, suffixes: tuple[str, ...] = (".md", ".txt")
) -> list[tuple[int, str, int, Path]]:
    """閲覧できるメモの更新時刻・相対名・サイズ・パスを新しい順に返す。"""
    candidates = []
    if directory.is_symlink():
        return []
    for name in list_note_files(directory):
        if not name.lower().endswith(suffixes):
            continue
        path = resolve_note_file(directory, name)
        if path is None:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        candidates.append((stat.st_mtime_ns, name, stat.st_size, path))
    return sorted(candidates, reverse=True)


class ExhibitNotes:
    """主ループのターン境界で最新の Markdown を読む。Web のポーリングではディスクに触れない。"""

    def __init__(self) -> None:
        self.signature: tuple[str, int, int] | None = None
        self.latest: ExhibitNote | None = None

    def read(self, directory: Path) -> ExhibitNote | None:
        for modified, name, size, path in list_exhibit_notes(directory, (".md",)):
            signature = (name, modified, size)
            if signature == self.signature:
                return self.latest
            try:
                with path.open("rb") as file:
                    content = file.read(65536).decode("utf-8", errors="replace")
            except OSError:
                continue
            lines = []
            for line in content.splitlines():
                line = line.strip()
                if line and not line.startswith(("#", "```", "|", "---")):
                    lines.append(re.sub(r"^(?:[-*+] |\d+[.)] )", "", line)[:360])
                if len(lines) == 3:
                    break
            if lines:
                self.signature = signature
                self.latest = ExhibitNote(name, modified / 1e9, tuple(lines))
                return self.latest
        self.signature = self.latest = None
        return None
