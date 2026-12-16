# Flotilla

[![CI](https://github.com/pjlab-model-safety/flotilla/actions/workflows/ci.yml/badge.svg)](https://github.com/pjlab-model-safety/flotilla/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)

[English](README.md) | [中文](README_zh.md)

**在只提供单容器的沙盒平台上跑多智能体、多服务的 Harbor 任务：每个服务一个沙盒，不用 Docker-in-Docker。**

Flotilla 直接读 Harbor 任务目录。它给每个 Compose 服务开一个独立沙盒，按任务的网络策略把它们连起来，每个 Actor
跑一个 agent。开发者和评审者、拣货员和质检员可以在同一个环境里同时干活，各自打分。

![一次 trial：任务目录、部署文件和运行配置先经过本地规划，然后四个阶段作用于每个服务一个的沙盒，最终得到 Reward](docs/overview.svg)

## 为什么用 Flotilla

如果你在云沙盒平台上跑 Harbor 任务，大概碰到过这些：

| | Harbor 跑在 E2B、Modal、Daytona、GKE 上 | Flotilla |
|---|---|---|
| 多服务任务 | 在一个沙盒里跑 `docker compose`（Docker-in-Docker） | 每个服务一个沙盒，由 Flotilla 连起来 |
| 平台要允许什么 | 沙盒里能跑 Docker daemon | 普通容器，加命令和文件接口 |
| 服务的资源与网络 | 所有服务挤在一个沙盒的 CPU 和内存里；Modal 的 DinD 模式下共用一个主机网络 | 每个服务各有规格；服务之间在任务的网络上按名字互访，和 Compose 一样 |
| 每个 trial 几个 agent | 一个 | 多个 Actor，每个服务一个，各有自己的 instruction、Skills、MCP server 和时限 |
| 奖励 | 按 trial | 按 trial，也按 Actor |

Flotilla 不是 Harbor 的分叉，也不 import 它。任务格式由 Flotilla 自己逐字段实现（支持和拒绝哪些字段见
[DESIGN_zh.md](DESIGN_zh.md)）。镜像已发布并写在任务里的 Harbor 任务，不用改就能跑。Harbor 的 agent 集合和数据集
registry 照用，真正跑任务的地方用 Flotilla。

## 一个任务里放几个 agent

在 `task.toml` 里加 `[[actors]]`。每个 Actor 跑在一个服务里，其余服务是 sidecar。

```toml
# task.toml
[task]
name = "demo/review-a-fix"

[verifier]
timeout_sec = 600

[[actors]]
name = "developer"
service = "dev"
instruction = "instructions/develop.md"
workdir = "/repo"
timeout_sec = 1800

[[actors]]
name = "reviewer"
service = "review"
instruction = "instructions/review.md"
workdir = "/repo"
timeout_sec = 1800
skills_dir = "/skills"
skills = ["skills/code-review"]     # 评审者启动前传到 /skills
```

```yaml
# environment/docker-compose.yaml
services:
  dev:                                   # 开发者的沙盒
    image: registry.example.com/demo/app:1.4
    volumes: [repo:/repo]
    depends_on:
      db: {condition: service_healthy}
  review:                                # 评审者的沙盒，同一个仓库
    image: registry.example.com/demo/app:1.4
    volumes: [repo:/repo]
  db:                                    # 两边都能用 `db` 访问的 sidecar
    image: postgres:16
    environment: {POSTGRES_PASSWORD: demo}
    healthcheck:
      test: ["CMD", "pg_isready", "-U", "postgres"]
      interval: 2s
      retries: 30
volumes:
  repo: {}
```

这是三个沙盒、两个沙盒共享的一个卷和一个网络。两个 Actor 都停下之后，`tests/collect.py` 保存证据，
`tests/verify.py` 据此打分；两者都能访问每个服务，所以每个 Actor 各得一份奖励：

```python
# tests/collect.py
async def collect(ctx):
    await ctx.actor("reviewer").save("/repo/REVIEW", "review.txt")
```

```python
# tests/verify.py
async def verify(ctx):
    tests = await ctx.service("dev").run(["make", "-C", "/repo", "test"], timeout=300)
    fixed = int(tests.exit_code == 0)
    review = ctx.artifact("review.txt")
    approved = review is not None and review.read_text().strip() == "approve"
    right = int(approved == bool(fixed))
    return ctx.result(
        {"fixed": fixed},
        by_actor={"developer": {"reward": fixed}, "reviewer": {"reward": right}},
    )
```

agent 由你提供。harness 是一个对象，负责在 Actor 的服务里启动你的 agent 进程；每个 Actor 绑一个，然后运行：

```python
import asyncio
import time
from pathlib import Path

from flotilla import ActorReport, Flotilla, HarnessCapabilities, PlatformConfig, RunConfig


class MyAgent:
    capabilities = HarnessCapabilities(skills=True)  # Actor 要的能力超出这里，规划就拒绝
    mounts = ()

    async def run(self, actor, service, out):
        started = time.monotonic()
        done = await service.exec(["my-agent", "--prompt", actor.instruction], cwd=actor.workdir, env=dict(actor.env))
        return ActorReport("completed" if done.exit_code == 0 else "failed", time.monotonic() - started)


async def main():
    async with Flotilla(PlatformConfig.from_toml("platform.toml")) as client:
        run = RunConfig(
            run_id="review-1",
            output_dir=Path("runs/review-1"),
            harnesses={"developer": MyAgent(), "reviewer": MyAgent()},
        )
        verdict = await client.run(Path("tasks/review-a-fix"), run)
    print(verdict.status, verdict.rewards, verdict.by_actor)


asyncio.run(main())
```

没写 `[[actors]]` 的 Harbor 任务就是一个名为 `main` 的 Actor；绑 `harnesses={"main": ...}`，别的都不用变。

## 你能得到什么

- **基础设施出错不会变成 0 分。** trial 的结局是 `scored`、`infra` 或 `invalid`，只有 `scored` 带奖励。每个失败
  都写明阶段、是谁的代码出的错（`task`、`harness`、`platform`、`flow`），以及重跑有没有用。沙盒挂了，不会作为 0
  进入训练数据。
- **花沙盒之前先检查整个数据集。** 规划是本地计算：只读任务文件和 registry 里每个镜像的配置。
  `flotilla validate --config platform.toml TASK...` 按运行时的方式规划每个任务并扫描上传源，可重复传
  `--param KEY=VALUE` 设置参数。加 `--runtime` 会消耗平台资源实际运行：每个 Actor 都不做任何事，能判分就算通过，
  奖励预期为 0。用 `--concurrency N` 设置并发任务数、`--repeat N` 设置每个任务的运行次数、`--startup SECONDS`
  设置启动时限。两种模式都有失败就非零退出。
- **Compose 由 Flotilla 自己解析。** `depends_on` 的健康条件、healthcheck、网络与别名、卷、bind 挂载、`env_file`、
  `.env` 插值、资源上限、`user`。每个字段事先归为支持、近似或拒绝。不需要 `docker compose` 二进制。
- **天然可复现。** 什么都不构建。tag 在规划时钉成 digest，verdict 里记着评分时任务内容的 hash。
- **不泄漏、不重放。** 每个沙盒带属主标签，每个删除都确认后清理才算完成，`flotilla gc` 收掉崩溃进程留下的东西。
  命令从不重发；结果确认不了时，这个环境作废。
- **为 RL rollout 设计。** 同时跑多少 trial 由调用方决定。后端自己给 create、delete 和命令请求限速，客户端给沙盒
  续租，Actor 的时限由 Flotilla 执行，不靠 agent 自觉。
- **后端可插拔。** 生产用 OpenSandbox，本机和测试用 Docker。新后端实现一套协议即可（见
  [DESIGN_zh.md](DESIGN_zh.md) 第 11 章）。

## 开始

Flotilla 运行在 **Linux x86_64 + Python 3.12**，不需要 Harbor、Docker、Compose 二进制或 GPU 栈。

```sh
git clone https://github.com/pjlab-model-safety/flotilla.git
cd flotilla
python -m pip install .
```

从本仓库或由固定 commit 构建的 wheel 安装。**不要裸跑 `pip install flotilla`**：PyPI 上的同名包是无关项目。

平台运维方给你一份部署文件：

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

把任务的镜像发布到平台能拉取的地方，对数据集跑一遍 `flotilla validate`，然后用 `client.run` 跑 trial。每个 trial
在输出目录里写 `verdict.json`，每个 Actor 的文件在 `actor/<name>/`，收集到的证据在 `artifacts/`。

## 文档

- [DESIGN_zh.md](DESIGN_zh.md) / [DESIGN.md](DESIGN.md) — 设计：任务协议及其扩展、平台契约、存储、规划、一次
  trial、对外接口与分层、如何新增后端。
- [REFERENCE_zh.md](REFERENCE_zh.md) / [REFERENCE.md](REFERENCE.md) — 查表材料：Compose 字段与任务布局、部署
  文件字段、客户端与 harness API、判分脚本、CLI、后端机制。

## 状态

Flotilla 是 alpha 软件。支持的目标是 Linux x86_64、Python 3.12 和 OpenSandbox 后端（execd release 1.1.1 及以上）。
多步 Harbor 任务（`[[steps]]`）暂不支持。1.0 之前 API 与配置可能在小版本间变化。

## 参与

欢迎贡献；见 [CONTRIBUTING.md](CONTRIBUTING.md)。安全漏洞按 [SECURITY.md](SECURITY.md) 私下报告。本项目遵循
[行为准则](CODE_OF_CONDUCT.md)。

## 许可

Flotilla 以 [Apache License 2.0](LICENSE) 发布。存储镜像内含 BusyBox（GPLv2）；见
[第三方组件](THIRD_PARTY.md)。
