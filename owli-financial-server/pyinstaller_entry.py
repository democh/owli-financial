"""PyInstaller 入口点 — 使用绝对导入避免 relative import 问题。"""
from owli_financial_server.cli import main

if __name__ == "__main__":
    main()
