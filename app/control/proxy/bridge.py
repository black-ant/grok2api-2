"""Proxy kernel bridge manager — runs and supervises local kernel processes."""

from __future__ import annotations
import asyncio
import atexit
import hashlib
import json
import os
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import yaml
from app.platform.logging.logger import logger
from app.platform.config.snapshot import get_config
from app.platform.paths import data_path
from .clash import ClashProxyCandidate
from .kernels import (
    KERNEL_MIHOMO,
    KERNEL_NATIVE,
    KERNEL_SING_BOX,
    KERNEL_XRAY,
    ProxyKernelManager,
    normalize_kernel,
)

from .bridge_configs import KernelBridgeError, build_mihomo_config, build_sing_box_config, build_xray_config


@dataclass
class _RunningBridge:
    key: str
    kernel: str
    port: int
    process: subprocess.Popen[Any]
    workdir: Path
    log_path: Path
    last_used: float


class ProxyKernelBridgeManager:
    """Starts and reuses one local SOCKS bridge per node and kernel."""

    def __init__(self, kernel_manager: ProxyKernelManager | None = None) -> None:
        self.kernel_manager = kernel_manager or ProxyKernelManager()
        self._bridges: dict[str, _RunningBridge] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def work_root(self) -> Path:
        configured = get_config().get_str("proxy.kernels.work_directory", "").strip()
        if configured:
            path = Path(configured).expanduser()
            return path if path.is_absolute() else Path.cwd() / path
        return data_path("proxy-bridges")

    def statuses(self):
        return self.kernel_manager.statuses()

    def choose_kernel(
        self, candidate: ClashProxyCandidate, preferred: str | None = None
    ) -> str:
        normalized = normalize_kernel(preferred)
        supported = tuple(candidate.kernels)
        if normalized:
            if normalized not in supported:
                raise KernelBridgeError(
                    f"节点 {candidate.name} 不支持 {normalized} 内核"
                )
            return normalized
        if KERNEL_NATIVE in supported:
            return KERNEL_NATIVE
        for kernel in supported:
            if self.kernel_manager.status(kernel).installed:
                return kernel
        if supported:
            return supported[0]
        raise KernelBridgeError(f"节点 {candidate.name} 没有可用的代理内核")

    async def ensure_candidate(
        self,
        candidate: ClashProxyCandidate,
        preferred: str | None = None,
        *,
        auto_download: bool = False,
    ) -> tuple[str, str]:
        kernel = self.choose_kernel(candidate, preferred)
        if kernel == KERNEL_NATIVE:
            if not candidate.proxy_url:
                raise KernelBridgeError("原生代理 URL 为空")
            return candidate.proxy_url, kernel
        if not candidate.raw_node:
            raise KernelBridgeError("节点原始配置为空，无法生成内核配置")
        try:
            binary = await self.kernel_manager.ensure(kernel, auto_download=auto_download)
        except RuntimeError as exc:
            raise KernelBridgeError(str(exc)) from exc
        key = self._bridge_key(candidate, kernel)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            running = self._bridges.get(key)
            if running and await self._is_ready(running):
                running.last_used = time.time()
                return f"socks5://127.0.0.1:{running.port}", kernel
            if running:
                self._forget_bridge(key, running)
            try:
                bridge = await self._launch(
                    key,
                    kernel,
                    binary,
                    candidate.raw_node,
                )
            except Exception:
                raise
            self._bridges[key] = bridge
            return f"socks5://127.0.0.1:{bridge.port}", kernel

    def stop_candidate(self, candidate: ClashProxyCandidate, kernel: str | None = None) -> None:
        if kernel:
            keys = [self._bridge_key(candidate, normalize_kernel(kernel))]
        else:
            prefix = self._candidate_prefix(candidate)
            keys = [key for key in self._bridges if key.startswith(prefix)]
        for key in keys:
            bridge = self._bridges.pop(key, None)
            if bridge:
                self._terminate(bridge.process)

    def stop_all(self) -> None:
        bridges = list(self._bridges.values())
        self._bridges.clear()
        for bridge in bridges:
            self._terminate(bridge.process)

    def _candidate_prefix(self, candidate: ClashProxyCandidate) -> str:
        raw = candidate.raw_node or {
            "id": candidate.proxy_id,
            "name": candidate.name,
            "type": candidate.proxy_type,
            "server": candidate.server,
            "port": candidate.port,
        }
        digest = hashlib.sha256(
            json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        return f"{digest[:24]}-"

    def _bridge_key(self, candidate: ClashProxyCandidate, kernel: str) -> str:
        return f"{self._candidate_prefix(candidate)}{kernel}"

    async def _launch(
        self,
        key: str,
        kernel: str,
        binary: Path,
        node: dict[str, Any],
    ) -> _RunningBridge:
        port = self._free_port()
        workdir = self.work_root / kernel / key
        workdir.mkdir(parents=True, exist_ok=True)
        config_path = workdir / self._config_name(kernel)
        if kernel == KERNEL_XRAY:
            config = build_xray_config(node, port)
            config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        elif kernel == KERNEL_SING_BOX:
            config = build_sing_box_config(node, port)
            config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        elif kernel == KERNEL_MIHOMO:
            config = build_mihomo_config(node, port)
            config_path.write_text(
                yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8"
            )
        else:
            raise KernelBridgeError(f"不支持的代理内核：{kernel}")
        try:
            config_path.chmod(0o600)
        except OSError:
            pass
        log_path = workdir / "bridge.log"
        command = self._command(kernel, binary, config_path, workdir)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            with log_path.open("ab") as log_file:
                process = subprocess.Popen(
                    command,
                    cwd=str(workdir),
                    stdin=subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                )
        except OSError as exc:
            raise KernelBridgeError(f"{kernel} 内核启动失败：{exc}") from exc
        bridge = _RunningBridge(key, kernel, port, process, workdir, log_path, time.time())
        try:
            await self._wait_ready(bridge)
        except Exception as exc:
            self._terminate(process)
            detail = self._log_tail(log_path)
            suffix = f"；日志：{detail}" if detail else ""
            raise KernelBridgeError(f"{kernel} 内核未就绪：{exc}{suffix}") from exc
        logger.info(
            "proxy kernel bridge started: kernel={} port={} pid={}",
            kernel,
            port,
            process.pid,
        )
        return bridge

    @staticmethod
    def _config_name(kernel: str) -> str:
        return {
            KERNEL_XRAY: "xray-config.json",
            KERNEL_SING_BOX: "singbox-config.json",
            KERNEL_MIHOMO: "mihomo-config.yaml",
        }[kernel]

    @staticmethod
    def _command(kernel: str, binary: Path, config: Path, workdir: Path) -> list[str]:
        if kernel == KERNEL_MIHOMO:
            return [str(binary), "-d", str(workdir), "-f", str(config)]
        return [str(binary), "run", "-c", str(config)]

    @staticmethod
    def _free_port() -> int:
        last_error: OSError | None = None
        exclusive_option = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        for _ in range(128):
            tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                if exclusive_option is not None:
                    tcp_sock.setsockopt(socket.SOL_SOCKET, exclusive_option, 1)
                    udp_sock.setsockopt(socket.SOL_SOCKET, exclusive_option, 1)
                tcp_sock.bind(("127.0.0.1", 0))
                port = int(tcp_sock.getsockname()[1])
                udp_sock.bind(("127.0.0.1", port))
                return port
            except OSError as exc:
                last_error = exc
            finally:
                tcp_sock.close()
                udp_sock.close()
        detail = f": {last_error}" if last_error else ""
        raise KernelBridgeError(
            f"无法分配同时支持 TCP/UDP 的本地代理端口{detail}"
        )

    async def _is_ready(self, bridge: _RunningBridge) -> bool:
        if bridge.process.poll() is not None:
            return False
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", bridge.port), timeout=0.5
            )
            del reader
            writer.close()
            await writer.wait_closed()
            return True
        except (OSError, asyncio.TimeoutError):
            return False

    async def _wait_ready(self, bridge: _RunningBridge) -> None:
        timeout = max(5.0, get_config().get_float("proxy.kernels.bridge_start_timeout_sec", 20.0))
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if await self._is_ready(bridge):
                return
            if bridge.process.poll() is not None:
                raise KernelBridgeError(f"进程已退出，返回码 {bridge.process.returncode}")
            await asyncio.sleep(0.1)
        raise KernelBridgeError(f"本地 SOCKS 端口 {bridge.port} 启动超时")

    def _forget_bridge(self, key: str, bridge: _RunningBridge) -> None:
        if self._bridges.get(key) is bridge:
            self._bridges.pop(key, None)
        self._terminate(bridge.process)

    @staticmethod
    def _terminate(process: subprocess.Popen[Any]) -> None:
        if process.poll() is not None:
            return
        try:
            process.terminate()
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            try:
                process.kill()
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass

    @staticmethod
    def _log_tail(path: Path, limit: int = 2000) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")[-limit:].strip().replace("\n", " ")
        except OSError:
            return ""


_bridge_manager: ProxyKernelBridgeManager | None = None


def get_proxy_bridge_manager() -> ProxyKernelBridgeManager:
    global _bridge_manager
    if _bridge_manager is None:
        _bridge_manager = ProxyKernelBridgeManager()
        atexit.register(_bridge_manager.stop_all)
    return _bridge_manager


__all__ = [
    "KernelBridgeError",
    "ProxyKernelBridgeManager",
    "build_mihomo_config",
    "build_sing_box_config",
    "build_xray_config",
    "get_proxy_bridge_manager",
]

