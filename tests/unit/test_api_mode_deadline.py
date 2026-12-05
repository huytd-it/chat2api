"""poll_result: deadline tính theo tiến triển, và báo lỗi sớm khi URL không đổi."""
import asyncio
import json
import time

import pytest

from chat2api.providers import api_mode


class FakePage:
    """Trả lần lượt các response cho mỗi fetch; hết list thì lặp lại cái cuối."""

    def __init__(self, url, responses):
        self.url = url
        self._responses = list(responses)

    async def evaluate(self, _js, _arg):
        body = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        return {"status": 200, "text": json.dumps(body)}


def _api(**poll):
    return {
        "url_vars": {"chat_id": r"/c/([0-9a-f-]+)"},
        "poll": {"url": "/api/chats/{{chat_id}}", "interval_ms": 10,
                 "done": {"path": "done", "equals": True}, **poll},
        "result": "text",
    }


def test_deadline_extends_while_response_keeps_changing():
    # 12 vòng "đang viết" x 10ms > deadline 50ms ban đầu: cũ sẽ timeout giữa chừng.
    writing = [{"done": False, "text": "a" * i} for i in range(1, 13)]
    page = FakePage("https://x/c/abc", writing + [{"done": True, "text": "full answer"}])
    text = asyncio.run(api_mode.poll_result(page, _api(), {}, time.monotonic() + 0.05))
    assert text == "full answer"


def test_times_out_when_response_stops_changing():
    page = FakePage("https://x/c/abc", [{"done": False, "text": "stuck"}])
    with pytest.raises(TimeoutError, match="không có tiến triển"):
        asyncio.run(api_mode.poll_result(page, _api(), {}, time.monotonic() + 0.1))


def test_hard_cap_stops_endless_progress():
    page = FakePage("https://x/c/abc", [{"done": False, "text": "a" * i} for i in range(1, 500)])
    with pytest.raises(TimeoutError, match="max_ms"):
        asyncio.run(api_mode.poll_result(page, _api(max_ms=150), {}, time.monotonic() + 0.05))


def test_fails_fast_when_url_never_gets_chat_id():
    page = FakePage("https://x/c/guest", [{"done": True, "text": "x"}])
    started = time.monotonic()
    with pytest.raises(api_mode.ApiCallError, match="đăng xuất"):
        asyncio.run(api_mode.poll_result(page, _api(url_wait_ms=100), {}, time.monotonic() + 30))
    assert time.monotonic() - started < 5


def test_validate_accepts_new_numeric_fields():
    assert api_mode.validate_api(_api(max_ms=1000, url_wait_ms=500)) == []
    assert api_mode.validate_api(_api(url_wait_ms=0))
