# 95598 代理购电资料中心

统一仓库，包含 Windows 本地控制台和 Linux/Docker 无头服务两套版本。

## 单仓库开发启动

准备 Python 3.11 或 3.12（含 venv）和 Node.js 22.14+（带 npm 或 pnpm）。仅克隆本仓库，在仓库根目录执行：

```sh
python dev.py --admin admin@example.test
```

首次运行会安装本仓库 auth-dist 中的认证包及第三方依赖，构建前端并提示设置管理员密码。将示例邮箱换成自己的地址。以后运行 `python dev.py` 即可。Linux/macOS 可用 python3。首次安装需要访问公共依赖源，不需要 heli-auth 仓库权限、公司 MySQL、额外的 Git 凭据或独立认证服务。

- 访问 http://127.0.0.1:18766/login 。端口占用可加 `--port 19765`。
- `--setup-only` 只准备环境和构建，`--rebuild` 重新安装依赖。更换解释器或迁移电脑时请重建虚拟环境。
- IDE 使用 `linux/.dev-env` 中的解释器。开发入口固定使用回环地址与独立 SQLite，数据保存在 `linux/.dev-data/`。不要用 dev.py 启动公司生产环境。
- 这里启动资料中心 Web 版。开发模式关闭自动采集，实际采集前在 linux 目录用虚拟环境执行 python -m playwright install chromium。 其他部署方式见 [认证配置](linux/AUTH.md)。

## 目录

- `windows/`：Windows Edge 控制台、扫描器和启动脚本。
- `linux/`：Linux/Docker 服务、Web 管理页面、测试和初始目录快照。
- `outputs/`：本地历史运行目录，仅作为开发留档，不作为部署目录。

## Windows

进入 `windows/`，双击 `start_95598_console.cmd` 启动页面；也可运行：

```text
python 95598_interactive_console.py
```

## Linux / Docker

进入 `linux/`，复制 `.env.example` 后按需修改，再执行：

```bash
docker compose up -d --build
```

管理页面默认端口为 `8765`。下载资料和扫描状态保存于挂载的 `data/` 目录。

## 多选导出

展开省份后可勾选多个资料，点击“下载所选”。服务会先补齐缺失附件，再按电网和省份生成 ZIP，浏览器可直接下载。

## 测试

```bash
python -m pytest -q linux/tests
```

运行数据、下载文件、浏览器配置、日志和打包产物已由 `.gitignore` 排除。
