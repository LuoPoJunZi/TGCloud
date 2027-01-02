## TGCloud v0.3.1

- 更新 CloudDrive2 网关镜像和 Bot Python 基础镜像的固定摘要，继续使用 AMD64／ARM64 原生架构校验。
- 更新开发与质量检查依赖，包括 PyYAML、Pygments、urllib3、cyclonedx-python-lib 和 idna，并保留完整哈希锁定。
- 依赖和镜像更新不改变 Bot 配置、数据库格式或公网与可信内网安装入口。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。详见[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.3.1/docs/install.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包和 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。

## TGCloud v0.3.0

- 移除独立 Docker Compose 部署链路，仅保留面向 CloudDrive2 的一键安装脚本（公网 HTTPS 与可信内网）及对应宿主工具、文档与 CI 验证。
- 新增 CloudDrive2 本地网关保护与观测：基于只读挂载（`/gateway-temp`、`/gateway-log`）监测缓存增长、上游上传错误日志与连续上传失败，异常时保护性暂停新转存并保留在途与排队任务；任务详情与诊断补充失败阶段、下载耗时与恢复摘要。
- 升级监听队列与公平调度机制：提供 `small`／`normal`／`large` 队列容量预设并保留 10% 余量给实时消息与其他来源；手动任务分页优先，监听按来源轮转与小文件交替调度；升级下载限流退避与持续试探机制，支持访问受限来源延后复核及已删除来源积压清理。
- 强化上传前退避、通知设置与外部入口核验：上传前临时网络／服务端异常支持指数退避、重启保留与本地文件指纹复核；新增每用户通知设置（手动／监听成功通知开关与 1／6／24 小时定时汇总）；加固 `rclone` 流式中止清理，改进外部 Docker Nginx Webroot 重试与升级前交互式 NAT 公网 IP 复核；保持现有数据库版本与实例运行配置不变。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.3.0/docs/install.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包和 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
