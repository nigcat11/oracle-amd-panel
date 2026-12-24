# Oracle Cloud 免费 AMD 实例自动创建与可视化管理面板

一个轻量化、自托管的单 Python 服务：通过可视化界面配置 OCI API 签名凭据，创建并持续重试
Oracle Always Free 的“免费实例”创建任务，同时支持 **AMD Micro（`VM.Standard.E2.1.Micro`）**
与 **ARM Ampere A1.Flex（`VM.Standard.A1.Flex`）**，严格约束免费额度，并通过用户配置的 SMTP
发送成功 / 失败通知。

- 后端：FastAPI + Uvicorn + SQLite + OCI Python SDK
- 前端：Jinja2 + 原生 JavaScript（`fetch`），**无 Node 构建链、无 CDN 外链**
- 部署：systemd 托管，**无 Docker**，单 `uvicorn` 进程
- 安全：管理员密码 PBKDF2 加盐哈希、会话 Cookie 签名、OCI PEM 与 SMTP 密码 AES-GCM 加密

> 📦 部署到自己的 VPS：见 [手把手 VPS 部署教程](docs/VPS_DEPLOY.md)

---

## 1. 环境要求

- Python 3.10+（开发与自检使用 3.12）
- 无需 Node.js / npm、无需 Docker
- 可访问 OCI API 与所用 SMTP 服务的出网能力

## 2. 安装与启动

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# 编辑 .env：至少填写 PANEL_ENCRYPTION_KEY 与 PANEL_SESSION_SECRET
uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

生成随机密钥：

```bash
python3 -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
```

### systemd 部署

```bash
sudo cp oracle-amd-panel.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now oracle-amd-panel
sudo journalctl -u oracle-amd-panel -f
```

生产环境建议监听 `127.0.0.1`，并在 systemd 服务前放置 Nginx / Caddy 提供 HTTPS（见第 9 节）。

## 3. 首次访问设置密码 / 登录（重要）

本版本采用“首次访问设置密码”为主流程，`PANEL_ADMIN_PASSWORD` 为可选：

- **未设置 `PANEL_ADMIN_PASSWORD`**：系统视为未初始化。首次访问前端任意页面（`/`、`/tasks` 等）会自动跳转到
  `/setup` 设置后台密码（用户名默认 `admin`，密码不少于 8 位且两次一致）。设置成功即完成初始化并自动登录。
- **已设置 `PANEL_ADMIN_PASSWORD`**：首次启动用该密码初始化，系统直接进入已初始化状态，用该密码登录，不再走设置向导。
- 初始化完成后，所有前端页面与 `/api/*` 都需要登录（签名 Session Cookie，`HttpOnly`、`SameSite=Lax`，POST 携带 CSRF token）。
- 并发保护：初始化使用数据库事务（`BEGIN IMMEDIATE`）+ `app_settings.initialized` 主键 + `users.username` 唯一约束，
  并发首次初始化只有一个请求成功，其余返回 409。
- 已初始化后匿名访问 `/setup` 会被重定向到 `/login`，禁止匿名重置密码。
- 密码只以 PBKDF2 加盐哈希入库，不写日志、不出现在 API 响应中。

对应实现：`app/auth.py`（`is_initialized` / `setup_admin` / `create_admin_from_env` / `authenticate` /
`create_session` / `parse_session`）、`app/routes/auth_api.py`、`app/routes/pages.py`、`app/deps.py`、`app/templates/setup.html`。

## 4. 在 OCI 控制台创建 API 密钥

1. 登录 `cloud.oracle.com`；
2. 右上角个人资料 → **API 密钥**（My profile → API keys）；
3. **添加 API 密钥** → 生成密钥对 → 下载私钥（PEM，仅能下载一次）；
4. 复制配置预览中的 **User OCID、Tenancy OCID、Fingerprint、Region**；
5. 在面板“凭据管理”页填写并保存。保存时后端会校验凭据并强制要求 **region == 租户 home region**。

> 说明：OCI 的 “API Token” 实际是 **API 签名密钥**（User OCID + Fingerprint + PEM 私钥 + Tenancy OCID + Region），
> 请勿误粘贴 Console Session Token（会话令牌不能用于 Compute 创建）。

## 5. 创建向导与免费额度约束

创建向导 4 步（AMD / ARM 通用）：

1. **选择实例类型与 Profile / AD**：实例类型支持 **AMD**（`VM.Standard.E2.1.Micro`，固定 1 OCPU / 1 GB，最多 2 台）与 **ARM**（`VM.Standard.A1.Flex`，弹性 1–4 OCPU、1–24 GB，租户合计 4 OCPU / 24 GB）。选择 ARM 时会显示醒目提示：“只有升级号（已升级账号）才有 4 OCPU / 24 GB 的免费 Ampere A1 额度；免费试用号通常无法创建满配 ARM 实例。”并展示 ARM 已用额度；仅展示已通过 home region 校验的 Profile。
2. **选择镜像**：按所选实例类型对应的 shape（ARM 使用 `VM.Standard.A1.Flex`）拉取架构兼容的免费合格镜像（Oracle Linux / Ubuntu / CentOS，`AVAILABLE` 状态，优先 Always Free 标记），并显示默认启动卷 GB。
3. **启动卷**：显示剩余免费存储、统计范围（`scope`）与警告。启动卷不得低于镜像默认值、不超过允许上限；
   `scope == "single_compartment"`（权限不足无法跨 compartment 统计）时上限收紧为 50 GB。存储 200 GB 额度对 AMD/ARM 一致。启动卷还可选 VPU 性能档（默认 10 Balanced；选择更高档可能计费，详见“启动卷 VPU（性能档）”一节）。
4. **确认**：实例名、Subnet OCID、重试间隔、成功后邮件、临时公网 IP。公网 IP 文案固定为
   “使用临时公网 IP（ephemeral），随实例终止自动释放；不会申请保留公网 IP（reserved，未绑定也计费）。”

免费额度硬约束（每次 `POST /api/tasks` 都由后端实时复核，前端标志不作放行依据）：

- **AMD**：`VM.Standard.E2.1.Micro` 每租户最多 **2 台**（固定 1 OCPU / 1 GB）；
- **ARM**：`VM.Standard.A1.Flex` 所有实例 OCPU 之和 **≤ 4**、内存之和 **≤ 24 GB**（含本次请求）；`ocpus` 取 1–4、`memory_gb` 取 1–24 的整数，不强制 OCPU:内存 = 1:6；
- 免费存储总量 **≤ 200 GB**（启动卷 + 块卷，AMD/ARM 共享）；
- 启动卷 **不低于镜像默认值**；
- 仅 **home region** 免费；非 home region Profile 一律拒绝保存；
- 免费存储查询失败默认阻止提交，不提供“忽略并继续”。

## 6. 常见邮箱 SMTP 参数

| 服务商 | SMTP 主机 | 端口 / 加密 | 说明 |
|---|---|---|---|
| Gmail | `smtp.gmail.com` | 587 STARTTLS 或 465 SSL | 需开启两步验证并使用应用专用密码 |
| QQ 邮箱 | `smtp.qq.com` | 465 SSL 或 587 STARTTLS | 使用授权码，不是登录密码 |
| 163 邮箱 | `smtp.163.com` | 465 SSL 或 587 STARTTLS | 使用授权码 |
| Outlook / Office365 | `smtp.office365.com` | 587 STARTTLS | 部分租户需启用 SMTP AUTH |

> 以上参数**以服务商当前文档为准**，可能变化。授权码请在对应邮箱的“设置 → 账户 → POP3/SMTP/IMAP”中开启并生成。

### 6.1 认证方式（basic 密码 / OAuth2）

- **密码 / 应用专用密码（basic）**：使用 `server.login(username, password)`。Gmail 需开启两步验证并生成“应用专用密码”；QQ/163 使用“授权码”（不是登录密码）；Outlook/Office365 多数租户已关闭基础认证，请改用 OAuth2。
- **OAuth2（XOAUTH2）**：用 `refresh_token` 换取 `access_token`，再以 `XOAUTH2` 认证。需填写 OAuth Client ID、Client Secret、Refresh Token；Token URL 可留空，按 SMTP 主机推断（Gmail / Outlook）。

Token 端点与建议 scope：

| 服务商 | Token URL | 建议 scope |
|---|---|---|
| Gmail | `https://oauth2.googleapis.com/token` | `https://mail.google.com/` |
| Outlook / Office365 | `https://login.microsoftonline.com/common/oauth2/v2.0/token` | `https://outlook.office.com/SMTP.Send offline_access` |

获取 refresh_token 概述：在对应云平台创建 OAuth 客户端（Google Cloud Console / Azure AD 应用注册），把 `redirect_uri` 指向可接收授权码的临时端点，用户授权后以授权码换取 token，即可得到 `refresh_token`（一次性操作，之后长期使用）。Google 需启用 Gmail API 并使用上述 scope；Microsoft 需在应用注册中允许公共客户端流并授予 `SMTP.Send`。

端口建议：**465（SSL）或 587（STARTTLS）**；**25 端口常被封禁，不建议**。

> **POP3/IMAP 仅用于收件，不能用于发送通知**；本面板仅增强 SMTP 发送能力，不引入 POP3/IMAP。

### 6.2 OAuth2 授权助手（浏览器获取 refresh_token）

在“通知设置”页点击“🔑 用浏览器授权获取 Token”进入 `/notifications/oauth`：

1. 先到服务商后台登记**回调地址**（必须与页面中的 `redirect_uri` 完全一致，且为 **HTTPS**，localhost 除外）：
   - **Azure（Outlook/Office365）**：应用注册 → 身份验证 → 添加平台“Web” → 重定向 URI 填 `https://<你的域名>/notifications/oauth/callback`；API 权限为 **Office 365 Exchange Online** 添加**委派权限 `SMTP.Send`**（并勾选 `offline_access`），scope 用 `https://outlook.office.com/SMTP.Send offline_access`。此外该邮箱/租户必须**已开启 SMTP AUTH**，否则发送会报 `535 5.7.3 Authentication unsuccessful`，可用 Exchange 管理员执行 `Set-CasMailbox -Identity user@yourdomain -SmtpClientAuthenticationDisabled $false` 开启。注意 `SMTP.Send` 是**用户委派**权限（本页授权码流程用）；若做后台守护（client credentials、无用户登录）则需**应用权限 `SMTP.SendAsApp`** + 管理员同意 + Exchange 服务主体注册，二者不同，勿混用。
   - **Google（Gmail）**：Google Cloud Console → OAuth 客户端（Web 应用）→ 已获授权的重定向 URI 填 `https://<你的域名>/notifications/oauth/callback`；启用 Gmail API。
2. 在助手页选择服务商、填 OAuth Client ID / Client Secret；`redirect_uri` 默认已填为当前站点 + `/notifications/oauth/callback`。
3. 点“开始授权”，浏览器跳转服务商同意页；同意后回跳结果页，展示 `access_token` / `refresh_token` / `expires_in` / `scope` / `token_type`，可一键复制。
4. Gmail 需附加 `access_type=offline&prompt=consent` 才会返回 refresh_token（助手已自动附加）；Outlook 需 `offline_access`。
5. 点“把此 refresh_token 保存到当前 SMTP 配置（OAuth2）”，会加密写入启用的 SMTP 配置；也可手动复制到“通知设置”。

> 安全：`client_secret` 仅在服务端换取 token 时使用，不进入返回浏览器的授权 URL、不回显、不写入日志；`state` 为一次性、约 15 分钟有效并绑定当前登录会话，回调时校验；授权失败结果页会区分 `state / token / param / provider` 等阶段。

### 6.3 Microsoft Graph 发信（推荐 Outlook/Office365）

- 在 Azure 应用注册中为应用添加 **委派权限 `Mail.Send`**（并勾选 `offline_access`）。
- 到“🔑 用浏览器授权获取 Token”页把服务商选为 **Microsoft Graph（Outlook/Office365 推荐）**，授权后获取 `refresh_token`。
- 在“通知设置”把 **发送方式 = Microsoft Graph（Outlook/Office365 推荐）**，填写 OAuth Client ID / Client Secret / Refresh Token / Token URL（默认 `https://login.microsoftonline.com/common/oauth2/v2.0/token`）、发件人（授权邮箱账号）、收件人。
- Graph 通过 `POST https://graph.microsoft.com/v1.0/me/sendMail` 发信；换取 token 时 scope 使用 `https://graph.microsoft.com/.default`；采用**委派**方式（由已授权的用户邮箱发信），**无需开启 SMTP AUTH**。
- 与 SMTP/XOAUTH2 的区别：SMTP+XOAUTH2 走 `smtp.office365.com` 且要求开启 SMTP AUTH；Graph 走 HTTPS API，仅需委派 `Mail.Send`，更适合 Outlook/Office365。

## 7. 通知测试、发送记录与排查

- “通知设置”页可保存 SMTP 配置并**发送测试邮件**；返回 `{ok, stage, message}`，`stage` 区分 `token/connect/auth/from/to/send`（`token` 表示 OAuth2 换取 access_token 失败）。
- 测试失败不会保存为启用状态；同一时间只有一套启用的 SMTP 配置（保存时原子切换）。
- 发送记录在“通知设置”页底部（最近 50 条）。
- 常见失败：出站 587/465 端口被防火墙封禁（25 端口常被封，建议 465/587）；认证失败通常是用了登录密码而非授权码；
  收件人被拒可能是收件地址拼写或对方拒收。

### 7.1 通知配置的查看与修改

“通知设置”页加载时会读取已有配置并回填表单（主机/端口/加密/用户名/发送方式/认证方式/OAuth Client ID/Token URL/发件人/收件人/启用状态）；密码、OAuth Client Secret、Refresh Token **一律留空（占位“留空表示不修改”）**，绝不回显。已有配置时保存按钮为“保存修改”，无配置为“新建配置”；仍为单配置 upsert（name=default）。页面中的“当前配置”摘要展示名称、发送方式、主机/Graph、发件人、收件人、启用状态与上次结果/时间。

### 7.2 运行中任务的错误通知（详细、可调频次）

- 仅针对**重试类错误**（容量不足、限流、瞬时错误）发送**详细错误提醒**；**终止性失败**仍单独发送一次失败通知，不重复发送错误提醒。
- 两种触发方式（满足任一即发送）：**每累计 N 个错误**（默认 3）或**每 M 分钟**（默认 30 分钟）提醒一次；发送后计数清零并记录本次时间。
- 在“通知设置 → 错误通知设置”可调整：启用开关、累计错误数、间隔分钟，保存后立即生效（存 `app_settings`）。
- 邮件正文包含：任务 ID、实例名称、实例类型（AMD/ARM）、可用域、镜像、当前状态、已尝试次数、错误分类（容量不足/限流/瞬时等）、OCI 错误码、**完整错误信息（不截断）**、建议操作、下次重试时间、发生时间。

## 8. 任务日志、暂停 / 恢复 / 取消

- 任务列表每 10 秒轮询本地 SQLite；任务详情每 5 秒轮询本地状态，**均不触发 OCI 调用**。
- 任务详情展示最近 50 条尝试记录、实例 OCID（不截断可复制）。
- 暂停：`paused`，保留计数器与下次尝试时间；恢复：回到 `retrying` 并立即尝试；取消：`cancelled`，不可恢复。
- 后台 Worker 与 Web 进程同进程、单线程每 5 秒扫描；重启后自动恢复 `pending/retrying` 任务，`created` 不再重复创建。
- 错误分类：`capacity`（容量不足持续重试）、`rate_limit`（指数退避）、瞬时错误（有限重试，连续 5 次失败）、
  `quota/auth/not_found/hard`（立即失败并发失败通知）。

## 9. 安全注意事项

- 管理端口默认仅监听 `127.0.0.1`；**不要直接暴露到公网**。生产请在前端放 Nginx/Caddy 提供 HTTPS。
- OCI 私钥与 SMTP 密码使用 AES-GCM 加密入库；日志、API 响应、错误信息不出现私钥 / SMTP 密码 / 完整 config。
- 会话 Cookie：`HttpOnly`、`SameSite=Lax`、基于 `PANEL_SESSION_SECRET` 的 HMAC 签名；POST 请求携带 CSRF token。
- SMTP 证书默认校验；自签名证书选项默认关闭且有风险提示。
- 建议为面板单独创建受限用户运行 systemd 服务（示例中为 `oracle-amd`），并设置 `chmod 600 .env`。
- 建议定期备份 `data/panel.db`（含加密后的凭据密文，务必同时妥善保管 `PANEL_ENCRYPTION_KEY`）。

Nginx HTTPS 反向代理示例：

```nginx
server {
    listen 443 ssl;
    server_name panel.example.com;
    ssl_certificate     /etc/letsencrypt/live/panel.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/panel.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

## 10. 沙盒验证与部署验收（分开）

### 沙盒可完成

```bash
python -m compileall app
python -m unittest discover -s tests
python scripts/selfcheck.py
```

不发起任何真实 OCI / SMTP 网络请求；测试全部使用 `FakeOciClient` / `FakeSender`，fixture 数据明确标记为 mock。

### 部署环境验收

- 真实 OCI 凭据保存前校验，错误凭据被拒绝且原因可读；
- 真实查询可用域、免费镜像、免费存储、AMD 实例数；
- 真实发起 `VM.Standard.E2.1.Micro` 创建：容量不足重试、429 退避、硬错误失败；
- 创建成功记录实例 OCID 并停止后续创建；
- 真实 SMTP 测试邮件成功 / 失败显示具体阶段；
- systemd 启动、重启恢复未完成任务，已创建任务不重复创建；
- 暂停 / 恢复 / 取消行为符合规格。

## 11. CPU 闲置回收提示

Oracle Always Free 实例若 **7 天 CPU 利用率低于 20% 可能被回收**。本工具只负责创建，**不负责保活**。

---

## 12. 免费额度与扣费风险

- **home region**：Always Free 仅在租户 home region 免费；本工具拒绝保存非 home region Profile。如你在控制台或其他工具中于非 home region
  创建 `VM.Standard.E2.1.Micro`，将按量计费。
- **公网 IP**：本工具只使用 ephemeral public IP；reserved public IP 未绑定也计费。请勿在控制台把 ephemeral 转为 reserved，
  也不要自行申请 reserved IP；请到“公网 IP → 保留公网 IP”页面自行检查并释放。
- **启动卷**：终止实例默认保留启动卷；200 GB 免费额度是**租户级共享**；超出按量计费；本工具不自动删除卷。
- **AMD 配额**：每租户最多 2 台 `VM.Standard.E2.1.Micro`；已有 2 台时本工具阻止创建；在其他工具中创建的 AMD 实例也计入配额。
- **ARM 配额**：`VM.Standard.A1.Flex` 免费额度为租户级合计 **4 OCPU / 24 GB**；本工具按所有运行中 ARM 实例的 OCPU 与内存之和校验，超限阻止创建；在其他工具中创建的 ARM 实例也计入。
- **只有升级号才有 4 OCPU / 24 GB**：Oracle Always Free 的 Ampere A1 4 OCPU / 24 GB 通常仅对**升级账号（Pay As You Go）**开放；免费试用号/纯免费账号往往无法创建满配 ARM 实例，请以 OCI 控制台实际配额为准。
- **CPU 闲置回收**：7 天 CPU 利用率低于 20% 可能被回收（AMD/ARM 均适用）；本工具不负责保活。
- **不提供绕过**：本工具不提供任何忽略免费校验的选项；如需付费资源，请使用 OCI 控制台或其他工具并自行确认计费。
- **统计范围**：免费存储统计在权限不足时仅覆盖配置的 compartment，并收紧可分配额度；请在提交前到控制台核对总占用。

## 13. 启动卷与终止实例

终止实例**不自动删除启动卷**；200 GB 免费额度是租户级共享；超出部分按量计费；本工具只负责创建、不负责清理，
清理需你在 OCI 控制台操作。任务详情页对 `created`、以及 `failed` 且已有实例 OCID 的任务会显示启动卷保留提示。

## 14. API Token 说明

OCI 的 “API Token” 实际是 **API 签名密钥**（User OCID + Fingerprint + PEM），不是 Console Session Token；
请避免误粘贴不能在 Compute 创建中使用的令牌。

## 15. 启动卷 VPU（性能档）

启动卷性能以 **VPU（Volume Performance Units，VPUs/GB）** 衡量，本工具在创建向导“步骤 3：设置启动卷”中允许选择：

- **10（Balanced）**：默认值，**通常为免费基线**；向导默认 10。
- **20（Higher Performance）**：更高性能档。
- **30–120（整数，Ultra High）**：最高性能档（可选择常用值或自定义 30–120 整数）。
- **Lower Cost（0）不适用于启动卷**：本工具拒绝 0。

**重要风险提示**：高 VPU **并非官方承诺免费，可能产生额外费用**（即使启动卷容量在 200 GB 免费额度内）。官方文档仅保证 ≤200 GB 容量免费，VPU 在价格表中是独立计费项。请以账单为准（**OCI 账单 / Usage Report**），并务必在 **Billing 设置消费预警（如 $0.01）**。

实现说明：本工具通过 OCI SDK 的 `InstanceSourceViaImageDetails.boot_volume_vpus_per_gb` 传入该值（字段名以实际安装的 `oci` 包为准，本仓库使用 `oci==2.167.3`）。后端对 `vpus_per_gb` 做白名单校验（仅允许 **10、20 或 30–120 的整数**），非法值（如 0、25、121、负数）一律拒绝创建；`tasks` 表新增 `vpus_per_gb INTEGER NOT NULL DEFAULT 10`，旧库启动时自动迁移并回填 10。

## 16. SSH 公钥、一键生成密钥与 IPv6

- **一键生成密钥对**：在“创建向导 → 步骤 4”的 SSH 公钥处点击「🔑 一键生成公钥私钥」，后端用 `cryptography` 生成 **ed25519** 密钥对：公钥自动填入公钥框，私钥以 `id_ed25519`（OpenSSH PEM）触发浏览器下载。**私钥仅返回一次、不落库、不写日志，丢失无法找回**。
- **SSH 公钥注入原理**：创建实例时把公钥写入 `LaunchInstanceDetails.metadata = {"ssh_authorized_keys": <公钥>}`；Profile 可保存默认公钥（`oci_profiles.ssh_public_key`），向导未填写时回退使用。公钥需以 `ssh-rsa` / `ssh-ed25519` / `ecdsa-sha2-` 开头，否则拒绝创建。
- **连接实例**：`ssh -i <你的私钥路径> opc@<公网IP>`（Oracle Linux / CentOS 用 `opc`；Ubuntu 用 `ubuntu`）。若暂时拿不到公网 IP，请到 OCI 控制台或任务详情查看；日志中会尽力回填 `tasks.public_ip`。
- **IPv6（可选，默认关）**：勾选“分配 IPv6 公网地址”会把 `CreateVnicDetails.assign_ipv6_ip=True`。前置条件：先在 VCN 分配 IPv6 前缀、子网添加 IPv6 CIDR、公有子网路由 `::/0 → Internet Gateway`，否则 OCI 会拒绝。IPv6 地址免费、不占 200 GB 免费存储额度。

---

## 实现备注

- 依赖版本：`fastapi==0.115.0`、`uvicorn==0.30.6`、`jinja2==3.1.4`、`python-multipart==0.0.9`、
  `oci==2.167.3`、`cryptography==43.0.1`；测试额外使用 `httpx==0.27.2`（FastAPI `TestClient` 依赖）。实际安装版本与任务书要求一致。
- OCI SDK 差异：`oci.exceptions.ServiceError` 构造签名为 `(status, code, headers, message)`，封装层已按实际签名构造 fixtur 错误。
- OCI SDK 差异（home region）：任务书 §6.1 示例中的 `oci.identity.RegionClient` 为笔误，实际 SDK 应使用 `oci.identity.IdentityClient(...).list_region_subscriptions(tenancy_ocid)`，已修正（`app/oci_client.py` `RealOciClient.get_home_region`）。
- OCI SDK 差异（存储统计）：免费存储统计需用 `oci.core.BlockstorageClient` 的 `list_boot_volumes` / `list_volumes`；`oci.core.ComputeClient` 并无这两个方法（任务书 §6.4 示例已同步修正）。
- Compartment：任务书 `oci_profiles` 表未包含 compartment 字段，本实现统一以 **租户根 compartment（tenancy_ocid）** 作为查询 / 创建 compartment；
  跨 compartment 统计失败时降级为单 compartment 并收紧额度。
- 只读缓存：`list_region_subscriptions`（home region）、`list_availability_domains`、`list_images`、`free-storage`（boot+volumes+instances）
  均带进程内 TTL 缓存与每分钟速率限制；缓存命中响应含 `cached: true` 与 `cached_at`；超限返回 429 且附 `Retry-After`。
- 公网 IP：仅通过 `assign_public_ip=True` 获取 ephemeral IP，代码中不存在 reserved / 保留公网 IP 创建调用。
- 实例规格：AMD 使用 `VM.Standard.E2.1.Micro`（不传 shape_config）；ARM 使用 `VM.Standard.A1.Flex` 并通过 `LaunchInstanceShapeConfigDetails(ocpus=..., memory_in_gbs=...)` 传入弹性规格。`tasks` 表新增 `instance_type / shape / ocpus / memory_gb / vpus_per_gb` 列，旧库启动时自动 `ALTER TABLE` 迁移（默认回填为 AMD / 10）。
- XOAUTH2 认证串：`build_xoauth2_string()` 返回 base64 的 **ASCII str**（`smtplib.auth` 会自行 `.encode('ascii')`）；不要返回 bytes，否则报 `'bytes' object has no attribute 'encode'`。
- Microsoft Graph 发信：`GraphSender` 用 refresh_token 换 token（scope `https://graph.microsoft.com/.default`）后 POST `https://graph.microsoft.com/v1.0/me/sendMail`（JSON，`saveToSentItems=true`，不设置 from）；`smtp_configs` 新增 `delivery_method`（smtp|graph，默认 smtp），`Notifier.process_pending` 按该值选择 GraphSender 或 SmtpSender。
- 防绕过：所有创建请求在后端实时复核免费额度；请求若携带禁用字段一律 400 拒绝（清单集中维护于 `app/forbidden.py`）。
- `.env` 仅含系统级配置；OCI 凭据与 SMTP 密码全部由前端录入并加密入库。
