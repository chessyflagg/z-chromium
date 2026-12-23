# z-chromium

**简体中文** · [English](README.en.md) · [部署](#快速部署) · [健康巡检](#健康巡检) · [镜像更新](#镜像更新) · [开发交接](docs/HANDOFF.md)

在一台 Linux 服务器上长期运行多个独立 Chromium。用网页桌面完成登录和人工操作，再让 Playwright、Magpie mclaw 等可信客户端通过固定的 Chrome DevTools Protocol（CDP）地址接入同一个浏览器。

每个实例有自己的 Docker 容器、浏览器数据目录、Selkies 网页桌面和端口。重启保留端口与本地数据。管理端支持中文面板、批量启停、资源限制、异常恢复、镜像检查和本机备份。

> [!IMPORTANT]
> 面板默认监听服务器的 `127.0.0.1:8790`。CDP 有独立端口，面板密码和实例密码都不保护 CDP。远程使用请走 SSH 隧道。不要把管理端、Docker socket 或裸 CDP 暴露到公网。

## 部署要求

| 项目 | 单实例建议 |
| --- | --- |
| 运行环境 | Linux、Docker Engine、本机 Docker socket。推荐使用 Compose v2 或更高版本 |
| 轻量试用起点 | 1 vCPU、2 GiB 内存、至少 10 GiB 可用磁盘，少量轻页面 |
| 日常使用起点 | 2 vCPU、4 GiB 内存、20 GiB 可用磁盘，另为下载和备份留空间 |

以上是容量规划建议，尚未测出整机硬下限。在嵌套 Docker 的短时测试中，管理端约占 19 MiB，单个 Chromium 约占 715–740 MiB，容器上限为 1 核和 1536 MiB。复杂页面、视频和并发任务可能显著增加占用。使用 `vfs` 时，短时辅助容器也会复制镜像层，需要额外磁盘空间。

**能不用 Docker 吗？** 目前浏览器的启动、桌面、克隆、备份和恢复都依赖 Docker。可以省略 Compose，直接在有 Docker CLI 和本机引擎访问权限的 Linux 主机上用 Python 3.12 运行管理端。先按下方步骤准备 `cdp-forward` 和 `.env`，再用 `python3 endlesschrome.py` 替代 Compose 启动命令。两种方式只选一种。纯逻辑测试可以脱离 Docker 运行。

## 快速部署

在服务器上选择当前用户可写、路径只含英文字母、数字、点、斜杠、下划线和连字符的目录。确认当前用户能运行 `docker ps`。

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

初始化脚本创建权限为 `600` 的 `.env`，保留已有文件。默认账号为 `admin`，随机密码见文件内的 `ENDLESS_PASSWORD`。请在私有终端查看。`Z_ROOT` 必须指向宿主机项目绝对路径。使用 root 初始化时，管理进程默认使用 UID/GID 1000，请确保它可读写 `data/`。

在自己的电脑上运行下列命令，将 `user@server` 换成实际 SSH 目标，保持终端打开。

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:8790:127.0.0.1:8790 user@server
```

1. 打开 [本机面板](http://127.0.0.1:8790/)，使用管理账号登录。
2. 选择 **新建实例 → 浏览器 → 创建并启动**。首次启动会下载 LinuxServer Chromium 镜像。
3. 点击 **打开桌面** 操作浏览器。点击卡片的 **CDP** 按钮复制服务器上的回环地址。

## 接入自动化客户端

管理接口和浏览器调试接口走不同端口。以卡片显示 `23101` 为例，远程客户端需要另开一个 SSH 隧道。

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:23101:127.0.0.1:23101 user@server
```

在连接端检查服务。`curl -u admin` 会交互式询问管理密码。将 `PROFILE_ID` 替换为第一条命令返回的实例 ID。

```sh
curl -u admin http://127.0.0.1:8790/api/profiles
curl -u admin http://127.0.0.1:8790/api/profiles/PROFILE_ID/cdp
curl http://127.0.0.1:23101/json/version
```

第二个接口返回 `endpoint`、`running` 和 `ready`。`ready` 表示发现接口返回了 WebSocket 地址。页面可能还在初始化，首次接管请允许有限重试。浏览器重启后应通过固定 HTTP 地址重新发现 WebSocket 地址。

下面的 Python 示例需要客户端已安装 Playwright。它读取现有浏览器版本，不启动另一个 Chromium。

```python
from playwright.sync_api import sync_playwright

with sync_playwright() as pw:
    browser = pw.chromium.connect_over_cdp("http://127.0.0.1:23101", timeout=30000)
    print(browser.version)
    browser.close()
```

调用管理 API 时，所有写请求均需携带 `X-EndlessChrome: 1`。例如启动一个已停止的实例。

```sh
curl -u admin -X POST -H 'X-EndlessChrome: 1' http://127.0.0.1:8790/api/profiles/PROFILE_ID/start
```

## 管理实例

| 操作 | 行为 |
| --- | --- |
| 搜索与批量操作 | 按名称、分组或端口搜索。批量重启仅处理运行中的实例，依次等待 CDP 就绪。单个等待超过 180 秒或遇到错误时暂停。操作期间请保持标签页打开 |
| 固定端口 | 创建时自动分配或成对指定桌面与 CDP 端口。修改前须手动停止。两个端口必须不同，范围 1024–65535。与面板、已有配置或监听冲突时返回 HTTP 409 |
| 资源上限 | 留空或填 0 表示不限。非零上限最小值为 0.1 核、256 MiB。设置过低可能导致页面或浏览器退出。下次启动生效 |
| 独立代理 | 支持 `http://host:port`、`https://host:port` 和 `socks5://host:port`。地址须从容器可达，不接受凭据、路径或额外参数。与 Tor 互斥，下次启动生效 |
| 资源采样 | 默认点击时采样，可选前台每 20 秒刷新。标签页隐藏后暂停。多客户端共享 10 秒缓存 |
| 实例菜单 | 编辑名称、颜色、图标和分组，克隆、删除、复制只读观看链接、设置访问密码或查看运行中内核版本 |

## 健康巡检

管理端用 `.restore` 标记记录应持续运行的 Chromium。启动恢复与运行期间的巡检分开处理。

| 情况 | 管理端动作 |
| --- | --- |
| 手动停止或删除 | 清除恢复标记，不再自动启动 |
| 管理端重新启动 | 对有标记的实例立即尝试恢复。失败后依次等待 1、3、7、15 秒，最多五轮 |
| 巡检发现容器消失 | 再确认容器仍未运行，尝试用原端口和原数据目录重新启动 |
| 容器仍在，CDP 无响应 | 前两轮等待，第三轮检查 Chromium 进程。确认进程消失才重建容器。进程仍在或无法确认时保留实例并记录告警 |
| 端口冲突或连续恢复失败 | 保留原端口。巡检阶段最多自动尝试三次，之后暂停拉起。CDP 恢复正常会清零计数。排障后可手动启动或取消恢复 |

巡检检查本地 CDP 发现接口，不探测业务网站。页面加载慢、网站故障或登录过期不会单独触发重启。**运行日志** 在内存中保留最近 200 条事件，管理端重启后清空。更多日志可用 `docker compose logs manager` 查看。

| `.env` 配置 | 默认值 | 作用 |
| --- | --- | --- |
| `ENDLESS_PORT` | `8790` | 管理面板端口 |
| `Z_FIRST_PORT` | `23100` | 仅影响新实例的端口分配起点 |
| `Z_RESTORE` | `1` | 设为 0 同时关闭启动恢复和持续巡检 |
| `Z_WATCH_INTERVAL` | `60` | 两轮巡检之间等待的秒数。非零时至少 15 秒。设为 0 时仅保留启动恢复 |
| `ENDLESS_IMAGE` | `lscr.io/linuxserver/chromium:latest` | Chromium 镜像引用 |

修改 `.env` 后执行 `docker compose up -d`。手动计划停机请使用面板，直接执行 `docker stop` 可能触发恢复。

## 镜像更新

**内核版本 → 检查更新** 比较本地镜像与仓库清单。默认关闭每日检查。要开启，请在 **内核版本** 中选择时间，例如 `03:00`，点击 **保存并启用**。选择 **关闭定时检查** 可随时停用。

- 采用保存时浏览器的本地时区，换算为固定 UTC 时刻。北京时间 03:00 对应 19:00 UTC。跨夏令时时，如需保持当地钟点，请重新保存。
- 计划和最近结果保存在 `data/image-check.json`。管理端运行时才会检查，错过的时间不会补跑。检查独立于健康巡检，失败后等到次日再试。
- 发现有更新时，面板显示 **内核版本 · 有更新**。检查只读仓库清单，不下载镜像、不重启实例。`latest` 标签也不会主动刷新本机缓存。
- 升级前先备份，再点 **拉取镜像**。拉取会更新本机同名标签，可能影响其他部署。先重启一个实例确认正常，再逐个重启其他实例。
- **锁定本地版本** 会固定后续启动使用的镜像 ID。**解除锁定** 恢复跟随本机标签。通过面板拉取不同镜像时会保留上一版供切换。回退镜像无法撤销浏览器对用户数据的迁移。

## 备份与停机

停止实例后，从菜单选择 **备份到本机**。服务器的 `data/backups/` 会保存该实例的浏览器目录、配置、图标和密码保护文件。**备份恢复** 会创建新 ID 和新端口的已停止实例，原实例保持不变。公共 `Shared` 目录需单独备份。备份包含敏感数据，请限制访问，保留离机副本，及时清理旧备份。

Compose 只管理管理端。单独执行 `docker compose down` 会留下独立运行的浏览器容器。要停止全部实例并清除恢复标记，再关闭管理端，可依次运行下面两条命令。

```sh
docker compose exec manager python3 /app/endlesschrome.py --stop-all
docker compose down
```

浏览器退出时会先请求 Chromium 正常关闭，再停止容器。登录是否跨重启保留还取决于网站和 Cookie 生命周期。请保留宿主机项目和 `data/` 目录。容器部署中，文件管理器快捷按钮可能不可用，可直接在远程桌面访问文件。

## 测试与项目说明

```sh
python3 endlesschrome.py --selftest
python3 -m unittest discover -s tests -v
```

在独立 Linux Docker 测试机上，可用具有本机 Docker 权限的非 root 用户执行真实容器冒烟测试。先按部署步骤准备 `cdp-forward`，并安装 Node.js 24 和 npm。无需项目 `.env` 或桌面浏览器。

```sh
client=$(mktemp -d)
npm install --prefix "$client" --ignore-scripts --no-audit --no-fund playwright-core@1.66.1
NODE_PATH="$client/node_modules" node tests/smoke.cjs
```

默认构建独立管理镜像。已核对 `z-chromium-manager:local` 与当前代码一致时可追加 `--reuse-manager`。使用 `vfs` 时，脚本要求 Docker 文件系统至少剩余 6 GiB，首次拉取与构建还需额外空间。测试使用临时项目、随机密码和虚拟数据，结束后回收测试容器和配置，保留 Chromium 镜像及客户端目录。清理失败时按日志定位临时目录。也可以手动触发 [容器测试工作流](.github/workflows/smoke.yaml)。

**访问边界**　仅限可信管理员使用。[Docker 组具有宿主机级权限](https://docs.docker.com/engine/install/linux-postinstall/)。应隔离不可信的容器网络。实例密码设置、镜像变更、更新检查及备份操作只接受本机管理请求，可使用 SSH 转发。

本项目基于 [EndlessChrome](https://github.com/qxZap/EndlessChrome) 开发，采用 [MIT 许可](LICENSE)，管理与 CDP 分离的设计参考了 [Verge Browser](https://github.com/zzzgydi/verge-browser)。当前验收范围为 Chromium。其他继承的配置类型仍属实验功能。另见[原始说明](README.upstream.md)和[接手记录](docs/HANDOFF.md)。
