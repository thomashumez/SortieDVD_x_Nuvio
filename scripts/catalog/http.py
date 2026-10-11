from __future__ import annotations

import json
import time
from typing import Optional
from urllib.parse import urlparse

import requests

from .config import (
    GUIDE_RAPIDE_HOST_SUFFIX,
    METADATA_FAST_HOSTS,
    REQUEST_DELAY_SECONDS,
    REQUEST_TIMEOUT,
)
from .utils import log

class HttpMixin:
    GUIDE_RAPIDE_FAILURE_LIMIT = 3

    def request_profile(self, url: str) -> tuple[str, float, int]:
        host = (urlparse(url).hostname or "").lower()
        if host == GUIDE_RAPIDE_HOST_SUFFIX or host.endswith(f".{GUIDE_RAPIDE_HOST_SUFFIX}"):
            return (
                "guide_rapide",
                self.config.guide_rapide_delay_seconds,
                self.config.guide_rapide_request_timeout,
            )
        if host in METADATA_FAST_HOSTS:
            return (
                "metadata_api",
                self.config.metadata_api_delay_seconds,
                self.config.metadata_api_request_timeout,
            )
        return "default", REQUEST_DELAY_SECONDS, REQUEST_TIMEOUT

    def throttle(self, bucket: str, delay_seconds: float) -> None:
        now = time.time()
        last_request_ts = self.last_request_ts_by_bucket.get(bucket, 0.0)
        wait_for = delay_seconds - (now - last_request_ts)
        if wait_for > 0:
            time.sleep(wait_for)

    def fetch_url(self, url: str) -> Optional[str]:
        bucket, delay_seconds, timeout_seconds = self.request_profile(url)
        if bucket == "guide_rapide" and self.guide_rapide_circuit_open:
            return None
        if not self.reserve_request_budget(bucket):
            return None
        self.throttle(bucket, delay_seconds)
        self.last_request_ts_by_bucket[bucket] = time.time()
        try:
            response = self.session.get(url, timeout=timeout_seconds)
            response.raise_for_status()
            response.encoding = response.encoding or "utf-8"
            if bucket == "guide_rapide":
                self.guide_rapide_consecutive_failures = 0
            return response.text
        except requests.RequestException as exc:
            self.log_request_failure(url, exc)
            if bucket == "guide_rapide":
                response = getattr(exc, "response", None)
                status = getattr(response, "status_code", None)
                anti_bot_challenge = self.is_guide_rapide_challenge(exc)
                immediate_block_status = status in {401, 403, 429}
                retryable_server_status = status in {500, 502, 503, 504}
                transport_failure = self.is_transport_failure(exc)

                if anti_bot_challenge:
                    self.guide_rapide_consecutive_failures = 1
                    self.guide_rapide_circuit_open = True
                    log(
                        f"[{self.elapsed()}] Guide-Rapide anti-bot challenge detected "
                        "(HTTP 503); stopping requests for this run"
                    )
                elif retryable_server_status or transport_failure:
                    self.guide_rapide_consecutive_failures += 1
                else:
                    self.guide_rapide_consecutive_failures = 0

                if not anti_bot_challenge and (
                    immediate_block_status
                    or self.guide_rapide_consecutive_failures >= self.GUIDE_RAPIDE_FAILURE_LIMIT
                ):
                    self.guide_rapide_circuit_open = True
                    failure_count = max(self.guide_rapide_consecutive_failures, 1)
                    log(
                        f"[{self.elapsed()}] Guide-Rapide circuit opened after "
                        f"{failure_count} consecutive request failures; "
                        "skipping further Guide-Rapide requests this run"
                    )
            return None

    def fetch_json(
        self,
        url: str,
        params: Optional[dict[str, str]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> Optional[dict]:
        self.last_http_status = None
        bucket, delay_seconds, timeout_seconds = self.request_profile(url)
        if not self.reserve_request_budget(bucket):
            return None
        self.throttle(bucket, delay_seconds)
        self.last_request_ts_by_bucket[bucket] = time.time()
        try:
            response = self.session.get(
                url,
                params=params,
                headers=headers,
                timeout=timeout_seconds,
            )
            self.last_http_status = response.status_code
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, json.JSONDecodeError, ValueError) as exc:
            if isinstance(exc, requests.RequestException):
                response = getattr(exc, "response", None)
                if response is not None:
                    self.last_http_status = response.status_code
                self.log_request_failure(url, exc)
            return None

        if not isinstance(payload, dict):
            return None
        return payload

    def log_request_failure(self, url: str, error: Exception) -> None:
        self.request_failures += 1
        host = (urlparse(url).hostname or "unknown-host").lower()
        response = getattr(error, "response", None)
        status = getattr(response, "status_code", None)
        status_suffix = f", status={status}" if status is not None else ""
        cause_suffix = self.request_failure_cause(error)
        is_guide_rapide_host = (
            host == GUIDE_RAPIDE_HOST_SUFFIX
            or host.endswith(f".{GUIDE_RAPIDE_HOST_SUFFIX}")
        )
        classification_suffix = (
            ", classification=anti_bot_challenge"
            if is_guide_rapide_host and self.is_guide_rapide_challenge(error)
            else ""
        )
        log(
            f"[{self.elapsed()}] Request failed: host={host}, "
            f"error={type(error).__name__}{cause_suffix}{status_suffix}{classification_suffix}"
        )

    @staticmethod
    def is_guide_rapide_challenge(error: Exception) -> bool:
        response = getattr(error, "response", None)
        if getattr(response, "status_code", None) != 503:
            return False

        body = getattr(response, "content", b"")
        if isinstance(body, bytes):
            body = body[:8192].decode("utf-8", errors="ignore")
        else:
            body = str(body)[:8192]
        lowered = body.lower()
        return (
            "__likuid_shield/verify" in lowered
            or "checking that you're not a robot" in lowered
            or "nous vérifions que vous n'êtes pas un robot" in lowered
        )

    @staticmethod
    def request_failure_chain(error: Exception) -> list[BaseException]:
        current: object = error
        chain: list[BaseException] = []
        seen: set[int] = set()

        for _ in range(5):
            if not isinstance(current, BaseException) or id(current) in seen:
                break
            seen.add(id(current))
            chain.append(current)

            nested = getattr(current, "reason", None) or getattr(current, "__cause__", None)
            if nested is None:
                nested = next(
                    (item for item in getattr(current, "args", ()) if isinstance(item, BaseException)),
                    None,
                )
            if not isinstance(nested, BaseException):
                break
            current = nested

        return chain

    @classmethod
    def request_failure_cause(cls, error: Exception) -> str:
        """Expose nested transport failure types without logging URLs or messages."""
        cause_types = [type(item).__name__ for item in cls.request_failure_chain(error)[1:]]
        if not cause_types:
            return ""
        return f", cause={'->'.join(cause_types)}"

    @classmethod
    def is_transport_failure(cls, error: Exception) -> bool:
        transport_error_types = {
            "ConnectTimeoutError",
            "NewConnectionError",
            "NameResolutionError",
            "ReadTimeoutError",
            "ProtocolError",
        }
        return any(
            isinstance(item, (requests.Timeout, requests.ConnectionError))
            or type(item).__name__ in transport_error_types
            for item in cls.request_failure_chain(error)
        )

    def reserve_request_budget(self, bucket: str) -> bool:
        if bucket != "metadata_api":
            return True
        # 0 means unlimited metadata API budget for the run.
        if self.config.max_metadata_api_lookups_per_run <= 0:
            self.metadata_api_requests += 1
            return True
        if self.metadata_api_requests >= self.config.max_metadata_api_lookups_per_run:
            if not self.metadata_budget_warning_emitted:
                log(
                    f"[{self.elapsed()}] Metadata API budget exhausted: "
                    f"{self.config.max_metadata_api_lookups_per_run} requests"
                )
                self.metadata_budget_warning_emitted = True
            return False
        self.metadata_api_requests += 1
        return True
