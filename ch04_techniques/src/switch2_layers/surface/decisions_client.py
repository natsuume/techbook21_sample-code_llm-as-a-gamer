"""OpenAI Decisions API (POST /v1/decisions) に、Jev と同じ形 (ask) で問いを送るクライアント。

要求と応答の形は公式ドキュメント (https://developers.openai.com/api/docs/guides/decisions と
https://developers.openai.com/api/reference/resources/decisions/methods/create、2026-12-17 に確認) に合わせる。

要求の input は user のメッセージ 1 つで、content は次の順に並べる:
    1. state の JSON の input_text。画像の参照文字列は、state の中の位置を書いたラベル (例: `<画像 frames[0].image>`) に
       置き換える (問いの文が `frames` のように state の中のパスで画像を指すため)
    2. images の順に、ラベルの input_text と、画像の input_image (JPEG の data URL) の組
問いは choice を choice に、noul を predicate にする。box に当たる型は無い。
失敗は Jev と同じ jev_client.JevError にする (呼び出し側が、どちらのモデルの失敗も同じに扱えるように)。
回答の拒否 (refusal) も失敗にする。確率 0 として扱うと、安全の監視が「危険な画面ではない」と読み違えるため。
Fast モードの指定 (service_tier) は送れない。/v1/decisions は、値に依らず 400 (Unknown parameter) を返す
(2026-12-17 に確認)。
"""

import base64
import json
from collections.abc import Mapping, Sequence

import httpx

from switch2_layers.surface.jev_client import (
    JevAnswers,
    JevClient,
    JevError,
    JevImage,
    read_probability,
)
from switch2_layers.surface.surface_questions import QuestionType, SurfaceQuestion

DECISIONS_URL = "https://api.openai.com/v1/decisions"
DECISIONS_MODEL = "gpt-6-luna"  # Decisions API で使える唯一のモデル
API_KEY_ENV = "OPENAI_API_KEY"  # API キーを読む環境変数の名前
# 問いの型 → 応答の答えの type
ANSWER_TYPES = {QuestionType.CHOICE: "choice", QuestionType.NOUL: "predicate"}


def label_image_references(
    value: object, references: frozenset[str], labels: dict[str, str], path: str = ""
) -> object:
    """state の中の画像の参照文字列を、その位置のラベルに置き換えた値を返し、参照文字列 → ラベルを labels に足す。"""
    if isinstance(value, str) and value in references:
        labels[value] = f"<画像 {path}>"
        return labels[value]
    if isinstance(value, Mapping):
        return {
            key: label_image_references(
                item, references, labels, f"{path}.{key}" if path else key
            )
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [
            label_image_references(item, references, labels, f"{path}[{index}]")
            for index, item in enumerate(value)
        ]
    return value


def build_question_json(question: SurfaceQuestion) -> dict[str, object]:
    """問い 1 つを、要求の questions の要素にする。box の問いは送れないため JevError。"""
    answer_type = ANSWER_TYPES.get(question.question_type)
    if answer_type is None:
        raise JevError(
            f"the decisions API cannot answer the {question.question_type.value} "
            f"question {question.name}"
        )
    value: dict[str, object] = {
        "type": answer_type,
        "name": question.name,
        "instructions": question.instructions,
    }
    if question.question_type is QuestionType.CHOICE:
        value["choices"] = [
            {"value": choice.name, "description": choice.description}
            for choice in question.choices
        ]
    return value


def build_decisions_payload(
    state: Mapping[str, object],
    questions: Sequence[SurfaceQuestion],
    images: Sequence[JevImage],
) -> dict[str, object]:
    """要求の本文 (モジュールの docstring の形) を返す。box の問いがあれば JevError。"""
    labels: dict[str, str] = {}
    labeled_state = label_image_references(
        state, frozenset(image.reference for image in images), labels
    )
    content: list[dict[str, str]] = [
        {"type": "input_text", "text": json.dumps(labeled_state, ensure_ascii=False)}
    ]
    for image in images:
        data = base64.b64encode(image.jpeg).decode("ascii")
        content.append({"type": "input_text", "text": labels[image.reference]})
        content.append(
            {"type": "input_image", "image_url": f"data:image/jpeg;base64,{data}"}
        )
    return {
        "model": DECISIONS_MODEL,
        "input": [{"role": "user", "content": content}],
        "questions": [build_question_json(question) for question in questions],
    }


def parse_decisions_answers(
    body: Mapping[str, object], questions: Sequence[SurfaceQuestion]
) -> JevAnswers:
    """応答の本文から questions それぞれの答えを読む。

    答えが無い・拒否された・型が違う・選択肢の確率が欠けた・確率が 0〜1 の数でないなら JevError。
    """
    items = body.get("answers")
    if not isinstance(items, list):
        raise JevError("decisions response has no answers list")
    answers = {item.get("name"): item for item in items if isinstance(item, dict)}
    choices: dict[str, dict[str, float]] = {}
    nouls: dict[str, float] = {}
    for question in questions:
        name = question.name
        answer = answers.get(name)
        if answer is None:
            raise JevError(f"decisions response has no answer for: {name}")
        if answer.get("type") != ANSWER_TYPES.get(question.question_type):
            raise JevError(
                f"decisions answer of {name} has unexpected type: {answer.get('type')!r}"
            )
        if question.question_type is QuestionType.CHOICE:
            choices[name] = _read_choice_probabilities(answer, question)
        else:
            nouls[name] = read_probability(answer.get("probability"), name)
    return JevAnswers(choices=choices, nouls=nouls, boxes={}, usage=body.get("usage"))


def _read_choice_probabilities(
    answer: Mapping[str, object], question: SurfaceQuestion
) -> dict[str, float]:
    """choice の答えから、問いの選択肢の順の (選択肢の名前 → 確率) を返す。欠けた選択肢があれば JevError。"""
    items = answer.get("probabilities")
    if not isinstance(items, list):
        raise JevError(f"decisions answer of {question.name} has no probabilities list")
    values = {
        item.get("value"): item.get("probability")
        for item in items
        if isinstance(item, dict)
    }
    # 欠けた選択肢は None になり、read_probability が失敗にする
    return {
        choice.name: read_probability(
            values.get(choice.name), f"{question.name}.{choice.name}"
        )
        for choice in question.choices
    }


class DecisionsClient:
    """Decisions API に要求を送る。1 回の ask で送る要求は 1 回だけ (再試行しない)。

    api_key   API キー (環境変数 API_KEY_ENV の値)
    client    要求に使う httpx.Client。None なら新しく作り、close で閉じる (渡された client は閉じない)
    """

    def __init__(self, api_key: str, client: httpx.Client | None = None) -> None:
        # HTTP の送信・タイムアウト・失敗の扱いは Jev と同じものを使う
        self._http = JevClient(
            api_key, client=client, model=DECISIONS_MODEL, url=DECISIONS_URL
        )

    def ask(
        self,
        state: Mapping[str, object],
        questions: Sequence[SurfaceQuestion],
        images: Sequence[JevImage],
    ) -> JevAnswers:
        """要求を 1 回送り、答えを返す。失敗は JevError。"""
        payload = build_decisions_payload(state, questions, images)
        # with_images は Jev だけの画像のヘッダーを付ける指定
        body = self._http.post(payload, with_images=False)
        return parse_decisions_answers(body, questions)

    def close(self) -> None:
        """自分で作った httpx.Client を閉じる。2 回呼んでもよい。"""
        self._http.close()
