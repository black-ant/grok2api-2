"""Clash proxy view helpers and the debug lease acquisition entry."""

from typing import Any
from urllib.parse import urlparse
from .clash import (
    ClashProxyCandidate,
)



BundleKey = tuple[str, str]


_DEFAULT_CLEARANCE_ORIGIN = "https://grok.com"


def _clash_mapping(cfg, key: str) -> dict[str, str]:
    getter = getattr(cfg, "get", None)
    value = getter(key, {}) if getter else {}
    if not isinstance(value, dict):
        return {}
    return {
        str(proxy_id): str(kernel).strip()
        for proxy_id, kernel in value.items()
        if str(proxy_id).strip() and str(kernel).strip()
    }


def _clash_speed_results(cfg) -> dict[str, dict[str, Any]]:
    getter = getattr(cfg, 'get', None)
    value = getter('proxy.clash.speed_results', {}) if getter else {}
    if not isinstance(value, dict):
        return {}
    return {
        str(proxy_id): result
        for proxy_id, result in value.items()
        if str(proxy_id).strip() and isinstance(result, dict)
    }


def _clash_egress_ip(results: dict[str, dict[str, Any]], proxy_id: str) -> str:
    result = results.get(proxy_id) or {}
    if result.get('state') != 'alive':
        return ''
    return str(result.get('egress_ip') or '').strip()


def _clash_speed_signature(results: dict[str, dict[str, Any]]) -> tuple:
    return tuple(
        sorted(
            (
                proxy_id,
                tuple(sorted((str(key), str(value)) for key, value in result.items())),
            )
            for proxy_id, result in results.items()
        )
    )


def _clash_proxy_metadata(
    candidate: ClashProxyCandidate,
    kernel: str,
    egress_ip: str,
) -> dict[str, Any]:
    return {
        'proxy_id': candidate.proxy_id,
        'proxy_name': candidate.name,
        'proxy_type': candidate.proxy_type,
        'proxy_server': candidate.server,
        'proxy_port': candidate.port,
        'proxy_kernel': kernel,
        'egress_ip': egress_ip,
    }


def _unique_proxy_ids(values) -> tuple[str, ...]:
    result: list[str] = []
    for value in values or []:
        proxy_id = str(value).strip()
        if proxy_id and proxy_id not in result:
            result.append(proxy_id)
    return tuple(result)


def _clearance_host(clearance_origin: str | None) -> str:
    host = urlparse(clearance_origin or _DEFAULT_CLEARANCE_ORIGIN).hostname
    return (host or "grok.com").lower()


