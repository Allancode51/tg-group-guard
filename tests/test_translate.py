import asyncio
import json

import httpx

from guard.translate import Translator
from test_rules import TRON


def run(text, answer, langs=("zh", "km", "en"), status=200):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(status, json={"choices": [{"message": {"content": answer}}]})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await Translator("http://x/v1/", "k", "m", client).translate(text, list(langs), [])

    return asyncio.run(go()), requests


def test_translates_into_other_languages_only():
    result, requests = run("今天发货", '```json\n{"en": "Shipping today", "km": "ដឹកថ្ងៃនេះ", "zh": "今天发货"}\n```')
    assert result == {"km": "ដឹកថ្ងៃនេះ", "en": "Shipping today"}
    assert '"targets": ["km", "en"]' in requests[0]["messages"][1]["content"]


def test_wallet_never_reaches_the_model_and_comes_back_exact():
    result, requests = run(f"打到 {TRON}", '{"en": "Send to ⟦0⟧"}')
    assert TRON not in json.dumps(requests)
    assert result == {"en": f"Send to {TRON}"}


def test_translation_that_drops_or_invents_an_address_is_discarded():
    assert run(f"打到 {TRON}", '{"en": "Send it"}')[0] == {}
    assert run("打钱给我", '{"en": "Send to %s"}' % TRON)[0] == {}


def test_provider_failures_give_no_translation():
    assert run("你好", "{}", status=500)[0] == {}
    assert run("你好", "抱歉")[0] == {}


def test_nothing_to_do_when_only_target_is_the_source():
    result, requests = run("你好", "{}", langs=("zh",))
    assert result == {} and requests == []


def test_busy_model_falls_back_to_the_next():
    tried = []

    def handler(request):
        tried.append(json.loads(request.content)["model"])
        if tried[-1] == "a":
            return httpx.Response(503)
        if tried[-1] == "b":
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"en": "Hi"}'}}]})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await Translator("http://x/v1", "k", "a, b,c", client).translate("你好", ["en"], [])

    assert asyncio.run(go()) == {"en": "Hi"} and tried == ["a", "b", "c"]


def test_bad_key_is_not_retried():
    result, requests = run("你好", "{}", status=401)
    assert result == {} and len(requests) == 1
