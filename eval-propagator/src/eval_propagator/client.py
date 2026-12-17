"""Thin client for the Langfuse public API endpoints the propagator uses.

Endpoints (Langfuse public API, Basic auth with a project's public/secret key pair):

    GET/POST         /api/public/v2/evaluators
    GET/PATCH/DELETE /api/public/v2/evaluators/{id}
    GET              /api/public/v2/evaluators/{id}/versions
    GET/POST         /api/public/v2/evaluation-rules
    GET/PATCH/DELETE /api/public/v2/evaluation-rules/{id}
    GET              /api/public/llm-connections
"""

from __future__ import annotations

import logging
import random
import time
from typing import Any, Iterator, Optional, Protocol

import requests

from . import __version__
from .errors import LangfuseApiError

log = logging.getLogger(__name__)

RETRY_STATUSES = {429, 500, 502, 503, 504}


class LangfuseApi(Protocol):
    """Interface the planner and executor depend on (the real client and the test fake both implement it)."""

    def list_evaluators(self) -> list[dict[str, Any]]: ...
    def create_evaluator(self, body: dict[str, Any]) -> dict[str, Any]: ...
    def update_evaluator(self, evaluator_id: str, body: dict[str, Any]) -> dict[str, Any]: ...
    def delete_evaluator(self, evaluator_id: str) -> dict[str, Any]: ...
    def list_evaluator_versions(self, evaluator_id: str) -> list[dict[str, Any]]: ...
    def list_rules(self) -> list[dict[str, Any]]: ...
    def create_rule(self, body: dict[str, Any]) -> dict[str, Any]: ...
    def update_rule(self, rule_id: str, body: dict[str, Any]) -> dict[str, Any]: ...
    def delete_rule(self, rule_id: str) -> dict[str, Any]: ...
    def list_llm_connections(self) -> list[dict[str, Any]]: ...


class LangfuseClient:
    def __init__(
        self,
        host: str,
        public_key: str,
        secret_key: str,
        timeout: float = 30.0,
        max_retries: int = 5,
        session: Optional[requests.Session] = None,
    ):
        self.host = host.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = session or requests.Session()
        self.session.auth = (public_key, secret_key)
        self.session.headers.update(
            {"Content-Type": "application/json", "User-Agent": f"eval-propagator/{__version__}"}
        )

    # ------------------------------------------------------------------ transport

    def _request(self, method: str, path: str, *, params=None, json=None) -> Any:
        url = f"{self.host}{path}"
        # A POST that failed with a 5xx or a dropped connection may still have created the object,
        # so creates are only retried when Langfuse rejected them up front (429 / connect failure).
        idempotent = method != "POST"
        retry_statuses = RETRY_STATUSES if idempotent else {429}
        for attempt in range(self.max_retries + 1):
            try:
                resp = self.session.request(method, url, params=params, json=json, timeout=self.timeout)
            except requests.RequestException as e:
                retryable = idempotent or isinstance(e, requests.ConnectionError) and not isinstance(
                    e, requests.exceptions.ReadTimeout
                )
                if attempt >= self.max_retries or not retryable:
                    raise LangfuseApiError(method, path, 0, str(e)) from e
                self._sleep(attempt, None)
                continue
            if resp.status_code in retry_statuses and attempt < self.max_retries:
                self._sleep(attempt, resp.headers.get("Retry-After"))
                continue
            if resp.status_code >= 400:
                raise LangfuseApiError(method, path, resp.status_code, resp.text)
            if not resp.content:
                return {}
            return resp.json()
        raise AssertionError("unreachable")

    @staticmethod
    def _sleep(attempt: int, retry_after: Optional[str]) -> None:
        delay: float
        try:
            delay = float(retry_after) if retry_after else 0.0
        except ValueError:
            delay = 0.0
        if delay <= 0:
            delay = min(30.0, 0.5 * (2**attempt)) * (0.8 + 0.4 * random.random())
        log.debug("retrying in %.1fs", delay)
        time.sleep(delay)

    def _cursor_pages(self, path: str, params: Optional[dict] = None) -> Iterator[dict[str, Any]]:
        params = dict(params or {})
        params.setdefault("limit", 100)
        while True:
            page = self._request("GET", path, params=params)
            yield from page.get("data", [])
            cursor = (page.get("meta") or {}).get("cursor")
            if not cursor:
                return
            params["cursor"] = cursor

    # ------------------------------------------------------------------ evaluators

    def list_evaluators(self) -> list[dict[str, Any]]:
        return list(self._cursor_pages("/api/public/v2/evaluators"))

    def create_evaluator(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/public/v2/evaluators", json=body)

    def update_evaluator(self, evaluator_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/api/public/v2/evaluators/{evaluator_id}", json=body)

    def delete_evaluator(self, evaluator_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/public/v2/evaluators/{evaluator_id}")

    def list_evaluator_versions(self, evaluator_id: str) -> list[dict[str, Any]]:
        return list(self._cursor_pages(f"/api/public/v2/evaluators/{evaluator_id}/versions"))

    # ------------------------------------------------------------------ rules

    def list_rules(self) -> list[dict[str, Any]]:
        return list(self._cursor_pages("/api/public/v2/evaluation-rules"))

    def create_rule(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/public/v2/evaluation-rules", json=body)

    def update_rule(self, rule_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/api/public/v2/evaluation-rules/{rule_id}", json=body)

    def delete_rule(self, rule_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/public/v2/evaluation-rules/{rule_id}")

    # ------------------------------------------------------------------ llm connections

    def list_llm_connections(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            resp = self._request("GET", "/api/public/llm-connections", params={"page": page, "limit": 100})
            out.extend(resp.get("data", []))
            meta = resp.get("meta") or {}
            if page >= int(meta.get("totalPages") or 1):
                return out
            page += 1
