"""A small client for the Lambda Cloud API (https://cloud.lambda.com/api/v1), stdlib only.

The API key goes out only in the Authorization: Bearer header; it is never put in a URL, a body, a log or an error.
Requests are paced (MIN_GAP between any two, LAUNCH_GAP before a launch) across every thread that shares a client, and a
429 waits RATE_WAITS before it gives up. An instance is returned without jupyter_token and jupyter_url: they are never
copied.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from typing import Optional

# Cloudflare in front of the API answers urllib's default User-Agent with a 403, so every request names the app.
USER_AGENT = "Klassify (desktop)"
DEFAULT_BASE = "https://cloud.lambda.com/api/v1"
MIN_GAP = 1.0
LAUNCH_GAP = 12.0
RATE_WAITS = (2, 4, 8, 16, 30)
FALLBACK_GB = {"B200": 180, "GH200": 96, "H100": 80, "A100": 40, "A6000": 48, "A10": 24, "RTX 6000": 24}
NO_BF16 = re.compile(r"V100|Quadro RTX 6000")


def base_url() -> str:
    return os.environ.get("KLASS_LAMBDA_BASE_URL") or DEFAULT_BASE


class LambdaError(Exception):
    """code: key_rejected | blocked | no_capacity | quota | rate_limited | unreachable | not_found | lambda_error."""

    def __init__(self, code: str, message: str = "", status: Optional[int] = None):
        super().__init__(message or code)
        self.code = code
        self.status = status


def gpu_memory_gb(description: str) -> Optional[int]:
    m = re.search(r"\((\d+)\s*GB", description or "")
    if m:
        return int(m.group(1))
    for key in sorted(FALLBACK_GB, key=len, reverse=True):
        if key in (description or ""):
            return FALLBACK_GB[key]
    return None


def _short_gpu(description: str) -> str:
    name = description.split(" (")[0].strip()
    if name.startswith("RTX ") and name[4:5] == "A":
        name = name[4:]
    return name


def _ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return None


def _code_for(status: Optional[int], api_code: str) -> str:
    if api_code == "global/invalid-api-key" or status == 401:
        return "key_rejected"
    if status == 403:  # the API's own auth error carries a code; a bare 403 is the CDN in front of it
        return "key_rejected" if api_code.startswith("global/") else "blocked"
    if api_code == "instance-operations/launch/insufficient-capacity":
        return "no_capacity"
    if api_code == "global/quota-exceeded":
        return "quota"
    if status == 404 or api_code == "global/object-does-not-exist":
        return "not_found"
    return "lambda_error"


def _instance(raw: dict) -> dict:
    tags = {t.get("key"): t.get("value") for t in (raw.get("tags") or []) if isinstance(t, dict)}
    itype = raw.get("instance_type")
    itype = itype.get("name") if isinstance(itype, dict) else itype
    kind = raw.get("instance_type") if isinstance(raw.get("instance_type"), dict) else {}
    desc = kind.get("gpu_description") or kind.get("description") or ""
    region = raw.get("region")
    region = region.get("name") if isinstance(region, dict) else region
    return {"id": raw.get("id"), "status": raw.get("status"), "ip": raw.get("ip"), "region": region,
            "instance_type": itype, "gpu": _short_gpu(desc) if desc else None,
            "price_cents_per_hour": kind.get("price_cents_per_hour"), "first_healthy": raw.get("first_healthy"),
            "tags": tags, "name": raw.get("name")}


class LambdaClient:
    def __init__(self, key: str, *, base: Optional[str] = None, timeout: float = 25.0, sleep=time.sleep,
                 clock=time.monotonic):
        self._key = key
        self._base = (base or base_url()).rstrip("/")
        self._timeout = timeout
        self._sleep = sleep
        self._clock = clock
        self._last_request: Optional[float] = None
        self._last_launch: Optional[float] = None
        self._pace_lock = threading.Lock()  # the launch workers, the monitor and terminate() share one client

    def _pace(self, launch: bool) -> None:
        """Wait for this request's turn. One thread at a time: a second waits here until the first has slept and taken
        its timestamp, then paces from it. The lock guards only these two timestamps."""
        with self._pace_lock:
            now = self._clock()
            wait = 0.0
            if self._last_request is not None:
                wait = max(wait, self._last_request + MIN_GAP - now)
            if launch and self._last_launch is not None:
                wait = max(wait, self._last_launch + LAUNCH_GAP - now)
            if wait > 0:
                self._sleep(wait)
            now = self._clock()
            self._last_request = now
            if launch:
                self._last_launch = now

    def _once(self, method: str, path: str, body):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self._base + path, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self._key)
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            ctx = _ssl_context() if self._base.startswith("https") else None
            with urllib.request.urlopen(req, timeout=self._timeout, context=ctx) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as e:
            raw, status = e.read(), e.code
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
            # HTTPException: a response cut short (IncompleteRead) or malformed is no answer either
            raise LambdaError("unreachable", "Lambda Cloud에 연결할 수 없습니다.") from e
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            payload = {}
        return status, payload

    def _request(self, method: str, path: str, body=None, *, launch: bool = False):
        waits = list(RATE_WAITS)
        first = True
        while True:
            self._pace(launch and first)  # the launch gap once: a 429's own waits pace the retries of the same launch
            first = False
            status, payload = self._once(method, path, body)
            err = payload.get("error") if isinstance(payload, dict) else None
            api_code = err.get("code", "") if isinstance(err, dict) else ""
            if status == 429 or api_code == "global/rate-limited" or "rate-limited" in api_code:
                if not waits:
                    raise LambdaError("rate_limited", "Lambda Cloud 요청 한도에 걸렸습니다.", status)
                self._sleep(waits.pop(0))
                continue
            if status >= 400:
                message = err.get("message", "") if isinstance(err, dict) else ""
                if status == 403 and not api_code:
                    message = "Lambda Cloud가 요청을 막았습니다."
                raise LambdaError(_code_for(status, api_code), str(message)[:300], status)
            return payload.get("data") if isinstance(payload, dict) else None

    def instance_types(self) -> list:
        data = self._request("GET", "/instance-types") or {}
        out = []
        for entry in data.values():
            t = entry.get("instance_type") or {}
            desc = t.get("gpu_description") or t.get("description") or ""
            specs = t.get("specs") or {}
            out.append({
                "name": t.get("name"), "description": desc, "gpu": _short_gpu(desc),
                "gpus": specs.get("gpus", 1), "gpu_memory_gb": gpu_memory_gb(desc),
                "bf16": not NO_BF16.search(desc), "arch": "arm64" if "GH200" in desc else "x86_64",
                "price_cents_per_hour": t.get("price_cents_per_hour"),
                "regions": [r.get("name") for r in (entry.get("regions_with_capacity_available") or [])],
            })
        out.sort(key=lambda x: (x["price_cents_per_hour"] or 0, x["name"] or ""))
        return out

    def launch(self, *, region: str, instance_type: str, ssh_key_name: str, name: str, tags: dict, user_data: str,
               image_family: str = "lambda-stack-24-04") -> str:
        body = {"region_name": region, "instance_type_name": instance_type, "ssh_key_names": [ssh_key_name],
                "name": name, "image": {"family": image_family},
                "tags": [{"key": k, "value": v} for k, v in tags.items()], "user_data": user_data}
        data = self._request("POST", "/instance-operations/launch", body, launch=True) or {}
        ids = data.get("instance_ids") or []
        if not ids:
            raise LambdaError("lambda_error", "Lambda Cloud가 인스턴스를 만들지 않았습니다.")
        return ids[0]

    def instance(self, instance_id: str) -> Optional[dict]:
        try:
            data = self._request("GET", "/instances/" + instance_id)
        except LambdaError as e:
            if e.code == "not_found":
                return None
            raise
        return _instance(data or {})

    def instances(self) -> list:
        return [_instance(i) for i in (self._request("GET", "/instances") or [])]

    def terminate(self, instance_ids: list) -> None:
        self._request("POST", "/instance-operations/terminate", {"instance_ids": list(instance_ids)})

    def ensure_ssh_key(self, name: str, public_key: str) -> None:
        for k in self._request("GET", "/ssh-keys") or []:
            if k.get("name") == name:
                if (k.get("public_key") or "").strip() == public_key.strip():
                    return
                self._request("DELETE", "/ssh-keys/" + str(k.get("id")))
                break
        self._request("POST", "/ssh-keys", {"name": name, "public_key": public_key})
