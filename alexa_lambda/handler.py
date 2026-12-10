"""Zero-dependency AWS Lambda handler forwarding Alexa Smart Home v3 directives to Home Assist Hub.

Environment variables required in AWS Lambda:
- HOME_ASSIST_BASE_URL: Public HTTPS URL of your Home Assist Hub (e.g. https://hub.yourdomain.com)
- HOME_ASSIST_TIMEOUT_SECONDS: Optional HTTP timeout (default: 7.5)
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from typing import Any


def _extract_bearer_token(event: dict[str, Any]) -> str | None:
    directive = event.get("directive") or {}
    endpoint = directive.get("endpoint") or {}
    payload = directive.get("payload") or {}

    # Standard Alexa directives place OAuth token under endpoint.scope.token,
    # Discovery uses payload.scope.token, and AcceptGrant uses payload.grantee.token.
    scope = endpoint.get("scope") or payload.get("scope") or payload.get("grantee") or {}
    token = scope.get("token")
    return str(token) if token else None


def _build_alexa_error(
    event: dict[str, Any],
    error_type: str,
    message: str,
) -> dict[str, Any]:
    directive = event.get("directive") or {}
    header = directive.get("header") or {}
    endpoint = directive.get("endpoint") or {}

    resp_header: dict[str, Any] = {
        "namespace": "Alexa",
        "name": "ErrorResponse",
        "messageId": str(uuid.uuid4()),
        "payloadVersion": "3",
    }
    if header.get("correlationToken"):
        resp_header["correlationToken"] = header["correlationToken"]

    resp_event: dict[str, Any] = {
        "header": resp_header,
        "payload": {"type": error_type, "message": message},
    }
    if endpoint.get("endpointId"):
        resp_event["endpoint"] = {"endpointId": endpoint["endpointId"]}
    return {"event": resp_event}


def lambda_handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    base_url = os.environ.get("HOME_ASSIST_BASE_URL", "").rstrip("/")
    if not base_url:
        return _build_alexa_error(
            event,
            "INTERNAL_ERROR",
            "HOME_ASSIST_BASE_URL environment variable is not configured.",
        )

    token = _extract_bearer_token(event)
    if not token:
        return _build_alexa_error(
            event,
            "INVALID_AUTHORIZATION_CREDENTIAL",
            "Missing OAuth bearer token in Alexa directive.",
        )

    timeout = float(os.environ.get("HOME_ASSIST_TIMEOUT_SECONDS", "7.5"))
    target_url = f"{base_url}/api/v1/alexa/directives"
    body = json.dumps(event).encode("utf-8")

    req = urllib.request.Request(
        target_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return _build_alexa_error(
                event,
                "EXPIRED_AUTHORIZATION_CREDENTIAL",
                "Home Assist Hub rejected the OAuth token.",
            )
        return _build_alexa_error(
            event,
            "BRIDGE_UNREACHABLE",
            f"Home Assist Hub returned HTTP {exc.code}.",
        )
    except Exception as exc:
        return _build_alexa_error(
            event,
            "BRIDGE_UNREACHABLE",
            f"Could not reach Home Assist Hub: {exc}",
        )
