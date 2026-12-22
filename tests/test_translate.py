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
