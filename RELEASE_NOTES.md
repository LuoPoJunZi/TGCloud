## TGCloud v0.1.3

公网与内网一键安装现在支持 1 vCPU、Linux 实测总内存 1 GiB。新装的安装盘最低需要 12 GiB 空闲。

- 常规存储方案空间不足时，向导通过原有「流式优先」推荐 2 GiB 任务暂存和 4 GiB 保留空间，预检另计算 6 GiB 安装余量。
- Go、Python 和 Bash 回退使用相同的内存门槛。已有一键部署升级沿用保存的配置和数据，Bot 运行时继续按可用资源保护下载。
- 正式发布并核验附件后，工作流保留最新三个正式版本及对应标签。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.3/docs/install.md)

独立 Docker Compose 部署沿用现有步骤。下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.3/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个版本标签生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
