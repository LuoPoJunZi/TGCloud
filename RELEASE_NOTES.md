## TGCloud v0.1.6

- 公网和内网一键新装将磁盘保留和安装余量各设为 3 GiB。安装盘实测空闲 10 GiB 时，均衡模式推荐 4 GiB 暂存预算。安装 Docker 依赖后复核预算和保留空间。
- 公网和内网一键安装及升级统一按 Linux 实测总内存至少 864 MiB 校验，修复标称 1 GiB 的 VPS 扣除系统保留内存后被拦截的问题。Go、Python 和 Bash 流程使用相同门槛。
- 公网新装在选择代理前核对域名解析，未解析时可直接重填。复用外部 Nginx 时，端口诊断显示已核实的容器名称。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.6/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.6/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
