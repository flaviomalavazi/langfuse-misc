import jsonschema
import pytest

from eval_propagator import client as client_mod
from eval_propagator.client import LangfuseClient
from eval_propagator.errors import LangfuseApiError

from . import schema


class Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.content = b"x" if body is not None else b""
        self.text = str(body)

    def json(self):
        return self._body


class Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.headers = {}
        self.auth = None

    def request(self, method, url, params=None, json=None, timeout=None):
        self.requests.append((method, url, dict(params or {}), json))
        return self.responses.pop(0)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda s: None)


def test_cursor_pagination_and_auth():
    s = Session([Resp(200, {"data": [{"id": "a"}], "meta": {"cursor": "c1"}}),
                 Resp(200, {"data": [{"id": "b"}], "meta": {}})])
    c = LangfuseClient("https://cloud.langfuse.com/", "pk", "sk", session=s)
    assert [e["id"] for e in c.list_evaluators()] == ["a", "b"]
    assert s.auth == ("pk", "sk")
    assert s.requests[0][1] == "https://cloud.langfuse.com/api/public/v2/evaluators"
    assert s.requests[1][2]["cursor"] == "c1"


def test_get_retries_on_429_and_5xx():
    s = Session([Resp(429, {}, {"Retry-After": "1"}), Resp(503, {}), Resp(200, {"data": [], "meta": {}})])
    assert LangfuseClient("h", "p", "s", session=s).list_rules() == []
    assert len(s.requests) == 3


def test_post_is_not_retried_on_5xx():
    s = Session([Resp(500, {"message": "boom"})])
    with pytest.raises(LangfuseApiError) as e:
        LangfuseClient("h", "p", "s", session=s).create_rule({"name": "x"})
    assert e.value.status == 500 and len(s.requests) == 1


def test_post_is_retried_on_429():
    s = Session([Resp(429, {}), Resp(200, {"id": "r1"})])
    assert LangfuseClient("h", "p", "s", session=s).create_rule({"name": "x"})["id"] == "r1"


def test_llm_connections_page_pagination():
    s = Session([Resp(200, {"data": [{"provider": "a"}], "meta": {"page": 1, "totalPages": 2}}),
                 Resp(200, {"data": [{"provider": "b"}], "meta": {"page": 2, "totalPages": 2}})])
    assert [c["provider"] for c in LangfuseClient("h", "p", "s", session=s).list_llm_connections()] == ["a", "b"]


def test_schema_validator_rejects_bad_bodies():
    with pytest.raises(jsonschema.ValidationError):
        schema.validate("CreateEvaluatorRequest", {"name": "x", "type": "llm_as_judge", "prompt": "p",
                                                   "outputDefinition": {"minValue": 0}})
    with pytest.raises(jsonschema.ValidationError):
        schema.validate("CreateEvaluationRuleRequest", {"name": "x", "enabled": True, "evaluatorAssignments": [],
                                                       "scoreName": "nope"})
