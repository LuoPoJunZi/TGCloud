## TGCloud v0.1.7

- 更新 Bot 运行依赖 `Telethon` 至 `1.46.0`，并同步更新 `python:3.12-slim-trixie` 基础镜像与 `cloudnas/clouddrive2` 网关镜像摘要。
- 更新开发与校验依赖锁定文件（`certifi 2026.11.20`、`cachecontrol 0.15.0`、`cyclonedx-python-lib 11.13.0`、`charset-normalizer 3.5.3`）。
- 更新 GitHub Actions 中的 `actions/setup-go` 至 `v7.1.0` 固定提交摘要。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.7/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.7/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
