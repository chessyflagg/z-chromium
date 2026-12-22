# z-chromium 接手记录

## 用户目标

在自管 Linux 主机上运行多个独立、长期在线的 Chromium。操作员通过浏览器接管桌面，多个可信客户端使用标准 HTTP CDP 发现和 WebSocket。优先满足 Docker 部署、固定地址、独立数据、断线重连、重启恢复和简单运维。Magpie mclaw 是兼容目标之一，还要支持任意标准客户端。用户希望有重要选择或环境缺失时主动沟通。

## 设计依据

- 用户选择基于 [EndlessChrome](https://github.com/qxZap/EndlessChrome/tree/f2edc3b) 二次开发，保留 MIT 和 Git 历史。Git 远端 upstream 为上游，origin 留给用户的新仓库。工作区为 E 盘的 z-chromium 文件夹。
- 借鉴 [Verge Browser](https://github.com/zzzgydi/verge-browser/tree/90ad42a) 的管理 API、沙箱启停、票据授权与 CDP 分离。当前不依赖 Verge 服务。优先支持根路径 /json/version 和 /devtools/browser/...。mclaw 拼接根路径时会丢掉反向代理子路径，也可用直接 WS URL。
- 前期在单独的 Simular 测试机上实测原版，两套各两个实例，均通过桌面点击、Playwright 双连接、断开重连、同源 Cookie 与 localStorage 隔离。各重启一个实例后持久数据仍在。EndlessChrome 的 CDP 端口从 23101 漂移到 23105。Verge 恢复时默认外部首页卡住，换成空白页后原有效票据可重连。不要把这些结果视为衍生版已通过。
- 测试机是嵌套 Docker，默认 overlayfs 不可用，使用 vfs。网桥和容器外网均有特殊限制。生产验收优先用普通 Linux Docker 主机。测试全用虚拟数据，禁止把凭证、登录态、测试实例标识或真实服务器地址提交到仓库。

## 交接方式

新会话先阅读此文件、README.md、AGENTS.md 和 git status。开发结束后更新进度、已跑测试和下一个可验证目标。用户未要求迁移现有生产环境。
## 当前实现和验收

- 主分支基线为 f2edc3b，首版 2e60016，CI 74abeb0，恢复竞态修复 ca967f7。源代码、控制面、测试和 Compose 部署均已提交。README.md 给出部署流程，README.upstream.md 保留原始功能说明。
- Linux 宿主机网络、Docker CLI 与本机 socket。Compose 只管理 manager，浏览器是独立的同级容器。宿主机必须保留项目和 data 目录，配置中的 Z_ROOT 不能随意移动。默认仅本机提供面板和 CDP，跨机优先 SSH。控制端使用非 root 用户，但 Docker 组仍有宿主机级权限。
- 分配时检查端口，Chromium 启动时保持原地址，冲突 HTTP 409。面板可以复制宿主机回环地址。GET /api/profiles/{id}/cdp 返回 endpoint、running、ready。ready 只测 HTTP 发现，不代表实际页面已可操作。
- .restore 标记代表之前成功运行、未手动停止的 Chromium。管理端启动时最多恢复五轮，避免 Docker --rm 清理竞态。不会对一直运行中的管理端提供持续看门狗功能。
- Windows 与 Linux 各通过 10 个单元测试。GitHub Actions 构建管理镜像、检查 Compose 和自检。独立 Linux 测试机通过 Compose 启动、认证拦截、CDP 双客户端、手动停止后管理端重启不误恢复、冲突 409、释放后原端口再次启动、浏览器进程丢失后管理端重启恢复及虚拟站点持久化回读。实测 Docker 清理旧容器期间出现三次名称冲突后自动恢复成功。
- 受测环境用了 Docker vfs 和单独的网桥修复。首次连接可能早于页面就绪，需要客户端重试。未验证普通 VPS 冷启动、真实站点或长时间压力。不要将旧版测试的桌面流畅度外推到生产环境。

## 下次优先做什么

1. 在普通 Linux Docker 主机上加可复现的真实容器冒烟测试。隔离测试目录、权限和端口，检查管理密码、浏览器恢复、断线重连与资源回收。只清理测试创建的容器。
2. 将启动恢复扩展为可关闭的健康监控，区分用户停用、端口冲突和无响应。慢页面与临时 DNS 超时不要触发误杀。管理面板展示异常原因与重试状态。
3. 增加每实例 CPU/内存上限、可编辑的固定端口及审计。评估受限私网访问方案。确认多用户授权边界后再做共享功能。
4. 大改前先核对主分支和工作区，避免丢失用户后续修改。若存在本地私有交接文件 .local-handoff.md，可按需阅读，勿提交。
