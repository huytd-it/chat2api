"""Đường dẫn/điều kiện mới của api_mode, dựng theo response thật đã kiểm 2026-11-16."""
from pathlib import Path

import yaml

from chat2api.providers import api_mode
from chat2api.providers.browser_recipe import validate_recipe

# Kimi ListMessages: tin mới nhất đứng đầu, user cũng có status COMPLETED.
KIMI = {"messages": [
    {"id": "a2", "role": "assistant", "status": "MESSAGE_STATUS_COMPLETED",
     "blocks": [{"text": {"content": "PONG "}}, {"think": {}}, {"text": {"content": "SEVEN"}}]},
    {"id": "u2", "role": "user", "status": "MESSAGE_STATUS_COMPLETED",
     "blocks": [{"text": {"content": "prompt"}}]},
    {"id": "a1", "role": "assistant", "status": "MESSAGE_STATUS_COMPLETED", "blocks": []},
]}

# ChatGPT /backend-api/conversations/{id}: list phẳng, role nằm trong author.
CHATGPT = {"messages": [
    {"id": "s", "author": {"role": "system"}, "status": "finished_successfully"},
    {"id": "u", "author": {"role": "user"}, "status": "finished_successfully"},
    {"id": "a", "author": {"role": "assistant"}, "status": "finished_successfully",
     "end_turn": True, "content": {"parts": ["PONG SEVEN"]}},
]}


def test_first_match_and_nested_field():
    assert api_mode.get_path(KIMI, "messages.[^role=assistant].id") == "a2"
    assert api_mode.get_path(KIMI, "messages.[role=assistant].id") == "a1"
    assert api_mode.get_path(CHATGPT, "messages.[author.role=assistant].id") == "a"


def test_star_maps_and_text_joins():
    value = api_mode.get_path(KIMI, "messages.0.blocks.*.text.content")
    assert value == ["PONG ", "SEVEN"]
    assert api_mode._as_text(value) == "PONG SEVEN"
    assert api_mode.get_path({"a": 1}, "a.*") is None


def test_done_accepts_list_of_conditions():
    done = [{"path": "messages.0.role", "equals": "assistant"},
            {"path": "messages.0.status", "equals": "MESSAGE_STATUS_COMPLETED"}]
    assert api_mode._matches(KIMI, done)
    only_user = {"messages": KIMI["messages"][1:2]}
    assert not api_mode._matches(only_user, done)
    gpt = [{"path": "messages.-1.end_turn", "equals": True}]
    assert api_mode._matches(CHATGPT, gpt)


def test_validate_vars_and_list_done():
    ok = {"poll": {"url": "/x", "done": [{"path": "a", "equals": 1}]},
          "vars": {"token": {"url": "/s", "path": "accessToken"}}}
    assert api_mode.validate_api(ok) == []
    bad = {"poll": {"url": "/x", "done": [{"equals": 1}]}, "vars": {"token": {"url": "/s"}}}
    errs = api_mode.validate_api(bad)
    assert any("api.poll.done" in e for e in errs)
    assert any("api.vars.token" in e for e in errs)


# Z.ai messages/batch: object khoá theo id, câu trả lời ở content_blocks phase=answer.
ZAI = {"data": {"m1": {"role": "assistant", "done": True, "content": None, "content_blocks": [
    {"type": "text", "phase": "thinking", "content": "hmm"},
    {"type": "text", "phase": "answer", "content": "PONG "},
    {"type": "tool", "phase": "tool"},
    {"type": "text", "phase": "answer", "content": "SEVEN"}]}}}


def test_filter_all_and_variable_in_path():
    path = api_mode.fill_path("data.{{msg_id}}.content_blocks.[*phase=answer].content",
                              {"msg_id": "m1"})
    assert path == "data.m1.content_blocks.[*phase=answer].content"
    assert api_mode._as_text(api_mode.get_path(ZAI, path)) == "PONG SEVEN"
    done = [{"path": "data.{{msg_id}}.role", "equals": "assistant"},
            {"path": "data.{{msg_id}}.done", "equals": True}]
    assert api_mode._matches(ZAI, done, {"msg_id": "m1"})
    assert not api_mode._matches(ZAI, done, {"msg_id": "other"})


def test_not_equals_for_business_error_codes():
    fail = {"path": "status_code", "not_equals": 0}
    assert not api_mode._matches({"status_code": 0, "status_desc": "OK"}, fail)
    assert api_mode._matches({"status_code": 712012002}, fail)


def test_refresh_flag_validated():
    api = {"poll": {"url": "/x"}, "vars": {"m": {"url": "/c", "path": "id", "refresh": "yes"}}}
    assert any("refresh" in e for e in api_mode.validate_api(api))


def test_checked_in_api_recipes_validate():
    root = Path(__file__).resolve().parents[2] / "recipes"
    for slug in ("chatgpt-web", "grok-web", "kimi", "qwen-web", "dola", "chat-z-ai"):
        recipe = yaml.safe_load((root / slug / "recipe.yaml").read_text(encoding="utf-8"))
        assert recipe.get("api"), slug
        assert validate_recipe(recipe) == [], slug
