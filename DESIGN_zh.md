# Flotilla 设计

[English](DESIGN.md) | [中文](DESIGN_zh.md)

本文档描述 Flotilla 当前的设计：解决什么问题、按什么契约工作、为什么这样取舍。字段值、Compose 每个字段的行为、
每个后端的实现机制在 [REFERENCE_zh.md](REFERENCE_zh.md)；安装与最小用法见 [README_zh.md](README_zh.md)。文档只描述现在的
代码，历史变更由 Git 承担。

| 章 | 内容 |
|---|---|
| 1 | 定位与边界 |
| 2 | 任务协议 |
| 3 | 平台契约 |
| 4 | 存储 |
| 5 | 任务解析与规划 |
| 6 | 一次运行 |
| 7 | 运行时与配置分层 |
| 8 | 平台事实与校验 |
| 9 | 对外接口、分层与集成 |
| 10 | 测试与验证 |
| 11 | 新增一个后端 |

## 术语

| 术语 | 含义 |
|---|---|
| 任务 | 一个目录：`task.toml`、`environment/`、`instruction.md`、`tests/` |
| 服务 | Compose 里的一个 service；一个服务对应一个实例。Actor 跑在一个服务里，其余服务是 sidecar |
| 实例 | 一个服务的沙盒或容器 |
| 组 | 按一份计划打开的一组实例，一个服务一个；也叫环境 |
| 一次运行 | 一个任务从规划到 `Reward` 的全过程（Harbor 叫 trial）；有一个运行组，`separate` 时还有一个判分组 |
| 计划 | 一个组的规划结果：每个服务的镜像、资源、挂载、上传、网络、依赖 |
| 共享卷 | 一个组内由存储提供、挂进实例的目录 |
| 上传 | 客户端直接写进实例的文件或目录树（单文件源、只读 bind、secret、config） |
| launch | 一个 Flotilla 客户端从创建到关闭；它建的资源都带它的标识 |
| Actor | 在一个服务里跑一个 agent 进程的角色 |
| harness | 调用方提供的、驱动一个 Actor 的 agent 进程的对象 |
| 存储沙盒 | 存储 driver 为了在平台存储上执行一次文件操作而临时建的实例，用完即删 |
| 占位进程 | 实例自己的主进程：镜像与 Compose 都没给命令时，它是一个保持运行的空进程；"执行 + 文件"型后端
也用它承载实例生命周期 |
| 工具包 | "执行 + 文件"型后端共用的 BusyBox、命令包装与 `FileRoot` 实现（`flotilla.platform.toolkit`） |
| 部署配置 | 平台文件，由部署方写（7.3） |
| 运行配置 | 调用方给一次运行的配置，与 `task.toml` 同形（2.5） |
| 数据集 | 一组任务目录；只是普通文件，不是部署概念 |

## 第 1 章 定位与边界

### 1.1 Flotilla 是什么

Flotilla 是 Harbor 任务协议的一个独立实现，同时实现本协议在其上做的扩展。

- "独立实现"指：按 Harbor 协议定义的字段与语义自己实现一遍，运行器的内部模型、代码和
  依赖都不来自 Harbor。Harbor 是协议文本，不是依赖。
- "扩展"指：多 Actor、随任务包交付的 Skill、`tests/setup.py` / `collect.py` / `verify.py`
  三个宿主脚本（第 2 章）。
- 目标平台包括只提供单容器、不提供 docker daemon 的沙盒平台：一个 Compose 服务是一个独立
  实例，服务之间的连接由 Flotilla 接起来，不依赖 DinD。

### 1.2 和 Harbor 的关系

- **只兼容格式，不依赖代码。** Flotilla 不 import harbor 包；Harbor 的模型以 Flotilla 自己的
  类型定义，字段名、语义、默认值对齐 Harbor。
- **可以复制 Harbor 的代码。** 两者都是 Apache-2.0。在声明版权、保留许可证与文件头的前提下，
  可以把 Harbor 的实现复制过来改写。
- **兼容的程度用字段枚举表达。** 第 2 章逐个字段列出支持情况。Harbor 将来改了协议，以枚举表
  为准逐项评估，不承诺跟随。
- **不校验 `schema_version`。** 等出现真正的 break change 再引入。
- **不提供 Harbor 后端适配。** Flotilla 不作为 Harbor 的环境后端。

### 1.3 和 voyager 的关系

- Flotilla 管一个任务从头到尾的生命周期：解析、建环境、跑 Actor、取证、判分、清理。
- Voyager 管任务的分发：从哪来、什么时候跑、哪个 episode 跑哪个任务、结果怎么回流。
- 平台方言（例如 `platform.toml`）属于 Flotilla 的部署配置，不属于任务协议。

### 1.4 支持的后端

多后端是目标。固定形态：**一个 Compose 服务对应一个实例**（一个沙盒或一个容器），不因
后端而变。

- **OpenSandbox 系**：现在的生产后端，本版先把它梳理清楚。
- **Docker**：本机或单机 Docker，每个服务一个容器。实现细节之后再讨论。
- **e2b**：云沙盒。没有沙盒间组网，多服务任务在准入阶段按平台缺口拒绝。

core 负责服务之间的编排；后端负责让单个实例的语义成立（第 3 章）。

### 1.5 输入与输出

Flotilla 对一次运行的接口只有一进一出：

- **输入**：任务目录 + 运行配置。运行配置与 `task.toml` 同形（2.5），另带运行级字段：
  运行标识、输出目录、每个 Actor 绑定的 harness（代码对象）、`params`。部署配置在创建客户端时
  给出，不属于运行配置（7.3）。
- **输出**：一个 `Reward` 对象。

```text
Reward
  status        scored | infra | invalid
  rewards       只有 scored 有：任务的命名 reward
  by_actor      只有 scored 有：给单个 Actor 的 reward
  evidence      只有 scored 有：判分引用的证据
  failure       非 scored 时有：phase、origin、reason、retryable
  actors        每个 Actor 的结束原因与耗时
  durations     跑过的各脚本阶段的耗时（setup、collect、verify）
```

- **没有分不是零分。** `infra` / `invalid` 没有 `rewards`，调用方只能丢弃或重跑。
- `verdict.json` 是 `Reward` 的落盘形态，作为输出目录里的副作用保留，不是主接口。它带 `status`、
  结束到的每个 Actor、`scored` 时的 `rewards`/`by_actor`/`evidence`、非 `scored` 时的 `phase`/`origin`/`reason`
  （`infra` 还有 `retryable`）、`durations`，以及运行配置写过的 `config` 与 `timeout_multiplier`；空键省略。
- 输出目录的布局：

```text
<output_dir>/
  verdict.json
  actor/<Actor>/     # harness 自己的文件，由它决定
  artifacts/         # 取证得到的证据，manifest.json 逐条列出
  verifier/          # 内置判分的产物（test-stdout.txt、reward.txt 或 reward.json）
```

### 1.6 不做什么

- 不构建镜像。镜像必须已发布；`build:` 与 Dockerfile 构建不支持。
- 不调度、不排队。重试只给出 `retryable` 标记，重不重试由调用方决定。
- 不做跨运行的统计（pass@k、Elo 等），不做训练。
- 多步任务（`[[steps]]`、`steps/`、`multi_step_reward_strategy`）暂不支持。
- 不支持破坏服务之间隔离的 Compose 语义（共享 pid / ipc 命名空间、`network_mode: service:*` 等），
  也不支持跨运行共享状态的写法（`external` 网络与卷）（第 5 章）。
- 除此之外，Harbor 与 Compose 的字段原则上都应该能表达；平台不具备的，按
  "平台能力缺口"报出，不当成任务错误。

## 第 2 章 任务协议

### 2.1 任务包

以 Harbor 的任务目录为底：

```text
task/
  task.toml
  instruction.md
  environment/        # docker-compose.yaml 与所需文件
  tests/              # test.sh 等，Harbor 判分入口
  solution/           # 参考解
  trajectory.json     # 可选：轨迹回放
```

扩展不改变这棵树的形状，只增加可选文件与字段（2.3）。

### 2.2 Harbor 字段支持枚举

分类：**支持** = 实现并生效；**按平台能力** = 平台能表达就生效，表达不了按平台缺口报出；
**不支持** = 明确拒绝。

#### 顶层 `task.toml`

| 字段 | 支持情况 | 说明 |
|---|---|---|
| `schema_version` | 支持（不校验） | 读取，不据此拒绝 |
| `task`（name/version/description/authors/keywords） | 支持 | 元数据 |
| `metadata`、`source` | 支持 | 透传 |
| `artifacts` | 支持 | 与 `tests/collect.py` 互斥 |
| `[[steps]]`、`multi_step_reward_strategy`、`steps/` | 不支持 | 多步任务，暂不支持 |
| `trajectory.json` | 支持 | 轨迹回放：作为 Actor 的初始对话上下文交给 harness。harness 声明能否接受；不做规划期匹配校验，不匹配时在启动处自然报错 |
| `solution/` | 支持 | 由内置的 Oracle harness 运行（2.7） |

#### `[environment]`

| 字段 | 支持情况 | 说明 |
|---|---|---|
| `docker_image` | 支持 | 已发布的镜像，规划时固定为 digest |
| `build_timeout_sec` | 支持 | 环境启动预算 |
| `cpus`、`memory_mb` | 支持 | 主服务资源 |
| `storage_mb` | 按平台能力 | |
| `gpus`、`gpu_types`、`tpu` | 按平台能力 | |
| `os` | 按平台能力 | |
| `env`、`workdir`、`healthcheck` | 支持 | `env` 支持 `${VAR}` 插值 |
| `mcp_servers` | 支持 | 由 harness 兑现；harness 声明不支持时规划阶段拒绝 |
| `skills_dir` | 支持 | 与扩展字段 `skills` 配合 |
| `allow_internet`、`network_mode`、`allowed_hosts` | 按平台能力 | `allowlist` 需要平台的目标放行能力 |

#### `[agent]`

| 字段 | 支持情况 | 说明 |
|---|---|---|
| `timeout_sec` | 支持 | 由 flow 执行；超时照常判分（6.8） |
| `user` | 支持 | 在服务内解析成 uid:gid |
| `network_mode`、`allowed_hosts` | 按平台能力 | 执行阶段的网络策略 |

#### `[verifier]`

| 字段 | 支持情况 | 说明 |
|---|---|---|
| `timeout_sec` | 支持 | 未单独设置的阶段沿用这个预算 |
| `env`、`user` | 支持 | |
| `environment_mode`（`shared`/`separate`） | 支持 | |
| `environment` | 支持 | 单独一组判分环境 |
| `collect` | 支持 | Harbor 的取证钩子 |
| `network_mode`、`allowed_hosts` | 按平台能力 | 判分阶段的网络策略 |

### 2.3 本协议的扩展

| 扩展 | 内容 |
|---|---|
| `[[actors]]` | 每个 Actor 声明 `name`、`service`、`instruction`、`env`、`user`、`workdir`、`mcp_servers`、`skills_dir`、`skills`、`timeout_sec`。一个服务最多一个 Actor |
| `skills` | 随任务包交付的 Skill 目录，Actor 启动前上传到它的 `skills_dir` |
| `[verifier].setup_timeout_sec`、`[verifier].collect_timeout_sec` | `setup.py` 与取证各自的预算，缺省等于 `[verifier].timeout_sec`；判分本身仍用 `[verifier].timeout_sec` |
| `[environment.services.<name>]` | 按服务的资源，字段与 `[environment]` 同名（`cpus`、`memory_mb`，以及按平台能力的 `storage_mb`、`gpus` 等） |
| `tests/setup.py` | Actor 启动前在宿主运行，准备本次输入 |
| `tests/collect.py` | Actor 全部停止后在宿主运行，从各服务取证到 `artifacts/` |
| `tests/verify.py` | 在宿主运行，读证据、给 reward；存在时不跑 `test.sh` |

扩展是"用了才写"：只用 Harbor 字段的任务是合法的任务。

### 2.4 归一

不写 `[[actors]]` 的 Harbor 写法，规划时归一成一个名为 `main`、位于 `main` 服务的 Actor，
`[agent]` 和 `[environment]` 的 Actor 字段归到它名下。之后内部只有一种模型。

### 2.5 运行配置：统一的配置接口

运行配置与 `task.toml` 用**同一套字段形状**。运行配置里写了的字段覆写任务里的同名字段，
没写的沿用任务。它是"同一份配置的另一个来源"，不是一组特例式的 override。

- 用途之一是统一兜底：题目配置不靠谱、或平台有特殊规则时，在这一处写统一配置。
- 运行级字段（任务路径、运行标识、输出目录、harness 绑定、`params`）与任务字段
  并列，不在 `task.toml` 的形状里。
- 按服务的资源通过 `[environment.services.<name>]` 覆写（2.3）。
- `${VAR}` 插值、时限倍率也从这一接口进入；在哪些字段上生效写在字段说明里。

### 2.6 脚本的信任边界

`setup.py`、`collect.py`、`verify.py` 在调用方进程内以 Python 执行，权限就是调用方进程的
权限。这是接受的边界：任务包来源可信，运行器不为其做进程隔离。

### 2.7 Oracle

`solution/` 由一个内置的 Oracle harness 运行：把 `solve.sh` 当成一个不说话的 Actor，在它
对应的服务里执行；之后取证与判分完全复用。不另开执行路径。

## 第 3 章 平台契约

### 3.1 原则

1. **平台契约按语义定义，由后端保证。** core 说"要什么"，不说"在某个平台上怎么做到"。
   判断标准：Docker 用原生能力就能实现的语义，core 不应自己用更低的原语拼。
2. **core 不补偿任何具体平台的缺陷。** 重试窗口、通道抖动、权限怪癖、资源下限都在后端里。
   core 里出现某个平台的名字、路径或数字，即为泄漏。
3. **同类后端共用的实现放后端工具包，不放 core。** OpenSandbox 与 e2b 都是"执行 + 文件"型
   平台，可以共用一套用命令实现文件树、属主、权限的工具包；Docker 后端不用它。
4. **能力由后端声明，不测量。** `Capabilities` 只描述后端的请求面能不能表达某个写法（第 8 章）。
5. **一个服务一个实例。** 后端提供的是单个实例的语义；服务之间的编排在 core。
6. **故障域是一次运行。** 没有跨运行共享的常驻实例（例如整个训练共用的管理沙盒）：
   任何一个实例出问题，最多让它所属的那次运行失败。

### 3.2 core 与后端的分工

| core 负责 | 后端负责 |
|---|---|
| `depends_on` 的顺序与条件、healthcheck 的判定 | 单个实例的建、启动、停、删 |
| 依据计划决定每个挂载给谁可写 | 让挂载对声明的身份可写 |
| 决定哪些文件进哪个实例 | 把文件树带属主放进实例、取出来 |
| 决定哪些服务在同一网络、叫什么名字 | 让同网络的实例按名字互相可达 |
| 标签、对账、续租时机、GC | 平台自身的重试、限流、抖动吸收 |
| 安全选项、资源的语义 | 把它们翻译成平台字段 |

### 3.3 协议

四个协议：文件、实例生命周期、执行、网络；挂载描述随 `create` 交给后端。共同约定：

- **`handle` 必须能只由实例标识重建。** create 响应丢失时，core 按标签 `list` 拿到标识，之后
  照样要能寻址、互连、执行。
- **标签是对账的唯一凭据**：launch、组、服务、任务、角色。
- **就绪的语义由后端保证。** 协议里没有单独的"通道探活"：实例处于 `created` 时文件通道可用，
  处于 `running` 时执行通道也可用。执行超时必须表示"命令没在预算内完成"，不能是"通道暂时
  连不上"。

#### 3.3.1 文件

实例的文件系统与存储（第 4 章）用**同一个接口** `FileRoot`：后端为每个实例给出一个以 `/`
为根的 `FileRoot`，存储 driver 给出以存储根为根的 `FileRoot`。core、flow、grading SDK 只用它。

| 操作 | 语义 |
|---|---|
| `stat(path)` | 种类（文件/目录/链接/不存在）、权限位、属主、大小 |
| `read(path)` / `write(path, data, mode, owner)` | 读写一个文件 |
| `mkdir(path, mode, owner)` | 建目录，连同缺的父目录 |
| `put_tree(source, path, owner)` | 把本机的一个文件或目录树放到 `path`，保留权限位，属主为 `owner` |
| `get_tree(path, target, exclude)` | 把 `path` 下的树取到本机 `target`；`exclude` 是相对路径的 glob |
| `remove(path)`、`list(path)` | 删除；列直接子项 |

后端必须保证：

1. **docker cp 语义。** 操作以 root 权限执行，产物属主是调用方给的 `owner`；不依赖实例进程的
   身份与能力（`cap_drop` 不影响文件操作）。
2. **不依赖镜像里的工具。** distroless 镜像上同样成立。
3. **主进程启动前可用。** 实例建好、主进程未启动时就能放文件。
4. **看到的是实例的完整视图。** 写进挂载点即写进卷。
5. **"不存在"与"取不到"可区分。** 路径不存在是一个确定的结果，通道失败是另一种错误；前者
   可以判 0 分，后者无法判分。
6. **树的规则。** 放入：只接受普通文件与目录，上传时和 `flotilla validate` 都检查待传的树。
   取出：沿用 Harbor 的规则——树内的符号链接保留为链接，指向树外的链接与特殊文件逐个跳过并
   记录，清除 setuid/setgid 位；一个坏条目不让整棵树失败。
7. **大小上限是能力。** 单个文件与单次传输的上限由后端在 `Capabilities` 里声明，core 不写死。
8. 写操作失败后目标状态不确定，调用方按 `infra` 处理；成功即完整。

身份解析不需要协议方法：core 通过 `read` 读实例的 `/etc/passwd`、`/etc/group`，按 Docker 的规则
把 `user`（名字或数字、可带组）解析成 `uid:gid`。Compose `user` 与 Actor `user` 都这样解析。

#### 3.3.2 实例生命周期

一个实例就是一个服务的容器，生命周期与 Docker 的容器一致：

```text
create ──► created ──start──► running ──(主进程退出)──► exited(code)
              │                  │                          │
              └──────────────────┴──────── delete ──────────┴──► gone
```

| 操作 | 语义 |
|---|---|
| `create(spec) -> handle` | 实例存在、文件系统可读写，**主进程未运行**。`spec` 含镜像、资源、挂载（含可写身份）、所在网络、安全选项、设备、标签、TTL，以及主进程的定义（argv、env、user、cwd、`stop_signal`、`stop_grace_period`、restart 策略） |
| `start(handle)` | 启动主进程 |
| `state(handle)` / `list(labels)` | `created`、`running`、`exited(code)`、`gone`，附平台给的原因 |
| `logs(handle, nbytes)` | 主进程的合并输出末尾 |
| `stop(handle)` | 按 `stop_signal` 停主进程，超过 `stop_grace_period` 强杀 |
| `delete(handle)` | 删实例 |
| `renew(handle, until)` | 续租；没有 TTL 的后端是空操作 |

后端必须保证：

1. **`created` 时文件操作可用**（3.3.1 第 3 条）。core 的顺序是 create → 放文件 → 互连 → 按依赖
   start（3.5）。
2. **主进程就是服务的主进程。** 它的退出码、输出、停止信号都是 Docker 意义上的；后端怎样实现
   （原生容器进程，或沙盒里的一个后台进程）是后端内部的事。
3. **`state` 如实反映主进程。** 主进程丢了（例如平台的执行守护进程重启）报 `gone` 或带原因的
   `exited`，不让 core 自己去推断。
4. **主进程的 env 不经平台查询接口回显。** 平台的查询接口会原样回显创建参数时，后端自己决定
   env 什么时候、以什么方式交给平台。
5. **restart 策略是能力。** 声明支持的后端按 Compose 规则重启主进程；不支持的，core 接受任务，
   主进程按 Docker 会重启的方式退出时本次作废（`infra`、`origin = platform`）。

每个实例都有主进程：镜像与 Compose 都没给命令时，主进程是一个保持运行的空进程。

在运行中的实例里执行其他命令（healthcheck、任务脚本、Actor 的 agent 进程）属于 `Execution`，
不属于生命周期。

#### 3.3.3 执行

在运行中的实例里执行主进程以外的命令：healthcheck、collect 钩子、任务脚本的命令、Actor 的
agent 进程。

| 操作 | 语义 |
|---|---|
| `exec(handle, spec) -> Result` | 前台执行，等它结束；`Result` 是退出码、stdout、stderr、是否超时 |
| `spawn(handle, spec) -> pid` | 后台启动，立即返回 |
| `status(handle, pid)` | `running`、`exited(code, reason)`、`lost` |
| `output(handle, pid, nbytes)` | 后台进程合并输出的末尾，只用于诊断 |
| `stop(handle, pid, timeout)` | 停掉它，直到确认停了才返回 |

`spec` 是 argv、完整的 env、uid:gid、cwd，前台还有 timeout。

后端必须保证：

1. **env 就是给定的那份。** core 传完整 env（镜像 ENV、Compose、本次运行的变量合并后的结果），
   后端不掺入平台自己的变量。
2. **超时是命令的结果。** 前台超过 timeout，后端杀掉它并返回 `timed_out`；这不是通道失败，
   healthcheck 把它记为一次失败。
3. **每次失败只归三类之一：**
   - *发出前被拒*：确定什么都没执行（繁忙、限流、配额），core 可以再发；
   - *结果未知*：可能已经执行了。core 不重放、不据此给分，这个环境作废；
   - *结果已知*：返回 `Result`。
4. **停是确认过的。** `stop` 返回即表示进程已经退出；确认不了就报错，core 把环境作废。
   取消一个前台调用时同样先确认停了再返回。
5. **停的范围是整棵进程树。** 超时、`stop`、取消都作用于命令及它派生的全部进程。脱离进程组的
   后台进程不在此列：`shared` 判分本来就容忍 Actor 留下的进程影响现场，需要干净现场的任务用
   `separate`，那里 Actor 的服务在取证前整个删除。
6. **找不到记录报 `lost`。** 后端丢了进程记录时如实报告，core 把环境判为丢失。
7. 单条命令的长度、输出大小等平台限制由后端吸收（分块、截断并标记）或在 `Capabilities` 里声明。

#### 3.3.4 网络

网络分成两件独立的事：服务之间怎么连（组内），实例怎么出网（组外）。

| 操作 | 语义 |
|---|---|
| `connect(members, networks)` | `networks` 是 Compose 网络：每个网络的成员，以及名字到服务的映射（服务名、别名、`hostname`、`container_name`），外加每个成员的 `extra_hosts` |
| `set_egress(handle, policy)` | `policy` 是 `none`、`any`，或 `allowlist(主机名, CIDR)` |

`connect` 之后，后端必须保证：

1. **同一网络上的成员互相可达**，TCP 所有端口；UDP 按能力。
2. **按名字互相解析**：成员能用网络里声明的名字解析到对方，只解析到与自己共享网络的服务；
   `extra_hosts` 按声明生效。用 `/etc/hosts`、DNS 还是别的办法是后端内部的事。
3. **不同网络之间不可达**；不在任何网络里的成员（`network_mode: none`）既无入站也无出站。
4. 在主进程启动前完成（3.3.2 的顺序）。

`set_egress` 的语义：

5. **对单个实例生效，返回即生效。**
6. **可以双向切换**：收窄和放开都要支持，因为 agent 阶段与判分阶段的策略可以不同（5.6）。
   只能收窄不能放开的后端在 `Capabilities` 里声明，任务需要放开时在准入阶段拒绝，不悄悄不生效。
7. `none` 的隔离强度（是否仍能访问集群 DNS 等）由平台负责，Flotilla 不核实（第 8 章）。

core 决定每个实例在每个阶段用什么策略：只在 `internal` 网络上的、或 `network_mode: none` 的
服务始终是 `none`，其余用该阶段的任务策略。

#### 3.3.5 挂载

挂载描述（`MountSpec`）随 `create` 交给后端：

| 字段 | 含义 |
|---|---|
| `storage`、`key` | 哪个存储里的哪个目录（第 4 章） |
| `target` | 实例里的挂载点 |
| `read_only` | 只读 |
| `writers` | 会写这个卷的全部身份（`uid:gid` 的集合），跨所有挂载它的服务算 |

后端必须保证：主进程启动时，`writers` 里的每个身份都能读写卷里已有的全部内容、并能在里面
新建。挂载点属主、特权运行时的用户命名空间映射、平台自动建目录的默认属主，都由后端处理。

卷的内容：需要从任务目录播种的卷，core 在建实例前经 `Storage.files.put_tree` 写好；空卷不播种。
core 不处理属主：上面的保证覆盖播种进去的内容。

tmpfs 挂载保持现在的形状（大小、权限位、属主），按能力。

### 3.4 能力表

规划和准入只按 `Capabilities` 判断，不按后端名字分支；判断集中在一处，`run` 与 `validate` 共用
（9.1 的 `plan`）；能力不足是平台缺口（`origin = platform`），破坏隔离是任务错误（`origin = task`）。
构造请求要用的数字（label 长度、TTL 上限、list 可见性延迟、单组成员上限）不是能力，在部署配置
里（8.2）。

能力按语义分组，每项都是"后端能不能兑现某个任务写法"：

| 组 | 能力 |
|---|---|
| 生命周期 | restart 策略 |
| 文件 | 单个文件与单次传输的上限 |
| 网络 | 多实例互连；UDP；按网络隔离；出网形态（`none`/`any`/`allowlist`）；出网能否放开 |
| 挂载 | 共享卷；命名卷从镜像拷初始内容；tmpfs；只读根；`shm_size` |
| 安全 | `cap_add`/`cap_drop`；`no-new-privileges`、`seccomp`；`group_add`；`ulimits`；`pids_limit`；`privileged`；各设备（`fuse`、`kvm`、`tun`）分别声明 |
| 进程与身份 | 镜像 `USER` 非 root；`hostname` 改 `gethostname()` |
| 资源 | GPU；`storage_mb`；`os` |
| 其余 Compose | 命名空间内的 `sysctls`；`dns*`；静态 IP；`memswap_limit` |

能力之间的组合限制（例如某个后端的特权运行时上不能用只读根）也由后端声明，不写进 core。
能力只用来拒绝后端**确定**表达不了的写法；拿不准的一律去试（第 8 章）。

### 3.5 一组服务的搭建顺序

| 步 | 做什么 | 调用 |
|---|---|---|
| 0 准入 | 对照 `Capabilities` 检查整份计划（规划的一部分） | 无 |
| 1 播种 | 需要内容的共享卷从任务目录写入存储 | `Storage.files.put_tree` |
| 2 建实例 | 所有服务并行 `create`；带挂载（含 `writers`）、初始出网策略、主进程定义 | `create` |
| 3 放文件 | 任务文件上传到各实例 | 实例 `FileRoot.put_tree` / `write` |
| 4 互连 | 多实例时建网络与名字解析 | `connect` |
| 5 启动 | 按 `depends_on` 的条件逐个 `start`；healthcheck 用 `exec` 判；`service_completed_successfully` 看 `state` | `start`、`exec`、`state` |
| 6 运行中 | 续租；用 `state` 监控主进程；阶段切换时改出网 | `renew`、`state`、`set_egress` |

第 1–5 步共用一个预算：任务的 `build_timeout_sec`（6.5）；超时记 `infra`、`origin = platform`、可重试。
create 失败的重建策略是后端的事。

### 3.6 拆除与回收

- **release**：先停进程，再删实例，按标签确认删除；确认不了是 `CleanupError`。
- **GC**：两次观测间隔 `gc_window`；任一次看到带该 launch 标签的单元或存储沙盒，就视为活着。
  GC 自己的存储沙盒不带 launch 标签。list 失败则放弃本轮。两次都看不到，才收集它的目录。
- **对账**：create 响应超时不等于创建失败；按标签找回。

## 第 4 章 存储

### 4.1 问题

存储可能在本机，可能是平台才能挂载、主机访问不到的共享存储，将来还可能是对象存储。
框架对它做两类事：

- **挂载**：把存储里的一个目录挂进实例（共享卷、只读输入）。
- **文件操作**：建目录、带属主写入、读、列目录、删（播种共享卷、GC 收集 launch 目录）。

"主机能不能直接访问"只是某一种存储的事实，不是框架里的概念。

### 4.2 抽象

```text
Storage
  name
  mountable: bool            # 能否挂进实例
  files: FileRoot            # 文件操作；键相对存储的根
  mount(key, target, read_only, writers) -> MountSpec
```

- `FileRoot` 与实例用的是同一个接口（3.3.1）。键相对存储的根，`""` 是根本身。
- `MountSpec` 是交给平台 `create` 的挂载描述；后端把它翻译成平台的挂载字段。
- 文件操作怎么执行是 driver 的内部实现，core 看不到。
- "主机能否访问"不暴露给调用方。collect 取证据走实例的文件通道。

本版只做文件系统类：

| driver | 挂载 | 文件操作 |
|---|---|---|
| 本地目录 | 后端支持 bind 时可挂 | 主机直接读写 |
| 平台共享存储（OpenSandbox 的 host 路径 / PVC） | 可挂 | driver 内部实现（主机访问不到） |

对象存储只在 `mountable` 上留位，本版不实现。

### 4.3 配置

- 一个可写的**工作存储**：每个 launch 一个目录，共享卷在它下面；GC 只收集这里。
- 若干**只读输入存储**：外部提供的只读内容（例如 Agent runtime 层），只挂载，不写、不清理、
  不收集。
- 每个存储的配置只描述它自己；driver 执行文件操作需要的东西（镜像、资源、TTL）属于该
  driver 的配置。

### 4.4 共享卷

- 需要内容的卷在建实例前经 `Storage.files` 播种（3.3.5）；core 根据计划算出每个卷的 `writers`，
  写进挂载描述，让它们都能读写由后端与存储 driver 保证。

### 4.5 存储操作由谁执行

| 操作 | 何时 | 经由 |
|---|---|---|
| 卷挂载点的属主与可写 | 每个组建实例时 | 后端（3.3.5） |
| 播种卷内容 | 建实例前 | 存储 driver |
| GC 的文件操作 | 低频，不在运行路径上 | 存储 driver |

driver 怎么完成这些操作（主机直接读写，或借平台实例）是 driver 的实现选择，受 3.1 第 6 条约束：
不能依赖跨运行共享的常驻实例。

## 第 5 章 任务解析与规划

### 5.1 原则

- **离线、无状态、确定。** 规划只读任务目录、运行配置和镜像在 registry 里的 config，不建
  实例、不写东西、不读宿主进程环境。同一份输入在任何主机上得到同一个计划。
- **语义对齐 Docker Compose。** 每个字段要么与 Docker 行为一致，要么明确拒绝，要么记为
  "等价"并写明差异；不悄悄近似。
- **平台无关。** 解析不知道是哪个后端。后端的限制一律通过 `Capabilities` 在准入阶段判断。

### 5.2 字段分类

| 分类 | 含义 | 何时报 | origin |
|---|---|---|---|
| 支持 | 与 Docker 一致 | — | — |
| 等价 | 接受；无效果或有写明的近似 | 记 note | — |
| 按平台能力 | 语义成立，看平台有没有对应能力 | 准入 | `platform` |
| 未实现 | Flotilla 自己的活，还没做；是待办，不是设计拒绝 | 解析 | `flow` |
| 不支持 | 职责外（构建镜像），或破坏隔离（共享 pid/ipc 等），或跨运行共享状态（`external` 网络/卷） | 解析 | `task` |

"不支持"只有这三个理由。其余字段的终态都是"支持 / 等价 / 按平台能力"。

### 5.3 读取任务

- 读 `task.toml`、`environment/docker-compose.yaml`、`environment/.env`、服务声明的
  `env_file`；只读这几类，且都限制在任务目录内。
- 没有 Compose 文件时合成一个只有 `main` 的项目，镜像取 `[environment].docker_image`。有
  Compose 时 `main` 默认保持运行，任务的 Compose 合并在上面。
- 插值：`$VAR`、`${VAR}`、`${VAR:-d}`、`${VAR-d}`、`${VAR:+a}`、`${VAR+a}`、`$$`。值来自
  `.env`、`CONTEXT_DIR`、运行配置的 `params`。未定义且无默认值的变量替换为空字符串，每个 Compose
  文件用一条提示列出这些变量名。env 文件值里的 `$` 拒绝。
- 镜像 tag 经 registry 固定为 digest，并从镜像 config 读 entrypoint、cmd、workdir、
  healthcheck、user。

### 5.4 服务字段

下表是分类总表；每个字段的具体行为、接受的写法以及与 Docker 的已知差异见
[REFERENCE](REFERENCE_zh.md#compose-支持)。


| 字段 | 分类 | 说明 |
|---|---|---|
| `image`、`command`、`entrypoint`、`environment`、`env_file`、`working_dir`、`user`、`stop_signal`、`stop_grace_period`、`depends_on`、`healthcheck`、`volumes`、`secrets`、`configs`、`networks`、`links`、`volumes_from`、`extra_hosts`、`cpus`/`mem_limit`/`deploy.resources.limits` | 支持 | |
| `ports`、`expose`、`init`、`labels`、`logging`、`pull_policy`、`domainname` | 等价 | 同网络互通所有端口 |
| `platform` | 等价 | 只核对它与镜像 digest 的平台一致 |
| `tty`、`stdin_open` | 忽略 | 设为 `true` 时提示未连接终端 |
| `tmpfs`、`shm_size`、`read_only`、`cap_*`、`security_opt`、`group_add`、`ulimits`、`pids_limit`、`devices`、`privileged`、UDP 端口、`restart`、`hostname`、`dns`、`dns_search`、`dns_opt`、`memswap_limit`、静态 IP、顶层卷的 driver 选项、非默认 `ipam`、命名卷从镜像拷初始内容 | 按平台能力 | |
| `sysctls` 中命名空间内的键（`net.*`、`kernel.shm*`、`fs.mqueue.*`） | 按平台能力 | |
| `sysctls` 中其余的键 | 不支持 | 破坏隔离：影响宿主 |
| `scale`、`profiles`、`extends`、顶层 `include`、`!reset`/`!override`、只改 healthcheck 时间参数而沿用镜像的 test | 未实现 | 待办 |
| `build` | 不支持 | 职责外 |
| `pid`、`ipc`、`userns_mode`、`cgroup`、`network_mode: service:*/container:*/host` | 不支持 | 破坏隔离 |
| 顶层 `external` 网络与卷、`volumes_from: container:` | 不支持 | 跨运行共享 |

### 5.5 文件：上传还是共享存储

任务里的文件在客户端读；能上传就上传，只有需要"活的共享"时才用共享卷：

| 情形 | 走法 |
|---|---|
| 单文件源（含 secret、config） | 每个引用它的实例各上传一份 |
| bind 只有一个引用，或所有引用都只读 | 每个实例各上传一份 |
| 可写 bind 被多个服务引用 | 共享卷，从任务目录播种，挂进每个引用者 |
| 只读根文件系统的服务引用的卷 | 共享卷（根不可写，收不了上传） |
| 命名卷只有一个可写根引用 | 在实例里建空目录，不用共享卷 |
| 命名卷多个引用，或有只读根引用 | 共享卷，空 |

隐藏测试不进 agent 环境；判分阶段才带到判分环境。

### 5.6 网络

- Compose 网络原样交给 `connect`（3.3.4）：同一网络上的服务按服务名、别名、`hostname`、
  `container_name` 互相可达。
- 出网：在任一非 `internal` 网络上的服务按阶段策略出网；只在 `internal` 网络上的、或
  `network_mode: none` 的服务不出网。
- 阶段策略：agent 阶段用 `[agent].network_mode`（缺省 `[environment]`），判分阶段用
  `[verifier].network_mode`；取值 `public`、`no-network`、`allowlist`，分别对应 `set_egress` 的
  `any`、`none`、`allowlist`，再应用平台上限和运行追加的放行项（7.3）。阶段之间由 flow 切换。
- 后端表达不了 `allowlist` 时在准入阶段按平台缺口拒绝。

### 5.7 计划的形状

```text
计划
  task, task_dir
  units: 服务名 -> Unit
    image(digest), resources, mounts(含可写身份), tmpfs, security, devices, privileged, readonly_rootfs
    context(env, uid, gid, cwd), command, healthcheck, restart
    uploads, udp_ports, extra_hosts
  agent_service
  networks: 名字 -> (internal, members, 别名)
  depends_on: 服务 -> 依赖 -> (condition, required)
  volumes: 共享卷（key, 播种源, writers）
  external_units          有出网的服务
  external_mounts         harness 要求的只读输入挂载
```

`separate` 判分的任务是两份计划，先后打开，从不同时存在。

## 第 6 章 一次运行

### 6.1 一次运行做什么

`run(任务目录, 运行配置) -> Reward`。四个阶段，顺序固定：

| 阶段 | 步骤 |
|---|---|
| 准备 | 规划 → 打开运行组 → 上传 Skill → `setup.py` |
| 做题 | 启动所有 Actor → 等它们全部结束 |
| 判分 | 取证（`collect`）→ 判分（`verify`）；`separate` 时两步之间换组 |
| 收尾 | 写 `Reward`（落盘为 `verdict.json`）→ 释放 |

**运行组**是装任务服务的那组实例；`separate` 模式下判分在**判分组**里进行，它在运行组释放之后
才打开。

| 阶段 | 步 | 做什么 | 被谁约束 |
|---|---|---|---|
| 准备 | 1 规划 | 6.3 | — |
| | 2 打开运行组 | 运行时按 3.5 搭建，`request_id` 是本次运行的标识 | 整个打开用一份预算：任务的 `build_timeout_sec` |
| | 3 上传 Skill | 每个 Actor 的 Skill 以 root 解到它的 `skills_dir`，在 agent 启动前 | 每条命令自己的超时 |
| | 4 setup | 任务的 `tests/setup.py(ctx)` | `[verifier].setup_timeout_sec`，缺省 `[verifier].timeout_sec` |
| 做题 | 5 启动 Actor | 绑定 Actor（`user` 解析成 `uid:gid`、`${VAR}` 填进 env 与 MCP），需要时切换出网到 agent 阶段，各 harness 启动 | 每条命令自己的超时 |
| | 6 等 Actor 结束 | harness 并行跑；第一个抛错取消其余。到 Actor 的 `timeout_sec` 时 flow 取消它、确认停掉它在服务里起的进程，结束原因记 `timeout`，照常判分 | Actor 的 `timeout_sec`，由 flow 执行 |
| 判分 | 7 取证 | 切到判分阶段的出网；`tests/collect.py(ctx)`，或内置取证的钩子与 artifacts | `[verifier].collect_timeout_sec`，缺省 `[verifier].timeout_sec` |
| | 8 判分 | `separate` 时先释放运行组、按判分策略打开判分组；`tests/verify.py(ctx)`，或内置判分（`separate` 时先把 `artifacts/` 放回取证时的位置） | `[verifier].timeout_sec`；判分组的 `build_timeout_sec` |
| | 9 写结果并释放 | 写 `verdict.json`，再释放各组 | `runtime.close_timeout_s` |

### 6.2 三条保证

1. **先停后取。** 所有 Actor 确认停止后才取证；停止无法确认，本次不判分。
2. **没有分不是零分。** 无法判分的结果没有 `rewards`，只有状态与原因。
3. **两组不同时存在。** 运行组与判分组之间只有 `artifacts/` 传过去。
   内置取证将确认不存在的源记作 `failed`。查询文件状态、下载或写清单出错时，以可重试的 `Infra` 中止判分；
   只有 `shared` 下的 `test.sh` 原地判分，副本仅作归档，才允许收集失败。

### 6.3 规划

规划是同步的，不建任何实例。它检查引用的路径，不遍历整个任务目录。
规划错误作为异常抛给调用方，不产生 `Reward`：

- 任务本身的错误（读取、字段、插值、Compose 解析、计划）：`origin = task`。
- harness 绑定：每个 Actor 恰好一个 harness；Actor 要的 Skill、MCP 传输、MCP header 在 harness
  的能力内：`origin = harness`。
- 运行配置本身不合法：`origin = flow`。
- 平台能力不足（准入）：`origin = platform`。

规划读这些输入：

| 输入 | 形状 | 作用 |
|---|---|---|
| 任务目录 | `task.toml`、`instruction.md`、`environment/`、`tests/` | 任务本身 |
| `params` | 名字 → 字符串 | 填 Compose 文件与 `env` 表里的 `${VAR}`/`${VAR:-默认}`，以及每个 Actor 的 env 与 MCP |
| `config` | 与 `task.toml` 同形的表 | 覆写任务：写的字段替换同名字段，没写的沿用任务。表按键合并（`environment.services` 逐服务逐字段），具名表列表按名字合并，其余整体替换；`actors` 按 Actor 名合并，不增不减 Actor |
| `timeout_multiplier` | 正数 | 乘 `[agent].timeout_sec`、各 Actor 的、`[verifier].timeout_sec`/`setup_timeout_sec`/`collect_timeout_sec`、各取证钩子的超时与 `build_timeout_sec`；没有上限的仍没有 |
| `default_resources` | `cpus`、`memory_mb` | 任务与 Compose 都没给大小的服务的尺寸 |
| `default_network_mode` | `public`、`allowlist` 或 `no-network` | `[environment]` 没写网络模式的任务用的模式（不设即 Harbor 的 `public`） |
| `added_hosts` | 主机 | 运行自己要访问的主机（如反代），追加进每个不通公网的阶段；`no-network` 阶段变成只放行这些主机的白名单。没写模式的阶段沿用环境的 |
| `harnesses` | Actor 名 → harness | 每个 Actor 一个；它的 `mounts` 挂进 Actor 所在服务（以及 `separate` 判分组里同名的服务） |

规划拒绝（除 `[[steps]]` 这类任务错误外）：未知字段；`network_mode = "allowlist"` 而部署表达不了；多步任务；
既没有 `tests/verify.py`、也没有 `tests/test.sh`、也没有带测试的独立判分环境；从 `tests/Dockerfile` 构建判分
镜像；`tests/collect.py` 与 `artifacts` 或 `verifier.collect` 同时出现；Actor 没有 `main` 服务却依赖内置的
取证/判分（它们只认 `main`）；harness 缺 Actor 要的 Skill、MCP 传输或 header 能力。

规划的结果是 `TaskDefinition`：Harbor 的 `TaskConfig` 加上运行配置与时限倍率、每个 Actor 的 `ActorSpec`、
`environment_mode` 以及三个脚本路径（`None` 表示用内置）。

### 6.4 harness 契约

harness 是调用方的对象，负责一个 Actor 的 agent 进程。

```text
Harness
  capabilities     skills、mcp_transports、mcp_headers、trajectory
  mounts           要只读挂进它所在服务的输入存储目录（例如 agent runtime 层）
  run(actor, service, out) -> ActorReport
```

- flow 交给它：绑定好的 Actor（题面、env、解析成 `uid:gid` 的 user、workdir、MCP、`skills_dir`、
  轨迹），它所在服务的句柄（执行与文件，第 3 章），以及它自己的输出目录 `out`。
- 它返回 `ActorReport`：结束原因（`completed`、`max_turns`、`failed`）与耗时；`timeout` 和 `budget` 由 flow 记。
- 自己计量某种预算的 harness 可以暴露 `budget_exhausted`（一个 `asyncio.Event`），预算用完时置位；flow 按
  `timeout` 的路径把 Actor 记成 `budget`（6.4），运行照常判分。
- agent 进程没起来、停止确认不了、平台错误：抛出，不报成 `failed`。
- Oracle（2.7）是一个内置 harness。

### 6.5 预算

| 预算 | 约束什么 | 来源 |
|---|---|---|
| 打开一个组 | 3.5 的第 1–5 步 | 任务的 `build_timeout_sec` |
| Actor | 每个 Actor 的进程，由 flow 执行 | Actor 的 `timeout_sec` |
| setup | `setup.py` | `[verifier].setup_timeout_sec`，缺省 `[verifier].timeout_sec` |
| collect | `collect.py`，或内置取证的全部钩子与 artifacts | `[verifier].collect_timeout_sec`，缺省 `[verifier].timeout_sec` |
| verify | `verify.py`，或 `test.sh` | `[verifier].timeout_sec` |

三项都是 `task.toml` 字段，运行配置按同名字段覆写（2.5）。

### 6.6 结局与归因

| status | 含义 | 带什么 |
|---|---|---|
| `scored` | 判分完成，可以是 0 分 | `rewards`、`by_actor`、`evidence` |
| `infra` | 本次无法判分 | `phase`、`origin`、`reason`、`retryable` |
| `invalid` | 任务错误，只有在实例里才暴露（脚本导入失败、服务名不存在、Actor 的 user 解析不了、`verify.py` 返回值不对） | `phase`、`origin`、`reason` |

`origin` 是谁的代码出了问题：`task`（任务的定义、脚本、测试、服务）、`harness`、`platform`
（运行时与沙盒平台）、`flow`（flow 自己与它拒绝的运行配置）。

| 情形 | status | origin | retryable |
|---|---|---|---|
| 任务脚本或内置取证/判分超出预算 | `infra` | `task` | 是 |
| Actor 超出时限，或用完 harness 自己计量的预算 | 不是失败：结束原因记 `timeout` 或 `budget`，照常判分 | | |
| 一个组没能在时限内打开 | `infra` | `platform` | 是 |
| 执行或文件通道失败（grading SDK 看到） | `infra` | `platform` | 是 |
| 服务没起来（`SERVICE`）：healthcheck 失败、一次性服务非零退出、主进程启动后退出 | `infra` | `task` | 否 |
| 主进程按 Docker 会重启的方式退出，而后端不支持 restart | `infra` | `platform` | 是 |
| 平台明确拒绝请求为"不支持"（8.3） | `infra` | `platform` | 否 |
| 平台配额不够、限流（7.2） | `infra` | `platform` | 是 |
| 其他运行时错误 | `infra` | `platform` | 是 |
| 任务脚本主动抛 `Infra`，直接原因不是 `FlotillaError` 或 `OSError` | `infra` | `task` | 按脚本指定 |
| 其他未预期的异常 | `infra` | 当时在执行谁的代码 | 否 |

### 6.7 取消

取消 `run` 会释放所有还开着的组、等确认后再抛出取消。做题或判分中途被取消的运行不写 `Reward`；
运行开始时先删掉同一输出目录里旧的 `verdict.json`。

### 6.8 Actor 的结束

- **时限由 flow 执行。** 到 Actor 的 `timeout_sec`，flow 取消它的 harness，确认停掉 harness 在服务里
  起的进程（3.3.3），结束原因记 `timeout`，照常取证判分。与 Harbor 一致：agent 超时、非零退出、
  上下文超长都照常判分。harness 不实现时限。
- **harness 自己的预算用完，走同一条路。** harness 计量 flow 看不见的预算时可以暴露 `budget_exhausted`，
  预算用完时置位；flow 按 `timeout` 的路径处理，结束原因记 `budget`。
- **一个 harness 抛错，取消其他 Actor。** 抛错说明这次运行不可信，整次记 `infra`，
  `origin = harness`。
- 停止确认不了时本次不判分（6.2 第 1 条）。

## 第 7 章 运行时与配置分层

### 7.1 运行时管什么

运行时持有当前打开的环境（一个组的全部实例），负责：

- 打开：按 3.5 搭建；
- 维持：续租，用 `state` 监控每个主进程；
- 失去：任一实例 `gone` 或续租到临界仍失败，整个环境判为丢失，之后对它的操作都失败，
  flow 记 `infra`、`origin = platform`；
- 释放：3.6。

### 7.2 不排队、不调度

同时开多少个环境、什么时候开，是调用方的事（1.3、1.6）。运行时不设准入队列，也不替调用方
等名额：

- 平台配额不够（拒绝创建、限流）就是这次打开的结果，`infra`、`origin = platform`、可重试；
- 调用方自己控制并发。

平台 API 的节奏控制（建实例速率、并发、list 限流、执行并发）是后端的实现与配置（3.1 第 2 条）。
create 在其中排队时核心不设时限，请求超时从请求发出时算起。

### 7.3 两层配置

| 层 | 内容 | 谁写 |
|---|---|---|
| 部署配置（平台文件） | 选哪个后端及其设置、存储（第 4 章）、构造请求要用的数字（8.2） | 部署方 |
| 运行配置 | 与 `task.toml` 同形的字段，加运行级字段（2.5） | 调用方（训练里是 recipe） |

部署配置的字段与默认值见 [REFERENCE](REFERENCE_zh.md#部署文件)。部署配置不含任务语义。服务的缺省资源、给 agent 服务加的
环境变量由调用方在运行配置里写。任务没写网络模式时用 `default_network_mode`。OpenSandbox 可用 `egress_allowlist` 限制各阶段的出网范围，任务显式要求 `public`
也受此限。规划时先应用这个上限，再追加可信调用方的 `added_hosts`。

## 第 8 章 平台事实与校验

### 8.1 原则

Flotilla 不探测平台，也不按探测结果拒绝任务。每个平台都有自己的特殊情况，Flotilla 预先判定
"平台做不到"，多半是自己的代码没考虑到，结果把平台本来能做的事挡掉了。

### 8.2 三类平台信息

| 类别 | 例子 | 从哪来 | 怎么用 |
|---|---|---|---|
| 请求面能力 | 后端有没有互连、tmpfs、设备的请求字段 | 后端代码；站点开关写在部署配置 | 后端确定表达不了的写法，准入时拒绝 |
| 构造请求要用的数字 | label 长度上限、TTL 上限、list 可见性延迟、单组成员上限 | 部署配置 | 构造请求、定 GC 窗口 |
| 平台是否兑现 | `none` 是否真的断网、入站是否隔离、执行通道是否鉴权 | 平台自己负责 | Flotilla 不核实 |

### 8.3 拿不准就去试

- 后端能表达的写法一律发出去。平台拒绝了，就是这次的结果：拒绝明确是"不支持"的，
  `infra`、`origin = platform`、不可重试；其他失败按 3.3 的分类走。
- 不做"先测一遍平台再决定放行哪些任务"的环节；也没有"接受不安全"之类的豁免开关。

### 8.4 不提供平台验证工具

确认某个部署是否兑现了隔离、网络等承诺是部署方的事；Flotilla 与 voyager 都不提供这类工具。

## 第 9 章 对外接口与分层

### 9.1 对外接口

| 接口 | 给谁 | 内容 |
|---|---|---|
| `Flotilla(部署配置, on_event)` | 调用方 | 一个客户端是一次 launch，持有连接与运行时 |
| `client.run(任务目录, 运行配置) -> Reward` | 调用方 | 一次运行（第 6 章） |
| `client.plan(任务目录, 运行配置)` | 调用方、`flotilla validate` | `run` 的规划那一步本身（6.3），不建实例；`run` 用的就是它 |
| `client.close() -> CleanupReport` | 调用方 | 停进程、删实例、确认删除 |
| 运行时事件流 | 调用方 | `on_event` 收到的结构化事件，用于观测 |
| `Harness`、`ActorReport` | harness 作者 | 6.4；harness 拿到的服务句柄只有该服务的 `FileRoot` 与执行（第 3 章） |
| `flotilla.verifier`：`Context`、`Infra`、`Result` | 任务作者 | `setup.py`、`collect.py`、`verify.py` 用的 SDK |
| `Backend`、`Storage` | 后端作者 | 第 3、4 章的协议 |
| `flotilla.testing` | 下游测试 | 忠实实现协议的假后端与假存储 |
| `flotilla validate`、`flotilla gc` | 运维 | 静态检查数据集或实际运行任务；收集已结束 launch 的目录 |

`validate` 的两种模式用相同的 `--run-config` 配置表与 `--param KEY=VALUE` 参数做规划。默认扫描规划中的上传源，不建实例。
`--runtime` 则按规划中的 Actor 名绑定空 harness，调用 `client.run`，消耗平台资源。每个 Actor 都不做任何事，能判分就算
通过，不要求正奖励（预期为 0）。`--repeat` 指定每个任务的运行次数，`--concurrency` 限制同一客户端同时规划或运行的任务数，
`--startup` 覆盖环境的启动时限。每次运行有独立的临时输出目录和运行 ID，按运行 ID 把启动事件归到对应的报告。

不在表里的都是内部实现，可以随时改。不提供脱离 `run` 单独打开环境的公开接口。

### 9.2 客户端契约

- `Flotilla(部署配置, on_event=None)`：一个客户端就是一次 launch，持有配置快照、运行时与镜像配置缓存；不要在
  进程之间共享它，也不要按 episode 新建。
- `PlatformConfig.from_toml(path)` 加载平台文件；`bind_credentials(env_file)` 只绑定平台凭据；registry 凭据的
  环境变量名由 `config.registry.credential_envs` 给出，由调用方自己绑定。
- `RunConfig(run_id, output_dir, harnesses={}, params={}, default_resources=…, config={}, timeout_multiplier=None, default_network_mode=None, added_hosts=())`。
  规划可以不带 harness（跳过 harness 检查与挂载，`flotilla validate` 就是这样查数据集的）；`run` 要求每个 Actor
  恰好绑定一次。规划不读 `run_id` 与 `output_dir`。打开组前，`run` 要求 `output_dir` 不存在或为空目录，避免混入其他运行的证据。
- `Plan` 与 `Group`：`plan.groups` 按运行打开的顺序给出组；`Group.services` 报告每个服务的尺寸，
  `Group.build_timeout_sec` 是打开它的那份预算，`Group.warnings` 是方言记下的 note。规划不建实例、不碰平台，
  只读任务目录与镜像配置。
- `close()` 停进程、删实例、确认删除，可以重复调用；`async with` 退出时调用它，报告不干净则抛 `CleanupError`。
  `CleanupReport.clean` 要求没有剩余实例、没有结果未知的 create；不干净的记录带原因（`create_in_flight`、
  `create_outcome_unknown`、`delete_unconfirmed`、`in_progress`）。
- `on_event` 收到结构化诊断事件，在独立线程上回调（回调要线程安全）。事件是尽力而为的观测，不是生命周期确认；
  不含 argv、输出、环境值或凭据。
- 一次运行的各阶段也是 OpenTelemetry span，走 API 的全局 tracer：tracer provider 由宿主进程装，没装时 span 什么也不做。
  它们挂在调用 `run` 时的当前 span 下；有哪些 span、带什么属性见 [REFERENCE_zh.md](REFERENCE_zh.md#span)。

### 9.3 harness 拿到的句柄

harness 拿到的是它那个服务（`ActorService`），只有该服务的文件与执行：

| 操作 | 语义 |
|---|---|
| `exec(argv, timeout=None, cwd=None, env=None, uid=None, gid=None)` | 前台执行，返回 `ExecResult(exit_code, stdout, stderr, timed_out)`；没有隐式 shell |
| `start_process(argv, …, stdin=None, stdout=None, stderr=None)` | 后台启动；三个路径由进程自己的身份打开，像 shell 的 `<`、`>`、`2>`；缺 `stdin` 时进程在启动前结束 |
| `mkdir(path, mode=0o755, uid=None, gid=None)` | 等同 `mkdir -p`，新目录属于该身份；已存在的不改属主与权限 |
| `stat`、`read_file` | 路径状态；读一个文件 |
| `write_file(path, data, mode=0o644, uid=None, gid=None)` | 写一个文件，属主默认为服务身份 |
| `identity(user)` | 按 Docker 规则读实例的 `/etc/passwd`、`/etc/group` 解析成 `uid:gid` |
| `upload_file`、`download_file`、`upload_dir`、`download_dir` | 本机与实例之间传文件；放进去的树可以指定属主；取出的树按 Harbor 规则处理链接与特殊文件 |

身份与超时：`uid`/`gid` 缺省是服务自己的身份；`timeout` 缺省是部署配置的 `runtime.exec_default_timeout_s`。
命令不重放：`timed_out=True` 表示到点且确认停了；确认不了是 `ExecOutcomeUnknown`，环境作废。后端在接收前明确
拒绝（繁忙）是 `CommandBusy`，可以再发。取消、环境到期与释放期间的在途命令按上述三类处理，不变成结果。

### 9.4 集成方要守的约定

- 一个进程一个客户端，用到底；runtime 在第一次 `run` 时才启动，自带线程做续租与清理。
- 并发由调用方控制：没有队列、没有预留；配额不够就是这次运行的 `infra`、`origin = platform`、可重试。一个
  episode 占的实例数要按"每个服务一个 + trial 建的存储沙盒 + `separate` 时的第二组"算。
- 一次运行的结局是 `Reward`（落盘 `verdict.json`），只有 `Refused`（创建任何实例之前）和释放确认不了
  （`CleanupError`，在落盘之后）会抛异常。
- 清理不干净是基础设施问题，不能用分数抵消：单独检查 `CleanupReport.clean`。
- 进程崩溃后由 `flotilla gc` 收尾（3.6）；运行中途的路径选择（哪些任务、跑几次）属于调用方，重复即重复尝试。

### 9.5 稳定面

对调用方、harness 作者和下游扩展稳定的是：`flotilla` 的顶层导出、`flotilla.verifier` 的 `Context`/`Infra`/`Result`、
`flotilla.flow.oracle.OracleHarness`、`flotilla.testing` 的测试替身，以及本节的接口语义。其余模块布局可以随时改；
import 契约保证的是层图，不是模块路径。1.0 之前 minor 版本可以有破坏性变更，由 Git 历史承担。

### 9.6 分层

自下而上，每层只能导入它下面的层：

`pyproject.toml` 里有一条穷举的 `layers` 契约（CI 跑 `lint-imports`），把每个顶层模块放进某一层并强制顺序；
另有四条更窄的契约约束顺序表达不了的事。

| 层 | 内容 |
|---|---|
| `models`、`_io` | 各层共用的值对象与错误；本地文件 I/O 的线程管理 |
| `platform`、`backends`、`registry`、`share` | 第 3 章的协议与能力表、后端；构造后端的 `Backend` 协议；镜像 registry 客户端；"执行 + 文件"型后端共用的工具包与它携带的 BusyBox |
| `storage` | 第 4 章的 `Storage`、`FileRoot` 与 driver |
| `compose` | 读任务、解析 Compose、产出计划（第 5 章）；离线，不碰平台 |
| `core` | 搭建一组服务、维持、释放、GC（3.5、3.6、7.1） |
| `config` | 部署配置（`PlatformConfig`）：构造选中的后端与工作存储，给出 core 要的设置 |
| `runtime` | 一次 launch 的运行时（`runtime.client.Fleet`）：打开环境、服务句柄、监控、维护循环 |
| `verifier` | 任务脚本的 SDK；只依赖服务句柄 |
| `flow` | 一次运行、规划、harness 边界、`Reward` |
| `client` | 公开客户端 `Flotilla`：`plan`、`run`、`close` |
| `validate` | 数据集检查报告：检查规划中的上传源，或用空闲 Actor 运行任务并记录启动事件 |
| `cli`、`testing`、`storage_build` | 最外层：命令、下游测试替身、构建存储镜像；内部不导入它们 |

与"每层只依赖下面一层"的理想图相比有两处让步，都由代码结构决定：`config` 是独立一层，夹在 `core` 与
`runtime` 之间，因为部署配置构造后端与存储并给出 core 的设置；公开客户端在 `flow` 之上，因为它调用 flow，
而运行时保留它自己的内部客户端。

四条窄契约：只有 backend 与 storage driver 用工具包；只有 `config` 构造具体后端与读 registry；`compose` 离线；
没有模块导入 `cli`/`testing`。

## 第 10 章 测试与验证

测试按"能证明什么"分层，任何一层通过都不自动证明另一层：

| 层 | 在哪 | 证明 | 不证明 |
|---|---|---|---|
| 单元测试 | `tests/unit`，CI 的 `fast` | 规划、协议映射、错误分类、运行流程、清理逻辑按契约工作 | 任何真实平台的行为 |
| 假平台端到端 | `flotilla.testing` 的 `FakePlatform`、`FakeConfigs`、`deployment` fixture | 规划、客户端、运行时与一整次运行（开、传、判）串得起来；`tests/unit/test_documentation.py` 用它执行 README 与 REFERENCE 里标了可执行的示例 | 平台接受请求；隔离是否兑现 |
| 真平台契约 | `tests/contract`（opt-in，用真实部署） | 前台/后台执行、超时与取消确认、二进制传输、退避、回收 | 长期负载、并发下的配额行为 |
| Compose 差分 | `tests/contract/compose_differential.py`（opt-in） | 在给定语料上，Flotilla 的解析与官方 Compose 逐字段一致 | 语料没覆盖的写法 |
| Docker 后端集成 | `tests/docker`（opt-in，daemon 不可达即 skip） | 单/多服务任务的整次运行、出网切换、环境间隔离、TTL 续租、文件操作、存储沙盒 | OpenSandbox 的行为 |
| 真实部署验收 | 平台方自己的任务集 | 这个部署兑现了它承诺的隔离与能力 | 其它部署 |

- 每项新行为都配单元测试；改协议时同步改 `FakePlatform`，它必须忠实实现协议，否则下游测试的结论无效。
- `flotilla.testing` 是给下游用的公开测试替身，随 wheel 发布；运行时永远不导入它。
- 常规 gate：`ruff check`、`ruff format --check`、`mypy src tests`、`lint-imports`、`pytest`。改完必须全绿。
- 文档里的可执行示例由 `test_documentation.py` 真跑，链接也在同一个测试里校验；删改文档要同时改它。
- 离线测试不等于平台验收：平台是否兑现 `none`、入站隔离、执行通道鉴权，只能在该部署上用真实任务观察（第 8 章）。

## 第 11 章 新增一个后端

### 11.1 后端是什么

一个后端把 Flotilla 接到一个沙盒平台。它实现第 3 章的四组协议（`Lifecycle`、`Execution`、`Files`、`Network`，
由 `platform.base` 合成为 `Platform`），并提供一个 `Backend` 对象给 `config` 构造。代码放在
`flotilla/platform/<后端名>/`，在 `backends` 模块的 `BACKENDS` 表里登记；设置表在平台文件的
`[backends.<name>]` 下，由后端的 pydantic 模型校验，未知键报错，报错带字段路径且不回显值。

### 11.2 `Backend` 的钩子

| 钩子 | 作用 |
|---|---|
| `settings_model` | 该后端设置表的模型 |
| `check(settings, cfg)` | 加载时的跨字段检查，返回消息，一起抛出 |
| `capabilities(settings, cfg)` | 按这份配置收窄能力；配置选择协议但不能凭空授予能力 |
| `pacing(settings)` | 建/删/执行的速率与并发；运行时与 core 不再加限制 |
| `image_configs(settings, cfg)` | 每个镜像的 entrypoint/cmd/workdir/user 从哪读：registry 或本地 daemon |
| `build(settings, cfg, *, clock, credential, caps, pacing)` | 返回 `Platform`；调用方负责 `aclose()` |

### 11.3 协议要点（实现最常错的地方）

各协议文件的 docstring 是权威；这里是共同要求：

- **错误分类。** 每个平台失败都抛 `FlotillaError(message, category=…, retryable=…)`，不带 stage（core 自己加）。
  `TRANSIENT` 表示"平台可能已经做了"（5xx、断连、超时），create 只有这一类会触发按标签对账；`RATE_LIMITED`、
  `CAPACITY` 是"确定没做"；`IMAGE`、`INVALID`、`NOT_FOUND` 是确定拒绝。消息里不放响应体、凭据、环境值与命令输出。
- **create 不幂等、不重试。** `spec.labels` 必须能被 `list` 过滤出来；create 响应丢失就靠它找回。句柄只能存
  实例标识，其它东西要能由标识重建。
- **状态归一。** `PENDING`（还不能执行）、`RUNNING`、`TERMINAL`、`UNKNOWN`；原生状态写进 `reason`。
- **created 时文件通道可用**，`start` 才起主进程；`state` 如实反映主进程（丢了报 `gone`）；`stop` 按
  `stop_signal`，超 `stop_grace_s` 强杀，返回即确认停了。
- **执行语义。** 精确 argv、uid:gid、cwd、完整 env；超时是命令的结果（确认停止后 `timed_out=True`），确认不了
  报 `ExecOutcomeUnknown`；已发出的命令永不重放；`attempt` 要如实记 `sent` 与 `command_id`。
- **文件语义。** 实例的 `FileRoot` 以 `/` 为根，是 core、flow、判分 SDK 唯一的文件接口；写入的产物属主是调用方
  给的 `uid:gid`（docker cp 语义），不依赖镜像里的工具，主进程启动前可用。做不到的用 `file_owner_needs` 声明
  实例必须保留的能力，由准入拒绝丢掉这些能力的任务。
- **网络。** `connect` 之后：同网络成员互相可达（TCP 全部端口，UDP 按能力），按声明的名字解析，不同网络不可达，
  主进程启动前完成。`set_egress` 对单个实例、返回即生效，支持收窄与放开；后端做不到放开时在能力里声明。
- **就绪。** 后端保证"报告 Running 就能接命令"，必要时在内部等通道；core 不做探活。
- **不探测平台。** 能力只用来拒绝"确定表达不了"的写法；拿不准就发出去，让平台拒绝（第 8 章）。

### 11.4 工具包

"执行 + 文件"型平台（只能执行命令与传文件的沙盒）不必自己实现文件树：`flotilla.platform.toolkit` 提供

- 打包进 wheel 的静态 BusyBox（`share`），后端把它写进实例后在每条命令前用它；
- `env -i` 命令包装：清掉平台注入的环境，按名字恢复调用的 env；
- `SandboxRoot`/`InstanceRoot`：以命令实现 `stat`、`list`、`remove`、属主与权限、tar 收发，组成 `FileRoot`；
- `confirm_stopped`：只能发信号、看状态的后端用它确认停止。

后端自己的命令不要比实例多任何权限：它是实例里的文件，任务里的进程可以改它。OpenSandbox 用 execd 的身份路由
避免这一点，Docker 用"以命令自己的身份发信号 + 声明 `file_owner_needs`"。

### 11.5 加一个后端的步骤

1. 写设置模型与 `Backend`，登记进 `BACKENDS`；`check` 覆盖它与存储/网络的组合约束。
2. 实现四个协议，能力逐项声明（只声明 `create` 真能兑现的）；组合限制写在 `combination_errors`。
3. 单元测试用 `httpx.MockTransport` 之类的 mock 传输覆盖请求映射与错误分类（丢失 create、执行超时确认、
   无法确认的中断、被拒的删除）。
4. opt-in 真实测试：至少单服务与多服务任务各跑一整次，`CleanupReport.clean` 为真，独立列一遍平台确认没有带
   标签的残留。
5. 在 REFERENCE 里补一节（照 [Docker 后端](REFERENCE_zh.md#docker-后端)那一节的写法）：配置、机制、拒绝项、已知限制。
