#!/bin/bash
# ============================================================
# 文档分割工具 — 双击启动器
# ============================================================
# 用法:
#   1. 在 Finder 里双击本文件 (启动.command)
#   2. 系统会弹出终端窗口,自动激活环境并启动 GUI
#
# 第一次运行如果发现 venv 或依赖缺失,会自动帮你装好。
# 出错时窗口会保留,方便看错误信息。
# ============================================================

# 切换到本脚本所在目录(关键: 双击时工作目录不一定是项目目录)
cd "$(dirname "$0")" || {
    echo "❌ 无法切换到脚本目录"
    read -p "按回车键关闭..."
    exit 1
}

# 让标题栏显示一个友好的名字
echo -ne "\033]0;文档分割工具\007"

echo "================================================"
echo "  文档分割工具 — 启动中"
echo "================================================"
echo "  项目目录: $(pwd)"
echo

# ---------- 1) 检查 Python 3 ----------
if ! command -v python3 &> /dev/null; then
    echo "❌ 未找到 python3"
    echo
    echo "请先安装 Python 3.10 或更高版本:"
    echo "  访问 https://www.python.org/downloads/  下载安装"
    echo
    read -p "按回车键关闭..."
    exit 1
fi

PY_VERSION=$(python3 --version 2>&1)
echo "✅ Python: $PY_VERSION"

# ---------- 2) 检查/创建虚拟环境 ----------
if [ ! -d ".venv" ]; then
    echo
    echo "🔧 首次运行,正在创建虚拟环境(只需一次,大约 30 秒)..."
    python3 -m venv .venv
    if [ $? -ne 0 ]; then
        echo "❌ 创建虚拟环境失败"
        read -p "按回车键关闭..."
        exit 1
    fi
    echo "✅ 虚拟环境已创建"
fi

# ---------- 3) 激活虚拟环境 ----------
source .venv/bin/activate
if [ $? -ne 0 ]; then
    echo "❌ 激活虚拟环境失败"
    read -p "按回车键关闭..."
    exit 1
fi
echo "✅ 虚拟环境已激活"

# ---------- 4) 检查/安装依赖 ----------
# 用 PyQt6 是否能 import 来判断依赖装齐没有(它是最大的依赖)
if ! python -c "import PyQt6, requests, striprtf" &> /dev/null; then
    echo
    echo "📦 正在安装依赖(只需一次,大约 1-2 分钟)..."
    pip install --upgrade pip > /dev/null 2>&1
    pip install -r requirements.txt
    if [ $? -ne 0 ]; then
        echo
        echo "❌ 依赖安装失败"
        echo "可以手动重试:"
        echo "  cd $(pwd)"
        echo "  source .venv/bin/activate"
        echo "  pip install -r requirements.txt"
        echo
        read -p "按回车键关闭..."
        exit 1
    fi
    echo "✅ 依赖已就绪"
fi

# ---------- 5) 检查 ffmpeg(可选,缺了只是不能切视频) ----------
if ! command -v ffmpeg &> /dev/null; then
    echo
    echo "⚠️  未找到 ffmpeg,视频切割功能将不可用"
    echo "    如需使用视频切割,请在终端执行: brew install ffmpeg"
    echo "    (现在仍可继续使用文档拆分功能)"
fi

# ---------- 6) 启动 GUI ----------
echo
echo "🚀 启动 GUI..."
echo "------------------------------------------------"
echo "(关闭 GUI 窗口后,本终端窗口可手动关闭)"
echo

python main_gui.py
EXIT_CODE=$?

# ---------- 7) 出错时保留窗口 ----------
if [ $EXIT_CODE -ne 0 ]; then
    echo
    echo "================================================"
    echo "❌ 程序异常退出(退出码 $EXIT_CODE)"
    echo "================================================"
    echo "上面的红字是错误信息,请截图发给开发者。"
    echo
    read -p "按回车键关闭..."
fi
