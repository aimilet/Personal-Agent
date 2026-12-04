"""在已经独立的进程会话中绑定控制终端；供 full 模式与沙箱内启动器共用。"""

import fcntl
import os
import sys
import termios


def attach_terminal() -> None:
    """为目标命令建立自己的控制终端，使前台进程组能收到 Ctrl-C。"""
    if os.getsid(0) != os.getpid():
        os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    os.tcsetpgrp(0, os.getpgrp())


if __name__ == "__main__":
    attach_terminal()
    os.execvpe(sys.argv[1], sys.argv[1:], os.environ)
