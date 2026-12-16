"""主ループの応答から最後の判断を取り出し、操作の内容に触れず JSON の表記を整える。"""

import json
import re
from dataclasses import dataclass

# 文字列はエスケープも含めて一つのトークンにし、説明文の中のカンマを保存する。
_STRING_OR_TRAILING_COMMA = re.compile(r'"(?:\\.|[^"\\])*"|,([ \t\r\n]*)(?=[]}])')
_NOISY_FINAL_FENCE = re.compile(r"""```(?:[ \t]+[\w?!.。！？]+|[^\w\s`{}\[\]"']+)""")


@dataclass(frozen=True)
class ResponseParts:
    explanation: str
    candidate: str | None
    last_closed_block: str | None
    unclosed: bool


def split_response(text: str) -> ResponseParts:
    """展示用の説明と、検証・記録に使う最後の候補（補正前）を返す。"""
    text = text.strip().removeprefix("\ufeff").strip()
    head = None
    body = None
    start = None
    bare_start = None
    foreign = False
    offset = 0
    for line in text.splitlines(keepends=True):
        marker = line.strip(" \t\r\n").lower()
        end = offset + len(line)
        # 閉じ行に余分な語・約物だけが付いた実例がある。後続の文や JSON は捨てない。
        if (
            start is not None
            and end == len(text)
            and _NOISY_FINAL_FENCE.fullmatch(marker)
        ):
            marker = "```"
        if foreign:
            if marker == "```":
                foreign = False
        elif marker == "```json":
            bare_start = None
            start = end
            if head is None:
                head = text[:offset].strip()
        elif marker == "```":
            bare_start = None
            if start is None:
                start = end
                if head is None:
                    head = text[:offset].strip()
            else:
                body = text[start:offset].rstrip("\r\n")
                start = None
        elif start is None and marker.startswith("```"):
            foreign = True
        elif start is None and bare_start is None and marker.startswith("{"):
            bare_start = offset
        offset = end
    last_closed = body
    if start is not None:
        # 閉じ忘れでも中身全体を検証する。途中で切れた新しい案は古い案に戻さない。
        body = text[start:]
    elif bare_start is not None:
        body = text[bare_start:]
        if head is None:
            head = text[:bare_start].strip()
    return ResponseParts(
        text if head is None else head, body, last_closed, start is not None
    )


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}; specify it once")
        result[key] = value
    return result


def _remove_trailing_comma(match: re.Match[str]) -> str:
    if match[1] is None:
        return match[0]
    previous = match.start() - 1
    while previous >= 0 and match.string[previous] in " \r\n\t":
        previous -= 1
    if previous < 0 or match.string[previous] in "[{,:":
        return match[0]
    return match[1]


def read_response_object(text: str) -> dict[str, object]:
    body = split_response(text).candidate
    if body is None:
        raise ValueError("return the decision as an object in the final ```json block")
    try:
        value = json.loads(body, object_pairs_hook=_unique_keys)
    except json.JSONDecodeError:
        corrected = _STRING_OR_TRAILING_COMMA.sub(_remove_trailing_comma, body)
        if corrected == body:
            raise
        value = json.loads(corrected, object_pairs_hook=_unique_keys)
    if not isinstance(value, dict):
        raise TypeError("the decision must be a JSON object")
    return value
