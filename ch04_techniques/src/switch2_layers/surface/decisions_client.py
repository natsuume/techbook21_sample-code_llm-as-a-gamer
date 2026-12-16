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
"""

from collections.abc import Mapping, Sequence

import httpx

from switch2_layers.surface.jev_client import JevAnswers, JevImage
from switch2_layers.surface.surface_questions import SurfaceQuestion

DECISIONS_URL = "https://api.openai.com/v1/decisions"
DECISIONS_MODEL = "gpt-6-luna"  # Decisions API で使える唯一のモデル
API_KEY_ENV = "OPENAI_API_KEY"  # API キーを読む環境変数の名前


def build_decisions_payload(
    state: Mapping[str, object],
    questions: Sequence[SurfaceQuestion],
    images: Sequence[JevImage],
) -> dict[str, object]:
    """要求の本文 (モジュールの docstring の形) を返す。box の問いがあれば JevError。"""
    raise NotImplementedError


def parse_decisions_answers(
    body: Mapping[str, object], questions: Sequence[SurfaceQuestion]
) -> JevAnswers:
    """応答の本文から questions それぞれの答えを読む。

    答えが無い・拒否された・型が違う・選択肢の確率が欠けた・確率が 0〜1 の数でないなら JevError。
    """
    raise NotImplementedError


class DecisionsClient:
    """Decisions API に要求を送る。1 回の ask で送る要求は 1 回だけ (再試行しない)。

    api_key   API キー (環境変数 API_KEY_ENV の値)
    client    要求に使う httpx.Client。None なら新しく作り、close で閉じる (渡された client は閉じない)
    """

    def __init__(self, api_key: str, client: httpx.Client | None = None) -> None:
        raise NotImplementedError

    def ask(
        self,
        state: Mapping[str, object],
        questions: Sequence[SurfaceQuestion],
        images: Sequence[JevImage],
    ) -> JevAnswers:
        """要求を 1 回送り、答えを返す。失敗は JevError。"""
        raise NotImplementedError

    def close(self) -> None:
        """自分で作った httpx.Client を閉じる。2 回呼んでもよい。"""
        raise NotImplementedError
