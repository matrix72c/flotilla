# 参考

[English](REFERENCE.md) | [中文](REFERENCE_zh.md)

Flotilla 的查表材料：任务与 Compose 字段、部署文件、客户端与 harness API、命令行、各后端的机制，以及一个部署必须
提供什么。设计与取舍见 [DESIGN_zh.md](DESIGN_zh.md)；安装与最小用法见 [README_zh.md](README_zh.md)。

## 任务目录

```text
<task>/
  task.toml                       # [environment] 的镜像与资源，[verifier] 的环境与超时
  instruction.md                  # 要求 agent 做什么
  environment/
    docker-compose.yaml           # 各服务；单服务任务可以没有
    .env                          # 可选：插值用的值
    ...                           # bind 源，按相对本目录的路径引用
  tests/                          # 隐藏测试，只在判分时提供
  solution/                       # 可选：参考解，由 Oracle harness 运行
  trajectory.json                 # 可选：给 Actor 的初始对话
```

- `image:` 可以是 `repo@sha256:...` 或 `repo:tag`。tag 在任务被规划时解析并钉住到该 digest：之后每个服务都运行那个 tag
  在那一刻指向的镜像，计划和运行记录都带着这个 digest。可复现的是计划，不是任务。
- 声明了 `build:` 的任务，或只有 `Dockerfile`、没有 `[environment].docker_image` 的单服务任务，一律拒绝。先发布镜像，
  再按名引用。
- 每个镜像自己的 `USER` 必须是 root，除非后端声明了 `non_root_image_user`（OpenSandbox 要求 root：它的 execd 就是
  沙盒入口）。应用身份用 Compose `user` 声明，写成数字 `uid[:gid]`。
- 多步 Harbor 任务一律拒绝：一次运行就是一次 agent 运行加一次判分。
- 任务可以声明多个 Actor，并用自己的脚本替换 setup、collect 与 verify，而不声明 `schema_version`；
  [DESIGN_zh.md](DESIGN_zh.md#第-2-章-任务协议) 说明这需要什么。
- 任务的存储上限、加速器与目标 OS 作用于 `main`，且必须由后端支持；它们不配置训练硬件。

**数据集**是一组任务目录。它不是部署概念：运行指定任务目录（或数据集根），客户端就地读取任务文件，目录与沙盒之间
不做暂存。让规划这次运行的进程能读取该目录；正在被规划并上传的任务不能在运行读取它时发生变化。不要在数据集里放凭据、
checkout 路径或镜像归档。

### 任务文件如何到达沙盒

`environment/` 下的 bind 源——目录或单个文件——由客户端写进每个引用它们的沙盒，在该沙盒的服务启动之前完成。每个文件
是平台文件接口上的一次请求，以该沙盒的应用身份、按它在任务目录里的权限位写入；链接与特殊文件一律拒绝。

- 所有引用都只读、或恰好被一个服务引用的 bind 组，按沙盒逐个上传——各处字节相同，属主是该沙盒的应用身份。单文件源
  永远走这种形态。目标嵌套在可写卷挂载点之内时，写进那个活的挂载，就像 Docker 把 bind 挂载在卷上。
- 带写者、且被两个或更多服务引用的 bind 组保留活共享：它成为归该次运行（trial）所有的共享存储，从任务目录复制进去，
  再挂进每个引用它的沙盒。
- 只被一个服务引用的命名卷是该沙盒里的一个空目录；被多个服务引用的，是归该次运行所有的共享存储。

只有后两种形态会碰平台存储，位于 `launches/<launch>/<trial>/` 下。播种的内容在该次运行的任何沙盒创建之前写入，以卷的
唯一写者身份或 root 身份；空卷的目录由平台在第一个挂载它的沙盒创建时顺带创建。每个会写这个卷的身份，在它的服务启动后
都能写它。客户端关闭后，目录仍留在 launch 目录下；`flotilla gc` 会删除它。

## Compose 支持

Flotilla 在进程内读取任务的 Compose 项目，把每个服务映射到自己的沙盒。它**不**运行 Docker Compose 容器，也不承诺与
Docker 在 PID 1、信号投递、进程树或容器检查上完全等价：它支持 Compose 的一个子集，并维护这个子集与 Docker 行为的一致。
它没有 Compose 可执行文件，也不需要 Docker daemon，所以准备或检查任务的宿主两样都不需要。

支持的字段不产生 finding。等价字段被接受，但无效果或有写明的近似。有些请求取决于后端能力：它们保留在计划里，并在创建
任何沙盒之前检查。finding 用 `note` 表示接受的近似，`reject` 表示任务错误，`unimplemented` 表示 Flotilla 缺少支持。
两种阻断性 finding 都会终止规划；运行把缺失的支持归因到 `flow`，除非项目同时还有任务错误。运行 `flotilla validate`
可以看到一个任务的 finding。

### 任务布局

```text
task/
  task.toml
  environment/
    docker-compose.yaml    # 可选；只会读这个名字的 Compose 文件
    .env                   # 可选：插值用的值，含 CONTEXT_DIR 与调用方给的值
```

- 主（agent）服务永远叫 `main`。没有 `main` 服务的任务一律拒绝。
- 没有 Compose 文件时，任务只有一个 `main` 服务，运行 `[environment].docker_image`。
- 有 Compose 文件时，`main` 得到 `command: ["sh", "-c", "sleep infinity"]`，除非 Compose 文件覆盖它。任务的 Compose
  文件合并在上面，与 `docker compose -f base -f task` 相同。
- 服务名必须匹配 `[A-Za-z0-9][A-Za-z0-9_.-]*`。

### `task.toml`

| 键 | 作用 |
|---|---|
| `[task].name` | 任务名（缺省为目录名） |
| `[environment].docker_image` | `main` 的镜像；必填，因为 `build` 被拒绝 |
| `[environment].workdir` | `main` 的 `working_dir` |
| `[environment].cpus` | `main` 的 CPU |
| `[environment].memory` / `memory_mb` | `main` 的内存（只设一个） |
| `[environment].network_mode` | `"public"`、`"allowlist"` 或 `"no-network"`；`no-network` 要求禁止出网，同时保留 Compose 网络。调用方仍可通过 `RunConfig.added_hosts` 追加放行目标 |
| `[environment].allowed_hosts` | 配合 `network_mode = "allowlist"`：服务可访问的主机、通配符（`*.example.com`）与 CIDR |
| `[environment].allow_internet` | `false` 选择 `no-network`，`true` 选择 `public`。显式的 `network_mode` 优先；否则在存在 `allowed_hosts` 时忽略 |

`[environment]` 是一个组打开时采用的策略。需要另一种策略的阶段在 `[agent].network_mode` 或 `[verifier].network_mode`
里声明（allowlist 还要 `allowed_hosts`），运行在阶段开始时把该阶段的策略给非 internal 网络上的服务。任务让其不接外部
网络的服务保持不接。

### 读取项目

`flotilla.compose.parse.load_project` 负责 YAML 加载、插值、`env_file` 展开、多个文件的有序合并，以及 Harbor 合成的
`main` 服务。调用方提供环境目录、有序的 Compose 文件与显式的插值值；loader 缺省读取该目录的 `docker-compose.yaml`。
进程环境从不读取，所以同一个任务在任何宿主上都解析成同一个项目。`CONTEXT_DIR` 是环境目录；其他 Harbor 变量由调用方
显式提供。

只打开三类文件：参数里点名的 Compose 文件、任务本地的 `.env`，以及服务声明的字面 `env_file` 路径。每种都限制在环境
目录内，并解析符号链接。`env_file` 里的动态 `$` 路径一律拒绝。`include` 与 `extends` 指向更多文件，按名字拒绝，而不是
展开。

Harbor 显式的 `docker_image` 取代解析出的主镜像，显式的工作目录优先。bind 源被重写为规范化的任务相对路径，因为归该次
尝试所有的存储以 bind 源为键，`conf`、`./conf` 与 `./x/../conf` 必须指同一个东西。环境目录之外的路径一律拒绝。YAML
锚点与 `<<` 合并键在加载时解析；Compose 的 `!reset` 与 `!override` 标签会让加载以一条 `unimplemented` finding 停下。

### 顶层键

| 键 | 状态 |
|---|---|
| `services` | 支持；必须是非空映射 |
| `name`、`version` | 等价（忽略） |
| `networks` | 支持，带限制，见下文 |
| `volumes` | 仅无选项的命名卷（`data: {}` 或 `data:`） |
| `secrets`、`configs` | 仅文件形式（`name: {file: path}`），见 [Secret 与 config](#secret-与-config) |
| `x-*` | 等价（只记录）。锚点先解析，所以幸存下来的 `x-` 键是残留元数据；Compose 自己会剥掉服务级、网络级与卷级的扩展字段 |
| `include`、其他 | 拒绝 |

顶层网络支持 `internal: true`。`driver` 必须是 `bridge`。空或 `{driver: default}` 之外的 `ipam` 按平台能力（能力
`ipam`；OpenSandbox 自己分配地址并拒绝它），且只接受 bridge 名称、MTU 与 `gateway_mode_ipv4/ipv6` driver 选项。
`external` 网络与卷拒绝，因为各次运行从不共享资源。未使用的网络被丢弃；`default` 网络隐式创建。

### 为什么字段会被拒绝

Flotilla 不支持的字段属于四类之一。含义是后端能兑现的字段永远不在这里：它属于按平台能力一类，保留在计划里，并在创建任何沙盒
之前检查。

| 类别 | 含义 | 什么会改变它 |
|---|---|---|
| `unimplemented` | Flotilla 自己的活，还没做 | 在这里实现它 |
| `out-of-scope` | 与编排不同的另一种活；flotilla 把已发布的镜像变成沙盒 | 在别处、准备之前做那件事 |
| `isolation` | 兑现它会破坏每个沙盒与其他沙盒及宿主之间的隔离 | 无 |
| `cross-run` | 它跨运行共享状态，而每次运行都只属于自己 | 无 |

### 服务键

| 键 | 状态 |
|---|---|
| `image` | 支持 |
| `build` | 拒绝（out-of-scope）：构建镜像与编排镜像是两件不同的事 |
| `command`、`entrypoint` | 支持（字符串形式按 shell 词表切分，但不经过 shell）。Docker 语义：`entrypoint` 丢弃镜像的 `CMD` |
| `environment` | 支持，包括 Docker 接受、但不是 shell 标识符的名字（`discovery.type`）。没有值的键（从宿主继承）拒绝：不存在宿主环境 |
| `env_file` | `environment/` 内的一个路径或路径列表，短或长（`path`、`required`）形式。路径必须是字面的并留在任务内。`environment` 条目优先 |
| `working_dir` | 支持为绝对字面路径。相对路径、开头的 `~` 与 `$` 拒绝：exec 通道会为它自己的 daemon 展开或解析它们，而不是为沙盒 |
| `user` | 支持为数字 `uid[:gid]`。具名用户或组拒绝，而不是在镜像内查找：查找意味着从中创建容器，这会让规划需要 Docker daemon。镜像 `USER` 非 root 时，需要部署的 `non_root_image_user` 能力，与 Compose `user` 无关 |
| `depends_on` | 列表或映射。条件 `service_started`、`service_healthy`、`service_completed_successfully` 与 `required` 支持；依赖的 `restart` 等价 |
| `healthcheck` | `test`、`interval`、`timeout`、`retries`、`start_period`、`start_interval`、`disable`。声明的 healthcheck 必须给出 `test`：只覆盖时间参数而沿用镜像的 test 未实现。没有声明 healthcheck 的服务继承镜像的 `HEALTHCHECK`；`["NONE"]` 或 `disable: true` 关掉它 |
| `volumes` | 见 [卷与 bind 挂载](#卷与-bind-挂载) |
| `secrets`、`configs` | 见 [Secret 与 config](#secret-与-config) |
| `tmpfs`、`type: tmpfs` | 原生内存挂载；需要已验证的 `native_tmpfs`。短语法支持 size/mode/uid/gid，`rw` 等同默认值；长语法支持 size/mode。不做目录模拟 |
| `shm_size` | `/dev/shm` 容量；需要 `sandbox-system-v1` 文件系统方言（在上游 OpenSandbox 上拒绝）。与 tmpfs 计入同一份内存预算。不写时用平台默认。见 [OpenSandbox](#opensandbox-后端) |
| `networks` | 带 `aliases` 的列表或映射。`gw_priority`/`priority` 等价。静态 `ipv4_address`/`ipv6_address` 按平台能力（能力 `static_ip`；OpenSandbox 拒绝它们） |
| `network_mode` | 只有 `none`。`host`、`bridge`、`service:*` 与 `container:*` 拒绝 |
| `ports`、`expose` | 等价：什么都不发布，共享网络上的服务能访问每个端口。端口范围与 TCP/UDP 之外的协议拒绝；UDP 需要部署的 `link_udp` 能力 |
| `restart` | 在声明了 `restart` 的后端上支持。其他地方（OpenSandbox）接受 `always`、`unless-stopped`、`on-failure` 与 `on-failure:N`，但不重启服务；服务以 Docker 本会重启的方式退出时，本次运行作废 |
| `read_only` | 服务根文件系统保护；`true` 需要 `sandbox-system-v1` 文件系统协议。与卷的只读标志无关 |
| `privileged` | 按平台能力（能力 `privileged`）。OpenSandbox 在它的特权运行时上运行该服务，那不是宿主上的 Docker privileged 模式。那个运行时不能组合什么见 [OpenSandbox](#opensandbox-后端) |
| `hostname`、`container_name` | 两者都是对端用来解析的名字。`hostname` 还设置服务主机名，且需要 `hostname` 能力 |
| `extra_hosts` | 只有字面 IPv4/IPv6 地址，映射或 `name:address` 列表形式。它们按声明解析，与服务名并列（OpenSandbox 上在同一段 `/etc/hosts` 里）；不受网络成员关系过滤。`host-gateway` 在值层面拒绝：沙盒没有可到达的宿主 |
| `links` | `service` 或 `service:alias`。别名发布在两个服务都在的那个网络上；都不在时两者加入 `default`。与 Docker 不同，别名对该网络的每个成员可见，而不只是声明 link 的服务 |
| `volumes_from` | `service` 或 `service:ro`。供体的已声明挂载加到这个服务上，`:ro` 折进每个挂载的只读标志。它不跟随供体自己的 `volumes_from`；这个服务已经挂载的目标是冲突，拒绝而不是悄悄替换。`container:` 拒绝 |
| `cpus`、`mem_limit`、`deploy.resources.limits.{cpus,memory}` | 支持；两种形式都给时必须一致。内存单位是二进制（`g` = GiB） |
| `stop_signal`、`stop_grace_period` | 支持：停一个服务（separate 模式取证）时发信号并等完宽限期。没有 `stop_signal` 的后端在宽限期内按自己的方式停它（OpenSandbox：execd 的中断） |
| `init`、`labels`、`logging`、`pull_policy` | 等价（只记录） |
| `cap_drop`、`cap_add` | 能力名，可带或不带 `CAP_`；`ALL` 只用于 `cap_drop`。每项按平台能力（安全能力 `cap_drop`、`cap_add`）：应用不了的部署拒绝该任务，因为忽略一个 drop 会让本该失败的利用成功并判为已解。删掉后端文件操作所需能力的 drop（OpenSandbox：`SETUID`/`SETGID`；Docker：`CHOWN`/`DAC_OVERRIDE`/`FOWNER`）会让准入拒绝以非 root 用户上传文件的任务 |
| `security_opt` | `no-new-privileges`（`:` 或 `=`，可选 `true`/`false`）与 `seccomp=unconfined`（警告：沙盒内系统调用过滤关闭）。其他（`apparmor=`、`label=`、seccomp profile 文件）拒绝。按平台能力（安全能力 `no_new_privileges`、`seccomp`） |
| `group_add` | 数字 gid，最多 32 个，1 到 2147483647。组名在镜像内解析，拒绝 |
| `ulimits` | `nofile`（1..1048576）与 `nproc`（1..65536），一个值或 `soft` 等于 `hard`；平台对两者应用同一个值。其他限制拒绝 |
| `pids_limit` | 1..65536；`0` 与 `-1`（无限）等同于不声明 |
| `sysctls` | 命名空间内的键（`net.*`、`fs.mqueue.*`、`kernel.shm*`、`kernel.msg*`、`kernel.sem`）按平台能力（能力 `sysctls`；OpenSandbox 拒绝它们）。其他任何键设置宿主内核，在路径处拒绝 |
| `dns`、`dns_search`、`dns_opt` | 按平台能力（能力 `dns`；OpenSandbox 拒绝它们：解析器是平台的）。`dns` 取 IP 地址 |
| `platform`、`domainname` | 等价：digest 固定镜像平台；域名只记录 |
| `memswap_limit` | 按平台能力的内存加交换上限，字节，`-1` 表示无限或 `0` 表示未设 |
| `pid`、`ipc`、`userns_mode`、`runtime`、`cgroup` | 拒绝（隔离） |
| `tty`、`stdin_open` | 忽略。设为 `true` 时会提示沙盒未连接终端 |
| `devices` | `/dev/fuse`、`/dev/kvm` 与 `/dev/net/tun`，同一路径、`rwm`（默认），各自按平台能力（能力 `devices`）。其他宿主设备拒绝。OpenSandbox 上设备让服务跑在特权运行时 |
| `extends`、`profiles`、`scale` | 拒绝（未实现）：每个都会展开成模型已有的东西 |
| 其他任何键，包括资源上限之外的 `deploy` 键与 `x-*` | 拒绝 |

一个服务可以既有要求健康的依赖者，也有要求成功完成的依赖者。两个条件独立跟踪；只要求成功完成的依赖者不要求该服务通过
healthcheck。探测命令未超时且退出码为 126 或 127 时，即使在 `start_period` 内也立即判失败。这种失败和重试耗尽时，
错误信息包含最后一次探测输出（stdout 接 stderr）的末尾 4096 字节和主进程日志尾部。若因执行通道不可用跳过探测，也会
列出跳过的轮数。

### 卷与 bind 挂载

短语法 `source:target[:ro|rw]` 在源以 `.`、`/` 或 `~` 开头时是 bind 挂载，否则是命名卷。长语法支持 `type`（`volume`、
`bind`、`tmpfs`）、`source`、`target`、`read_only`、`volume.nocopy`（等价）与 `bind.create_host_path`。匿名卷未实现，
target 必须是绝对路径（且不是 `/` 或 `/.flotilla` 之下），bind 源必须是 `environment/` 内的相对路径。

- 只读 bind 组由客户端直接从任务目录上传到每个引用它的沙盒：各处字节相同，没有需要保留的活共享。
- 只有一个可写引用时，那个单元的副本归它自己，仍按同样方式上传，所以运行无法写进任务自己的文件。
- 被多个服务引用的可写组成为归该次运行所有的共享存储，从任务目录播种，挂进每个引用它的沙盒。
- 只读根服务引用的每个卷都成为归该次运行所有的共享存储，因为只读根收不了上传。
- 单文件源无论有多少引用，都按沙盒逐个上传。只读根服务上的文件 bind 拒绝：它既收不了上传，也挂不了共享存储。
- 上传目标可以嵌套在同一服务的可写卷或 tmpfs 挂载内，就像 Docker 把 bind 挂在卷上：上传阶段运行时挂载已就位，文件落进
  活的挂载。嵌套在只读挂载下、以及挂载在上传目标之下，都拒绝。
- bind 树内的符号链接与非普通条目拒绝；缺失的 bind 源拒绝，而不是凭空创建。跨独立 bind 根的硬链接拒绝。这不是完整的
  POSIX 快照契约。
- `/tmp` 必须保持可写（框架的文件传输与 exec 守护进程会写那里），所以在其上的只读挂载拒绝。
- 顶层命名卷可以给 `driver` 与 `driver_opts`；默认 `local` driver 且无选项之外的任何写法都按平台能力（能力
  `volume_driver`）。其他顶层卷字段拒绝。
- 命名卷永远从空开始。Docker 会把挂载目标下镜像里的内容复制进新卷；Flotilla 不这么做。因此 `volume.nocopy: true`
  记为等价。需要卷里有内容的任务应从任务目录 bind 挂载。

只读根的沙盒在 `/.flotilla` 得到 Flotilla 自己的 tmpfs，用于 BusyBox 与传输临时文件，计入它的内存；`/.flotilla` 在
每个服务上都保留。

### Secret 与 config

顶层条目必须是文件形式：`name: {file: <path inside the task directory>}`。Swarm 风格的绝对 `target` 被接受。其他一切（`external`、
`environment`、`content`、driver 支撑的 config）拒绝，服务条目必须引用已声明的名字。

每个服务级条目是一个任务文件的只读 bind：`source` 指名顶层条目，`target` 是挂载后的文件名，缺省为 `source`；secret 的
路径是 `/run/secrets/<target>`，config 的是 `/<target>`。由于单文件源永远是按沙盒上传，每个引用条目的服务都得到自己的
副本，没有活共享。

与 Docker 的差异（Docker 缺省把 secret 挂成 root 所有、模式 0444 的文件）：文件落到运行该服务的身份名下，并保留它在
任务目录里源文件的模式。服务条目上的 `uid`、`gid` 与 `mode` 拒绝而不是忽略；改为在源文件上设置模式。

secret 走的上传路径遵循上面的 bind 规则：目标目录必须能被服务身份创建（非 root 服务通常建不了 `/run/secrets`；改为
指向可写位置），只读根服务上的文件拒绝，与同一服务另一挂载重复的目标是冲突。

### 网络

共享一个 Compose 网络的服务可通过服务名、别名、`hostname` 与 `container_name` 互相访问。至少在一个非 `internal` 网络
上的服务得到该阶段的出网策略；只在 internal 网络上、或 `network_mode: none` 的服务永远没有出站访问。多服务任务不能
超过 `[platform].link_max_members`。

离线策略编译为 `defaultAction = "deny"`，且不为平台的解析器加规则，所以在其下 DNS 是否仍可达是平台自己的行为，Flotilla
不测量。这适用于任务级 `no-network`、internal 网络与 Compose `none`。

Compose `network_mode: none` 还会把服务排除在对端链接之外，所以没有东西链接到它，它自己的策略也不放行任何对端。它隔离
服务流量，同时保留平台管理访问；它不移除沙盒的网络接口。

### 变量插值

插值支持 `$VAR`、`${VAR}`、`${VAR:-default}`、`${VAR-default}`、`${VAR:+alt}`、`${VAR+alt}`，以及 `$$` 表示字面美元符号，
默认值内允许引用。宿主环境从不读取：值来自 `environment/.env`、`CONTEXT_DIR`（绝对的环境目录），以及调用方为本次运行
提供的值（`RunConfig.params`）。插值只发生一次，在任务规划时；打开时没有延迟替换。

未定义且无默认值的变量替换为空字符串，每个 Compose 文件用一条提示列出这些变量名。要把字面 `$` 传给沙盒里的 shell，
写成 `$$`。

env 文件值或变量名里的 `$` 无论是否加引号都拒绝。Flotilla 不在 env 文件中继续插值。
`tests/contract/compose_differential.py` 对照 Compose 检查解析结果。

## 部署文件

部署是一个 TOML 文件，用 `PlatformConfig.from_toml(path)` 加载。调用进程之外的命令（`flotilla validate`、`flotilla gc`）
接受 `--config <path>` 并加载同一个文件。字段路径按 TOML 表书写（`[opensandbox.network]` 是 `[opensandbox]` 的
`network` 表）。时长以秒为单位。校验错误显示字段路径，不显示输入值。

该文件描述一个平台。任务或调用方决定的东西——服务的尺寸、各阶段的出网要求、同时运行多少个环境——不在这里。

### `backend` 与 `[backends.<name>]`

| 键 | 默认值 | 含义 |
|---|---|---|
| `backend` | `"opensandbox"` | 沙盒后端。`opensandbox` 读 `[opensandbox]`；`docker` 读 `[backends.docker]`；其他名字必须在 `flotilla.config.backends` 的 `BACKENDS` 里注册 |
| `[backends.<name>]` | | 选中后端自己的设置。对于有这些概念的后端，`endpoint`/`credential_env` 的含义与 OpenSandbox 相同 |

后端表只能存在一个。

### `[opensandbox]`

| 键 | 默认值 | 含义 |
|---|---|---|
| `endpoint` | 必填 | 服务器根（`http(s)://...`）；后端在后面追加 `/v1` |
| `credential_env` | 必填 | 持有 API 凭据的环境变量名。凭据本身永远不写进文件 |
| `filesystem_protocol` | `"upstream"` | `"upstream"` 不发送生命周期文件系统扩展，并拒绝需要只读根、tmpfs 或 `shm_size` 的任务；`"sandbox-system-v1"` 启用内部方言与这些能力 |
| `extensions` | `{}` | 每次 create 都发送的额外 `extensions` |
| `privileged_extensions` | `{}` | 只为特权服务（包括带 `/dev/fuse`、`/dev/kvm`、`/dev/net/tun` 的服务）发送的额外 `extensions`。设备键 `fuse`、`kvm`、`tun` 按实例逐个写入，不能在这里设置 |
| `create_fields` | `{}` | 额外的顶层 create 请求字段。Flotilla 管理的字段（`image`、`entrypoint`、`metadata`、`timeout`、`resourceLimits`、`resourceRequests`、`volumes`、`networkPolicy`、`extensions`、`env`、`readOnlyRootFilesystem`、`tmpfsMounts`）拒绝 |
| `group_extension` | 未设 | 把一个环境的所有沙盒放进一个调度组的扩展键；只有当部署实现了它才设置 |
| `max_connections` | `100` | 每个连接池的 HTTP 连接数。三个池：控制面、内部命令、用户命令。超过的请求在 Flotilla 里等待；命令的超时从它被发送时开始 |
| `volume_ownership` | `[]` | 在可写卷条目上由 create 声明 `uid`/`gid`/`mode "0755"` 的实例类别：`"ordinary"` 和/或 `"privileged"`。未列入的类别不发送这些字段，由该次运行自己分配属主 |

`[opensandbox.create]`：

| 键 | 默认值 | 含义 |
|---|---|---|
| `rate` | `5.0` | 每秒 create 请求数，进程级 |
| `concurrency` | `64` | 并发 create 请求数 |
| `request_timeout_s` | `60` | 单个 create 请求，从发出时算起，等 `rate` 的时间不计。响应丢失时按标签对账并收养该实例 |

`[opensandbox.reap]`：

| 键 | 默认值 | 含义 |
|---|---|---|
| `concurrency` | `16` | 并发删除数 |

`[opensandbox.exec]`：

| 键 | 默认值 | 含义 |
|---|---|---|
| `rate` | `500.0` | 每秒命令请求数 |
| `concurrency` | `64` | 并发命令数。命令在自己的超时内等一个槽位，等不到就未发送地失败（`CAPACITY`，可重试） |

`[opensandbox.network]`：

| 键 | 默认值 | 含义 |
|---|---|---|
| `link` | `"cidr"` | 服务之间如何互相访问：`"cidr"`（对端策略用沙盒 IP 段）或 `"sandbox"`（策略用 `sandbox:<id>` 目标） |
| `ingress` | `"deployment"` | 使用平台自己的入站隔离，或选择按沙盒身份的入站规则（`"sandbox"`，需要 `link = "sandbox"`） |
| `sandbox_cidrs` | `[]` | 沙盒地址段；`link = "cidr"` 时使用 |
| `platform_cidrs` | `[]` | 从 `any` 出网策略中排除的平台基础设施段。`link = "cidr"` 下的 `any` 需要这些 |
| `egress_allowlist` | 未设 | 任务出网范围的上限。与 `allowed_hosts` 一样是字符串数组：域名、通配符（`*.example.com`）、IP 地址或 CIDR |
| `max_rules` | `4096` | 一个网络策略里的最大规则数 |

规划时先按任务声明和 `RunConfig.default_network_mode` 确定各阶段的出网要求，再应用 `egress_allowlist`。
`public`（含 `allow_internet = true`）只放行平台名单，`allowlist` 取 `allowed_hosts` 与平台名单的交集，`no-network` 仍禁止出网。
设为 `[]` 不放行任何任务自选的目标；未设则保留原要求。最后追加可信调用方的 `RunConfig.added_hosts`，因此即使设为 `[]`
或阶段为 `no-network`，列在 `added_hosts` 里的模型代理仍可访问。

### `[storage]`（必填）

| 键 | 默认值 | 含义 |
|---|---|---|
| `volumes` | `"host"` | `"host"`：每个 worker 上由同一份共享存储支撑的宿主路径。`"pvc"`：每个 worker 都能以读写挂载的既有卷 |
| `host_path` | `""` | `volumes = "host"` 的共享根：宿主绝对路径或平台定义的标识符，原样传给平台 |
| `claim_name` | `""` | `volumes = "pvc"` 的卷声明 |
| `root_subpath` | `""` | 用作共享根的宿主路径或声明的子目录；每个挂载都留在它之内 |

`[storage]` 是可写的工作根：`launches/<launch>/<trial>/` 目录放在那里，`flotilla gc` 收集已结束的 launch。

### `[storage.sandbox]`

存储 driver 为一次文件操作（播种一次运行的卷、`gc` 的列举或删除）临时创建的实例。操作一结束就删除。

| 键 | 默认值 | 含义 |
|---|---|---|
| `image` | 文件操作时必填 | 按远端 digest 引用的存储镜像（`repo@sha256:...`），用 `flotilla.storage_build.build_storage_image` 构建。不写时工作存储仍然能挂载；播种卷失败，`gc` 只收沙盒 |
| `ttl_s` | `600` | 每个存储沙盒请求的 TTL（删除失败者的上限）。声明时不能超过 `platform.max_ttl_s` |

### `[inputs.<name>]`（可选）

键与 `[storage]` 相同。每个声明一个具名只读根，用于外部载荷（例如由属主只读共享的 Agent 运行时）。名字匹配
`[a-z][a-z0-9_-]{0,62}`；`work` 保留。harness 在它挂载的每个 `SharedVolume` 上用 `root=` 指定根。任务实例以只读方式
挂载输入根里的文件。那里不写入、不清理、不回收。

### `[platform]`

请求无法发现的事实：值写错了不会拒绝任何东西，而是在之后行为异常。

| 键 | 默认值 | 含义 |
|---|---|---|
| `list_visibility_s` | `30` | 创建的实例出现在列举中之前的最坏延迟。GC 会等完这段时间；必须小于 `reaper.gc_window` |
| `max_ttl_s` | 未设 | 平台授予的最大 TTL（如果平台有上限）。一次运行的 TTL 会被夹到它；`storage.sandbox.ttl_s` 不能超过它 |
| `max_label_value_len` | `63` | 存储的 label 值最长长度；更长的值被截断 |
| `link_max_members` | `9` | 平台连接的最大组；服务更多的任务在任何 create 之前拒绝 |

### `[reaper]`

| 键 | 默认值 | 含义 |
|---|---|---|
| `gc_window` | `180` | GC 两次观测之间的时间；两次观测都没列出该 launch 的单元或存储沙盒才收集。必须大于 `platform.list_visibility_s` |
| `trial_ttl` | `1800` | 每个服务沙盒的平台 TTL，环境存活期间不断续租 |
| `renew_before_s` | `600` | 剩余 TTL 为这么多时续租（上限为 `trial_ttl / 2`） |
| `renew_margin_s` | `120` | 续租的安全余量（上限为 `renew_before_s` 的一半） |

### `[runtime]`

| 键 | 默认值 | 含义 |
|---|---|---|
| `run_timeout_s` | `21600` | 环境从就绪起存活多久 |
| `exec_default_timeout_s` | `300` | 未给命令超时时的缺省值 |
| `cancel_confirm_timeout_s` | `15` | 确认超时或取消的命令已停止的预算 |
| `check_timeout_s` | `60` | 健康与属主检查的超时。没有回答的检查让健康状态未确认（`TRANSIENT`，可重试） |
| `close_timeout_s` | `60` | 释放一个环境以及 `client.close()` 的超时 |
| `exec_output_limit_bytes` | `8388608` | 每条命令捕获的 stdout + stderr 上限 |

`[process].poll_interval`（默认 `2`）设置后台进程状态的轮询频率。

### `[transfer]`（可选）

| 键 | 默认值 | 含义 |
|---|---|---|
| `scratch_dir` | `"/tmp"` | 沙盒内用于目录传输（`upload_dir`、`download_dir`）的临时目录，这些传输会打包 tar 归档。只读根的沙盒改用它的 `/.flotilla` tmpfs |

## 客户端与 harness API

公开名字从 `flotilla` 导入。一个客户端就是一次 launch：它在一个部署上规划和运行任务，持有它创建的一切直到 `close`。
环境只在一次运行内部打开。

### 客户端

| 操作 | 行为 |
|---|---|
| `PlatformConfig.from_toml(path)` | 加载部署文件。`config.bind_credentials(env_file)` 从字面 `KEY=value` 文件绑定平台凭据；`config.registry.credential_envs` 给出读取 registry 凭据的变量名 |
| `Flotilla(config, on_event=None)` | 一次 launch：配置快照、运行时与镜像配置缓存。不要跨进程共享 |
| `client.plan(task_dir, run_config) -> Plan` | 运行的规划步骤；不创建任何东西；抛 `Refused` |
| `await client.run(task_dir, run_config) -> Verdict` | 一次运行：规划、打开、Setup、跑 Actor、取证、判分、写 `verdict.json`、释放 |
| `await client.close() -> CleanupReport` | 停掉 launch 的进程，删除它的实例并确认每次删除；可以重复调用 |
| `async with Flotilla(config) as client:` | 退出时关闭，报告不干净时抛 `CleanupError` |

规划读取任务目录与每个镜像的配置（registry，按 digest），不读其他远端的东西。只做过规划的客户端从未到达平台。运行时
在第一次运行开始时启动，在自己的 event-loop 线程上做续租、监控与清理。同时有多少次运行在途由调用方决定；没有队列。

`RunConfig(run_id, output_dir, harnesses={}, params={}, default_resources=..., config={}, timeout_multiplier=None, default_network_mode=None, added_hosts=())`
是一次运行决定的东西。`config` 是 `task.toml` 的形状，替换任务里的同名字段；`harnesses` 为每个 Actor 绑定一次。只做
规划时 `harnesses` 可以为空（跳过 harness 检查与挂载，如 `flotilla validate` 的静态模式）；运行时要求每个 Actor
恰好绑定一次。规划既不读 `run_id` 也不读 `output_dir`。运行时 `output_dir` 必须不存在或为空目录，否则
`run` 在创建沙盒前抛出 `Refused`（origin 为 `flow`），保留已有文件。

`Plan` 持有运行配置写成的任务（`definition`）、Actor 所在的组（`run`），以及 `separate` 模式下判分打开的组
（`verifier`）；`plan.groups` 按打开顺序列出它们。每个 `Group` 报告它的 `services`（名字到打开尺寸）、
`build_timeout_sec`（打开它的那一份预算）与 `warnings`（带近似保留的 Compose 字段）。

### harness 与服务的句柄

`Harness` 有 `capabilities`（`HarnessCapabilities`）、`mounts`（只读 `SharedVolume`，`root=` 指名一个
`[inputs.<name>]` 根）与 `async run(actor, service, out) -> ActorReport`。`actor` 是占位符已替换、`user` 已解析成
`uid:gid` 的 `ActorSpec`；`out` 是 harness 自己的输出目录。flow 执行 Actor 的 `timeout_sec`：到时限时取消 `run`，并
停掉通过 `service` 启动的每个进程。

`service` 是 `ActorService`：那一个服务的文件与执行。路径是服务内的绝对路径；`uid`/`gid` 缺省为该服务自己的身份。

| 调用 | 行为 |
|---|---|
| `await service.exec(argv, timeout=None, cwd=None, env=None, uid=None, gid=None)` | `ExecResult(exit_code, stdout, stderr, timed_out)`；字节。`argv` 是参数序列，没有隐式 shell。`timeout` 缺省为 `runtime.exec_default_timeout_s` |
| `await service.start_process(argv, ..., stdin=None, stdout=None, stderr=None)` | 后台 `Process`。指定的文件以进程自己的身份打开，像 shell 的 `<`、`>`、`2>`；`stdin` 缺失时进程在启动前结束。`status()`、`wait(timeout=None, poll_interval=0.2)`（不停它）、`stop()`（确认终止后才返回） |
| `await service.mkdir(path, mode=0o755, uid=None, gid=None)` | 以该身份执行 `mkdir -p`；已存在的目录保留属主与模式 |
| `read_file(path)` | 读取字节 |
| `write_file(path, data, mode=0o644, uid=None, gid=None)` | 写入字节；未指定的 uid、gid 分别取服务身份的值 |
| `stat(path)` | 路径上有什么（什么都没有时为 `None`） |
| `identity(user)` | 按 Docker 规则对照镜像的 `/etc/passwd` 与 `/etc/group`，把 `name[:group]` 解析成 `uid:gid` |
| `upload_file`、`download_file`、`upload_dir`、`download_dir` | 本机路径。路径约束与后端的 `max_transfer_bytes` 强制执行；链接与特殊文件放入时拒绝、取出时保留在树内或跳过 |

harness 返回带 `completed`、`max_turns` 或 `failed` 的 `ActorReport`；flow 在 Actor 的 `timeout_sec` 到点时记 `timeout`，
在 harness 的 `budget_exhausted` 事件置位后记 `budget`。没能启动的进程、确认不了的停止以及任何平台错误
都抛出，verdict 把 harness 记为 origin。`flotilla.flow.oracle.OracleHarness(task_dir)` 运行任务的参考解。

### 取消与错误

命令不幂等，永不自动重放。执行记录请求是否已发送及其远端命令 ID，后台启动也一样。确认取消期间，同一服务里的新命令被拒绝
（`command cancellation is being confirmed`）；其他服务继续服务。

只有一种拒绝会重试：在任何效果之前（什么都没跑）就拒绝的 429，按传输层的有限退避重试。持续的限流拒绝以 `rate_limited`
呈现；带 `QUOTA_EXCEEDED` 的 429 是配额拒绝，不重试，以 `capacity` 呈现。两者都是已知的无效果结局。

`timeout` 是分别用于两个阶段的一份预算：先等槽位/连接，命令发出后再是它自己的截止时间。如果发送前就超时，调用抛可重试的
`CAPACITY` `FlotillaError`，什么都没跑。`timed_out=True` 表示发送后截止时间已过，且远端停止已确认。ID 缺失、状态记录
缺失或终止未确认会产生 `ExecOutcomeUnknown`；环境作废并释放。永不自动重试结果未知的执行。

一个环境从就绪起最多存活 `runtime.run_timeout_s`。它结束时，或它的服务在命令在途时被释放，已发送的命令得到
`ExecOutcomeUnknown`，仍在等待的得到 `CAPACITY`；文件传输与状态读取得到 `LOST`（已终止的服务为 `INVALID`）。这些取代
`CancelledError`，后者只由调用方自己的取消产生。

`CommandBusy` 表示后端在接受命令之前明确拒绝了它。前台与后台调用都不重放它。

`FlotillaError` 携带 `stage`、`category` 与 `retryable`；平台抛出时不带 stage，由 core 命名 stage。HTTP 错误不包含
原始响应体。不要把命令输出、凭据或完整配置对象加进诊断信息。

`CleanupReport.clean` 要求没有剩余实例、没有结果不确定的 create。每条不干净的 `CleanupRecord` 有 `reason`
（`create_in_flight`、`create_outcome_unknown`、`delete_unconfirmed`、`in_progress`），看到过错误时还有最后一条相关
`error`。`CleanupError` 暴露该报告。清理针对的是实例：一旦它们被确认删除，记录就是干净的，无论共享存储上 launch
目录下还剩什么。未确认的删除留在报告里，客户端在后台重试（1 s，倍增到 60 s）。

`client.close()` 在同一个 close 超时内把每个仍未确认的清理再重试一次，使用保留的属主记录。它不碰 `launches/<launch>`：
目录留在那里，直到 `flotilla gc` 在两次观测都看不到该 launch 的单元或存储沙盒后把它收掉。

经存储沙盒读取共享存储 `stat` 元数据时，对瞬时/限流的传输错误与未知命令响应会重试：最多五次尝试，延迟 0.5/1/2/4 s，
重试准入窗口 30 s。命令退出失败与畸形输出不重试。这是瞬时读取恢复，不是修复存储服务，也不会解开硬 NFS 挂载上被内核
阻塞的读取。

### 诊断事件

`on_event` 在独立的分发线程上收到 `RuntimeEvent`；回调必须线程安全。队列容纳 1024 个事件；满了以后新事件被丢弃并在
内部计数。事件是尽力而为的观测，永远不是生命周期确认，慢回调不会拖慢续租或清理。事件字段里不出现 argv、输出、环境值或
凭据。

### Span

一次运行的各阶段是全局 tracer 上的 OpenTelemetry span（只依赖 `opentelemetry-api`）。宿主进程装 tracer provider、决定
span 发到哪里；没装时它们什么也不做。每个 span 在阶段开始时开始，挂在那一刻的当前 span 下面，所以调用方在 `client.run`
外面把自己的 span 设为当前，运行就挂在它下面；`sandbox.release` 总挂在打开该组时的当前 span 下，不管是谁释放的。

| Span | 覆盖什么 | 属性 |
|---|---|---|
| `sandbox.queue` | 从打开请求到准入 | `flotilla.environment_id`、`flotilla.task` |
| `sandbox.open` | 从准入到组就绪或打开失败。子 span 是计划需要的各步：`prepare`、`create`、`connect`、`upload`、`start`；`create` 每重建一次带一个 `recreate` 事件（`flotilla.service`、`error.type`、`flotilla.wait_s`） | `flotilla.environment_id`、`flotilla.task`、`flotilla.recreated`（create 失败后重建过的单元） |
| `flow.setup`、`flow.collect`、`flow.verify` | 一个脚本阶段，内置的取证与判分也算；它跑的命令是下面的 `sandbox.exec` span | `flotilla.timed_out`（阶段用完了预算） |
| `actor.<name>` | 一个 Actor，从 harness 开始到结束 | `flotilla.service`、`flotilla.end_reason` |
| `sandbox.exec` | 一条前台命令，从等执行槽到拿到结果 | `flotilla.environment_id`、`flotilla.service`、`flotilla.timeout_s`、`flotilla.slot_wait_s`、`flotilla.exit_code`、`flotilla.timed_out` |
| `sandbox.cancel` | 确认被取消或被停止的命令已经停下 | `flotilla.environment_id`、`flotilla.service`、`flotilla.outcome`（`confirmed`；确认不了而回收了环境时是 `released`） |
| `sandbox.release` | 释放一组，直到清理确认完成或留下未完成；后台重试各是一个 span | `flotilla.environment_id`、`flotilla.task`、`flotilla.outcome`（`clean`、`incomplete`） |

因失败结束的 span 状态为 `ERROR`，带 `error.type`：`FlotillaError` 的类别或异常类名；不记录消息。取消不算失败。和事件一样，
span 不带 argv、输出、环境值或凭据。

同样的测量也在事件和 verdict 里：`admitted` 事件的 `elapsed_s` 是排队等待，每一步有同名事件，`execution_admitted` 带执行槽
等待，`cleanup_finished` 带释放耗时；`Verdict.durations` 是各脚本阶段的秒数，`ActorReport.duration_sec` 是各 Actor 的。

## 判分脚本

没有 `tests/collect.py` 时，内置取证把确认不存在的文件在 `artifacts/manifest.json` 中记为 `failed`。
使用 `separate` 或 `tests/verify.py` 时，查询文件状态、下载或写清单失败会以可重试的 `Infra` 中止取证。
只有 `shared` 下的 `test.sh` 原地读取文件，归档副本才允许收集失败。

任务的 `tests/verify.py`（以及任务声明时，`tests/setup.py`、`tests/collect.py`）从 `flotilla.verifier` 导入：

| 名字 | 含义 |
|---|---|
| `Result(rewards, by_actor=None, evidence=None)` | 一个判分器返回的东西。`rewards` 把名字映射到有限数；`by_actor` 把 Actor 名映射到它们自己的 reward 映射；`evidence` 必须是 JSON |
| `Infra(reason, retryable=False)` | 这次运行无法判分：没有分数，不是零分。verdict 保留 `retryable`；直接原因是 `FlotillaError` 或 `OSError` 时归 `platform`，否则归 `task` |

判分命令的非零退出是任务自己的结果。抛 `Infra` 属于基础设施问题。

## SDK 面

稳定的导入面是 `flotilla`、`flotilla.verifier`、`flotilla.flow.oracle` 与 `flotilla.testing`。其他一切都是内部实现，
包括运行时；没有脱离运行单独打开环境的公开方式。深层导入路径可能移动；import 契约钉住的是层图，不是模块布局。

### 从 `flotilla` 导入

| 符号 | 是什么 |
|---|---|
| `PlatformConfig` | 部署配置：`from_toml`、`bind_credentials`、`registry.credential_envs` |
| `Flotilla` | 客户端：一次 launch 的 `plan`、`run`、`close` |
| `RunConfig` | 一次运行决定的东西 |
| `EnvironmentResources` | 任务未声明尺寸时，运行给每个服务的尺寸 |
| `Plan`、`Group` | 一个已规划的任务；它的一个容器组 |
| `Refused` | 创建任何东西之前抛出的规划错误；`origin` 说明是谁的 |
| `Verdict` | 一次运行的唯一结果（终局），作为写进 `verdict.json` 的形态 |
| `Harness`、`HarnessCapabilities`、`ActorSpec`、`ActorService`、`ActorReport`、`SharedVolume` | harness 契约及其句柄 |
| `Process`、`ProcessStatus`、`ExecResult` | 执行结果 |
| `ErrorCategory`、`FlotillaError`、`CommandBusy`、`ExecOutcomeUnknown` | 失败分类 |
| `CleanupError`、`CleanupReport` | 清理结局 |
| `RuntimeEvent` | 一条诊断事件 |

`flotilla.testing`（随 `testing` extra 发布）持有给下游用的契约测试替身：假时钟、假 registry（`FakeConfigs`）、任务树
规划 fixture、假平台（`FakePlatform`、`SharedTree`），以及 `TaskHarness`/`prepared_source`，后者在那个平台上驱动真实
任务环境——包括传输与判分。运行时永远不导入它。

`flotilla.storage_build` 构建存储镜像（`StorageBuildOptions`、`build_storage_image`）。见
[存储镜像](#存储镜像)。

### 稳定性

1.0 之前，minor 版本可以包含破坏性变更；由 Git 历史记录。在此范围内：

- 上面的表格。每张表都由单元测试对照其包的 `__all__` 检查，所以文档与导出面不会悄悄漂移。
- `Flotilla.run` 的结果：完成判分的运行是 `scored` verdict，其他任何结局是注明所属阶段的 `infra` 或 `invalid` verdict，
  只有 `scored` 带 rewards。
- 层图（[DESIGN_zh.md](DESIGN_zh.md#96-分层)）：`models` 在最底层，`compose` 离线，运行时不含 compose，客户端在 flow 之上。
  CI 强制执行。

### 谁的责任，怎么办

| 情形 | 抛出 | `category` | 重试 |
|---|---|---|---|
| 沙盒 create 被拒：限流、容量、瞬时传输 | `FlotillaError` | `RATE_LIMITED` / `CAPACITY` / `TRANSIENT` | core 对账结果不确定的 create；调用方可以重新打开 |
| 任务自己的服务失败：启动、健康、一次性退出 | `FlotillaError` | `SERVICE` | 否——样本丢弃 |
| 就绪后环境丢失 | `FlotillaError` | `LOST` | 是 |
| 命令结果未知 | `ExecOutcomeUnknown` | `TRANSIENT` | 永不重放；永不作为结果 |
| 命令的 `timeout` 在发送前就已过 | `FlotillaError` | `CAPACITY` | 是——什么都没跑，环境仍可用 |
| 清理无法确认删除 | `CleanupError` | — | 再次 close 或 `flotilla gc` |
| 判分超出它的超时 | `infra` verdict | — | 策略选择 |
| 读取 registry 时网络出错，或返回 HTTP 429、5xx | 规划时 `Refused`，`origin` 为 `platform` | — | 检查 registry 可用性 |
| 任务数据畸形，或部署无法创建它 | 规划时 `Refused`，`origin` 为 `task` 或 `platform` | — | 修输入；同一个任务会以同样方式失败 |

`retryable` 表示调用方可以再试，不表示有副作用的命令可以重放。运行时里没有任何东西重放 exec。

## 命令行

```sh
flotilla validate TASK... --config platform.toml [--run-config run.toml] [--param KEY=VALUE]... \
  [--default-network MODE] [--add-host HOST]... [--concurrency N] \
  [--runtime [--repeat N] [--startup SECONDS]] [--out report.json] [--json]
flotilla gc --config platform.toml [--launch ID]
```

- `validate` 接受一个或多个目录。有 `task.toml` 的目录代表一个任务，否则检查该目录下的全部任务。只检查一部分时，
  直接传这些任务的目录。`--run-config` 把一个 `task.toml` 形状的 TOML 表应用到每个任务。可重复传
  `--param KEY=VALUE` 设置 `RunConfig.params`。`--default-network MODE` 设置 `RunConfig.default_network_mode`，
  每个 `--add-host HOST` 追加一项 `RunConfig.added_hosts`。`--concurrency N` 同时规划（带 `--runtime` 时同时运行）N 个任务，默认 1。
  - 默认不绑定 harness，逐个规划任务，再扫描服务上传源、卷的初始内容和内置判分器要上传的测试，拒绝其中的链接、
    特殊文件和大小超过 `max_transfer_bytes` 的单个文件。不建沙盒，相同的失败原因只打印一次，附失败任务数和几个示例，最后打印汇总。
  - `--runtime` 消耗平台资源，需要设置平台文件指定的凭据环境变量。每个 Actor 都不做任何事，任务仍执行准备、
    采集与判分。能判分（`scored`）就算通过，不看分数高低，奖励预期为 0。每次运行结束打印耗时、启动各阶段耗时、
    奖励、环境 ID 和失败原因。以下选项仅限 `--runtime`：`--repeat N` 指定每个任务的
    运行次数（默认 1），`--startup SECONDS` 替换 `environment.build_timeout_sec`，包括 `--run-config` 中的值。
  - `--out` 写出 JSON 报告；`--json` 打印它而不是文本。两种模式都报告 `passed` 和 `failed` 数量。静态模式列出
    `tasks`，运行模式按任务顺序、再按从 0 开始的运行序号列出 `attempts`。有失败或清理不完整时退出码为 1。
- `gc` 两次观测平台，间隔 `reaper.gc_window`。任一次列出带该 launch 标签的单元或存储沙盒，便保留该 launch。
  GC 自己的存储沙盒不带 launch 标签。`--launch ID` 跳过等待，连同该 launch 遗留的存储沙盒一起清理，但列出它的单元时拒绝收集；只在确认属主已退出后使用。

## OpenSandbox 后端

`opensandbox.endpoint` 是服务器根（后端追加 `/v1`）；凭据来自 `opensandbox.credential_env` 命名的变量。后端持有自己的
HTTP 客户端并显式关闭它们。错误消息保留 HTTP 状态与受限的错误码/请求 ID，永远不含原始响应体。

### execd 协议

- execd release **1.1.1 或更高**。命令是带数字身份字段的 `argv` 请求；文件操作走 `/v1/filesystem/{uid}/{gid}/...`，
  由路由身份按请求的模式写文件。不回退到命令字符串或普通 `/files/...` 路由。
- 命令通过固定在 `/.flotilla/bin/busybox` 的 BusyBox 运行。静态二进制随 Flotilla 包发布，在实例的第一条命令之前以
  root 身份、经两次文件请求写入那里（模式 0755），每个实例一次。
- 沙盒入口是占位进程 `sleep infinity`，所以每个任务镜像都必须提供 `sleep`。服务的主进程是一次 execd 后台 `start`；
  `state` 读 execd 的记录；`stop` 是 execd 的中断，在 `stop_grace_period` 内确认（execd 不收信号，所以不声明
  `stop_signal`）。
- execd 守护进程以 root 运行，所以每个任务镜像都必须声明 root `USER`（空、`0`、`0:0` 或 `root`）。用 `USER 0:0`
  发布镜像，用 Compose `user` 声明应用身份。
- OpenSandbox 不能设置服务主机名或应用交换上限；这些请求在准入时失败。它不重启主进程：服务以 Docker 会重启的方式
  退出时本次运行作废。
- 从未启动的前台命令（二进制缺失、不可执行、不在 `PATH`）是确定的非零退出，不是未知结果。因资源不足失败的 `fork`
  保持未知。拒绝请求的 400（例如 `cwd` 缺失）是确定的 `INVALID` 失败。
- 只有命令流把 HTTP 409 `CONFLICT` 当作部署方的显式繁忙拒绝（`CommandBusy`）。裸 409、其他状态码以及其他路由上的冲突
  保持原有分类。文件路由对确定拒绝回 500，原因写在消息里（`permission denied`、`already exists`、`is a directory`、
  `unknown user`、`unknown group` → `INVALID`）；其他一律保持瞬时。
- 平台在沙盒能接受请求之前就报告 `Running`；实例第一次使用时最多花 30 s 等 execd `GET /ready`，每个实例一次。状态
  读取、输出读取与停止确认不等待。
- 请求经过 `/v1/sandboxes/{id}/proxy/{port}`。已删除的沙盒得到纯文本 `404 sandbox route not found`（not_found），
  与 execd 自己的 JSON 404 不同。
- 排查命令冲突时，对 logger `flotilla.platform.opensandbox.http` 开 DEBUG：send/headers/init/end，带共享的本地
  `trace_id`、后台标志、单调时间戳、状态、受限 ID 与耗时。不含载荷、环境值、输出、凭据或原始错误体。

### 存储与网络

- 卷使用部署方批准的宿主路径或既有共享 PVC，配以受限的相对子路径。`host_path` 原样作为 `host.path` 发送，所以平台
  存储标识符（`@user`、`@user:<owner>`）可以不经解释地工作；`root_subpath` 给每个 `subPath` 加前缀。具名输入根上的卷
  用 `[inputs.<name>]`，其余用 `[storage]`。存储沙盒以读写挂载工作根，以只读挂载每个输入根。
- 每个可写挂载都点名会写它的身份；后端在主进程启动前为每个身份把它变成可写。`volume_ownership` 里的类别在卷条目上声明
  `uid`/`gid`/`mode "0755"`；否则后端在第一次 `start` 时通过 BusyBox 以 root 运行：一个写者做 `chown`；多个写者，
  或特权运行时（它的 root 不拥有外部创建的存储），让目录归第一个写者所有，并打开它下面的所有东西（`chmod a+rwX`，
  execd 自己的 `opensandbox-execd` 除外）。
- `link = "cidr"` 要求准确的 `sandbox_cidrs`。`link = "sandbox"` 使用 `sandbox:<id>` 对端目标。create 使用公共顶层
  `networkPolicy`；替换用 `PUT /v1/sandboxes/{id}/networkpolicy`。没有厂商特定的回退。
- `connect` 与 `set_egress` 都用沙盒的 execd token 为每个沙盒整体发送一份 `networkPolicy`（出网加对端）。`connect`
  还会往每个沙盒的 `/etc/hosts` 写一段带标记的块并读回；读回不一致会让环境失败。
- 在 `link = "sandbox"` 且 `ingress = "sandbox"` 时，每个实例以
  `ingress = {"defaultAction": "allow", "rules": [{"action": "deny", "from": "sandbox:any", "protocol": "ANY"}]}`
  启动；`connect` 把每个服务的精确对端加进 `except`。`network_mode: none` 的服务保持不链接。
- 无网络策略是 `defaultAction="deny"`，只放行已链接的对端。`external="any"` 不会让沙盒子网变得可达；未链接的沙盒段与
  平台段仍然排除在外。

### 只读根、tmpfs 与共享内存

由 `opensandbox.filesystem_protocol` 选择。`"upstream"` 不发送扩展字段，并拒绝需要它们的任务；`"sandbox-system-v1"`
把 Compose `read_only`、`tmpfs` 与 `shm_size` 映射到内部生命周期 API，在启动前检查生效配置，并把不支持的请求当作不可
重试。

- **tmpfs。** 短语法：绝对目录加可选的 `rw`、`size`、`mode`、`uid`、`gid`。长语法：`type: tmpfs`、`target`、
  `tmpfs: {size, mode}`。不支持的选项（`exec`、`noexec`、`nosuid`、只读 tmpfs）拒绝。`64m` → 67108864。不给 `size` →
  服务请求内存的一半，至少 64 MiB。最多八个挂载；tmpfs 加 `shm_size` 总量不超过请求内存；规范绝对路径，无重复/
  父子/卷重叠；永远不在 `/run`、`/var/run`、`/opt/opensandbox`、`/dev`、`/proc`、`/sys`、`/sandbox-data`、`/data`、
  `/var/lib/docker` 或 `/.flotilla` 处或其下；不在特权运行时上。tmpfs 计入沙盒内存。
- **共享内存。** `shm_size` 设置 `/dev/shm`（`2gb` → 2147483648），以
  `extensions["sandbox-system.io/shm-size"]` 发送。不写时用平台默认（内部平台为 `min(8Gi, memory)`，上游通常是
  64 MiB）。它计入同一份内存预算；特权运行时拒绝它。请求了它的实例必须原样回显该大小，否则就绪失败。
- **特权运行时。** `privileged` 服务与带设备的服务跑在 `privileged_extensions` 上：那里的 root 在运行时的用户命名
  空间内持有全部能力。它拒绝只读根文件系统、tmpfs 与 `shm_size`、`cap_drop`、`no-new-privileges`、seccomp，以及除
  `[NET_ADMIN]` 配 `/dev/net/tun` 之外的任何 `cap_add`（这一对不发送：root 在沙盒 netns 里已经持有它）。
- **容器安全。** 在 `"sandbox-system-v1"` 下，`cap_drop`、`cap_add`、`no-new-privileges`、`seccomp`、`group_add`、
  `ulimits` 与 `pids_limit` 以 `sandbox-system.io/*` 扩展发送。在 `"upstream"` 下，准入拒绝声明其中任何一项的任务。
  平台回显声明的值；回显不一致就让就绪失败。回显证明的是接受，不是生效：在 kata 上，同时声明安全选项时 `pids-limit`
  会被跳过。如果服务的上传以非 root 用户写入，删除 `SETUID`/`SETGID` 的 drop 会被拒绝。
- **只读服务的存储。** 只读服务在共享存储上得到 `/.flotilla-runtime` 的框架挂载（一个归该服务 UID/GID 所有的每次
  尝试私有子目录，存放传输归档，实例删除后移除）。它不占 tmpfs 槽位或内存。`/.flotilla` 工具挂载保持只读。
- **线上契约。** 每次 create 都显式发送 `readOnlyRootFilesystem` 与 `tmpfsMounts`（辅助实例也发送 false/空）。
  业务启动之前，运行中实例的生效配置在规范化后必须与请求一致；不一致就让就绪失败。HTTP 400/501 是不可重试的配置/能力
  失败；永远不会为了让 create 成功而删掉文件系统字段，也永远不会用普通目录替代 tmpfs。

### 兼容性验证

```sh
python -m tests.contract.foreground --config myproject/platform.toml \
  --image "$CONTRACT_IMAGE" --out artifacts/foreground-contract.json
```

缺省契约要求三个互相可达的服务；`--services 1` 只检查执行、取消、超时、二进制传输与清理（跳过的对端检查会被记录；
通过该子集不满足多服务验收）。`--soak-seconds 120` 增加有界的并发与续租检查（配一份私有测试配置
`reaper.trial_ttl=120`、`renew_before_s=60`、`renew_margin_s=20`）。本地 mock 契约不能作为真实网关的证据。

## Docker 后端

在本地 Docker daemon 上把每个服务作为一个容器运行，用于本地开发和跑真实任务的 CPU 侧测试。它不是在 Docker 自身隔离之外
为不可信 agent 提供的沙盒。需要经 unix socket 的 Docker Engine 25+（API 1.44）；不需要 Docker CLI、Compose 或
registry。

```toml
backend = "docker"

[backends.docker]
socket = "/var/run/docker.sock"   # 默认值

[storage]
volumes = "host"
host_path = "/srv/flotilla"

[storage.sandbox]
image = "python:3.12-slim"        # 任一含 sh、mkdir、rm、ls、chown、chmod、sleep 的本地镜像
```

- 没有 `endpoint`，没有 `credential_env`：socket 权限就是访问控制。`[backends.docker.create|reap|exec]` 接受与
  OpenSandbox 各表相同的键和默认值。
- `[storage]` 与每个 `[inputs.<name>]` 必须是 `volumes = "host"` 且 `host_path` 为绝对路径：卷是 daemon 文件系统上
  `host_path/root_subpath/<key>` 的 bind 挂载。客户端跑在容器里时，把该目录以同一路径挂进两边。
- 任务的镜像必须已经在 daemon 里。规划读取 `GET /images/{name}/json`，把引用钉住到镜像 ID（它 config 的 digest）；
  什么都不拉取，缺镜像在规划时拒绝任务。
- 容器自己的进程是占位进程（启动前用 archive API 把固定 BusyBox 复制进 `/.flotilla/bin/busybox`）；`start` 以后台
  `docker exec` 运行主进程。`stop` 以命令自己的身份把服务的 `stop_signal` 发给命令的整个会话，`stop_grace_period`
  之后发 `KILL`。
- 每条命令都通过 BusyBox 以 `env -i` 和显式的 `uid:gid`/`cwd` 运行；它的会话记录在 `/.flotilla/run`，超时/取消/
  停止对它发信号（`pkill -s`）。改变过身份（`sudo`）的进程无法这样发信号；它的停止未确认，环境被放弃。
- Docker 没有 TTL：`/.flotilla/expires` 里的时间一到，占位进程退出，容器（`AutoRemove`）随之删除。`create`/`renew`
  写该文件；占位进程每 30 s 读一次。
- 文件使用 archive API（`PUT`/`GET /containers/{id}/archive`），属主与模式在 tar 头里。需要读其他身份文件的命令
  （`stat`、`list`、`remove`、取树、把卷变成可写）以 root 运行，带容器自己的能力：`CHOWN`、`DAC_OVERRIDE`、`FOWNER`
  （`Capabilities.file_owner_needs`）。非 root 上传的服务若 `cap_drop` 删掉了其中之一，准入拒绝。
- 每个 Compose 网络是它自己的 Docker 网络，`internal`，没有宿主侧地址，内嵌 DNS 限定在成员内。出网 `any` 是加入
  环境自己的 bridge（`enable_icc=false`）；`none` 不在其中。`set_egress` 在容器运行期间加入或离开。网络随最后一个
  容器删除；残留由下一个连接的环境在闲置十分钟后清理。每个网络从 daemon 的 `default-address-pools` 取一个子网
  （缺省约三十个：一个带一个 Compose 网络与出网的环境用两个）。

### 它拒绝什么

| 请求 | 原因 |
|---|---|
| 出网 `allowlist` | Docker 没有按容器的目标过滤；用 `no-network` 或 `public` |
| `tmpfs`、`read_only` | archive API 会在 tmpfs 挂载之下写入，并拒绝只读根 |
| Docker 会应用的 `restart` | 主进程不重启；本次运行作废 |
| GPU、`storage_mb`、静态地址、网络 `ipam`、卷 driver | 未映射 |

Compose 能对容器要求的其他一切都会透传：`privileged`；`/dev/fuse`、`/dev/kvm`、`/dev/net/tun`；`cap_add`/`cap_drop`；
`no-new-privileges`；`seccomp:unconfined`；`group_add`；`ulimits`；`pids_limit`；`shm_size`；`hostname`；
`memswap_limit`；命名空间内的 `sysctls`；`dns*`；CPU/内存写成 `NanoCpus`/`Memory`。

错误：没有回答的请求是 `transient`（对 `create`，core 按标签查找容器）；404 是 `not_found`（create 时缺镜像为
`image`），429 `rate_limited`，5xx `transient`，其他拒绝 `invalid`。消息带 daemon 的短消息，exec 除外——daemon
可能引用它的环境。

`tests/docker` 对真实 daemon 跑整任务以及网络、过期与文件操作契约；daemon 不应答时跳过。

## 运维一个部署

一个部署提供沙盒端点、镜像 registry、共享存储与存储镜像。用户通过另一个渠道收到 TOML 文件与凭据。隔离的落实是平台
自己的事：Flotilla 发送每个实例的策略与挂载，不测量平台拿它们做了什么。

平台必须提供：

- **生命周期 API。** 带 `/v1` 的服务器根；单容器实例的 create、get、按标签 list、delete、TTL 续租。create 接受顶层
  `networkPolicy` 与受管字段。`list(labels)` 必须能按标签找到一个已创建的实例（丢失的响应就这样对账）。
- **Exec 守护进程。** 每个沙盒一个，经平台的沙盒代理路由可达（需要时在 `opensandbox.create_fields` 里声明显式端口）。
  以 root 运行以初始化并应用每条命令的数字身份；release 1.1.1+。
- **共享存储。** 一个每个沙盒 worker 都一致可见的共享根（各处由同一份存储支撑的宿主路径，或带子路径根的 RWX PVC）。
  实例只收到声明的挂载；未声明的卷不得自动挂载。平台在第一个挂载它的实例创建时创建声明挂载的目录。
- **镜像 registry。** 从 worker 可达，按 digest 拉取，linux/amd64。Flotilla 只读；客户端凭据只需要拉取权限。
- **BusyBox 与存储镜像。** 固定的静态 BusyBox 随包发布，写入每个沙盒的 `/.flotilla/bin/busybox`；共享存储上不需要
  任何东西。任务镜像必须提供 `sleep`。按 digest 钉住的存储镜像（scratch + BusyBox）是存储沙盒的镜像。
- **配额与标签。** 有长度上限的标签用于属主/对账；实例与 TTL 配额至少覆盖调用方的并发、`[reaper]` 预算与存储沙盒。
  并发由调用方控制在配额之内。

永远不要把宿主 Docker socket 或未鉴权的构建端点暴露给任务/判分沙盒。

### 存储镜像

在 Python 3.12 Linux x86_64 上，从固定 commit（或受控的 wheel）运行 builder。不要使用无关的公开 PyPI `flotilla`。

```python
from pathlib import Path

from flotilla.storage_build import StorageBuildOptions, build_storage_image

result = build_storage_image(
    StorageBuildOptions(
        image="registry.example.org/team/flotilla-storage:VERSION",
        push=True,
        authfile=Path("/private/registry-auth.json"),
    )
)
print(result.pin)   # 除非 push 成功，否则为 None
```

BusyBox 从固定源下载并按钉住的哈希校验；一个全新容器在没有网络或源挂载的情况下演练 applet。发布使用可配置的
Docker/Skopeo 命令与 manifest 格式（缺省 `v2s2`）。`pin` 是给 `storage.sandbox.image` 用的**远端 manifest
digest**；本地镜像 ID 不是平台能拉取的东西。`docker=("sudo", "docker")` 处理需要 `sudo` 的宿主 daemon。

### 能力启用

一个能力在部署提供了它、配置又选择了它之后才可用。不先测量任何东西：托管不了它的平台会拒绝 create；隔离能力是否真的
成立是平台自己的行为。

| 能力 | 平台必须提供 | 在哪里选择 |
|---|---|---|
| 服务对端链接 | 已链接服务之间精确到对的放行（原始对端 IP/CIDR 或 `sandbox:<id>`），行为上强制执行 | `opensandbox.network.link = "cidr"`（配 `sandbox_cidrs`）或 `"sandbox"` |
| 协同调度组 | 把一个环境的所有实例放进一个调度组 | `opensandbox.group_extension`（仅当实现时） |
| 入站隔离 | 平台级租户间缺省拒绝，或按沙盒身份的入站规则 | `opensandbox.network.ingress = "deployment"` 或 `"sandbox"` |
| 离线任务 | 出网 `defaultAction=deny`，只放行已链接对端 | 任务 `network_mode = "no-network"` |
| 出网 allowlist / any | 把出网编译成 none、allowlist 或 `any` | `network_mode = "allowlist"` + `allowed_hosts`，或 `"public"`；`link = "cidr"` 下的 `any` 需要 `platform_cidrs` |
| 只读根 / tmpfs / `shm_size` | `sandbox-system-v1` 方言 | `opensandbox.filesystem_protocol = "sandbox-system-v1"` |
| 服务间 UDP | 已链接对端之间的 UDP 强制执行 | 同样的选择器（`link_udp` 能力） |
| 宿主设备 | 暴露设备节点的特权运行时；TUN 需要沙盒 netns 里的 `CAP_NET_ADMIN` | `opensandbox.privileged_extensions` |

`scripts/check_network.py` 是一个独立的诊断工具（只用标准库），检查对端策略与 hosts 设置；它直接接受端点与镜像，
Flotilla 里没有任何东西读它的结果。

### 验收

用真实任务覆盖多服务网络、separate 判分角色、非 root 应用、播种的私有状态、真实 tmpfs/只读根、隐藏测试、产物交接与
失败清理。用独立观察者验证前台/后台执行、超时与反复取消、二进制传输、服务网络与清理，确认实例确实消失；launch 目录
留到 `flotilla gc` 收集它们。检查 `CleanupError.report`——TTL 只是兜底。用测量到的事实配置 `[platform]`
（`list_visibility_s < reaper.gc_window`、`storage.sandbox.ttl_s <= max_ttl_s` 在加载时检查）。旧作业保留它们原来的
代码、镜像与证据；原生 release 与历史运行不会自动迁移或删除。

## 本地 OpenSandbox 运行手册

OpenSandbox Docker 运行时的单机搭建。它证明协议端到端可用；它不提供也不验证入站隔离、exec 鉴权或出网隔离。

前置条件：带 nf_tables 的 Linux x86_64、能访问 Docker Hub 的 Docker、装好 Flotilla 的 Python 3.12、`curl` 与
`openssl`。

```sh
export FLOTILLA_REPO=$PWD
export LOCAL=$HOME/flotilla-local
mkdir -p "$LOCAL/shared" "$LOCAL/opensandbox"
cd "$LOCAL"
```

1. **Registry**（使存储镜像可拉取）：

```sh
docker run -d --name flotilla-registry -p 127.0.0.1:5000:5000 registry:2
```

2. **OpenSandbox 服务器**——`$LOCAL/opensandbox/sandbox.toml`：

```toml
[server]
host = "127.0.0.1"
port = 8080
max_sandbox_timeout_seconds = 86400

[proxy]
resolve_internal = true

[runtime]
type = "docker"
execd_image = "opensandbox/execd:release-1.1.1"

[docker]
network_mode = "bridge"
publish_host = "127.0.0.1"
port_range_min = 40000
port_range_max = 41000

[ingress]
mode = "direct"

[egress]
image = "opensandbox/egress:release-1.1.1"
mode = "dns+nft"

[storage]
allowed_host_paths = ["/path/to/flotilla-local/shared"]   # = $LOCAL/shared

[store]
type = "sqlite"
path = "/var/lib/opensandbox/opensandbox.db"
```

```sh
openssl rand -hex 32 > api_key && chmod 600 api_key
docker run -d --name flotilla-opensandbox --network host \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$LOCAL/opensandbox/sandbox.toml:/etc/opensandbox/config.toml:ro" \
  -v "$LOCAL/shared:$LOCAL/shared" \
  -v flotilla-opensandbox-state:/var/lib/opensandbox \
  -e OPENSANDBOX_SERVER_API_KEY="$(cat api_key)" \
  opensandbox/server:release-1.1.1
until curl -sf http://127.0.0.1:8080/health; do sleep 1; done
export FLOTILLA_OPENSANDBOX_CREDENTIAL="$(cat "$LOCAL/api_key")"
```

3. **存储镜像**：

```sh
python -c 'from flotilla.storage_build import StorageBuildOptions, build_storage_image
build_storage_image(StorageBuildOptions(image="localhost:5000/flotilla/storage:local"))'
docker push localhost:5000/flotilla/storage:local
```

记录推送后的远端 manifest digest，不是本地镜像 ID。

4. **平台文件**——找到 Docker 的 bridge 子网（`docker network inspect bridge --format '{{(index .IPAM.Config
   0).Subnet}} {{(index .IPAM.Config 0).Gateway}}'`，通常是 `172.17.0.0/16 172.17.0.1`）并写
   `$LOCAL/platform.toml`：

```toml
backend = "opensandbox"

[opensandbox]
endpoint = "http://127.0.0.1:8080"
credential_env = "FLOTILLA_OPENSANDBOX_CREDENTIAL"

[opensandbox.network]
link = "cidr"
sandbox_cidrs = ["172.17.0.0/16"]
platform_cidrs = ["172.17.0.1/32"]

[storage]
volumes = "host"
host_path = "/path/to/flotilla-local/shared"

[storage.sandbox]
image = "localhost:5000/flotilla/storage@sha256:REPLACE_WITH_STORAGE_DIGEST"

[platform]
list_visibility_s = 30.0
```

5. **运行**——创建 [README_zh.md](README_zh.md#示例) 里的示例任务，然后：

```sh
flotilla validate --config "$LOCAL/platform.toml" ./task
python example.py   # PONG
```

清理：客户端正常退出时删除它创建的东西；`flotilla gc --config "$LOCAL/platform.toml"` 收集崩溃客户端留下的东西。
要移除部署本身：`docker rm -f flotilla-opensandbox flotilla-registry`、
`docker volume rm flotilla-opensandbox-state`，然后删除 `$LOCAL`（沙盒会在 `shared/` 下创建 root 所有的文件）。

它不提供：Docker bridge 上容器之间的入站隔离；验证过的 exec 鉴权（execd 端口发布在宿主上）；验证过的出网隔离或
服务间 UDP。这些要用真实部署。

容器里的 `localhost` 不是宿主 registry：任务镜像必须能从沙盒网络访问（本地 registry 发布在 `127.0.0.1:5000`，所以从
宿主的 bridge 地址拉取，或推到沙盒能访问的 registry）。

## 测试一个集成

安装 `testing` extra，使用 `flotilla.testing` 里的公开辅助工具。它们在内存平台与假 registry 上运行规划、客户端、
运行时与一整次运行——不需要部署、Docker 或凭据：

```python
import pytest

from flotilla import Flotilla, HarnessCapabilities, PlatformConfig, RunConfig
from flotilla.testing.harness import ScriptedHarness, Write
from flotilla.testing.planning import APP
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as deployment  # pytest fixture


@pytest.mark.asyncio
async def test_episode_releases_its_environment(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree], tmp_path
) -> None:
    cfg, platform, _ = deployment
    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "instruction.md").write_text("Say hello.\n")
    (task / "tests/test.sh").write_text("#!/bin/sh\nexit 0\n")
    (task / "task.toml").write_text(f'[environment]\ndocker_image = "{APP}"\n')
    harness = ScriptedHarness({"main": [Write("/tmp/hello", b"hi")]}, platform, capabilities=HarnessCapabilities())
    async with Flotilla(cfg) as client:
        verdict = await client.run(task, RunConfig("episode-1", tmp_path / "out", {"main": harness}))
    assert verdict.actors["main"].reason == "completed"
    assert platform.instances() == []
```

`deployment` fixture 用假 registry 规划，所以不需要网络。`FakePlatform` 让测试注入故障（`inject_fault`、
`inject_create_then_fail`）、加延迟、替换命令处理器（`set_exec_handler`）以及丢失后台进程。它是测试替身，不是后端或
隔离边界，并且会在它没有建模的操作上刻意失败。`flotilla.testing.task` 驱动真实任务环境——`write_task`、
`prepared_source`、`TaskHarness` 安装沙盒内的文件树与判分命令——所以一个 episode 的打开、传输与判分在没有平台、
registry 或网络的情况下端到端运行。
