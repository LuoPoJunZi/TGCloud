## TGCloud v0.2.2

- 修复 Compose 复用已有 Docker Nginx 时，平滑重载后的本机 Webroot 和新站点 HTTPS 探测可能过早失败的问题。首次失败时等待 2 秒，再按原规则复验一次。
- 复验仍失败时沿用原回滚流程。首次部署继续在 HTTPS 通过后提示挂载网盘、配置 WebDAV，再确认启动 Bot。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.2/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.2/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
