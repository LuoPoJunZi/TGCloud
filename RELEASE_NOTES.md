## TGCloud v0.1.9

- 公网和内网一键新装默认推荐均衡档，两档预算相同时推荐流式优先。Go 和 Python 回退采用相同规则，仍可手动选择。
- 安装盘空闲 8、10、15、18 GiB 时，默认暂存预算分别为 2、4、9、12 GiB。磁盘保留和安装余量各为 3 GiB，已有实例升级沿用原配置。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.9/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.9/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
