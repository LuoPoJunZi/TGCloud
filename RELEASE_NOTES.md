## TGCloud v0.1.8

- CloudDrive2 上传中断留下半截临时文件时，使用新临时名继续重传。正式改名结果不明确的任务保留原有核对流程。
- 失败副本占满暂存额度时，资源允许的情况下自动放行流式任务。`/retry all` 优先重试已有完整本地副本的任务。`/retry clean` 可在确认后结束没有关联文件的失效任务。
- 本地保留件按 5、15、30 分钟自动补传，次数仅在上传启动后计入 SQLite，重启后继续。三次失败后，只有重新读取的 Telegram 原附件与本地文件一致才清理 VPS 暂存并释放额度。原附件不可读或内容不符时保留副本并通知，清理过程保留云端文件。

## 安装与升级

公网一键安装运行 `bash <(curl -fsSL https://raw.githubusercontent.com/LuoPoJunZi/TGCloud/main/install.sh)`。可信内网在命令末尾追加 `--lan`。已有实例可通过安装向导或 `tgcloud` 管理菜单升级。[安装指南](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.8/docs/install.md)

独立 Docker Compose 的下载、校验和初始化命令见部署教程。[Compose 部署教程](https://github.com/LuoPoJunZi/TGCloud/blob/v0.1.8/docs/compose-guide.md)

## 发布附件

GitHub Actions 从同一个标签自动生成源码包、Compose 部署包和各自的 SHA256 校验文件。源码包随附 Linux AMD64 和 ARM64 的 Go 宿主工具。
