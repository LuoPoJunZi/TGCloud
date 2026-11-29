## TGCloud v0.1.2

本版本修复 Telegram 审批、任务订阅、WebDAV 转存和 Linux 宿主运维中的异常处理。

- 修复监听审批缺少消息来源和批量审批被单条异常中断的问题。统一无效任务编号的反馈，并确保旧进度更新不会覆盖新的 `/watch` 订阅。
- 在 WebDAV 改名报错后重新核对源和目标。仅目标存在时继续校验文件大小，状态不明时保留文件供核对。修复上传退出及取消任务时的并发额度释放，保留共享凭据异常的管理员提醒。
- Go 保留数据卸载先核对并更新 HTTPS 路由，再移除容器。路由发布失败时恢复原文件。实例快照在停机前核对配置覆盖，服务启停在锁内重新核对容器身份。
- CloudDrive2 网络检查兼容 IPv6。Certbot 续期日志每轮清空一次，保留当轮各域名的输出。Go 管理菜单调用 Python 代理操作时沿用原有时限和清理。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例按安装向导或 `tgcloud` 管理菜单升级。

Compose 下载、校验和初始化命令见 [Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.2/docs/compose-guide.md)。一键安装和升级步骤见 [安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.2/docs/install.md)。

## 发布附件

GitHub Actions 从同一个版本标签生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
