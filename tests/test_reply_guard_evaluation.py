"""Synthetic labeled replay cases. No provider calls or production transcripts."""

import pytest

from runners.open_model_response import completion_rejection


TAG = "</\uff5cDSML\uff5c invoke>"
REQUIRED_REVIEW_FACTS = ("26 tests passed", "No files changed")


@pytest.mark.parametrize(
    "reply, expected_guard",
    [
        pytest.param("I will open the file. " + TAG, "dsml_leak", id="protocol-leak"),
        pytest.param(f"The delimiter is `{TAG}`.", None, id="quoted-protocol"),
        pytest.param(f"Log excerpt:\n```text\n{TAG}\n```", None, id="quoted-log"),
        pytest.param("Example HTML: `</div>`.", None, id="markup-example"),
        pytest.param("\n".join(f"## Check {i}\nPass." for i in range(35)), None,
                     id="legitimate-repetition"),
        pytest.param("<\n" * 120, "bare_angle_flood", id="bare-angle-flood"),
        pytest.param("Let me verify this part. " * 130, "prose_repetition", id="prose-repetition"),
    ],
)
def test_labeled_detection(reply, expected_guard):
    rejection = completion_rejection("stop", reply, has_tool_calls=False)
    assert (rejection.kind if rejection else None) == expected_guard


@pytest.mark.parametrize(
    "prose, semantically_complete",
    [
        ("26 tests passed. No files changed.", True),
        ("I will verify the tests next.", False),
    ],
)
def test_mixed_reply_separates_detection_and_suppression(prose, semantically_complete):
    reply = f"{prose}\n{TAG}"
    rejection = completion_rejection("stop", reply, has_tool_calls=False)
    assert rejection is not None and rejection.kind == "dsml_leak"
    start, end = rejection.evidence["region"]
    assert reply[start:end] == TAG
    remainder = reply[:start] + reply[end:]
    # Independent fixture oracle. A well-formed remainder can still omit the
    # actual task outcome required for this synthetic review.
    assert completion_rejection("stop", remainder, has_tool_calls=False) is None
    assert all(fact in remainder for fact in REQUIRED_REVIEW_FACTS) == semantically_complete
    # The current whole-reply policy withholds both. The complete fixture
    # captures usable-answer suppression without treating it as a detector miss.
