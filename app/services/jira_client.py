import logging
import random
import time
from typing import Any, Iterator

import httpx

from app.config import get_settings
from app.utils import to_int as to_int_or_none

logger = logging.getLogger(__name__)

# Sub-resources are truncated inside a search response. When the payload says there are
# more than it returned, we fetch the rest from the dedicated endpoint.
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class JiraClient:
    """Jira Cloud REST client with pagination, retry and rate-limit handling.

    Every request goes through `_get`, so retries, backoff and request counting apply
    uniformly. `requests_made` lets a sync run report its API cost.
    """

    def __init__(self) -> None:
        settings = get_settings()
        if not settings.jira_api_configured:
            raise RuntimeError(
                "Jira API not configured: set JIRA_BASE_URL, JIRA_EMAIL and "
                "JIRA_API_TOKEN in .env"
            )
        self._settings = settings
        self._client = httpx.Client(
            base_url=settings.jira_base_url.rstrip("/"),
            auth=(settings.jira_email, settings.jira_api_token),
            headers={"Accept": "application/json"},
            timeout=settings.http_timeout,
            follow_redirects=True,
        )
        self.requests_made = 0

    def __enter__(self) -> "JiraClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _get(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        return self._request("GET", path, params=params)

    def _post(self, path: str, json: dict[str, Any]) -> httpx.Response:
        return self._request("POST", path, json=json)

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """Issue a request with bounded retries.

        Jira answers 429 with a Retry-After header; honouring it is the difference
        between backing off politely and being throttled harder.
        """
        attempts = self._settings.http_max_retries
        for attempt in range(1, attempts + 1):
            self.requests_made += 1
            try:
                response = self._client.request(method, path, params=params, json=json)
            except httpx.TransportError as exc:
                if attempt == attempts:
                    raise
                delay = self._backoff(attempt)
                logger.warning(
                    "%s on %s, retrying in %.1fs (%d/%d)",
                    type(exc).__name__, path, delay, attempt, attempts,
                )
                time.sleep(delay)
                continue

            if response.status_code in _RETRYABLE_STATUS and attempt < attempts:
                delay = self._retry_after(response) or self._backoff(attempt)
                logger.warning(
                    "HTTP %s on %s, retrying in %.1fs (%d/%d)",
                    response.status_code, path, delay, attempt, attempts,
                )
                time.sleep(delay)
                continue

            if response.status_code == 401:
                raise RuntimeError(
                    "Jira rejected the credentials (401). Check JIRA_EMAIL and "
                    "JIRA_API_TOKEN; the token must belong to that email."
                )
            if response.status_code == 403:
                raise RuntimeError(
                    f"Jira denied access to {path} (403). The account may lack "
                    "permission for this project."
                )
            if response.is_error:
                # Jira explains 400s in the body (e.g. a JQL syntax problem). Surfacing it
                # turns an opaque status code into an actionable message.
                raise RuntimeError(
                    f"Jira returned {response.status_code} for {path}: "
                    f"{self._error_detail(response)}"
                )
            return response
        raise RuntimeError(f"Exhausted retries for {path}")

    @staticmethod
    def _error_detail(response: httpx.Response) -> str:
        try:
            body = response.json()
        except ValueError:
            return response.text[:500]
        if isinstance(body, dict):
            messages = body.get("errorMessages") or []
            errors = body.get("errors") or {}
            parts = [*messages, *(f"{k}: {v}" for k, v in errors.items())]
            if parts:
                return "; ".join(str(p) for p in parts)
        return str(body)[:500]

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        value = response.headers.get("Retry-After")
        if not value:
            return None
        try:
            return min(float(value), 300.0)
        except ValueError:
            return None

    @staticmethod
    def _backoff(attempt: int) -> float:
        # Exponential with jitter, so parallel runs do not retry in lockstep.
        return min(2 ** (attempt - 1), 30) + random.uniform(0, 0.5)

    # ---- metadata -------------------------------------------------------------

    def myself(self) -> dict[str, Any]:
        return self._get("/rest/api/3/myself").json()

    def server_info(self) -> dict[str, Any]:
        return self._get("/rest/api/3/serverInfo").json()

    def fields(self) -> list[dict[str, Any]]:
        return self._get("/rest/api/3/field").json()

    def projects(self) -> Iterator[dict[str, Any]]:
        start_at = 0
        while True:
            body = self._get(
                "/rest/api/3/project/search",
                params={"startAt": start_at, "maxResults": 50},
            ).json()
            values = body.get("values") or []
            yield from values
            start_at += len(values)
            if body.get("isLast", True) or not values:
                return

    # ---- issues ---------------------------------------------------------------

    def approximate_count(self, jql: str) -> int | None:
        """Estimated number of issues matching JQL, without fetching any.

        Note this endpoint rejects a bare `order by ...` query, so pass a real clause.
        """
        response = self._post("/rest/api/3/search/approximate-count", {"jql": jql})
        if response.status_code != 200:
            logger.warning("approximate-count returned %s", response.status_code)
            return None
        return to_int_or_none(response.json().get("count"))

    def search(
        self,
        jql: str,
        *,
        page_size: int = 100,
        fields: str = "*all",
        expand: str | None = "changelog",
    ) -> Iterator[dict[str, Any]]:
        """Yield issues matching JQL, following the cursor-based pagination.

        The older offset-based /rest/api/3/search endpoint now returns 410 Gone on Jira
        Cloud, so /search/jql is the only option.
        """
        next_page_token: str | None = None
        while True:
            params: dict[str, Any] = {"jql": jql, "maxResults": page_size, "fields": fields}
            if expand:
                params["expand"] = expand
            if next_page_token:
                params["nextPageToken"] = next_page_token

            response = self._get("/rest/api/3/search/jql", params=params)
            body = response.json()
            issues = body.get("issues") or []
            yield from issues
            next_page_token = body.get("nextPageToken")
            if not next_page_token or not issues:
                return

    def issue_keys(self, jql: str, *, page_size: int = 100) -> Iterator[str]:
        """Just the keys, for cheap reconciliation of deletions."""
        for issue in self.search(jql, page_size=page_size, fields="key", expand=None):
            key = issue.get("key")
            if key:
                yield key

    # ---- sub-resources --------------------------------------------------------

    def changelog(self, issue_key: str, *, page_size: int = 100) -> Iterator[dict[str, Any]]:
        start_at = 0
        while True:
            body = self._get(
                f"/rest/api/3/issue/{issue_key}/changelog",
                params={"startAt": start_at, "maxResults": page_size},
            ).json()
            values = body.get("values") or []
            yield from values
            start_at += len(values)
            if body.get("isLast", True) or not values:
                return

    def comments(self, issue_key: str, *, page_size: int = 100) -> Iterator[dict[str, Any]]:
        start_at = 0
        while True:
            body = self._get(
                f"/rest/api/3/issue/{issue_key}/comment",
                params={"startAt": start_at, "maxResults": page_size},
            ).json()
            values = body.get("comments") or []
            yield from values
            start_at += len(values)
            if not values or start_at >= body.get("total", 0):
                return

    def worklogs(self, issue_key: str, *, page_size: int = 100) -> Iterator[dict[str, Any]]:
        start_at = 0
        while True:
            body = self._get(
                f"/rest/api/3/issue/{issue_key}/worklog",
                params={"startAt": start_at, "maxResults": page_size},
            ).json()
            values = body.get("worklogs") or []
            yield from values
            start_at += len(values)
            if not values or start_at >= body.get("total", 0):
                return
