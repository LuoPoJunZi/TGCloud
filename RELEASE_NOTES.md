## TGCloud v0.2.8

- 优化 WebDAV 健康探测抗抖动能力：区分确定性故障（401/403/429 仍第 1 次失败即拦截并严格保留原冷却窗口）与瞬时故障（超时、HTTP 5xx/`GeneralFailure`、普通探测失败）；健康状态下首次瞬时异常保持调度窗口就绪并在 5 秒后快速复检，连续 2 次失败才熔断。
- 加快冷启动与非限流故障恢复速度：启动尚未就绪或已确认非限流故障后，健康探测循环采用 `5s → 10s → 20s → 30s` 渐进退避并在恢复正常时记录日志，停机事件触发时可即时退出。
- 细化 WebDAV 探测服务端与超时分类：`rclone` 探测支持识别 HTTP 500/502/503/504 与 `GeneralFailure`（接入服务端异常观测）及超时的脱敏日志区分，保持既有命令契约、部署方式与数据库版本不变。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.8/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.2.8/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
