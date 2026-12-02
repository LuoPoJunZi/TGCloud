## TGCloud v0.1.5

- 公网和内网一键新装在总内存低于 2 GiB 时，自动采用 384 MiB 软限制和 192 MiB 硬下限。已有实例升级沿用保存的配置。
- 一键升级按安装、数据和备份目录的实际文件系统预留 SQLite 快照和备份空间，常规预算也计入同盘需求。配置归档完成后、停止旧 Bot 前再次复核，空间不足时保留正在运行的旧 Bot。
- Go、Python 和 Bash 使用统一的绝对容差识别 2 GiB 暂存和 3 GiB 保留的小盘预算。旧 Go 工具缺少对应检查能力时沿用现有回退流程。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.5/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.5/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
