# Flotilla

[![CI](https://github.com/matrix72c/flotilla/actions/workflows/ci.yml/badge.svg)](https://github.com/matrix72c/flotilla/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)

[English](README.md) | [中文](README_zh.md)

**把一个多服务 Compose 任务，作为一次隔离的试验（trial）跑在沙盒平台上。**

Flotilla 读一个任务目录，把它解析成每个服务一个沙盒，把任务自己的文件写进去，按显式网络策略把它们连起来，
用你提供的 harness 跑任务里的 agent，判分，写 `verdict.json`，再删掉自己建的东西。规划是一次本地计算：
只读任务自己的文件和 registry 里每个镜像的配置，不写任何之后还要读回的东西。没有构建步骤，不需要 Compose 或
Docker 可执行文件，也没有数据集搬运区。

![一次 trial：任务目录、部署文件和运行配置先经过本地规划，然后四个阶段作用于每个服务一个的沙盒，最终得到 Reward](docs/overview.svg)

## 示例

任务是含 `task.toml` 和 `environment/` 目录的目录。多服务任务在那里放一个 Compose 文件；单服务任务可以在
`task.toml` 里用 `[environment].docker_image` 直接指定镜像。镜像先发布、按 digest 引用，什么都不构建：

```text
task/
  instruction.md
  tests/test.sh            # Harbor 的判分脚本
  task.toml
  environment/
    docker-compose.yaml
```

```yaml
services:
  main:
    image: alpine@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc   # alpine:3.20
    depends_on:
      cache:
        condition: service_healthy
  cache:
    image: redis@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe    # redis:7-alpine
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 2s
      retries: 15
```

部署是一个平台的 TOML 文件。运行沙盒平台的人把它的值给你；把文件放在其它配置旁边，schema 会告诉你缺什么：

```toml
# platform.toml
backend = "opensandbox"

[opensandbox]
endpoint = "https://sandbox.example.com"
credential_env = "SANDBOX_CREDENTIAL"

[opensandbox.network]
sandbox_cidrs = ["10.42.0.0/16"]

[storage]
host_path = "/shared"

[storage.sandbox]
image = "registry.example.com/team/flotilla-storage@sha256:..."
```

harness 驱动 Actor：它就是你的 agent 进程，拿到那一个服务的文件与执行。

```python
import asyncio
import time
from pathlib import Path

from flotilla import ActorReport, Flotilla, HarnessCapabilities, PlatformConfig, RunConfig


class Ping:
    """一个 harness：Actor 的进程，这里就是 Actor 服务里的一条命令。"""

    capabilities = HarnessCapabilities()
    mounts = ()

    async def run(self, actor, service, out):
        started = time.monotonic()
        pong = await service.exec(["redis-cli", "-h", "cache", "ping"], timeout=30)
        print(pong.stdout.decode().strip())
        return ActorReport("completed" if pong.exit_code == 0 else "failed", time.monotonic() - started)


async def main():
    config = PlatformConfig.from_toml("platform.toml")
    async with Flotilla(config) as client:
        run = RunConfig(run_id="demo-1", output_dir=Path("runs/demo-1"), harnesses={"main": Ping()})
        verdict = await client.run(Path("tasks/demo/redis"), run)
    print(verdict.status, verdict.rewards)


asyncio.run(main())
```

`client.run` 规划任务目录、每个服务开一个沙盒、在服务启动前把任务自己的文件传进去、通过各自的 harness 跑每个
Actor，然后 collect、verify、写 `verdict.json` 并释放一切。`client.plan(task_dir, run_config)` 只是规划这一步，
所以可以在为一个任务花掉沙盒之前先把整个数据集检查一遍。

## 特性

- **Compose 语义，提前检查。** `depends_on` 的健康条件、healthcheck、网络、别名、卷、bind 挂载、`env_file`、
  `.env` 插值、资源上限和 `user`。每个字段被归为支持、近似或拒绝；被拒字段以字段路径在创建任何东西之前让任务
  失败。Compose 由 Flotilla 自己解析——不需要 `docker compose` 二进制——`flotilla inspect` 在本地显示结果。
- **显式隔离。** 网络策略由任务的网络与阶段编译而来：无、allowlist 或 any。兑现它们是沙盒平台的事；Flotilla 只发
  策略，不测量它是否生效。
- **确认的清理。** 每个沙盒和目录都带属主标签。丢失的 create 响应会被对账，清理只有在它拥有的每个删除都确认后
  才算干净，`flotilla gc` 收掉崩溃进程留下的东西。
- **不悄悄重放。** 命令从不发两次。`timed_out=True` 表示远端进程已确认停止；确认不了时得到
  `ExecOutcomeUnknown`，环境作废。
- **面向大量并发环境。** 同时开多少由调用方决定；后端给自己的 create、delete 和命令请求限速，客户端为它开的
  每个环境续租并套用每服务资源默认值。
- **后端可插拔。** 内置 OpenSandbox；Docker 后端在本地 daemon 上跑任务，用于开发和测试。新后端实现一套协议，
  在 `BACKENDS` 表里登记。

## 开始

Flotilla 运行在 **Linux x86_64 + Python 3.12**。它自己读 Harbor 的 `task.toml`；不需要 Harbor、Docker、
Compose 二进制或 GPU 栈。

```sh
git clone https://github.com/matrix72c/flotilla.git
cd flotilla
python -m pip install .
```

发行名、import 名和 CLI 都是 `flotilla`。从本仓库或由固定 commit 构建的 wheel 安装；**不要裸跑
`pip install flotilla`**，那会选中一个无关的公开 PyPI 项目。

任务的镜像必须已发布到平台能拉取的地方，按 digest 或按 tag（tag 在规划时钉住）。`flotilla inspect --config
platform.toml TASK...` 按一次运行会用的方式规划整个数据集，有任务打不开就以非零退出。`flotilla gc --config
platform.toml` 收掉崩溃客户端留下的 launch。

## 文档

- [DESIGN_zh.md](DESIGN_zh.md) / [DESIGN.md](DESIGN.md) — 设计：任务协议、平台契约、存储、规划、一次运行、
  对外接口与分层、如何新增后端。
- [REFERENCE_zh.md](REFERENCE_zh.md) / [REFERENCE.md](REFERENCE.md) — 查表材料：Compose 字段与任务布局、部署
  文件字段、客户端与 harness API、CLI、后端机制，以及部署方必须提供什么。

## 状态

Flotilla 是 alpha 软件。支持的目标是 Linux x86_64、Python 3.12 和 OpenSandbox 后端（execd release 1.1.1 及以上）。
1.0 之前 API 与配置可能在小版本间变化；每次变化都记在提交历史里。

## 参与

欢迎贡献；见 [CONTRIBUTING.md](CONTRIBUTING.md)。安全漏洞按 [SECURITY.md](SECURITY.md) 私下报告。本项目遵循
[行为准则](CODE_OF_CONDUCT.md)。

## 许可

Flotilla 以 [Apache License 2.0](LICENSE) 发布。存储镜像内含 BusyBox（GPLv2）；见
[第三方组件](THIRD_PARTY.md)。
