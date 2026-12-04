## TGCloud v0.2.0

- 独立 Docker Compose 首次部署可在管理向导启动网关并配置 HTTPS。HTTPS 通过后，使用域名打开 CloudDrive2、挂载网盘并配置专用 WebDAV 账号，再回到向导确认启动 Bot。
- 80 和 443 均由符合条件的 host 网络 Docker Nginx 持有时，可在首次部署向导确认复用。TGCloud 只添加当前域名的站点并平滑重载，保留原站点和证书。
- HTTPS 验收失败时回滚本次站点变更，Bot 保持待启动，可从管理菜单继续首次部署。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.0/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.0/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
