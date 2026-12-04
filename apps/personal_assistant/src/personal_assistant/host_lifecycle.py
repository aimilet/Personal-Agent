"""常驻宿主的配置、受控启动和私有日志；客户端退出不终止宿主，也不安装系统服务。"""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
import fcntl
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

import p_ai

from p_ai.app.config import load_config
from p_ai.app.storage import directory, open_file
from p_ai.common.validation import HarnessError
from p_ai.models.http import create_model
from personal_assistant.application import Application
from personal_assistant.config import analysis_model, load_settings
from personal_assistant.integration import profile_from_config
from personal_assistant.ipc import Client, IPCError
from personal_assistant.service import serve

LOGGER = logging.getLogger(__name__)


class PrivateLog(RotatingFileHandler):
    """轮转后仍通过私有文件接口打开日志，不能退回默认的公开文件权限。"""

    def _open(self):
        """日志只写固定路径，拒绝链接、非普通文件及其他用户拥有的文件。"""
        path = Path(self.baseFilename)
        with directory(path.parent, private=True) as parent, open_file(parent, path.name, os.O_WRONLY | os.O_CREAT | os.O_APPEND) as descriptor:
            return os.fdopen(os.dup(descriptor), "a", encoding="utf-8")


async def configured_service(root: Path, *, no_model=False):
    """显式 no_model 不创建模型客户端；正常宿主复用现有模型配置及全部持久额度。"""
    settings = load_settings(root)
    if no_model:
        settings = replace(settings, graph_python="", graph_config="")
    handler = PrivateLog(root / "state" / "host.log", maxBytes=1048576, backupCount=2, encoding="utf-8", delay=True)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger().addHandler(handler)
    try:
        async with AsyncExitStack() as stack:
            model, profile, secrets = None, None, ()
            if not no_model:
                configured = load_config(Path(settings.p_ai_config), workspace=Path.cwd())
                selected, secrets = configured.require_model(), configured.secrets
                model = await stack.enter_async_context(create_model(analysis_model(selected, settings),
                    max_tokens=settings.max_output_tokens, timeout=settings.model_timeout))
                worker = await stack.enter_async_context(create_model(selected,
                    max_tokens=configured.context.output_reserve, timeout=configured.runtime.model_timeout))
                profile = profile_from_config(configured, worker)
            await serve(Application(root, settings, model, secrets=secrets, profile=profile))
    except BaseException as exc:
        LOGGER.error("host.start_failed code=%s type=%s", getattr(exc, "code", "host_failed"), type(exc).__name__)
        raise
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()


async def ensure_service(root: Path, *, no_model=False):
    """先连接已有宿主；只有拿到启动锁的入口可以创建子进程，另一入口等待同一实例。"""
    load_settings(root)
    client = Client(root, timeout=2)
    deadline, process = time.monotonic() + 15, None
    with directory(root / "state", private=True) as parent, open_file(parent, "host-launch.lock", os.O_RDWR | os.O_CREAT) as descriptor:
        locked = False
        try:
            while time.monotonic() < deadline:
                try:
                    info = await client.connect()
                    if no_model and info["model_enabled"]:
                        raise HarnessError("host_mode_mismatch", "已有宿主启用了模型；请先退出该宿主再选择不启用模型模式")
                    client.timeout = 35
                    return client, info
                except IPCError as exc:
                    if exc.code not in ("host_unavailable", "host_response_unknown"):
                        raise
                if not locked:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                    except BlockingIOError:
                        await asyncio.sleep(0.1)
                        continue
                if process is None:
                    command = [sys.executable, "-P", "-m", "personal_assistant", "--data-dir", str(root), "serve"]
                    if no_model:
                        command.append("--no-model")
                    # 子进程固定复用当前已加载的两个包，不能被调用目录里的同名文件劫持。
                    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(Path(__file__).resolve().parents[1]), str(Path(p_ai.__file__).resolve().parent.parent)))}
                    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL, env=env, start_new_session=True, close_fds=True)
                    # 父入口仍在运行时及时回收退出状态；线程不会阻止客户端正常退出。
                    threading.Thread(target=process.wait, name="assistant-host-reaper", daemon=True).start()
                if process.poll() is not None and process.returncode != 0:
                    code = "host_failed"
                    try:
                        with open_file(parent, "host.log", os.O_RDONLY) as log:
                            os.lseek(log, max(0, os.fstat(log).st_size - 8192), os.SEEK_SET)
                            matches = re.findall(rb"host.start_failed code=([a-z_]+)", os.read(log, 8192))
                        if matches:
                            code = matches[-1].decode("ascii")
                    except FileNotFoundError:
                        LOGGER.warning("host.start_log_missing")
                    raise HarnessError(code, "宿主未能启动，请检查私有 host.log 或使用 serve 查看状态")
                await asyncio.sleep(0.1)
            raise HarnessError("host_start_timeout", "宿主尚未完成启动，请查看私有 host.log；没有重复创建宿主")
        finally:
            if locked:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
