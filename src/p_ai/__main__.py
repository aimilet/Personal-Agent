"""将 python -m p_ai 接到同一个 CLI，避免维护两条启动路径。"""

from p_ai.cli.main import main

raise SystemExit(main())
