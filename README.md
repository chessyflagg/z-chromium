# z-chromium

**简体中文** · [English](README.en.md) · [快速部署](#快速部署) · [连接浏览器](#连接浏览器) · [远程 CDP 网关](#远程-cdp-网关) · [日常运维](#日常运维)

z-chromium 是一个自托管的 Chromium 管理平台。在一台 Linux 主机上运行多个持久化浏览器，通过网页桌面完成人工登录和操作，再让 Playwright 或其他支持 Chrome DevTools Protocol（CDP）的服务接管同一个浏览器。

## 主要功能

| 功能 | 说明 |
| --- | --- |
| 独立实例 | 每个实例使用独立的 Docker 容器、用户数据目录和端口。重启后保留原有地址、浏览器配置和下载文件 |
| 人工接管 | 通过网页桌面查看和操作页面。自动化客户端断开后，浏览器可继续运行，客户端可重新连接 |
| 远程授权 | 多个实例共用一个 HTTPS/WSS 网关。按实例和服务签发凭据，限制来源 IP，查看连接数并随时撤销授权 |
| 集中管理 | 按名称、分组或端口查找实例，批量启停和逐个重启，分别设置代理、CPU 和内存上限 |
| 运行维护 | 支持异常恢复、按需资源采样、镜像版本锁定、实例克隆与备份恢复 |

## 快速部署

### 1. 准备 Linux 主机

安装 Git、Docker Engine 和 Docker Compose v2 或更高版本。当前用户需能运行 `docker ps`，管理端通过本机 `/var/run/docker.sock` 创建和管理浏览器容器。

选择可写的安装目录，路径只使用英文字母、数字、点、斜杠、下划线和连字符。为浏览器数据、下载和备份预留磁盘空间。

### 2. 启动管理端

```sh
git clone https://github.com/chessyflagg/z-chromium.git
cd z-chromium
sudo chown root:root cdp-forward
sudo chmod 755 cdp-forward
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
2. 选择 **新建实例 → 浏览器**，输入名称，点击 **创建并启动**。首次启动会下载 Chromium 镜像。
3. 点击 **打开桌面** 完成登录或手动操作。需要自动化时，按下表选择接入方式。

> [!WARNING]
> CDP 允许客户端控制浏览器及已登录的页面。面板密码和实例密码不会保护原始 CDP 端口。请将管理面板、Docker socket 和原始 CDP 端口保留在受信任的网络边界内。隔离能够直接访问浏览器容器 `9223` 端口的不可信负载。

## 连接浏览器

| 客户端位置 | 连接方式 | 客户端填写的地址示例 |
| --- | --- | --- |
| 与浏览器同一宿主机 | 点击实例卡片上的 **CDP** 复制地址 | `http://127.0.0.1:23101` |
| 通过 SSH 访问的电脑 | 单独转发该实例的 CDP 端口 | `http://127.0.0.1:23101` |
| 可通过私网或 VPN 访问网关的服务 | [启用网关](#远程-cdp-网关)，使用授权请求头或固定链接 | `https://cdp.example.com:9443` 或面板生成的 `wss://` 链接 |

`23101` 仅为示例，请使用实例卡片显示的端口。普通 Docker 容器中的 `127.0.0.1` 指向容器自身。转发面板端口只提供管理访问，使用 SSH 接入 CDP 时还需在客户端执行以下命令。

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:23101:127.0.0.1:23101 user@server
```

### 使用 Playwright

在客户端安装 `playwright-core`，将以下代码保存为 `connect.cjs`。它连接已运行的 Chromium 并读取版本。

```js
const { chromium } = require('playwright-core');

async function main() {
  const endpoint = process.env.CDP_ENDPOINT || 'http://127.0.0.1:23101';
  const authorization = process.env.CDP_AUTHORIZATION;
  const browser = await chromium.connectOverCDP(endpoint, {
    headers: authorization ? { Authorization: authorization } : {},
    timeout: 30000,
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

本机直连或 SSH 转发时，按需设置 `CDP_ENDPOINT`，留空 `CDP_AUTHORIZATION`。使用远程网关时，通过客户端的密钥管理工具注入下节说明的变量。

## 远程 CDP 网关

网关默认关闭。启用后，外部服务通过一个端口访问已授权的浏览器，无需为每个实例维护 SSH 隧道。网关只提供浏览器级 CDP 发现和 WebSocket 连接。管理面板继续监听回环地址。

### 配置网关

1. 选择宿主机上可用的具体 IPv4 地址，优先使用私网或 VPN。在防火墙中仅允许可信客户端访问网关端口。
2. 将客户端信任的 PEM 证书链和对应私钥分别放到 `data/tls/cdp.crt` 和 `data/tls/cdp.key`。证书需覆盖客户端使用的域名或 IP，私钥只允许管理员和管理进程读取。
3. 保留 `ENDLESS_PASSWORD`，在 `.env` 中加入以下配置。将示例地址替换为实际值，确保客户端能将域名解析到网关。

```dotenv
Z_CDP_BIND=10.0.0.8
Z_CDP_HOST=cdp.example.com
Z_CDP_PORT=9443
```

运行 `docker compose up -d` 应用配置。更换证书后执行 `docker compose restart manager` 重新加载。跨机监听必须使用 TLS。网关启动失败时，在 **远程 CDP** 或管理端日志中查看原因。

### 授权与连接

打开实例卡片的 **远程 CDP**，填写服务名称和网关实际看到的来源 IPv4 或 CIDR，例如 `10.0.0.21` 或 `10.0.0.0/24`，点击 **生成授权**。建议每个服务单独授权。网关使用 TCP 对端地址判断来源，忽略转发头。

| 接入方式 | `CDP_ENDPOINT` | `CDP_AUTHORIZATION` |
| --- | --- | --- |
| HTTPS 发现 | **复制地址** 得到的 HTTPS 地址 | **复制请求头值** 得到的完整 `Bearer …` |
| 固定 WSS 链接 | **复制固定链接** 得到的完整 `wss://…/connect/…` 地址 | 留空 |

- 使用自定义客户端时，HTTPS 模式需在 `GET /json/version` 和随后的 WebSocket 握手中都携带 `Authorization`。重连时重新发现浏览器地址。只接受 URL 的客户端可使用固定 WSS 链接。
- 凭据只显示一次。固定链接包含完整令牌，请避免将链接写入命令历史、请求日志或错误报告。
- 点击 **刷新状态** 查看连接数。**撤销** 会断开该服务的网关连接。更改面板或实例密码不会撤销服务授权。
- 清空 `Z_CDP_BIND` 并执行 `docker compose up -d` 可关闭网关。已有授权会保留，需要永久停用时请撤销。

## 日常运维

| 任务 | 操作 |
| --- | --- |
| 修改端口 | 停止实例后，在 **编辑配置** 中同时指定不同的桌面和 CDP 端口，范围为 1024–65535。冲突时保留原端口 |
| 设置代理和资源上限 | 支持不含凭据的 HTTP、HTTPS、SOCKS5 代理。CPU 和内存上限留空或填 0 表示不限。修改后重启实例生效 |
| 查看资源和日志 | 点击 **资源采样** 查看占用，可开启前台自动刷新。**运行日志** 显示近期事件，完整管理端日志使用 `docker compose logs manager` 查看 |
| 备份与恢复 | 停止实例后选择 **备份到本机**，备份位于服务器 `data/backups/`。**备份恢复** 创建新 ID、新端口的已停止实例，原实例保持不变 |
| 更新 Chromium | 在 **内核版本** 中检查更新。每日检查默认关闭，只查询镜像清单。升级前先备份，再拉取镜像并逐个重启实例。可锁定本地版本或切回上一镜像 |

备份包含敏感浏览器数据。请限制文件访问并保留离机副本。公共 `Shared` 目录需单独备份。克隆和内置备份不包含网关授权。回退镜像无法撤销浏览器对用户数据的迁移。

### 自动恢复与停机

管理端会尝试恢复此前运行且未手动停止的实例。默认每 60 秒巡检一次。将 `Z_WATCH_INTERVAL=0` 可仅保留启动恢复，`Z_RESTORE=0` 可关闭两种恢复机制。修改 `.env` 后执行 `docker compose up -d`。

计划停机时使用面板的 **停止**。直接停止浏览器容器可能触发自动恢复。Compose 只管理管理端，单独执行 `docker compose down` 会留下浏览器容器。要停止所有实例、清除恢复标记并关闭管理端，依次执行以下命令。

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
