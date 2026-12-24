# proxy_power 统一认证接入

推荐直接从仓库根目录执行 `python dev.py --admin admin@example.test`，以后执行 `python dev.py`。本页下面是单独配置运行环境的方式，使用不同的数据目录。认证 wheel 已随本仓库提供，通过 requirements.txt 安装，无须另外克隆组件源码。

安装 requirements.txt 和 Playwright Chromium，先在 frontend 构建并将 dist 放入 web/dist。Dockerfile 从 auth-dist 安装公共 wheel。独立容器将 /data 挂载到独立目录并保留 init。反代部署时保留页面路径前缀和 /api/ 路由，确保 /account-center 可达。本地验证禁用外部调度。正式交付需检查新登录入口及每日任务，不使用旧管理令牌。

以下 PowerShell 示例创建全新隔离数据目录。切换终端后需复用相同的绝对路径才能访问同一套账号。不要用示例替换已有业务目录。

```powershell
python -m pip install -r requirements.txt
$env:AUTH_MODE = 'local'
$env:AUTH_DB_TYPE = 'sqlite'
$env:AUTH_PRODUCT_ID = 'proxy_power'
$env:SGCC_DATA_DIR = Join-Path $env:TEMP ('heli-proxy_power-' + [guid]::NewGuid())
$env:SGCC_PORT = '18766'
$env:SGCC_HOST = '127.0.0.1'
$env:SGCC_SCAN_ENABLED = 'false'
$env:SGCC_GREEN_ENABLED = 'false'
$env:SGCC_SCAN_ON_START = 'false'
$business = Join-Path $env:SGCC_DATA_DIR 'auth.db'
python -m heli_auth bootstrap proxy_power $business --email operator@example.org
python -m app.main
```

打开 http://127.0.0.1:18766/login 登录，/register 注册，登录后可进入 /account-center。管理员密码交互输入。无邮件通道时用 python -m heli_auth provision proxy_power $business --email member@example.org 创建本地普通用户。默认需要审批，用户首次登录产生申请。

共享模式须明确指定 AUTH_MODE=shared、AUTH_DB_TYPE=mysql，配置 AUTH_MYSQL_HOST、AUTH_MYSQL_PORT、AUTH_MYSQL_DATABASE、AUTH_MYSQL_USER、AUTH_MYSQL_PASSWORD、AUTH_GLOBAL_PRODUCT=storage，并使用 HTTPS。由维护者单次初始化共享库。注册和找回依赖 AUTH_SMTP_*，不会通过页面返回验证码。新旧身份碰撞时使用公共组件的 inspect 和 claim，旧账号不会自动获得权限。详见交付包 README.md 和 MIGRATION.md。

全国电价地图为资料中心内页，登录并通过准入后才能访问。邮箱或手机注册需要投递验证码以及一次性图形验证码，手机通道使用 SGCC_SMS_WEBHOOK。
