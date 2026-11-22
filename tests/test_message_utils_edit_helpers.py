"""The capture helpers behind edit history, media replacement and poll snapshots."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from telethon.tl.types import (
    MessageEntityBold,
    MessageMediaPoll,
    Poll,
    PollAnswer,
    PollAnswerVoters,
    PollResults,
    TextWithEntities,
)

from src.message_utils import (
    extract_media_poll,
    extract_poll_state,
    media_file_id,
    media_read_date,
    message_edit_hide,
    message_formatting,
    stored_media_file_id,
)


def test_edit_hide_is_one_only_for_a_true_flag():
    assert message_edit_hide(SimpleNamespace(edit_hide=True)) == 1
    assert message_edit_hide(SimpleNamespace(edit_hide=False)) == 0
    assert message_edit_hide(MagicMock()) == 0  # a mock attribute is not True


def test_media_read_date_is_the_visible_edit_or_the_send_time():
    sent, edited = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)
    assert media_read_date(SimpleNamespace(date=sent, edit_date=edited, edit_hide=False)) == edited
    assert media_read_date(SimpleNamespace(date=sent, edit_date=edited, edit_hide=True)) == sent
    assert media_read_date(SimpleNamespace(date=sent, edit_date=None)) == sent


def test_media_file_id_reads_the_photo_or_document_id():
    assert media_file_id(SimpleNamespace(photo=SimpleNamespace(id=123))) == "123"
    assert media_file_id(SimpleNamespace(photo=None, document=SimpleNamespace(id=456))) == "456"
    assert media_file_id(SimpleNamespace(photo=None)) is None  # expired view-once
    assert media_file_id(None) is None
    assert media_file_id(MagicMock()) is None  # no usable id


def test_stored_file_id_prefers_the_column_then_a_long_numeric_name():
    assert stored_media_file_id("42", "999999999999999999_a.jpg") == "42"
    assert stored_media_file_id(None, "5123456789012345678_report.pdf") == "5123456789012345678"
    assert stored_media_file_id(None, "5123456789012345678.jpg") == "5123456789012345678"
    assert stored_media_file_id(None, "1704067200000.jpg") is None  # a millisecond timestamp
    assert stored_media_file_id(None, "IMG_0001.jpg") is None
    assert stored_media_file_id(None, None) is None


def test_formatting_of_a_plain_message_is_an_empty_list():
    assert message_formatting(SimpleNamespace(entities=None, raw_text="hi", message="hi")) == {"entities": []}


def test_formatting_keeps_raw_text_beside_its_entities():
    message = SimpleNamespace(entities=[MessageEntityBold(offset=0, length=2)], raw_text="hi", message="hi")
    assert message_formatting(message) == {"entities": [{"type": "bold", "offset": 0, "length": 2}], "raw_text": "hi"}


def _poll_media() -> MessageMediaPoll:
    poll = Poll(
        id=9,
        hash=0,
        question=TextWithEntities(text="Q?", entities=[]),
        answers=[PollAnswer(text=TextWithEntities(text="A", entities=[]), option=b"\x00")],
    )
    results = PollResults(results=[PollAnswerVoters(option=b"\x00", voters=3, correct=None)], total_voters=3)
    return MessageMediaPoll(poll=poll, results=results)


def test_poll_state_has_the_archived_poll_shape():
    state = extract_media_poll(_poll_media())
    assert state["id"] == 9 and state["question"] == "Q?"
    assert state["answers"] == [{"text": "A", "option": "AA=="}]
    assert state["results"] == {"total_voters": 3, "results": [{"option": "AA==", "voters": 3, "correct": None}]}


def test_a_results_only_update_carries_only_results():
    results = PollResults(results=[], total_voters=4)
    assert extract_poll_state(None, results) == {"results": {"total_voters": 4, "results": []}}


def test_other_media_has_no_poll():
    assert extract_media_poll(SimpleNamespace()) is None
