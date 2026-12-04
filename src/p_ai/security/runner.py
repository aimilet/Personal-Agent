"""仅在 bubblewrap 内运行的标准库启动器，先设置资源上限再替换为目标命令。"""

import os
import json
import resource
import sys


def main() -> None:
    """限制单进程资源，不继承额外描述符；整个进程树仍由 PID namespace 回收。"""
    seconds = int(sys.argv[1])
    limits = (
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_FSIZE, 67_108_864),
        (resource.RLIMIT_NOFILE, 128),
        (resource.RLIMIT_NPROC, 256),
        (resource.RLIMIT_AS, 1_073_741_824),
        (resource.RLIMIT_CPU, seconds + 1),
    )
    for name, value in limits:
        _, hard = resource.getrlimit(name)
        ceiling = value if hard == resource.RLIM_INFINITY else min(value, hard)
        resource.setrlimit(name, (ceiling, ceiling))
    os.umask(0o077)
    encoded = os.environ.pop("P_AI_PROCESS_ENV", None)
    if encoded is not None:
        try:
            environment = json.loads(encoded)
            if (len(encoded) > 65_536 or type(environment) is not dict or len(environment) > 64
                    or any(type(key) is not str or type(value) is not str or not key or "=" in key
                           or "\0" in key or "\0" in value for key, value in environment.items())):
                raise ValueError("invalid process environment")
            os.environ.update(environment)
        except (ValueError, TypeError):
            print("进程环境配置无效，未启动指定命令。", file=sys.stderr)
            raise SystemExit(127) from None
    argv = sys.argv[2:]
    try:
        os.execvpe(argv[0], argv, os.environ)
    except OSError:
        print("无法启动指定命令，请检查沙箱内的可执行文件和参数。", file=sys.stderr)
        raise SystemExit(127) from None


if __name__ == "__main__":
    main()
