# z-chromium

用一个管理面板运行多个长期使用的 Chromium。每个配置对应一个 Docker 容器、独立浏览器数据目录、一套 Selkies 网页桌面和固定的本机 CDP 端口。适合在单台 Linux 服务器上为可信的自动化服务提供浏览器。

基于 [EndlessChrome](https://github.com/qxZap/EndlessChrome) 开发，保留 MIT 许可与上游历史。管理与浏览器接入分离的设计参考了 [Verge Browser](https://github.com/zzzgydi/verge-browser)。首版聚焦 Chromium。其他继承的配置类型尚未做部署验收。

## 快速部署

使用安装了 Docker Engine 和 Compose v2 的 Linux 主机。管理端通过宿主机网络访问浏览器的回环端口，需要本机 Docker socket。以下命令在同一个 shell 执行，默认目录为当前用户可写的普通目录。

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

初始化脚本在项目根目录创建权限为 600 的 `.env`，含随机密码和绝对路径。已有文件不会被覆盖。默认用户为 `admin`，密码见 `ENDLESS_PASSWORD`。用本地终端查看，避免将文件贴到日志或聊天中。变更安装路径后同步更新 `Z_ROOT`。在 root 下执行脚本时管理进程默认使用 UID/GID 1000，已有数据目录需允许该用户读写。

通过 SSH 转发面板端口。将示例中的主机名换成自己的主机。

```sh
ssh -NT -L 127.0.0.1:8790:127.0.0.1:8790 user@server
```

打开 [本机面板](http://127.0.0.1:8790/)，选择 **New profile → Browser**。首次运行会拉取 LinuxServer Chromium 镜像。点击 **Open** 进入桌面，点击 **Copy CDP** 复制 Docker 主机上的地址。远程客户端必须另行转发 CDP 端口。

## 连接和检查

以下以卡片显示的端口为 23101 为例。使用管理员密码时让 curl 交互式询问。

```sh
curl -u admin http://127.0.0.1:8790/api/profiles
curl -u admin http://127.0.0.1:8790/api/profiles/PROFILE_ID/cdp
curl http://127.0.0.1:23101/json/version
```

第二个接口返回 `endpoint`、`running` 和 `ready`。就绪表示 HTTP 发现接口返回 WebSocket 地址。客户端应在浏览器重启后重新发现地址。需要从远端调用时，在客户端执行以下命令后再连接 `http://127.0.0.1:23101`。

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:23101:127.0.0.1:23101 user@server
```

## 行为和限制

- `Z_FIRST_PORT` 默认为 23100，只影响新创建的配置。已有 Chromium 的桌面与 CDP 端口不会自动变更。端口冲突时释放冲突后重新启动。
- `Z_RESTORE=1` 时，管理端在启动时尝试恢复先前由它启动且没有手动停止的 Chromium。启动时最多尝试 5 次，每轮间隔依次为 1、3、7、15 秒。恢复失败查看 `docker compose logs manager`。当前没有后台持续拉起进程的守护逻辑。
- 浏览器是管理端创建的独立容器。单独停止管理端或执行 `docker compose down` 不会关闭现有浏览器。需要全部关闭时，先运行 `docker compose exec manager python3 /app/endlesschrome.py --stop-all`。这会清除恢复标记。
- 先从面板停止浏览器，再备份 `data/`。登录态能否跨重启取决于网站和 Cookie 生命周期。不同配置共享 `Shared` 目录。容器模式下直接从桌面访问文件，宿主机文件管理器快捷按钮可能不可用。
- Docker socket 能控制宿主机，面板仅供可信管理员使用。CDP 独立于面板认证，任何能连到调试端口的进程都能控制浏览器。默认仅在宿主机回环发布端口，容器网络内仍须隔离不可信工作负载。请勿公开面板、Docker socket 或裸 CDP。
- 测试和开发接手见 [交接记录](docs/HANDOFF.md)。更多上游功能见 [原始说明](README.upstream.md)。

## 本地测试

```sh
python3 endlesschrome.py --selftest
python3 -m unittest discover -s tests -v
```

### Linux 真实容器冒烟测试

在独立的 Linux Docker 测试机上运行，使用有权访问本机 `/var/run/docker.sock` 的非 root 用户。先按快速部署步骤设置 `cdp-forward` 的归属和执行权限。测试客户端使用 Node.js 24 和 npm，无需安装桌面浏览器，也无需创建项目 `.env`。

```sh
client=$(mktemp -d)
npm install --prefix "$client" --ignore-scripts --no-audit --no-fund playwright-core@1.66.1
NODE_PATH="$client/node_modules" node tests/smoke.cjs
```

默认从当前代码构建独立的管理镜像。已核对本地 `z-chromium-manager:local` 与当前代码一致时，可加 `--reuse-manager` 跳过构建。首次拉取 Chromium 需预留镜像和容器空间。使用 vfs 时，脚本要求 Docker 所在文件系统至少有 6 GiB 可用空间，首次拉取和构建还要另留余量。

测试使用随机管理密码、临时 Compose 项目、独立数据目录和动态选择的端口。它在虚拟站点检查双客户端接管和重连、下载、Cookie 和 localStorage 持久化，还会验证管理端鉴权、改名、手动停止、冲突返回 409、原端口恢复、克隆与删除。每次只运行一个测试 Chromium。正常退出后删除测试配置并关闭临时管理端，保留 Chromium 镜像和上面创建的客户端目录。若清理失败，按日志中的临时目录核对残留资源。

仓库还提供手动触发的 GitHub Actions 工作流 `Chromium container smoke test`。普通推送和拉取请求不会启动这项容器测试。
