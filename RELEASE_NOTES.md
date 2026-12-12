## TGCloud v0.2.3

- 升级前已停止的 Compose Bot 会随新镜像重建并保持停止。重建报错后，先核验容器归属、镜像和启动状态，再尝试恢复旧版。
- 外部只读 WebDAV 支持 Compose 默认目录 `/root/TGCloud-Compose`，并核对路由所属的部署目录。
- 复用 Docker Nginx 证书时分别校验域名和有效期，避免选中其他站点的证书。
- Compose 证书续期并平滑重载后，如果首次探测失败，等待 2 秒再复验一次。仍未通过时保留待加载标记。
- NAT 主机重新打开 Compose 菜单时，可单独查看本机 HTTPS 检查结果。公网映射待核对时会明确提示，配置入口仍需确认公网地址。
- 将开发依赖 `filelock` 更新至 4.3.0，Bot 运行依赖保持不变。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.3/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.3/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
