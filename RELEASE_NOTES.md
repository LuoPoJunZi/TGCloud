## TGCloud v0.2.1

- 修复 Compose 首次部署复用 Docker Nginx 时的配置读取误报。只解析配置输出，并保留接入授权和重载前的配置检查。
- 修复 Compose 部署包解压后，BuildKit 可能沿用尺寸相同的旧源码文件的问题。相同的构建输入仍可重复生成一致的部署包。
- 修复 Docker 警告干扰 Bot 镜像指纹读取的问题。探测执行失败、输出无效或镜像版本与代码指纹不符时分别提示。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.1/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.1/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
