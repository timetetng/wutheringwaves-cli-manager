# ==============================================================================
# 鸣潮 CLI 管理器 (ww-manager)
# ==============================================================================

# 提取 pyproject.toml 中的版本号
VERSION := $(shell grep -m 1 "version =" pyproject.toml | cut -d '"' -f 2)
PKG_NAME := ww-manager

# 伪目标声明
.PHONY: help setup lint format build clean uninstall aur-local

help:
	@echo "可用命令列表:"
	@echo "  make setup      - 初始化开发环境 (安装 pre-commit 等工具)"
	@echo "  make format     - 自动格式化代码并修复可自动修复的 Lint 错误"
	@echo "  make lint       - 跑 CI 的同一套门禁 (ruff + mypy + 测试)"
	@echo "  make build      - 构建 Wheel 和 sdist 发行包"
	@echo "  make aur-local  - 在本地生成 PKGBUILD 并构建 Arch Linux 安装包"
	@echo "  make clean      - 清理所有构建产物、缓存和虚拟环境"
	@echo "  make uninstall  - 卸载AUR包"

# ==============================================================================
# 本地安装
# ==============================================================================

setup:
	@echo "=> 安装 pre-commit 钩子..."
	uv tool install pre-commit && uv tool install ruff

# ==============================================================================
# 代码审查与格式化
# ==============================================================================

format:
	@echo "=> 格式化代码并尝试自动修复..."
	ruff check --fix .
	ruff format .

# 与 .github/workflows/ci.yml 同一套门禁：本地 `make lint` 过 = CI 过。
# 覆盖率只报告不设阈值（阈值会变成「先补测试才能提交」的摩擦）。
# 一律走 uv run：直接写 ruff/mypy 在「没激活 .venv」的 shell 里会 找不到命令
# （CI 是先 pip install 再跑，本地不许依赖当前 shell 的 PATH）。
PY := uv run --offline

lint:
	@echo "=> 执行严格审查 (ruff + mypy)..."
	$(PY) ruff check .
	$(PY) ruff format --check .
	$(PY) mypy
	@echo "=> 跑离线回归测试并生成覆盖率..."
	$(PY) coverage run -m unittest discover -s tests -q
	$(PY) coverage report

# ==============================================================================
# 构建与分发
# ==============================================================================

build: clean
	@echo "=> 开始构建 v$(VERSION) 发行版..."
	uv build

# 专为 Arch 环境提供的本地 AUR 测试打包工作流
aur-local:
	@echo "=> 生成 PKGBUILD..."
	bash .github/generate-pkgbuild.sh
	@echo "=> 使用 makepkg 进行本地构建测试..."
	makepkg -si

# ==============================================================================
# 环境清理
# ==============================================================================

clean:
	@echo "=> 清理 Python 缓存与构建产物..."
	rm -rf .venv/
	rm -rf .ruff_cache/
	rm -rf dist/
	find . -type d -name "__pycache__" -exec rm -rf {} +
	find . -type f -name "*.py[co]" -delete
	@echo "=> 清理 Arch 打包残留..."
	rm -rf pkg/
	rm -rf src/wutheringwaves-cli-manager-* src/*.tar.gz
	rm -f PKGBUILD source.tar.gz
	rm -f *.pkg.tar.zst
	rm -f *.tar.gz
	@echo "=> 清理完成！"

uninstall:
	@echo "=> 从 Arch Linux 系统中卸载本地测试包..."
	sudo pacman -Rns $(PKG_NAME) || true
	@echo "=> 卸载完成！"
