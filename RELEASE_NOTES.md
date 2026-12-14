## TGCloud v0.2.6

- 优化核心模块分层与依赖边界：消除全部 Python 包级与模块级循环依赖，按职责拆分超长维护与卸载规划模块并降低高复杂度热点，保持 Bot 运行时与宿主机运维代码严格隔离。
- 增强静态质量与架构自动化门禁：为全部生产模块启用延迟类型求值并补齐顶层函数与方法类型标注，新增分层依赖、函数内局部导入与无 `telethon` 离线导入边界的 AST 回归校验。
- 改进测试与脚本维护体验：为测试入口新增 `--jobs` 并行与 `--preset` 分层模式（默认全量行为不变），拆分超大单体测试文件并去重安装脚本中的重复磁盘空间与路径检查逻辑。
- 修复离线与 Linux 测试边界兼容：保持个人监听账号模块在未安装 `telethon` 时可安全导入，修复共享代理 `PROXY_ROOT` 参数透传与外部 WebDAV 离线包属主测试钩子；现有部署方式和运行配置保持不变。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.6/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.6/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
