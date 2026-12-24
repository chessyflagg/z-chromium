# z-chromium

**简体中文** · [English](README.en.md) · [快速部署](#快速部署) · [连接浏览器](#连接浏览器) · [远程 CDP 网关](#远程-cdp-网关) · [日常运维](#日常运维)

z-chromium 是一个自托管的 Chromium 管理平台。在一台 Linux 主机上运行多个持久化浏览器，通过网页桌面完成人工登录和操作，再让 Playwright 或其他支持 Chrome DevTools Protocol（CDP）的服务接管同一个浏览器。

## 主要功能

| 功能 | 说明 |
| --- | --- |
| 独立实例 | 每个实例使用独立的 Docker 容器、用户数据目录和端口。重启后保留原有地址、浏览器配置和下载文件 |
| 人工接管 | 通过网页桌面查看和操作页面。自动化客户端断开后，浏览器可继续运行，客户端可重新连接 |
| 远程授权 | 多个实例共用一个 HTTPS/WSS 网关。按实例和服务签发凭据，限制来源 IP，查看连接数并随时撤销授权 |
| 集中管理 | 按名称、分组或端口查找实例，分别设置代理、CPU 和内存上限 |
| 运行维护 | 支持异常恢复、空闲回收、按需资源采样和镜像版本锁定 |

## 快速部署

### 1. 准备 Linux 主机

安装 Git、Docker Engine 和 Docker Compose v2 或更高版本。当前用户需能运行 `docker ps`，管理端通过本机 `/var/run/docker.sock` 创建和管理浏览器容器。

选择可写的安装目录，路径只使用英文字母、数字、点、斜杠、下划线和连字符。为浏览器数据、下载和备份预留磁盘空间。

### 2. 启动管理端

```sh
git clone https://github.com/chessyflagg/z-chromium.git
cd z-chromium
sudo chown root:root cdp-forward proxy_bridge.py tor/install tor/run
sudo chmod 755 cdp-forward proxy_bridge.py tor/install tor/run
sh scripts/configure.sh
docker compose config --quiet
docker compose up -d --build
docker compose ps
```

初始化脚本创建权限为 `600` 的 `.env`，已有配置会保留。默认账号为 `admin`，随机密码保存在 `ENDLESS_PASSWORD`。请在私有终端查看并妥善保管。

保持 `Z_ROOT` 指向宿主机上的项目绝对路径，确保管理端用户可读写 `data/`。如果使用 root 初始化，管理端默认以 UID/GID `1000:1000` 运行。

### 3. 创建第一个浏览器

面板默认监听服务器的 `127.0.0.1:8790`。远程管理时，在自己的电脑上执行以下命令，将 `user@server` 替换为 SSH 登录目标，保持连接。

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:8790:127.0.0.1:8790 user@server
```

1. 打开 [管理面板](http://127.0.0.1:8790/)，使用 `.env` 中的管理账号登录。
2. 首次使用空的实例目录时自动创建并启动一个无头主浏览器，首次启动将下载镜像。升级旧安装时，在目标实例菜单选择 **设为主实例**。系统不会自动指定旧实例。
3. 需要登录时先点 **切换有头模式**，再点 **打开桌面**。切换会重启 Chromium，页面中未提交的数据可能丢失。关闭桌面后再连接 Agent。额外实例通过 **新建实例** 创建，手动启动或由网关按需唤醒。

> [!WARNING]
> CDP 允许客户端控制浏览器及已登录的页面。面板密码和实例密码不会保护原始 CDP 端口。请将管理面板、Docker socket 和原始 CDP 端口保留在受信任的网络边界内。隔离能够直接访问浏览器容器 `9223` 端口的不可信负载。

## 连接浏览器

自动化客户端统一走[远程 CDP 网关](#远程-cdp-网关)。为每个服务签发目标实例的独立授权，原始调试端口保留在宿主机内部。

### 使用 Playwright

在客户端安装 `playwright-core`，将以下代码保存为 `connect.cjs`。它连接已运行的 Chromium 并读取版本。

```js
const { chromium } = require('playwright-core');

async function main() {
  const endpoint = process.env.CDP_ENDPOINT;
  if (!endpoint) throw new Error('Missing CDP_ENDPOINT');
  const authorization = process.env.CDP_AUTHORIZATION;
  const browser = await chromium.connectOverCDP(endpoint, {
    headers: authorization ? { Authorization: authorization } : {},
    timeout: 65000,
  });
  try {
    console.log(browser.version());
  } finally {
    await browser.close();
  }
}

main().catch(() => {
  console.error('CDP connection failed');
  process.exitCode = 1;
});
```

```sh
npm install playwright-core
node connect.cjs
```

请按下节说明通过客户端的密钥管理工具注入连接变量。

## 远程 CDP 网关

网关默认关闭。启用后，外部服务通过一个端口访问已授权的浏览器，无需为每个实例维护 SSH 隧道。网关只提供浏览器级 CDP 发现和 WebSocket 连接。管理面板继续监听回环地址。

### 配置网关

1. 选择宿主机上可用的具体 IPv4 或 IPv6 地址，优先使用私网或 VPN。在防火墙中仅允许可信客户端访问网关端口。
2. 将客户端信任的 PEM 证书链和对应私钥分别放到 `data/tls/cdp.crt` 和 `data/tls/cdp.key`。证书需覆盖客户端使用的域名或 IP，私钥只允许管理员和管理进程读取。
3. 保留 `ENDLESS_PASSWORD`，在 `.env` 中加入以下配置。将示例地址替换为实际值，确保客户端能将域名解析到网关。

```dotenv
Z_CDP_BIND=10.0.0.8
Z_CDP_HOST=cdp.example.com
Z_CDP_PORT=9443
```

运行 `docker compose up -d` 应用配置。更换证书后执行 `docker compose restart manager` 重新加载。跨机监听必须使用 TLS。网关启动失败时，在 **远程 CDP** 或管理端日志中查看原因。

### 授权与连接

打开实例卡片的 **远程 CDP**，填写服务名称和网关实际看到的来源 IPv4、IPv6 或 CIDR，例如 `10.0.0.21` 或 `10.0.0.0/24`，点击 **生成授权**。建议每个服务单独授权。网关使用 TCP 对端地址判断来源，忽略转发头。

| 接入方式 | `CDP_ENDPOINT` | `CDP_AUTHORIZATION` |
| --- | --- | --- |
| HTTPS 发现 | **复制地址** 得到的 HTTPS 地址 | **复制请求头值** 得到的完整 `Bearer …` |
| 固定 WSS 链接 | **复制固定链接** 得到的完整 `wss://…/connect/…` 地址 | 留空 |

- 使用自定义客户端时，HTTPS 模式需在 `GET /json/version` 和随后的 WebSocket 握手中都携带 `Authorization`。重连时重新发现浏览器地址。只接受 URL 的客户端可使用固定 WSS 链接。
- 凭据只显示一次。固定链接包含完整令牌，请避免将链接写入命令历史、请求日志或错误报告。
- 点击 **刷新状态** 查看连接数。**轮换** 会保留授权范围与到期时间，原令牌、连接和关联协作链接立即失效。**撤销** 会终止该授权。更改面板或实例密码不会撤销服务授权。
- **暂停网关** 会断开机器连接并取消 Agent 发起的协作，仍保留监听和管理员入口。恢复后有效授权可重新连接。只使用基础 Compose 时，清空 `Z_CDP_BIND` 并执行 `docker compose up -d` 可关闭网关。单端口部署还需停止 `edge` 才能关闭对外入口。

### Agent 通过 MCP 接入

在 Agent 主机准备 Node.js 24，将 [server.cjs](mcp/server.cjs) 放到单独目录，在该目录执行 `npm install --no-save playwright-core@1.66.1`。将 MCP 客户端设为通过 stdio 运行 `node /绝对路径/server.cjs`。通过客户端的私密环境变量传入 HTTPS 地址 `CDP_ENDPOINT` 和带 Bearer 前缀的 `CDP_AUTHORIZATION`。为每个 Agent 单独签发主实例授权。当前每个进程绑定一个授权实例。

第一次浏览操作自动连接。可用 `browser_acquire`、`browser_renew`、`browser_release` 主动申请、续租和释放。连续 120 秒没有工具操作时适配器断开。支持打开、切换标签、读取可见文本、点击、输入、等待、执行脚本和截图。状态查询只查看适配器连接，截图仅作为当次结果返回。

同一实例同一时间接受一个服务身份，同一授权最多两条网关连接。其他服务和桌面中继遇到占用时返回 409。新授权默认 30 天，可设 1–365 天。旧授权不自动过期。同一来源一分钟内认证失败 10 次后，该时段剩余请求返回 429。原始回环 CDP 绕过控制权和空闲保护，自动化请使用网关。

### 单端口远程管理和协作

可选的 [TLS 入口](compose.public.yaml) 共用一个 HTTPS/WSS 端口。入口独立运行，管理端和 CDP 监听器仍只绑定回环地址。建议仅对受信来源开放该端口，拒绝对外开放管理端、内部网关及浏览器映射端口。

1. 在 `data/public-tls` 放置与访问域名匹配的 `fullchain.pem`、`key.pem`。仅允许部署用户读取私钥。入口容器需要读取 `edge.py`。
2. 在私有 `.env` 设置 `Z_PUBLIC_ORIGIN=https://browser.example.org:15342`，替换域名，末尾不加斜线。将 `Z_EDGE_TOKEN` 设置为独立的随机值（至少 32 个字符），管理密码至少 16 个字符。请勿使用示例域名或测试证书提供正式服务。
3. 运行以下命令。更换证书后用同一组 Compose 文件重启 edge。停机时也需使用两个文件。

```sh
docker compose -f compose.yaml -f compose.public.yaml config --quiet
docker compose -f compose.yaml -f compose.public.yaml up -d --build
```

在 HTTPS 根地址登录。管理员会话有效 30 分钟。同一来源在一分钟内连续失败 5 次后暂时限制登录。入口不转发旧桌面、实例密码和本地 CDP 地址接口。授权来源填写客户端实际来源 IP 或网段。不要在入口前添加改变来源 IP 的代理。

- **协作**。从管理卡片签发 10 分钟的一次性观看或接管链接。浏览器地址片段包含凭据，请仅私下交付。观看传输 JPEG，服务端拒绝输入。管理员确认接管后，原观看票据失效。画面和输入每次取 CDP 发现的首个页面，可能与 Agent 选中的标签不同。处理敏感操作时请只保留一个标签，输入前确认页面。接管会断开网关连接，可点击、滚动及输入。空闲无头实例会重启为有头，最后一位离开、无控制连接后自动恢复。观看已有 Agent 的任务时保持原模式。重启可能丢失一次性挑战，登录任务宜提前固定有头。
- **Agent**。将 `CDP_ENDPOINT` 设为同一 HTTPS 根地址。用 `browser_watch_url` 获取只读链接，用 `browser_request_human` 提交 `login`、`verification`、`review` 或 `other`，再用 `browser_human_status` 查询返回的 ID。人工链接只通过已配置的通知发送，管理员可在面板更新链接。完成后重新连接并核对页面，不自动重放提交。
- **维护授权**。创建授权时单独勾选，仅用于绑定实例。先释放连接再启停，停止后才可修改模式和网络。可查询状态、审计。调用 `browser_preview` 预览 `cleanup`、`delete` 或 `revoke`，核对目标和范围后在 60 秒内用 `browser_confirm` 提交相同操作及一次性确认值。删除限停止的受管额外实例，撤销仅限自身授权。旧凭据不自动获得维护权限。协作和维护工具依赖此入口的 `/api/agent`。
- **数据**。清理策略默认禁用自动执行。启用后每小时处理已停止的受管实例，默认缓存 7 天、下载 30 天，额外实例停用 7 天后整份删除，整份删除优先。各项可填 0 关闭。主实例永不整份自动删除。文件清理限 `.cache/chromium` 和 `Downloads`，不清理历史、登录数据或扩展。审计保存在 `data/audit.sqlite`，保留约两万条。通知配置保存在 `data/notifications.json`，含敏感字段，限制目录访问。使用 SMTP 隐式 TLS 或 STARTTLS，远程 OneBot 需要 HTTPS。更换通知服务或 SMTP 账号时重新填写对应凭据。接管通知仅带站点来源，省略页面路径和查询参数。接管链接允许操作浏览器，请限制收件人。

### 启动页与代理认证

新建实例默认从 `about:blank` 启动，避免初始新标签加载异常阻塞自动化连接。可在编辑配置中指定不含查询、凭据或片段的 HTTP(S) 启动页，清空后恢复浏览器默认行为。既有实例没有启动页设置时保持原状。

先在编辑配置里保存代理地址，停止实例后从菜单进入 **代理认证**。用户名和密码独立保存在该实例目录的 `proxy-private.json`，只读挂载到容器，禁止在不同信任域共享同一个实例。切换地址前需先移除认证。认证时 Chromium 通过容器内部回环 SOCKS5 接口连接上游。HTTP(S) 上游需支持 Basic 和 CONNECT，未加密的 HTTP 和 SOCKS5 仅适用于可信网络。上游拒绝时不会改为直连。启用认证的实例不支持克隆。Tor 与显式代理互斥，启用 Tor 时容器启动可能需要访问软件源安装依赖。

## 日常运维

| 任务 | 操作 |
| --- | --- |
| 修改端口 | 停止实例后，在 **编辑配置** 中同时指定不同的桌面和 CDP 端口，范围为 1024–65535。冲突时保留原端口 |
| 设置代理和资源上限 | 支持 HTTP、HTTPS、SOCKS5 代理。地址和认证分开配置。CPU 和内存上限留空或填 0 表示不限。修改后重启实例生效 |
| 查看资源和日志 | 点击 **资源采样** 查看占用，可开启前台自动刷新。**审计日志** 支持按实例、操作者和起始时间筛选最近 200 条匹配事件，完整管理端日志使用 `docker compose logs manager` 查看 |
| 空闲策略 | `Z_IDLE_SLEEP=600` 表示空闲 10 分钟暂停，`Z_IDLE_CLOSE=2400` 表示从上次使用起累计 40 分钟关闭。单位为秒，0 禁用对应阈值。每 10 秒检查一次。`Z_MAX_RUNNING=2` 包含已暂停的实例 |
| 更新 Chromium | 在 **内核版本** 中检查更新。每日检查默认关闭，只查询镜像清单。升级前先备份，再拉取镜像并逐个重启实例。可锁定本地版本或切回上一镜像 |

新实例默认 1 核和 1536 MiB。空闲策略只对新建或指定为主实例的浏览器生效。网关或桌面连接存续期间禁止自动回收。暂停仍占内存。授权网关请求可唤醒空闲实例，手动停止后需显式启动。升级前请在旧版正常停止所有实例。重新启动后，每个实例使用独立 Docker 网桥，需预留可用网段。旧备份和 Shared 文件原地保留，后续启动不再挂载共享目录。内置备份已移除，请正常停机后自行做数据目录离线快照并限制访问。回退镜像无法撤销用户数据迁移。

在本机管理面板的 **空闲策略** 中可以更改并发上限和两个时间。保存后立即生效，配置写入 `data/idle-policy.json`，优先于环境变量。降低上限不会中止已有任务。

面板会提示 CDP 和恢复异常、数据盘不足 1 GiB、最近一分钟至少 10 次机器认证失败，以及证书已过期或将在 14 天内到期。资源采样反映当时的占用，暂停后仍可能占用内存。

### 删除接口变更

管理员调用 `DELETE /api/profiles/<id>` 时，两次请求均需管理员身份和 `X-EndlessChrome: 1`。首次发送 `{}`，HTTP 200 仅返回预览。核对 `scope` 中的实例、文件和授权后，在 60 秒内向同一地址提交带 `confirmation` 字段的 JSON。只有收到 `{"ok":true}` 才表示已删除。确认值只能使用一次，期间实例被使用或范围变化须重新预览。主实例和占用中的实例返回 409。

### 自动恢复与停机

管理端会尝试恢复此前运行且未手动停止的实例。默认每 60 秒巡检一次。将 `Z_WATCH_INTERVAL=0` 可仅保留启动恢复，`Z_RESTORE=0` 可关闭两种恢复机制。修改 `.env` 后执行 `docker compose up -d`。

计划停机时使用面板的 **停止**。直接停止浏览器容器可能触发自动恢复。浏览器容器由管理端独立创建，单独执行 `docker compose down` 会留下浏览器容器。要停止所有实例、清除恢复标记并关闭管理端，依次执行以下命令。

```sh
docker compose exec manager python3 /app/endlesschrome.py --stop-all
docker compose down
```

### 常见连接问题

| 现象 | 排查方法 |
| --- | --- |
| 网关返回 401 或 403 | 检查请求头、授权状态和网关看到的来源 IP |
| 网关返回 503 | 检查实例运行状态、Docker 端口映射和 CDP 是否就绪 |
| 能发现浏览器但接管失败 | 等待首个页面完成初始化后有限重试。网关仅支持浏览器级连接，拒绝带 `Origin` 的请求 |
| 实例启动时端口冲突 | 释放原端口，或停止实例后手动修改端口 |

## 许可与致谢

本项目采用 [MIT 许可](LICENSE)，基于 [EndlessChrome](https://github.com/qxZap/EndlessChrome) 开发。管理接口与 CDP 分离的设计参考了 [Verge Browser](https://github.com/zzzgydi/verge-browser)。
