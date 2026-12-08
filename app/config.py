"""运行期配置。

数据库路径可由环境变量 APP_DB_PATH 覆盖，便于测试时使用临时库。
"""
import os
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "archive.db"

DB_PATH = Path(os.environ.get("APP_DB_PATH", str(DEFAULT_DB_PATH)))

# 版式取值：simple = 简版检索页，standard = 标准版检索页
SIMPLE = "simple"
STANDARD = "standard"
LAYOUTS = (SIMPLE, STANDARD)
