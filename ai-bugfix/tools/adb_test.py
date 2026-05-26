#!/usr/bin/env python3
"""兼容入口：委托 test_runner 执行 Jira 测试步骤 + logcat 抓取。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_runner import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
