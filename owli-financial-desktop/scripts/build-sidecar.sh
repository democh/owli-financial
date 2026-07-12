#!/usr/bin/env bash
set -euo pipefail

# ──────────────────────────────────────────────
# Owli Financial 后端 PyInstaller 打包脚本
#
# 将 Python 后端打包为独立可执行文件，供 Tauri sidecar 使用
#
# 用法:
#   ./scripts/build-sidecar.sh          # 打包当前平台
#   ./scripts/build-sidecar.sh --debug  # 调试模式（带控制台输出）
# ──────────────────────────────────────────────

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SERVER_DIR="$(cd "$PROJECT_ROOT/../owli-financial-server" && pwd)"
BINARIES_DIR="$PROJECT_ROOT/src-tauri/binaries"

# 解析参数
DEBUG_MODE=false
for arg in "$@"; do
    case $arg in
        --debug) DEBUG_MODE=true ;;
    esac
done

echo "╔══════════════════════════════════════════╗"
echo "║  Owli Financial Sidecar Builder           ║"
echo "╚══════════════════════════════════════════╝"
echo ""
echo "  服务器目录: $SERVER_DIR"
echo "  输出目录:   $BINARIES_DIR"
echo "  调试模式:   $DEBUG_MODE"
echo ""

# 确认服务器目录存在
if [ ! -d "$SERVER_DIR" ]; then
    echo "❌ 服务器目录不存在: $SERVER_DIR"
    exit 1
fi

# 确认 uv 已安装
if ! command -v uv &>/dev/null; then
    echo "❌ 未找到 uv 命令，请先安装: curl -LsSf https://astral.sh/uv/install.sh | sh"
    exit 1
fi

# 创建输出目录
mkdir -p "$BINARIES_DIR"

# 进入服务器目录
cd "$SERVER_DIR"

# 安装 PyInstaller（如未安装）
echo "📦 安装 PyInstaller..."
uv pip install pyinstaller

# 确定 hidden imports（动态导入的模块）
HIDDEN_IMPORTS=(
    --hidden-import=uvicorn
    --hidden-import=uvicorn.logging
    --hidden-import=uvicorn.loops
    --hidden-import=uvicorn.loops.auto
    --hidden-import=uvicorn.protocols
    --hidden-import=uvicorn.protocols.http
    --hidden-import=uvicorn.protocols.http.auto
    --hidden-import=uvicorn.protocols.websockets
    --hidden-import=uvicorn.protocols.websockets.auto
    --hidden-import=uvicorn.lifespan
    --hidden-import=uvicorn.lifespan.on
            --hidden-import=scrapling
                            --hidden-import=anyio._backends
    --hidden-import=anyio._backends._asyncio
    --hidden-import=httpx
    --hidden-import=httpcore
    --hidden-import=openai
    --hidden-import=dotenv
    --hidden-import=chardet
    --hidden-import=readability
    --hidden-import=lxml
    --hidden-import=lxml.html
    --hidden-import=bs4
    --hidden-import=jinja2
    --hidden-import=starlette
    --hidden-import=starlette.responses
    --hidden-import=starlette.routing
    --hidden-import=starlette.middleware
    --hidden-import=starlette.middleware.cors
    --hidden-import=websocket
    --hidden-import=websockets
    --hidden-import=multidict
    --hidden-import=yarl
)

# 收集数据文件（prompts/md/*.md, static/*, browser/*.js, browserforge/apify 数据）
# patchright/playwright 需要内嵌的 Node.js driver 才能启动浏览器
COLLECT_DATA=(
    --collect-all=owli_financial_server
            )

# PyInstaller 参数
PYINSTALLER_ARGS=(
    --name=owli-financial-server
    --onefile
    --noconfirm
    --clean
    "${HIDDEN_IMPORTS[@]}"
    "${COLLECT_DATA[@]}"
)

if [ "$DEBUG_MODE" = true ]; then
    PYINSTALLER_ARGS+=(--console)
else
    PYINSTALLER_ARGS+=(--noconsole)
fi

# 执行打包
echo ""
echo "🔨 开始打包..."
uv run pyinstaller "${PYINSTALLER_ARGS[@]}" pyinstaller_entry.py

# 复制产物到 binaries 目录
echo ""
echo "📦 复制产物到 $BINARIES_DIR..."
if [ -f "dist/owli-financial-server" ]; then
    cp "dist/owli-financial-server" "$BINARIES_DIR/"
    chmod +x "$BINARIES_DIR/owli-financial-server"
    echo "✅ 打包完成: $BINARIES_DIR/owli-financial-server"
    echo ""
    echo "文件大小: $(du -h "$BINARIES_DIR/owli-financial-server" | cut -f1)"

    # 创建带 target triple 后缀的副本（Tauri externalBin 要求）
    ARCH=$(uname -m)
    if [ "$ARCH" = "arm64" ]; then
        TRIPLE="aarch64-apple-darwin"
    else
        TRIPLE="x86_64-apple-darwin"
    fi
    cp "$BINARIES_DIR/owli-financial-server" "$BINARIES_DIR/owli-financial-server-$TRIPLE"
    chmod +x "$BINARIES_DIR/owli-financial-server-$TRIPLE"
    echo "✅ 创建 triple 副本: owli-financial-server-$TRIPLE"
else
    echo "❌ 未找到打包产物"
    exit 1
fi

# 清理临时文件
rm -rf "$SERVER_DIR/build"
rm -rf "$SERVER_DIR/dist"
rm -f "$SERVER_DIR/owli-financial-server.spec"

echo ""
echo "🎉 完成！现在可以运行 'cd owli-financial-desktop && npx tauri build' 打包桌面应用。"
