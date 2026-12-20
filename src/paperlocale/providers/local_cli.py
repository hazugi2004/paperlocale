"""本地翻译 CLI 共用的进程生命周期管理。"""

from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path

from ..process_environment import local_helper_environment


def run_local_cli(
    command: list[str], *, timeout: float, input: str | None = None,
    cwd: Path | None = None, env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """独立管理一次本地 CLI 进程组。超时或取消时回收本组及继承管道的子进程。

    CLI 必须在自己的进程组执行任务，不能将后台工作转移到其他会话。
    """
    if os.name != "posix":
        raise NotImplementedError("本地 CLI Provider 的安全进程组管理目前仅支持 macOS/Linux（POSIX）")
    with subprocess.Popen(
        command, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", cwd=cwd,
        env=local_helper_environment() if env is None else env, start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(input, timeout=timeout)
        except BaseException:
            # Kill the group even when the leader has exited: descendants may
            # still hold its stdout/stderr pipes open. Never use our own group.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            # Reap the child we own. Orphaned descendants are reaped by the OS;
            # do not wait on inherited pipes that a detached process may hold.
            process.wait()
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
