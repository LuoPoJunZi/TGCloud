## TGCloud v0.2.4

- 外部 WebDAV 容器测试在 Nginx 就绪后立即继续，最长等待 15 秒，减少启动稍慢时的首次连接失败。
- 测试期间如容器异常退出，会提前停止等待并输出脱敏诊断。保留原有 TLS、认证和只读访问校验。
- 本次仅调整测试，现有部署方式和运行配置保持不变。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.4/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.4/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
