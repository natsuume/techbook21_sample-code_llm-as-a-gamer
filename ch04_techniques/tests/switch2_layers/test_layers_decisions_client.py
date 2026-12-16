"""DecisionsClient を MockTransport の Decisions API に対して動かす (実際の API は呼ばない)。"""

import base64
import json

import httpx
import pytest

from switch2_layers.orchestrator.decision_types import DelegateChoice
from switch2_layers.orchestrator.delegate_questions import (
    DelegateStateFrame,
    build_delegate_question,
    build_delegate_state,
)
from switch2_layers.safety.jev_safety import JevSafetyChecker
from switch2_layers.surface.decisions_client import (
    DECISIONS_MODEL,
    DECISIONS_URL,
    DecisionsClient,
    build_decisions_payload,
)
from switch2_layers.surface.jev_client import JevError, JevImage
from switch2_layers.surface.surface_questions import (
    QuestionKind,
    QuestionType,
    SurfaceQuestion,
)
from switch2_layers.system_screen.system_screen_references import (
    SYSTEM_SCREEN_CHOICE_NAMES,
    SYSTEM_SCREEN_NAMES,
)

DELEGATE_QUESTION = build_delegate_question((DelegateChoice("attack", "攻撃する"),))
READY_QUESTION = SurfaceQuestion(
    "ready", "READY が点灯中か", QuestionKind.DELEGATE, "", QuestionType.NOUL
)
DELEGATE_ANSWER = {
    "type": "choice",
    "name": "delegate",
    "choice": "attack",
    "probabilities": [
        {"value": "none", "probability": 0.2},
        {"value": "attack", "probability": 0.7},
        {"value": "return_control", "probability": 0.1},
    ],
}


def client_with(body: dict | None = None, status: int = 200):
    requests: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json=body)

    http = httpx.Client(transport=httpx.MockTransport(reply))
    return DecisionsClient("sk-test", client=http), requests


def test_ask_sends_the_state_images_and_questions_and_reads_the_answers():
    client, requests = client_with(
        {
            "answers": [
                {"type": "predicate", "name": "ready", "probability": 0.9},
                DELEGATE_ANSWER,
            ],
            "usage": {"input_tokens": 100},
        }
    )
    state = build_delegate_state(
        ["進む"],
        [],
        [],
        [DelegateStateFrame(1.0, "ref-a"), DelegateStateFrame(1.2, "ref-b")],
    )
    answers = client.ask(
        state,
        [DELEGATE_QUESTION, READY_QUESTION],
        [JevImage("ref-a", b"first"), JevImage("ref-b", b"second")],
    )

    [request] = requests
    assert str(request.url) == DECISIONS_URL
    assert request.headers["authorization"] == "Bearer sk-test"
    assert "typesafe-danger-zone-images" not in request.headers
    payload = json.loads(request.content)
    assert payload["model"] == DECISIONS_MODEL
    [message] = payload["input"]
    assert message["role"] == "user"
    sent_state, *image_parts = message["content"]
    frames = json.loads(sent_state["text"])["frames"]
    labels = ["<画像 frames[0].image>", "<画像 frames[1].image>"]
    assert [frame["image"] for frame in frames] == labels
    assert json.loads(sent_state["text"])["tasks"] == ["進む"]
    assert image_parts == [
        part
        for label, jpeg in zip(labels, (b"first", b"second"), strict=True)
        for part in (
            {"type": "input_text", "text": label},
            {
                "type": "input_image",
                "image_url": "data:image/jpeg;base64,"
                + base64.b64encode(jpeg).decode(),
            },
        )
    ]
    assert payload["questions"] == [
        {
            "type": "choice",
            "name": "delegate",
            "instructions": DELEGATE_QUESTION.instructions,
            "choices": [
                {"value": c.name, "description": c.description}
                for c in DELEGATE_QUESTION.choices
            ],
        },
        {"type": "predicate", "name": "ready", "instructions": "READY が点灯中か"},
    ]

    assert answers.choices == {
        "delegate": {"none": 0.2, "attack": 0.7, "return_control": 0.1}
    }
    assert answers.nouls == {"ready": 0.9}
    assert answers.usage == {"input_tokens": 100}


@pytest.mark.parametrize(
    "answer",
    [
        None,
        {"type": "refusal", "name": "ready"},
        {"type": "choice", "name": "ready", "probabilities": []},
        {"type": "predicate", "name": "ready", "probability": 1.5},
    ],
    ids=["missing", "refusal", "wrong-type", "out-of-range"],
)
def test_unusable_answer_is_a_failure_and_not_probability_zero(answer):
    client, _ = client_with({"answers": [answer] if answer else []})
    with pytest.raises(JevError, match="ready"):
        client.ask({}, [READY_QUESTION], [])


def test_missing_choice_probability_and_http_error_are_failures():
    incomplete = {
        **DELEGATE_ANSWER,
        "probabilities": DELEGATE_ANSWER["probabilities"][:2],
    }
    client, _ = client_with({"answers": [incomplete]})
    with pytest.raises(JevError, match="return_control"):
        client.ask({}, [DELEGATE_QUESTION], [])
    client, _ = client_with({"error": {"message": "bad"}}, status=429)
    with pytest.raises(JevError, match="429"):
        client.ask({}, [DELEGATE_QUESTION], [])


def test_box_question_cannot_be_sent():
    box = SurfaceQuestion("box_1", "位置", QuestionKind.BOX, "敵", QuestionType.BOX)
    with pytest.raises(JevError, match="box_1"):
        build_decisions_payload({}, [box], [])


@pytest.mark.parametrize("refused", [None, "purchase"])
def test_safety_check_runs_on_the_decisions_api_and_a_refusal_is_not_safe(refused):
    answers = [
        {"type": "refusal", "name": name}
        if name == refused
        else {"type": "predicate", "name": name, "probability": 0.25}
        for name in ("online", "purchase", "system_settings")
    ]
    answers.append(
        {
            "type": "choice",
            "name": "system_screen",
            "probabilities": [
                {"value": name, "probability": 1.0 if name == "home_menu" else 0.0}
                for name in SYSTEM_SCREEN_CHOICE_NAMES
            ],
        }
    )
    client, requests = client_with({"answers": answers})
    references = {name: (name.encode(),) for name in SYSTEM_SCREEN_NAMES}
    checker = JevSafetyChecker(client, references)
    if refused:
        with pytest.raises(JevError, match=refused):
            checker.check(b"frame")
        return
    result = checker.check(b"frame")
    assert result.probabilities["purchase"] == 0.25
    assert result.system_screen["home_menu"] == 1.0
    content = json.loads(requests[0].content)["input"][0]["content"]
    texts = [part["text"] for part in content if part["type"] == "input_text"]
    assert texts[1:] == [
        "<画像 frame>",
        *(f"<画像 references.{name}>" for name in SYSTEM_SCREEN_NAMES),
    ]
