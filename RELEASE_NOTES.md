## TGCloud v0.2.5

- 完善 Compose 停机 Bot 升级失败时的回滚逻辑：兼容旧容器被移除未重建以及候选阶段网关容器重建的场景，恢复旧部署文件并保持原 Bot 停止；容器意外运行或镜像不符时仍拒绝自动覆盖。
- 统一外部 Docker Nginx 的重载探测重试策略：一键 VPS 与 Compose 在复用外部 Docker Nginx 重载和证书续期后，首次探测失败均等待 2 秒后重试。
- 统一 NAT 主机只读入口检查状态：一键 VPS 管理菜单、`tgcloud proxy check` 与只读诊断报告（含 Compose 与一键 VPS）均区分「本机通过，公网 NAT 映射待核对」，写入配置仍须单独确认公网地址。
- 完善测试兼容性与稳定性：外部 WebDAV 容器就绪等待支持瞬时断连重试并修正 404 临界判定，OpenSSL 主机名复用测试兼容 Windows 环境。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.5/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.5/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
