"""Kernel config builders (xray / sing-box / mihomo) for proxy bridges."""

from __future__ import annotations
from typing import Any



class KernelBridgeError(RuntimeError):
    """Raised when a local proxy-core bridge cannot be started."""


def _text(node: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = node.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _int(node: dict[str, Any], *keys: str) -> int:
    for key in keys:
        value = node.get(key)
        try:
            parsed = int(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if 1 <= parsed <= 65535:
            return parsed
    return 0


def _bool(node: dict[str, Any], *keys: str) -> bool:
    for key in keys:
        value = node.get(key)
        if isinstance(value, bool):
            return value
        if str(value or "").strip().lower() in {"1", "true", "yes", "on"}:
            return True
    return False


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    return []


def _node_name(node: dict[str, Any]) -> str:
    return _text(node, "name") or "proxy-node"


def _server(node: dict[str, Any]) -> tuple[str, int]:
    server = _text(node, "server")
    port = _int(node, "port")
    if not server or not port:
        raise KernelBridgeError("节点缺少有效的 server 或 port")
    return server, port


def _sni(node: dict[str, Any]) -> str:
    return _text(node, "sni", "servername", "server-name")


def _tls_enabled(node: dict[str, Any]) -> bool:
    return _bool(node, "tls") or bool(_mapping(node.get("reality-opts")))


def _transport_options(node: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    network = _text(node, "network").lower() or "tcp"
    if network == "ws":
        ws_options = _mapping(node.get("ws-opts"))
        headers = _mapping(ws_options.get("headers"))
        if not headers:
            host = _text(node, "ws-host", "host")
            headers = {"Host": host} if host else {}
        return "ws", {
            "path": str(ws_options.get("path") or _text(node, "ws-path") or "/"),
            "headers": headers,
        }
    if network == "grpc":
        grpc_options = _mapping(node.get("grpc-opts"))
        service_name = _text(
            grpc_options,
            "grpc-service-name",
            "service-name",
            "serviceName",
        ) or _text(node, "grpc-service-name", "service-name", "serviceName")
        return "grpc", {"serviceName": service_name} if service_name else {}
    if network in {"http", "h2"}:
        http_options = _mapping(node.get("h2-opts"))
        hosts = _strings(http_options.get("host")) or _strings(node.get("host"))
        return "http", {
            "path": str(http_options.get("path") or _text(node, "path") or "/"),
            "host": hosts,
        }
    return network, {}


def _xray_stream(node: dict[str, Any]) -> dict[str, Any]:
    network, transport = _transport_options(node)
    stream: dict[str, Any] = {"network": network}
    if network == "ws":
        stream["wsSettings"] = {
            "path": transport.get("path", "/"),
            "headers": transport.get("headers", {}),
        }
    elif network == "grpc" and transport:
        stream["grpcSettings"] = transport
    elif network == "http":
        stream["httpSettings"] = transport

    reality = _mapping(node.get("reality-opts"))
    sni = _sni(node)
    fingerprint = _text(node, "client-fingerprint") or "chrome"
    if reality:
        reality_settings: dict[str, Any] = {
            "show": False,
            "fingerprint": fingerprint,
            "spiderX": _text(node, "spider-x", "spiderX") or "/",
        }
        if sni:
            reality_settings["serverName"] = sni
        public_key = _text(reality, "public-key", "public_key")
        short_id = _text(reality, "short-id", "short_id")
        if public_key:
            reality_settings["publicKey"] = public_key
        if short_id:
            reality_settings["shortId"] = short_id
        stream["security"] = "reality"
        stream["realitySettings"] = reality_settings
    elif _tls_enabled(node):
        tls_settings: dict[str, Any] = {
            "allowInsecure": _bool(node, "skip-cert-verify")
        }
        if sni:
            tls_settings["serverName"] = sni
        alpn = _strings(node.get("alpn"))
        if alpn:
            tls_settings["alpn"] = alpn
        if fingerprint:
            tls_settings["fingerprint"] = fingerprint
        stream["security"] = "tls"
        stream["tlsSettings"] = tls_settings
    return stream


def _xray_outbound(node: dict[str, Any]) -> dict[str, Any]:
    proxy_type = _text(node, "type").lower()
    server, port = _server(node)
    if proxy_type == "vless":
        user: dict[str, Any] = {
            "id": _text(node, "uuid"),
            "encryption": "none",
        }
        flow = _text(node, "flow")
        if flow:
            user["flow"] = flow
        outbound = {
            "protocol": "vless",
            "tag": "proxy-out",
            "settings": {"vnext": [{"address": server, "port": port, "users": [user]}]},
        }
    elif proxy_type == "vmess":
        user = {
            "id": _text(node, "uuid"),
            "security": _text(node, "cipher") or "auto",
            "alterId": int(node.get("alterId") or node.get("alter-id") or 0),
        }
        outbound = {
            "protocol": "vmess",
            "tag": "proxy-out",
            "settings": {"vnext": [{"address": server, "port": port, "users": [user]}]},
        }
    elif proxy_type == "trojan":
        server_config: dict[str, Any] = {
            "address": server,
            "port": port,
            "password": _text(node, "password"),
        }
        flow = _text(node, "flow")
        if flow:
            server_config["flow"] = flow
        outbound = {
            "protocol": "trojan",
            "tag": "proxy-out",
            "settings": {"servers": [server_config]},
        }
    elif proxy_type in {"ss", "shadowsocks"}:
        server_config = {
            "address": server,
            "port": port,
            "method": _text(node, "cipher", "method"),
            "password": _text(node, "password"),
        }
        plugin = _text(node, "plugin")
        if plugin:
            server_config["plugin"] = plugin
            plugin_opts = _mapping(node.get("plugin-opts"))
            if plugin_opts:
                server_config["pluginOpts"] = plugin_opts
        outbound = {
            "protocol": "shadowsocks",
            "tag": "proxy-out",
            "settings": {"servers": [server_config]},
        }
    else:
        raise KernelBridgeError(f"Xray 不支持 Clash 节点类型：{proxy_type or '未知'}")

    outbound["streamSettings"] = _xray_stream(node)
    return outbound


def build_xray_config(node: dict[str, Any], port: int) -> dict[str, Any]:
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "tag": "socks-in",
                "listen": "127.0.0.1",
                "port": port,
                "protocol": "socks",
                "settings": {"udp": True},
                "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"]},
            }
        ],
        "outbounds": [
            _xray_outbound(node),
            {"protocol": "freedom", "tag": "direct"},
            {"protocol": "blackhole", "tag": "block"},
        ],
        "routing": {
            "domainStrategy": "AsIs",
            "rules": [{"type": "field", "inboundTag": ["socks-in"], "outboundTag": "proxy-out"}],
        },
    }


def _sing_box_tls(node: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
    reality = _mapping(node.get("reality-opts"))
    tls: dict[str, Any] = {
        "enabled": force or _tls_enabled(node),
        "insecure": _bool(node, "skip-cert-verify"),
    }
    sni = _sni(node)
    if sni:
        tls["server_name"] = sni
    fingerprint = _text(node, "client-fingerprint")
    if fingerprint:
        tls["utls"] = {"enabled": True, "fingerprint": fingerprint}
    if reality:
        reality_config: dict[str, Any] = {"enabled": True}
        public_key = _text(reality, "public-key", "public_key")
        short_id = _text(reality, "short-id", "short_id")
        if public_key:
            reality_config["public_key"] = public_key
        if short_id:
            reality_config["short_id"] = short_id
        tls["reality"] = reality_config
    alpn = _strings(node.get("alpn"))
    if alpn:
        tls["alpn"] = alpn
    return tls


def _sing_box_transport(node: dict[str, Any]) -> dict[str, Any] | None:
    network, transport = _transport_options(node)
    if network == "ws":
        result: dict[str, Any] = {"type": "ws", "path": transport.get("path", "/")}
        if transport.get("headers"):
            result["headers"] = transport["headers"]
        return result
    if network == "grpc":
        return {"type": "grpc", "service_name": transport.get("serviceName", "")}
    return None


def _sing_box_outbound(node: dict[str, Any]) -> dict[str, Any]:
    proxy_type = _text(node, "type").lower()
    server, port = _server(node)
    if proxy_type == "vless":
        outbound: dict[str, Any] = {
            "type": "vless",
            "tag": "proxy-out",
            "server": server,
            "server_port": port,
            "uuid": _text(node, "uuid"),
        }
        flow = _text(node, "flow")
        if flow:
            outbound["flow"] = flow
    elif proxy_type == "vmess":
        outbound = {
            "type": "vmess",
            "tag": "proxy-out",
            "server": server,
            "server_port": port,
            "uuid": _text(node, "uuid"),
            "security": _text(node, "cipher") or "auto",
            "alter_id": int(node.get("alterId") or node.get("alter-id") or 0),
        }
    elif proxy_type == "trojan":
        outbound = {
            "type": "trojan",
            "tag": "proxy-out",
            "server": server,
            "server_port": port,
            "password": _text(node, "password"),
        }
    elif proxy_type in {"ss", "shadowsocks"}:
        if _text(node, "plugin"):
            raise KernelBridgeError("sing-box 当前不接受带插件的 Shadowsocks Clash 节点")
        outbound = {
            "type": "shadowsocks",
            "tag": "proxy-out",
            "server": server,
            "server_port": port,
            "method": _text(node, "cipher", "method"),
            "password": _text(node, "password"),
        }
    elif proxy_type in {"hysteria", "hysteria2", "tuic", "anytls"}:
        outbound = {
            "type": proxy_type,
            "tag": "proxy-out",
            "server": server,
            "server_port": port,
        }
        if proxy_type == "hysteria":
            outbound["auth_str"] = _text(node, "auth-str", "auth_str", "auth", "password")
        elif proxy_type == "hysteria2":
            outbound["password"] = _text(node, "password")
        elif proxy_type == "tuic":
            outbound["uuid"] = _text(node, "uuid")
            outbound["password"] = _text(node, "password")
        else:
            outbound["password"] = _text(node, "password")
    else:
        raise KernelBridgeError(f"sing-box 不支持 Clash 节点类型：{proxy_type or '未知'}")

    if proxy_type in {"vless", "vmess", "trojan", "hysteria", "hysteria2", "tuic", "anytls"}:
        outbound["tls"] = _sing_box_tls(
            node,
            force=proxy_type in {"hysteria", "hysteria2", "tuic", "anytls"},
        )
    transport = _sing_box_transport(node)
    if transport:
        outbound["transport"] = transport
    return outbound


def build_sing_box_config(node: dict[str, Any], port: int) -> dict[str, Any]:
    return {
        "log": {"level": "warn"},
        "inbounds": [
            {
                "type": "mixed",
                "tag": "socks-in",
                "listen": "127.0.0.1",
                "listen_port": port,
            }
        ],
        "outbounds": [
            _sing_box_outbound(node),
            {"type": "direct", "tag": "direct"},
        ],
        "route": {"final": "proxy-out", "auto_detect_interface": True},
    }


def build_mihomo_config(node: dict[str, Any], port: int) -> dict[str, Any]:
    node_copy = dict(node)
    name = _node_name(node_copy)
    node_copy["name"] = name
    return {
        "mixed-port": port,
        "allow-lan": False,
        "bind-address": "127.0.0.1",
        "mode": "rule",
        "log-level": "warning",
        "ipv6": True,
        "proxies": [node_copy],
        "proxy-groups": [{"name": "proxy-out", "type": "select", "proxies": [name]}],
        "rules": ["MATCH,proxy-out"],
    }
