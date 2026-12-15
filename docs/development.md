# TGCloud 开发与架构

## 目录与职责

| 路径 | 职责 |
| --- | --- |
| `src/tgcloud/cli/` | 标准库命令入口、宿主管理包装与 `wiring.py` 插件组合装配根 |
| `src/tgcloud/deployment/ui/` | 宿主终端交互、容器日志与操作提示渲染呈现 |
| `src/tgcloud/deployment/host_cli.py`、`runtime_installer.py` | 原生 Go 宿主管理工具调用桥接及线下包/宿主安装发布包装（保持 `runtime.py` 顶层纯标准库先验后导入边界） |
| `src/tgcloud/deployment/proxy/` | 内网网关、HTTPS（`manager.py`/`runtime_ops.py`/`maintenance_ops.py`）、校验叶子（`validation.py`）、外部入口与证书/备份（`external_entry.py`/`external_certificates.py`）、入口选择、代理配置与外部 WebDAV 探测/路由渲染 |
| `src/tgcloud/deployment/ops/` | 宿主只读检查与交互维护模块（用户、监听、分类/通知设置、诊断、就绪检查） |
| `src/tgcloud/deployment/lifecycle/` | 宿主安装、内网初始化、升级、备份、卸载规划与执行（`uninstall_plan.py`/`uninstall.py`）及共享管理基类（`management.py`） |
| `src/tgcloud/telegram/` | Bot 事件、命令与回调（`commands.py`/`callbacks.py`）、格式化层（`formatting.py`）、编辑草稿（`editor*.py`）与监听规划（`planning*.py`） |
| `src/tgcloud/domain/` | 核心领域规则、端口契约、命名、就绪检查结构与规划 |
| `src/tgcloud/monitoring/` | 运行观测、健康聚合、就绪评估与下载看门狗 |
| `src/tgcloud/transfer/`、`storage/` | 队列、资源窗口、下载、流式与 rclone |
| `src/tgcloud/persistence/` | SQLite 仓储拆分（`sqlite.py`/`sqlite_queries.py`/`sqlite_transitions.py`）、任务与配额、快照和隔离演练 |
| `src/tgcloud/listening/` | 个人账号授权、来源读取与鉴权（`source_reader.py`）、调度与筛选（`service.py`） |
| `src/tgcloud/compose/`、`addons/` | 独立 Compose（共享底层原语 `fs.py`）、HTTPS 和外部扩展（离线运行包安装 `runtime_bundle.py`） |
| `packaging/` | Dockerfile、CloudDrive2 Compose、受管钩子与源码清单 |
| `hostcli/` | Go 宿主管理工具（`tgcloud-host`），静态单二进制，负责宿主机预检、依赖/安装事务、入口/备份/卸载/诊断与原生交互菜单 |
| `scripts/` | 从源码运行 TGCloud、构建 Compose 部署包 |
| `scripts/dev/` | 本地合成数据库基准和依赖锁生成 |
| `.github/workflows/`、`.github/scripts/` | 自动化检查与发布工具 |
| `tests/` | 合成回归、架构层级约束及按环境显式启用的集成测试 |
| `docs/` | 安装、使用、维护和开发文档 |

模块间遵循单向无环分层约束：`version`/`config` 位于基础层，`domain` 仅依赖基础层，`persistence`、`storage` 与 `monitoring` 向上承接，`listening`、`transfer`、`telegram` 构成 Bot 运行链路；宿主侧由 `deployment` 向上延伸至 `addons` 与 `compose`，`deployment/` 内部遵循 `<dep_root> -> ui -> proxy -> ops -> lifecycle` 单向分层，且全仓全部 16 个 Python 包内部均已消除模块级循环依赖（含 `deployment/proxy/validation.py`、`telegram/formatting.py`、`compose/fs.py`、`addons/external_webdav/runtime_bundle.py` 与 `deployment/runtime_installer.py` 等底层解耦支撑），并由组合装配根（`cli` 与包根入口 `app.py`）统一注册回调。所有顶层、`deployment/` 内部、全仓各包内零循环依赖约束、`deployment/runtime.py` 顶层纯标准库边界、非分发模块本地导入卫生（`LocalImportHygieneTests`）及生产代码 100% 模块级函数／方法类型注解覆盖与 `from __future__ import annotations` 门禁（`TypeAnnotationCoverageTests`）均由 `tests/repository/test_architecture_layers.py` 通过 AST 静态检查强制验证。

Telegram 事件进入持久化任务和计划，经资源窗口调度下载／流式传输，再由 rclone 写入 CloudDrive2 WebDAV。宿主 CLI 延迟导入，帮助和版本检查不要求 Bot 依赖。Python 版本定义见 `src/tgcloud/version.py`，Go 宿主工具版本定义见 `hostcli/internal/hostutil/version.go`，仓库检查会核对两者一致。当前版本为 0.2.8。

## 开发环境

推荐 Python 3.12，与 Bot 镜像一致；宿主 CLI 保持 Python 3.10+。安装锁定的开发依赖后，以可编辑方式安装当前包：

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements/dev.lock.txt
python -m pip install --no-deps -e .
```

rclone、Bash、ShellCheck、Go 1.23+ 和 Docker 是相关检查的外部工具。不要将真实配置、Session、数据或下载放入测试夹具。

## 检查与构建

```bash
python -B .github/scripts/check_python.py all
python -B .github/scripts/check_python.py test --preset architecture --jobs 4
python -B .github/scripts/check_python.py test --preset fast --jobs 6
python -B .github/scripts/check_python.py test --jobs 6
python -B .github/scripts/prepare_bootstrap.py
python -B .github/scripts/maintenance_preflight.py --json
python -B .github/scripts/linux_validation.py shell
(cd hostcli && go vet ./... && go test ./...)
```

源码清单变动经过审阅后运行 `python -B .github/scripts/prepare_bootstrap.py --write-manifest`。文档索引和文件链接由仓库检查及现有回归验证。Compose 构建见[部署指南](compose-guide.md)。

Linux CI 覆盖 AMD64／ARM64、Python 3.10／3.13 宿主检查、Go `hostcli` 单元测试与跨架构构建、真实 rclone 和隔离 Docker。仅在所需环境中启用相关集成测试；本机缺少条件时如实报告，不将跳过项目描述为通过。源码检查不等于生产、网盘或长期稳定性验收。

## 命令边界

`python3 -B scripts/run_source.py --help` 列出 `install`、`lan`、`manage`、`compose`、`proxy`、`webdav`、`listen`、`uninstall` 和 `naming-preview`。子命令使用自己的 `--help`；部署变更需要实例归属检查和必要确认。

构建、测试和本地文档操作不会自动创建 Release。提交、推送、标签、镜像发布与部署按维护者明确指令执行。

正式版本发布并核验附件后，工作流按版本号保留最近三个正式 Release，清理更旧的 Release 及其对应 Git 标签。草稿、预发布和单独的 Git 标签不计入保留数量。
