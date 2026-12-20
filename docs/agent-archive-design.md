# agent-archive 设计与开发交接

2026-12-17 · 设计草案 v0.1 · 目标项目 `~/workspace/agent-archive`

## 1. 要解决的问题

同一设备上有多个长期运行的 Agent。任务结束后，原始轨迹、预测结果、数据集和检查点可能几个月都用不到，重新生成却很昂贵，甚至无法复现。希望任意 Agent 在用户授权的范围内，把自己已完成的工作成果移到远端，在原位置附近留下可读引用。另一个没有历史会话上下文的 Agent 也能判断资源用途并恢复。

**成功标准**是完成一次跨会话往返。Agent A 归档一个已完成的实验目录并释放本地空间。Agent B 在本地索引丢失、原会话不可用的情况下，只凭 Ref 和用户配置恢复目录，逐文件校验通过。即使工作区和 Ref 一并丢失，也能从远端找回归档。

**关键取舍**是显式恢复。归档后的原路径不存在，旁边保留 `<原名>.archive-ref`。依赖原路径的脚本必须先恢复。不要在原路径放空目录、假数据文件或自动联网的符号链接，以免下游把缺失数据当作有效输入。

## 2. 架构与责任

| 组件 | 职责 |
| --- | --- |
| 全局 Skill | 判断资源价值、任务是否结束、如何解释用途，识别 Ref，调用 CLI 并报告结果 |
| 独立 CLI | 统一执行路径检查、策略、锁、事务、校验、释放、恢复，供人和不同 Agent 共用 |
| 用户配置 | 将可信工作区绑定到指定存储、归档权限、释放条件与副本要求 |
| 存储适配层 | 首版支持本地目录测试后端和阿里云 OSS，后续扩展 S3、rclone 等 |
| 远端清单、工作区 Ref、本地索引 | 分别承担灾难恢复、就地发现、全局查询 |

建议采用 Python 独立包，提供 `agent-archive` 命令。核心逻辑不依赖具体 Agent、Git、项目目录结构或常驻服务。Skill 随仓库维护，可安装到不同运行环境。CLI 即使脱离 Skill 使用也必须执行全部安全检查。

同一系统用户下的各 Agent 通常共享文件权限。路径规则和协作锁只能约束遵守协议的调用者。若要隔离不可信 Agent，需要独立身份、受限凭证或代理服务。不要把项目名、调用者自报的 Agent ID 或一段归档理由当成授权。

## 3. 首版用户体验

以下为拟定接口，尚未实现。V1 每个事务处理一个普通文件或一个目录树。示例中的归档 ID 由归档命令返回。

```bash
agent-archive doctor
agent-archive inspect ./runs/h2/raw_traces --json
agent-archive archive ./runs/h2/raw_traces \
  --reason "H2 第一轮已结束，保留原始轨迹供误差分析" --tag h2 --json
agent-archive verify arc_123
agent-archive evict arc_123 --dry-run
agent-archive evict arc_123
agent-archive status ./runs/h2/raw_traces.archive-ref
agent-archive restore ./runs/h2/raw_traces.archive-ref
agent-archive restore arc_123 --to ./review/raw_traces
agent-archive list --tag h2
agent-archive recover --dry-run
agent-archive reindex --backend work-oss
```

- `archive` 默认保留原件，完成上传和回读后写 Ref。`evict` 只释放与该归档逐项一致的原件。可在两步都通过验收后提供 `archive --evict`，复用同一流程。
- `inspect` 报告文件数、逻辑大小、预计可释放空间、匹配策略、阻塞原因。实际回收量可能受 APFS 共享数据块和快照影响，分别报告逻辑字节和磁盘可用空间变化。
- `restore` 默认恢复到 Ref 同级原名，保留 Ref。凭 ID 恢复时显式指定目标。目标已存在即拒绝覆盖。已恢复内容允许继续编辑，旧 Ref 始终指向旧快照。
- 同一路径再次归档时生成新 ID。若同名 Ref 已存在，先确认它属于该路径并保存旧的版本化 Ref，再原子更新当前 Ref。无关文件或归属不明则停止。重复执行同一事务复用原 ID。
- `--json` 的标准输出只含结构化结果，日志走标准错误。至少返回 `schema_version, operation, archive_id, state, ref_path, logical_bytes, blockers, next_action`。失败返回非零退出码和稳定错误码，如 `POLICY_DENIED`、`SOURCE_CHANGED`、`VERIFY_FAILED`、`TARGET_EXISTS`。明确区分归档成功但释放失败与归档失败。

## 4. 用户配置与权限

建议按 XDG 目录布局，支持测试时重定向根目录。配置来自用户级可信路径，项目内文件不能放宽权限或改变远端。

```text
~/.config/agent-archive/config.yaml
~/.local/share/agent-archive/registry.sqlite
~/.local/share/agent-archive/transactions/
~/.local/share/agent-archive/locks/
~/.cache/agent-archive/staging/
```

配置示例仅展示结构，存储位置、凭证和允许范围均待用户配置。

```yaml
version: 1
backends:
  work-oss:
    type: oss
    bucket: "<approved-bucket>"
    prefix: "<approved-prefix>/agent-archive/"
    credential_profile: "<profile-name>"
routes:
  - root: "~/workspace/example/outputs/completed"
    backend: work-oss
    allow_archive: true
    allow_evict: false
    required_verified_copies: 1
    verification: full_readback_sha256
defaults:
  allow_remote_delete: false
  overwrite_restore_target: false
  max_staging_bytes: 2147483648
```

1. 默认拒绝未配置路径。对规范化路径按最具体的目录边界匹配，规则冲突则拒绝。禁止把工作区根、工具自身目录、凭证、Git 元数据、活跃数据库和运行中任务纳入自动释放。发现受保护条目时阻止整次操作，禁止静默跳过后删除父目录。
2. 企业与个人存储分开配置。禁止路由失败后回退到其他存储。Ref 只引用可信配置中的后端，不能指定任意网络端点、凭证、命令或本地绝对写入路径。后端名称重新绑定时核对存储位置标识，防止读写错误命名空间。
3. 凭证只通过受支持的 profile、环境或系统凭证服务加载。配置示例、Ref、日志、命令输出和远端元数据均不保存密钥或带签名 URL。日常凭证按前缀限制权限，禁用删除历史对象。防覆盖需要后端条件写入或受保护的对象版本，单靠随机 ID 无法抵御误覆盖。
4. **单远端副本释放本地原件后，资源只剩一个存储位置。** 普通资源可由用户明确接受这一风险。不可复现或不可丢失的资源建议要求两个独立保护域的已验证副本。V1 若只实现单后端，遇到双副本要求就保留原件并报告阻塞。版本控制可缓解误删，不能替代独立副本。检查远端生命周期规则，禁止唯一副本被自动过期。

## 5. 存储格式

每次归档创建不可变快照。V1 采用原生对象，文件用不透明编号映射，避免文件名直接成为对象路径。小文件分包与跨快照去重留待实测后决定。

```text
<prefix>/v1/archives/<archive-id>/
  objects/00000001
  objects/00000002
  inventory.jsonl
  manifest.json
  COMMITTED
```

| 文件 | 最低内容 |
| --- | --- |
| inventory.jsonl | 相对路径、条目类型、长度、文件 SHA-256、对象键及可用的版本 ID、普通权限位和修改时间，显式记录空目录 |
| manifest.json | 格式版本、归档 ID、项目与相对来源、原名、用途、标签、时间、文件数、总字节数、清单摘要、校验方式与结果 |
| COMMITTED | 最后创建的提交记录，包含归档 ID、Manifest 字节摘要和格式版本。缺失或不匹配的快照不得用于释放或正常恢复 |

对实际写入的字节计算摘要，固定编码和序列化规则。逐行处理大型清单，控制内存和临时空间。校验包含文件内容和目录结构。V1 只支持普通文件、普通目录、空目录及零字节文件。符号链接、硬链接、特殊文件、嵌套挂载、需保留的 ACL、扩展属性或 macOS 资源分叉若无法无损处理，应在预检时明确拒绝释放。权限恢复不设置特权位。

工作区示例 `raw_traces.archive-ref`

```yaml
version: 1
archive_id: arc_123
backend: work-oss
storage_id: "<configured-location-fingerprint>"
manifest_sha256: "<64 hex characters>"
original_name: raw_traces
kind: directory
logical_bytes: 17609365913
file_count: 18243
project: example
reason: "H2 第一轮已结束，保留原始轨迹供误差分析"
tags: [h2]
created_at: "2026-12-17T10:30:00+08:00"
```

Ref 是发现入口，远端已提交快照是恢复依据，SQLite 是可重建索引。Ref 不存储易过期的本地状态。禁止仅凭 Ref 触发释放，必须验证本机事务记录、原路径绑定及现有内容。远端重建索引不自动恢复释放授权。摘要用于检测损坏，若需防范有权同时篡改对象与清单的攻击者，另加可信签名或不可变存储。

## 6. 归档、释放与崩溃恢复

```text
PLANNED → UPLOADING → VERIFIED → COMMITTED → REFERENCED
                                                  ↓
                                      QUARANTINED → EVICTED
```

每次外部副作用前持久化操作意图，完成后记录可核验证据。启动恢复时同时检查日志、远端提交记录、Ref、原路径和暂存路径。不能只相信 SQLite 中最后一个状态。

### 6.1 归档

1. 获取跨进程路径锁。最简单的首版可按整个用户串行执行变更操作，避免父子路径冲突，后续再细化锁粒度。校验路由、任务状态、类型、空间和权限。
2. 记录目录树、文件身份及内容摘要。上传过程中检测变化，上传后重新比对。变化则停止释放，保留本地原件。目录清单必须能发现新增和消失的文件。
3. 流式上传，远端完整回读并逐文件比较 SHA-256。禁止将上传成功、大小一致或 multipart ETag 视为完整校验。记录传输量和耗时，回读可能产生下载流量费用。
4. 写入并回读清单与 Manifest，最后条件创建 COMMITTED 并核对。写 Ref 时在同目录创建临时文件，持久化并原子发布，再更新本地索引。磁盘已满、Ref 写入失败或索引异常均保留原件。

### 6.2 释放

1. 要求明确的释放策略及本次释放请求。仅对已经封存、生产者停止写入、没有活跃依赖的资源执行。若不能建立这一前提，只允许归档。文件占用扫描是辅助信号，无法排除已有打开句柄继续写入。
2. 重新检查当前策略、锁、Ref、已提交远端对象和副本数量。独立执行 `evict` 时重新回读验证，连续事务可复用刚完成且绑定到不可变版本的验证结果。远端不可访问则停止。
3. 在同一文件系统内把源原子改名到事务专属隔离路径，核对身份和完整清单。发现变化就尝试无覆盖回滚，若原路径已被重建则保留两者并报告冲突。
4. 只清理已核对的隔离条目，禁止对原路径递归盲删。出现未知条目、替换或部分失败立即停止，保留日志和剩余内容。隔离改名本身不释放空间。全部清理完成后才标记 EVICTED。

### 6.3 中断处理

| 观察到的情况 | 恢复动作 |
| --- | --- |
| 上传中断，远端无提交记录 | 保留原件，可按清单续传或重新开始 |
| 远端已提交，Ref 缺失 | 验证提交记录后补写 Ref，不自动释放 |
| 原件已隔离但清理未开始 | 优先无覆盖回滚，冲突时保留隔离目录 |
| 隔离条目已部分清理 | 禁止把残缺目录当成完整原件，重新校验远端后恢复到新目录或显式继续清理 |
| 远端不可用、日志矛盾或身份不明 | 停止破坏性动作，报告路径、事务 ID 和恢复建议 |

首版不提供远端历史删除或自动垃圾回收。未提交对象可列入维护报告，另行处理。

## 7. 恢复流程

1. 解析 Ref 或 ID，核对用户配置、目标路径授权、提交记录及摘要链。远端路径和清单均按不可信输入处理，拒绝绝对路径、路径穿越、符号链接逃逸、重复路径及目标文件系统大小写或 Unicode 归一化冲突。
2. 预检可用空间和目标冲突。流式下载到目标同一文件系统的独立临时路径，逐项校验摘要，重建空目录及支持的元数据。临时空间预算要区分最终恢复内容和额外传输缓存。
3. 完整核验后以无覆盖方式原子发布。下载失败、校验失败、空间不足或并发目标冲突时，不暴露残缺的正式目录，不修改远端快照。
4. 更新索引并返回恢复路径。工作区与索引均丢失时，用 `reindex` 枚举指定可信前缀中的已提交 Manifest，再按 ID 恢复。不得依赖原设备绝对路径。

## 8. Skill 行为约定

- 结束任务时优先保留 README、配置、汇总、小型交付物。识别自己产生的大型历史输出，说明用途、复用条件和活跃依赖。仅依据文件年龄或磁盘水位不能判定可释放。
- 可再生缓存、需保留的历史产物、仍在使用的工作数据分开处理。V1 不负责直接删除缓存，不扫描其他 Agent 的工作区并擅自回收。
- 先调用 `inspect`，有策略授权再归档。遇到阻塞如实报告，禁止通过手工上传后删除、修改配置或绕过校验来完成释放。
- 接手旧任务时，输入缺失先查同名 Ref 和全局索引。恢复前确认需要的版本与空间。任务总结记录 ID、Ref、验证结果、是否实际释放及恢复命令。
- Skill 不能保证所有 Agent 一定自动执行。若需要强制任务结束检查或统一水位调度，后续接入运行器钩子或设备级服务。

## 9. 开发顺序与验收

| 里程碑 | 可交付结果 | 通过条件 |
| --- | --- | --- |
| M1 本地闭环 | CLI、配置校验、目录测试后端、Ref、清单、归档、恢复、重建索引 | 在临时目录跨进程恢复，删除测试索引与测试 Ref 后仍能按 ID 恢复 |
| M2 安全释放 | 持久事务、互斥、隔离、释放和 recover | 仅在测试夹具启用释放，通过中断、并发和篡改测试 |
| M3 OSS | 验证 OSS SDK 或 ossutil 的条件写入、版本定位、流式回读、凭证与错误处理 | 在授权测试前缀用合成数据完成真实云端往返。缺少配置时明确标记未验证 |
| M4 Agent 接入 | 全局 Skill、安装说明、JSON 契约、操作手册 | 新会话凭 Ref 恢复，无需读取原会话，不需要手写 OSS 命令 |

**最低测试矩阵**

- 往返覆盖中文、空格、隐藏文件、空目录、零字节文件、大文件和大量小文件。比较归档前与恢复后的完整清单，并记录峰值临时空间。
- 上传中断、远端字节损坏、Manifest 篡改、远端对象缺失、Ref 写入失败、配额耗尽时，不进入释放。
- 在每个状态转换前后注入退出，重启后重复执行 recover。验证不会误删、覆盖或把部分恢复报告为成功。
- 两个进程同时处理同一路径、父子路径，生产者修改源、隔离后原路径重建，均不能删除新增或无关内容。
- 路由越界、伪造 Ref、恶意清单、同名恢复、受保护文件、双副本要求未满足，均应明确拒绝。检查日志不含凭证。
- 在干净环境只保留可信后端配置，重建索引后恢复并比对摘要。本地目录测试不能代替真实 OSS 验收。

**首版暂缓**：透明挂载、自动磁盘水位清理、跨 Agent 磁盘预留、远端删除、分片打包、部分恢复、内容去重和多后端复制。先实测代表性目录的对象数、请求成本、上传回读耗时和恢复速度，再决定分包策略。

## 10. 给新 Codex 项目的启动指令

> 请将这份设计作为项目初始设计草案，先检查仓库现状与本地开发约束，整理 README、数据格式和验收测试，再实现 M1 并运行测试。使用隔离的临时目录与合成数据，验证跨进程归档、恢复和丢失索引后的重建。随后按 M2 至 M4 推进，明确区分本地测试与真实 OSS 验证。不要用真实工作区做破坏性测试，不要自行选择企业存储位置、修改全局配置或释放真实资料。关键设计变更记录原因、影响和验证证据。

## 11. 参考实现

- [git-annex drop](https://git-annex.branchable.com/git-annex-drop/) 与 [DataLad get](https://docs.datalad.org/en/stable/generated/man/datalad-get.html) 提供安全释放和按需取回的交互参考。
- [DVC add](https://dvc.org/doc/command-reference/add) 和 [Aliyun OSS 远端](https://dvc.org/doc/user-guide/data-management/remote-storage/aliyun-oss) 可用于比较轻量引用和项目数据管理方式。
- [rclone check](https://rclone.org/commands/rclone_check/) 提供回读校验思路，[rclone S3](https://rclone.org/s3/) 可作为多存储适配候选。
- [OSS 版本控制](https://help.aliyun.com/zh/oss/user-guide/overview-78/) 说明历史版本的恢复能力。启用前需结合实际 Bucket 权限、生命周期和费用评估。
