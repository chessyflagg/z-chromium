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
