# 手把手 VPS 部署教程：Oracle AMD 免费实例面板

> 面向对象：懂一点云服务器、但不熟悉本项目的新手。
> 目标：在一台公网 Linux VPS 上，用 systemd 托管服务，用 Nginx/Caddy 提供 HTTPS，通过浏览器完成初始化并开始使用。
> 适用项目版本：本仓库 `main` 分支。全程 **无 Docker、无 Node**，只需要 Python 3.10+。

约定：
- 文中的 `your-domain.com` 请替换为你自己的域名；`/opt/oracle-amd-panel` 是推荐安装目录。
- 以 `#` 开头的代码命令表示需要 root 权限（已 `sudo -i`，或在命令前加 `sudo`）。
- 每一步都给出“预期输出 / 验证方法”，看到符合预期再继续。

---

## 目录

1. [准备一台 Linux VPS](#1-准备一台-linux-vps)
2. [安装系统依赖](#2-安装系统依赖)
3. [获取代码](#3-获取代码)
4. [创建 venv 并安装 Python 依赖](#4-创建-venv-并安装-python-依赖)
5. [配置 .env](#5-配置-env)
6. [用 systemd 托管服务](#6-用-systemd-托管服务)
7. [反向代理与 HTTPS](#7-反向代理与-https)
8. [首次访问与初始化](#8-首次访问与初始化)
9. [升级与备份](#9-升级与备份)
10. [常见故障排查](#10-常见故障排查)
11. [安全清单](#11-安全清单)

---

## 1. 准备一台 Linux VPS

1. 选购一台 Linux VPS，推荐系统：**Ubuntu 22.04 / 24.04**、**Debian 12**、**CentOS Stream 9 / Rocky Linux 9** 等主流发行版。
2. 最低配置建议：**1 vCPU / 1 GB 内存 / 10 GB 磁盘**起步（本服务非常轻量，长期运行 1 GB 足够；若同时跑 Nginx 也建议至少 1 GB）。
3. 网络要求：VPS 需要能访问外网，尤其是：
   - Oracle Cloud API（`*.oraclecloud.com`，用于创建/查询实例）；
   - 你所使用的 SMTP 服务器（常见出站端口 **587 / 465**）。
4. 准备好：
   - 一个可用的**域名**（用于 HTTPS，强烈建议）；
   - VPS 的 SSH 登录方式（密码或密钥）。

验证方法（本机终端）：

```bash
ssh root@<你的VPS公网IP>
cat /etc/os-release
```

预期输出：能看到 `PRETTY_NAME="Ubuntu 22.04..."`（或 Debian/CentOS 等）之类的信息。

---

## 2. 安装系统依赖

需要：Python 3.10+、`venv` 模块、`git`、基础编译工具。

### 2.1 Ubuntu / Debian

```bash
apt update
apt install -y python3 python3-venv python3-pip git build-essential ca-certificates curl
```

### 2.2 RHEL / CentOS Stream / Rocky Linux

```bash
dnf install -y python3 python3-pip git gcc gcc-c++ make ca-certificates curl
# venv 模块（部分版本需要单独安装）
dnf install -y python3-devel || true
```

验证方法：

```bash
python3 --version
python3 -c "import venv, ensurepip; print('venv ok')"
git --version
```

预期输出：`Python 3.10.x`（或更高，建议 3.11/3.12）；打印 `venv ok`；打印 `git version ...`。

> 说明：若 `python3 --version` 低于 3.10，请升级系统或安装更高版本 Python 后再继续。

---

## 3. 获取代码

### 3.1 方式 A：git clone（推荐）

```bash
git clone <你的仓库地址> /opt/oracle-amd-panel
```

### 3.2 方式 B：上传压缩包

```bash
mkdir -p /opt/oracle-amd-panel
# 将项目的 zip/tar.gz 上传到 VPS 后解压，例如：
tar -xzf oracle-amd-panel.tar.gz -C /opt/
mv /opt/oracle-amd-panel-*/* /opt/oracle-amd-panel/   # 视压缩包顶层目录而定
```

验证方法：

```bash
ls /opt/oracle-amd-panel
```

预期输出：能看到 `app/`、`requirements.txt`、`oracle-amd-panel.service`、`.env.example`、`README.md`、`schema.sql` 等文件。

---

## 4. 创建 venv 并安装 Python 依赖

1. 进入项目目录并创建虚拟环境：

```bash
cd /opt/oracle-amd-panel
python3 -m venv .venv
. .venv/bin/activate
python -V
```

预期输出：进入虚拟环境后提示符前出现 `(.venv)`，`python -V` 打印 `Python 3.10+`。

2. 升级 pip 并安装依赖：

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

3. 可选：国内网络较慢时使用镜像加速（二选一，命令内临时指定，不改全局配置）：

```bash
# 使用阿里云镜像
pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/

# 或使用清华镜像
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

验证方法：

```bash
python -c "import fastapi, uvicorn, jinja2, oci, cryptography, httpx; print('deps ok')"
```

预期输出：打印 `deps ok`。

---

## 5. 配置 .env

1. 复制示例配置：

```bash
cd /opt/oracle-amd-panel
cp .env.example .env
```

2. 生成两个随机密钥（**务必各自独立生成一次**）：

```bash
python3 -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
python3 -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
```

把第一条输出填入 `PANEL_ENCRYPTION_KEY`，第二条填入 `PANEL_SESSION_SECRET`。

3. 编辑 `.env`（使用 `nano .env` 或 `vim .env`）。各变量含义如下：

| 变量 | 必填 | 含义与建议 |
|---|---|---|
| `PANEL_ENCRYPTION_KEY` | 是 | AES-GCM 主密钥，**32 字节随机数的 base64**。用于加密 OCI PEM 与 SMTP 密码。缺失或非法将**拒绝启动**。生成一次后妥善保管，变更会导致既有密文无法解密。 |
| `PANEL_SESSION_SECRET` | 是 | 会话 Cookie 的 HMAC 签名密钥，随机长字符串即可。缺失将**拒绝启动**。 |
| `PANEL_ADMIN_USERNAME` | 否 | 管理员用户名，默认 `admin`。 |
| `PANEL_ADMIN_PASSWORD` | 否 | **留空**：启用“首次访问设置密码”流程（浏览器首次访问会跳转 `/setup` 让你设置密码）。**填入**：首次启动直接用该密码初始化，直接登录，不再走设置向导。两种方式数据库都只存 PBKDF2 加盐哈希，不存明文。 |
| `PANEL_DB_PATH` | 否 | SQLite 路径，默认 `./data/panel.db`。 |
| `PANEL_HOST` | 否 | 直接运行时监听地址，默认 `127.0.0.1`。用 systemd 时由服务文件参数决定（见第 6 节）。 |
| `PANEL_PORT` | 否 | 监听端口，默认 `8000`。 |
| `PANEL_START_WORKER` | 否 | 是否启动后台任务 Worker，默认 `true`。 |
| `PANEL_START_NOTIFIER` | 否 | 是否启动邮件通知线程，默认 `true`。 |
| `PANEL_COOKIE_SECURE` | 否 | 是否仅通过 HTTPS 发送会话 Cookie。**启用 HTTPS 后建议改为 `true`**。 |

4. 收紧权限（`.env` 含密钥，禁止其他用户读取）：

```bash
chmod 600 /opt/oracle-amd-panel/.env
```

验证方法：

```bash
grep -E "PANEL_ENCRYPTION_KEY|PANEL_SESSION_SECRET" /opt/oracle-amd-panel/.env
python3 - <<'PY'
import base64
for line in open('/opt/oracle-amd-panel/.env'):
    if line.startswith('PANEL_ENCRYPTION_KEY='):
        k=line.split('=',1)[1].strip(); print('enc_key_len=', len(base64.b64decode(k)))
    if line.startswith('PANEL_SESSION_SECRET='):
        s=line.split('=',1)[1].strip(); print('session_len=', len(base64.b64decode(s)))
PY
```

预期输出：`enc_key_len= 32`，`session_len= 32`，且两个值**不是**示例中的“请替换…”占位符。

> 安全提醒：`.env` 只放系统级配置，**不要**把 OCI 凭据或 SMTP 密码写进 `.env`；它们由前端录入并加密入库。`.env` 已在 `.gitignore` 中被忽略，切勿提交到版本库。

---

## 6. 用 systemd 托管服务

1. 创建专用运行用户（不允许登录）：

```bash
useradd --system --create-home --shell /usr/sbin/nologin oracle-amd
```

2. 设置目录属主与权限（让服务用户可写 `data/`，但 `.env` 仅属主可读）：

```bash
chown -R oracle-amd:oracle-amd /opt/oracle-amd-panel
chmod 600 /opt/oracle-amd-panel/.env
chmod 700 /opt/oracle-amd-panel/.venv
mkdir -p /opt/oracle-amd-panel/data
chown -R oracle-amd:oracle-amd /opt/oracle-amd-panel/data
```

3. 复制服务单元文件：

```bash
cp /opt/oracle-amd-panel/oracle-amd-panel.service /etc/systemd/system/
```

服务文件关键内容（应与仓库内 `oracle-amd-panel.service` 一致）：

```ini
[Service]
User=oracle-amd
WorkingDirectory=/opt/oracle-amd-panel
EnvironmentFile=/opt/oracle-amd-panel/.env
ExecStart=/opt/oracle-amd-panel/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
Restart=on-failure
RestartSec=5
```

> 注意：`--host 127.0.0.1` 表示**只监听本机**，由第 7 节的 Nginx/Caddy 反向代理对外提供 HTTPS，切勿把 8000 直接暴露到公网。

4. 加载并启动：

```bash
systemctl daemon-reload
systemctl enable --now oracle-amd-panel
```

5. 查看状态与日志：

```bash
systemctl status oracle-amd-panel --no-pager
journalctl -u oracle-amd-panel -f
```

预期输出：
- `systemctl status` 显示 `Active: active (running)`；
- 日志中出现 `Uvicorn running on http://127.0.0.1:8000` 与 `Application startup complete.`。

验证方法（本机 curl，不经过公网）：

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8000/
```

预期输出：`303` 或 `200`（未初始化时访问 `/` 会 303 跳转到 `/setup`，属正常）。

---

## 7. 反向代理与 HTTPS

推荐三选一：**Nginx + certbot**、**Apache（httpd）+ certbot** 或 **Caddy（自动 HTTPS）**。
无论选哪种，安全组/防火墙**只放行 80 与 443**，不要放行 8000。

### 7.1 方式 A：Nginx + certbot

1. 安装：

```bash
# Ubuntu/Debian
apt install -y nginx certbot python3-certbot-nginx
# RHEL/CentOS Stream
dnf install -y nginx certbot python3-certbot-nginx
systemctl enable --now nginx
```

2. 新建站点配置 `/etc/nginx/conf.d/oracle-amd-panel.conf`：

```nginx
server {
    listen 80;
    server_name your-domain.com;

    # 建议限制请求体大小（本面板不需要大文件上传，.pem 也是本地读取）
    client_max_body_size 2m;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 120s;
    }

    # 可选：只允许你的办公网 IP 访问（按需放开）
    # allow 203.0.113.10;
    # deny all;
}
```

3. 检查并重载：

```bash
nginx -t
systemctl reload nginx
```

预期输出：`nginx: configuration file ... test is successful`。

4. 申请证书（自动改写为 443 并配置跳转）：

```bash
certbot --nginx -d your-domain.com
```

按提示输入邮箱、同意协议，选择将 HTTP 自动跳转到 HTTPS。

验证方法：

```bash
curl -I https://your-domain.com/
```

预期输出：`HTTP/2 200`（或 303），证书由 Let's Encrypt 签发。

> 启用 HTTPS 后，建议把 `.env` 里的 `PANEL_COOKIE_SECURE=true`，然后 `systemctl restart oracle-amd-panel`。

### 7.2 方式 B：Apache（httpd）+ certbot

1. 安装（按发行版二选一）：

```bash
# Ubuntu / Debian
apt install -y apache2 certbot python3-certbot-apache
a2enmod proxy proxy_http ssl headers rewrite

# RHEL / CentOS Stream / Rocky Linux
dnf install -y httpd mod_ssl certbot python3-certbot-apache
systemctl enable --now httpd
```

2. 新建反向代理虚拟主机配置（Debian 与 RHEL 路径不同）：
   - Debian / Ubuntu：`/etc/apache2/sites-available/oracle-amd-panel.conf`
   - RHEL / CentOS Stream / Rocky：`/etc/httpd/conf.d/oracle-amd-panel.conf`

```apache
<VirtualHost *:80>
    ServerName your-domain.com

    ProxyPreserveHost On
    ProxyRequests Off
    ProxyPass / http://127.0.0.1:8000/
    ProxyPassReverse / http://127.0.0.1:8000/
    ProxyTimeout 120

    # 透传原始访问信息给后端
    RequestHeader set Host "your-domain.com"
    RequestHeader set X-Real-IP "%{REMOTE_ADDR}s"
    RequestHeader append X-Forwarded-For "%{REMOTE_ADDR}s"
    # 证书生效后，certbot 会另生成 443 虚拟主机，请把其中的该值改为 "https"
    RequestHeader set X-Forwarded-Proto "http"

    # 本面板无需大文件上传（.pem 在浏览器本地读取），限制请求体 2MB
    LimitRequestBody 2097152

    # 如将来用到 WebSocket，可再启用模块：a2enmod proxy_wstunnel（本面板通常不需要）
</VirtualHost>
```

3. 启用站点与自检：

```bash
# Debian / Ubuntu（使用 sites-available/sites-enabled 时）
a2ensite oracle-amd-panel
apachectl configtest
systemctl reload apache2

# RHEL / CentOS Stream / Rocky
httpd -t
systemctl reload httpd
```

预期输出：`Syntax OK`（两个发行版的自检结果均为 `Syntax OK`）。

4. 申请证书（自动改写为 443 并配置 HTTP→HTTPS 跳转）：

```bash
certbot --apache -d your-domain.com
```

按提示输入邮箱、同意协议，选择把 HTTP 自动跳转到 HTTPS；certbot 会为 Apache 自动生成 443 虚拟主机与跳转规则。

验证方法：

```bash
curl -I https://your-domain.com/
```

预期输出：`HTTP/2 200`（或 303），证书由 Let's Encrypt 签发。

> 启用 HTTPS 后，建议把 `.env` 里的 `PANEL_COOKIE_SECURE=true`，然后 `systemctl restart oracle-amd-panel`。

### 7.3 方式 C：Caddy（自动 HTTPS，最省心）

1. 安装 Caddy（以发行版仓库或官方文档为准），编辑 `/etc/caddy/Caddyfile`：

```caddyfile
your-domain.com {
    reverse_proxy 127.0.0.1:8000
}
```

2. 重载：

```bash
systemctl reload caddy
```

Caddy 会自动申请并续期证书。

### 7.4 防火墙 / 安全组

```bash
# Ubuntu（若使用 ufw）
ufw allow 80/tcp
ufw allow 443/tcp
ufw deny 8000/tcp

# RHEL/CentOS（firewalld）
firewall-cmd --permanent --add-service=http
firewall-cmd --permanent --add-service=https
firewall-cmd --reload
```

并在云厂商控制台的**安全组**中只放行 `80/443`（以及你自己的 SSH 端口），**不要**放行 8000。

---

## 8. 首次访问与初始化

1. 浏览器打开 `https://your-domain.com/`。
   - 若 `.env` 中 `PANEL_ADMIN_PASSWORD` 留空：会自动跳转到 **设置后台密码** 页（`/setup`），设置至少 8 位密码并确认，提交后自动登录。
   - 若已填入 `PANEL_ADMIN_PASSWORD`：直接进入登录页，用该密码登录。
2. 登录后进入面板，点击顶部 **“凭据管理”**：
   - 点击“查看《如何创建并添加 OCI Profile》教程”，按教程在 OCI 控制台创建 **API 签名密钥**（User OCID、Tenancy OCID、Fingerprint、Region、PEM 私钥）。
   - 在“添加 OCI Profile”表单填写上述字段；PEM 私钥可**手动粘贴**，也可点“选择文件”**上传 .pem 私钥文件自动导入**（仅在浏览器本地读取后填入，不会上传到其它地方）。
   - Profile 的 **Region 必须等于租户 home region**，否则保存会被拒绝（Always Free 仅 home region 免费）。
   - 点击“保存并校验”，后端会用密钥连接 OCI 校验；成功后列表出现该 Profile。
3. 点击顶部 **“创建向导”**：选择 Profile / 可用域 → 选择免费镜像 → 设置启动卷（不超过剩余免费额度）→ 填写 Subnet OCID 等 → 提交任务。
4. 打开 **“任务列表”** 观察状态；任务会在后台按间隔持续重试，成功后记录实例 OCID。
5. 打开 **“通知设置”** 配置 SMTP（主机、端口、加密方式、用户名、授权码、发件人、收件人），可先“发送测试邮件”，保存后任务成功/失败会发送通知。

验证方法：`systemctl status oracle-amd-panel` 为 `active (running)`；浏览器可正常登录并看到各页面。

---

## 9. 升级与备份

### 9.1 备份

数据都在一个 SQLite 文件里，备份时请连同 WAL/SHM 一起复制（或先停服务再复制）。

```bash
# 方式一：热备份（服务运行中，尽量在低峰）
mkdir -p /root/backups
cp -a /opt/oracle-amd-panel/data/panel.db \
      /opt/oracle-amd-panel/data/panel.db-wal \
      /opt/oracle-amd-panel/data/panel.db-shm \
      /root/backups/ 2>/dev/null || true
tar -czf /root/backups/panel-db-$(date +%F-%H%M).tar.gz -C /opt/oracle-amd-panel data

# 方式二：冷备份（更稳，推荐）
systemctl stop oracle-amd-panel
tar -czf /root/backups/panel-db-$(date +%F-%H%M).tar.gz -C /opt/oracle-amd-panel data
systemctl start oracle-amd-panel
```

> **重要**：`PANEL_ENCRYPTION_KEY` 必须与数据库一起备份/保管；换机恢复时若密钥不同，库内的 OCI PEM 与 SMTP 密码将无法解密。建议把 `.env` 也离线安全保存一份（切勿提交版本库）。

### 9.2 升级

```bash
cd /opt/oracle-amd-panel
# 先备份（见上）
git pull            # 或上传新压缩包覆盖
. .venv/bin/activate
pip install -r requirements.txt
deactivate
chown -R oracle-amd:oracle-amd /opt/oracle-amd-panel
systemctl restart oracle-amd-panel
journalctl -u oracle-amd-panel -n 50 --no-pager
```

预期输出：服务重启后 `Active: active (running)`，日志出现 `Application startup complete.`。

### 9.3 回滚

```bash
cd /opt/oracle-amd-panel
git log --oneline -5           # 找到要回退到的提交
git checkout <commit-id>       # 或 git reset --hard <commit-id>
. .venv/bin/activate && pip install -r requirements.txt && deactivate
systemctl restart oracle-amd-panel
# 如数据库结构/数据异常，停止服务后用备份覆盖 data/ 再启动
```

---

## 10. 常见故障排查

1. **端口被占用（address already in use）**
   ```bash
   ss -ltnp | grep ':8000'      # 查看谁占用 8000
   ```
   若是旧的 uvicorn 进程，`systemctl stop oracle-amd-panel` 后确认进程退出，再启动。

2. **启动失败：缺少 PANEL_ENCRYPTION_KEY / PANEL_SESSION_SECRET**
   ```bash
   journalctl -u oracle-amd-panel -n 100 --no-pager | grep -i "PANEL_"
   ```
   现象：日志报“缺少 PANEL_ENCRYPTION_KEY，拒绝启动”。解决：按第 5 节生成并写入 `.env`，确保无多余空格/引号，`chmod 600 .env` 后 `systemctl restart`。

3. **systemd 起不来 / 一直 restarting**
   ```bash
   systemctl status oracle-amd-panel --no-pager
   journalctl -u oracle-amd-panel -n 200 --no-pager
   ```
   重点看 `ExecStart` 路径是否正确、`User=oracle-amd` 是否有权限读 `.env` 与写 `data/`、`.venv/bin/uvicorn` 是否存在。

4. **pip 安装很慢或超时**
   使用第 4 节的国内镜像命令；或设置 `export PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/` 后重试。

5. **SMTP 测试失败：连接超时**
   - 出站 **587/465** 可能被云厂商或本地防火墙封禁（25 端口通常被封，不建议）。
   - 检查 SMTP 主机/端口/加密方式是否与服务商一致；Gmail/QQ/163 需使用“应用专用密码/授权码”，不是登录密码。
   - 可在 VPS 上测试连通性：`curl -v telnet://smtp.qq.com:465`（能连上即为网络通，认证问题另查）。

6. **Let's Encrypt 申请证书失败**
   - 确认域名 A/AAAA 记录已解析到本机公网 IP；
   - 确认安全组放行 80（HTTP-01 验证需要）；
   - 查看 `certbot` 报错与 `/var/log/letsencrypt/letsencrypt.log`；
   - 反复失败可先确保 `http://your-domain.com/` 能打开，再重试 `certbot --nginx -d your-domain.com`。

7. **访问域名显示 502 Bad Gateway**
   - 多为后端未启动或崩溃：`systemctl status oracle-amd-panel`、`journalctl -u oracle-amd-panel`；
   - 确认 Nginx `proxy_pass http://127.0.0.1:8000;` 端口与 `ExecStart` 一致。

8. **忘记后台密码**
   - 本面板不提供匿名重置。可在停服务后，用 sqlite 删除 `users` 表中记录并删除 `app_settings` 里 `initialized` 标记，重启后重新走 `/setup`（**操作前务必备份数据库**）。

---

## 11. 安全清单

- [ ] **管理端口不对外**：uvicorn 只监听 `127.0.0.1:8000`，安全组只放行 `80/443`（及 SSH），绝不放行 8000。
- [ ] **启用 HTTPS**：用 Nginx+certbot 或 Caddy；启用后把 `PANEL_COOKIE_SECURE=true`。
- [ ] **私钥/SMTP 密码不以明文入库**：OCI PEM 与 SMTP 密码均用 AES-GCM 加密存储，接口与页面永不回显明文。
- [ ] **`.env` 绝不提交版本库**：仓库已包含 `.gitignore` 忽略 `.env`；确认 `git status` 不出现 `.env`。`.env` 权限 `600`。
- [ ] **妥善保管 `PANEL_ENCRYPTION_KEY`**：丢失将无法解密库内凭据；泄露则加密失去意义。与数据库分开、安全备份。
- [ ] **SMTP 证书默认校验**：不要随意关闭 TLS 校验；自签名选项默认关闭。
- [ ] **最小权限运行**：用专用 `oracle-amd` 系统用户，目录属主正确。
- [ ] **定期备份** `data/panel.db`（含 WAL/SHM）与 `.env`。
- [ ] **只使用临时公网 IP**：本工具不申请保留公网 IP（reserved 未绑定也计费）；如手动在控制台改了公网 IP 类型，请自行检查并释放。
- [ ] **关注免费额度风险**：Always Free 仅 home region 免费；200 GB 存储为租户级共享；终止实例默认保留启动卷，超出按量计费。

---

## 附录：端口与进程速查

| 项目 | 值 | 说明 |
|---|---|---|
| 应用监听 | `127.0.0.1:8000` | 仅本机，由反向代理转发 |
| 对外端口 | `80` / `443` | Nginx/Caddy |
| systemd 服务名 | `oracle-amd-panel` | `systemctl status/restart oracle-amd-panel` |
| 数据库 | `/opt/oracle-amd-panel/data/panel.db` | SQLite（WAL 模式） |
| 配置 | `/opt/oracle-amd-panel/.env` | 仅系统级配置，权限 600 |
| 日志 | `journalctl -u oracle-amd-panel` | 由 systemd/journald 收集 |

祝部署顺利！如遇问题，先看 `journalctl -u oracle-amd-panel -n 200 --no-pager`。
