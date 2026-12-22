"""One-click cross-environment launcher/stopper for getFactorFromPaper Web Console."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import socket
import subprocess
import sys
import time
import urllib.parse
import webbrowser

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        return sock.connect_ex((host, port)) == 0
    finally:
        sock.close()


def _detect_env(proxy_port: int = 7897) -> dict[str, str]:
    env = os.environ.copy()
    hosts = ["localhost", "127.0.0.1", "::1"]
    cfg_path = ROOT / "config.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            prov = cfg.get("provider") or {}
            host = urllib.parse.urlsplit(str(prov.get("base_url") or "")).hostname
            if host and host not in hosts and (prov.get("bypass_proxy") or host.replace(".", "").isdigit()):
                hosts.append(host)
        except Exception:
            pass
    no_proxy = ",".join(hosts)
    env["NO_PROXY"] = no_proxy
    env["no_proxy"] = no_proxy
    if _port_open("127.0.0.1", proxy_port):
        env.setdefault("HTTP_PROXY", f"http://127.0.0.1:{proxy_port}")
        env.setdefault("HTTPS_PROXY", f"http://127.0.0.1:{proxy_port}")
    return env


def cmd_start(port: int, proxy_port: int, check_only: bool) -> int:
    url = f"http://127.0.0.1:{port}/"
    ui_open = _port_open("127.0.0.1", port)
    env = _detect_env(proxy_port)
    if check_only:
        print(
            f"UI_OPEN={int(ui_open)} PROXY={'on' if env.get('HTTP_PROXY') else 'off'} "
            f"NO_PROXY_HOSTS={len(env.get('NO_PROXY', '').split(','))}"
        )
        return 0
    if ui_open:
        print(f"[INFO] 控制台已在运行：{url}，正在为您打开浏览器...")
        print("[INFO] 如需完全重启，请先双击 stop_console.bat。")
        webbrowser.open(url)
        time.sleep(1.5)
        return 0
    print(f"[INFO] 代理状态: {'已自动接入 ' + env['HTTP_PROXY'] if env.get('HTTP_PROXY') else '直连模式'}")
    print(f"[INFO] 正在启动 getFactorFromPaper 控制台：{url}")
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "src.web_ui", "--port", str(port), "--open"],
        cwd=str(ROOT),
        env=env,
    )
    return proc.returncode


def cmd_stop() -> int:
    print("[INFO] 正在通知后台任务优雅暂停...")
    runs_dir = ROOT / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / "STOP").write_text("", encoding="utf-8")
    time.sleep(2.0)
    if os.name == "nt":
        ps_cmd = (
            'Get-CimInstance Win32_Process | '
            'Where-Object { $_.Name -match "^python" -and $_.CommandLine -match "src\\.web_ui|src\\.runner" } | '
            'Select-Object ProcessId | ConvertTo-Json -Compress'
        )
        try:
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                text=True,
                errors="replace",
            ).strip()
            items = json.loads(out) if out else []
            if isinstance(items, dict):
                items = [items]
            me = os.getpid()
            for it in items:
                pid = int(it.get("ProcessId") or 0)
                if pid and pid != me:
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    print(f"[INFO] 已关闭进程 PID={pid}")
        except Exception as exc:
            print(f"[WARN] 清理进程时出现提示: {exc}")
    print("[INFO] 已全部停止，可随时双击 start_console.bat 重新启动。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="One-click launcher for getFactorFromPaper")
    parser.add_argument("action", choices=("start", "stop"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--proxy-port", type=int, default=7897)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.action == "stop":
        return cmd_stop()
    return cmd_start(args.port, args.proxy_port, args.check)


if __name__ == "__main__":
    raise SystemExit(main())
