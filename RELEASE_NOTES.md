## TGCloud v0.1.4

公网和内网一键新装的安装盘最低需要 8 GiB 空闲。常规存储方案空间不足时，原有「流式优先」选项会推荐 2 GiB 暂存、3 GiB 保留和 3 GiB 安装余量。

采用这组预算时，Go 和 Bash 在安装 Docker 依赖后复核至少 5 GiB 空闲。独立 Docker 数据盘继续单独校验，已有实例升级沿用原预算和配置。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.4/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.4/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
