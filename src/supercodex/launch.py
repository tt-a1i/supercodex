#!/usr/bin/env python3
"""Start or reuse the loopback dashboard, returning a verified local URL."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from . import __version__

ROOT = Path(__file__).resolve().parent


def launch(port=4318):
    url = f"http://127.0.0.1:{port}"

    def health():
        try:
            with urlopen(url + "/api/health", timeout=1) as response:
                data = json.load(response)
        except (URLError, TimeoutError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def check():
        data = health()
        if not data or data.get("service") != "supercodex":
            return False
        if data.get("version") != __version__:
            running = data.get("version") or "未知版本"
            raise RuntimeError(f"端口 {port} 上正在运行 SuperCodex {running}，当前版本为 {__version__}；请先退出旧实例再重试")
        return True

    if check():
        return {"url": url, "running": True}
    directory = Path(os.environ.get("SCX_DATA_DIR") or Path.home() / ".local/share/supercodex")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / "server.log").open("ab") as logfile:
        process = subprocess.Popen([sys.executable, "-m", "supercodex.server", "--port", str(port)], cwd=ROOT.parent, stdin=subprocess.DEVNULL, stdout=logfile, stderr=logfile, start_new_session=True)
    for _ in range(30):
        if check():
            return {"url": url, "running": True}
        if process.poll() is not None:
            raise RuntimeError("总控台启动失败：端口可能被占用，请检查插件 server.log")
        time.sleep(0.1)
    raise RuntimeError("总控台未在预期时间内就绪，请查看插件 server.log")


if __name__ == "__main__":
    print(json.dumps(launch(), ensure_ascii=False))
