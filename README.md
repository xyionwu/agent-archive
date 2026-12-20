# agent-archive

0.7.0 增加[四类保留价值判断](docs/value.md)。清理时优先使用项目原生工具回收已核实的可丢弃项，仅为值得保留的数据创建快照。项目级新归档须提供 --value 和 --value-evidence。没有新增通用删除命令。

0.6.0 支持[项目级历史资源授权](docs/ownership.md)。指定负责人可处理项目下新日期、新任务和新目录中的历史产物。默认只备份，清理须显式传入 --intent cleanup 和 --history-evidence，并完成停写、依赖及恢复验证。项目专用规则优先。

0.5.0 增加[按责任范围清理和复用旧备份](docs/ownership.md)。默认 archive 只备份。确认清理授权、责任范围、停写和依赖后，使用 `archive --intent cleanup --sealed` 完成归档、异址恢复验证和释放。已有 Ref 用对应 ID 执行 `evict --intent cleanup`，避免重复上传。只有 EVICTED 表示释放完成。

0.4.1 支持同一设备多个 Agent 并发使用。doctor 只检查配置，不申请锁。inspect 和普通归档可以并行。list、status、verify、history 可在其他任务上传时读取已发布状态，结果只代表读取时刻。冲突时自动等待，默认 10 秒，可用 `--lock-timeout 60` 调整，范围 0 到 3600 秒，0 表示只尝试一次。详见[并发与超时](docs/format.md#并发与超时)。

0.4 新增[按清单释放、选择性归档和 SQLite 操作手册](docs/release.md)。普通 archive 仍保留原件。OSS 原件释放要求可信用户级清单、后端指纹、完整回读、明确停写和无活跃依赖。在线 SQLite 备份永远不用于释放。

0.3 新增独立用户凭证和项目优先规则。[资源与版本管理设计](docs/resource-design.md)继续适用。只有明确登记的资源参与历史淘汰。

按 [初始设计](docs/agent-archive-design.md) 实现显式归档。Python 3.11+，本地文件系统需支持 macOS renamex_np 或 Linux renameat2。运行 python3 -m unittest discover -s tests 验收，安装用 pipx install . 或 uv tool install .。源码可用 python3 -m agent_archive。

## 设计审查与安全边界

- 用户配置在 XDG_CONFIG_HOME/agent-archive/config.yaml，事务和索引在 XDG_DATA_HOME/agent-archive。默认 ~/.config 和 ~/.local/share。只信任用户控制的环境、配置、存储和父目录。项目不能提供策略。路由根必须预先创建。恢复同样要求目的地路由匹配后端。
- 按路径和资源互斥，recover、reindex 独占维护锁。仅在生产者停止、无活跃依赖时释放。锁无法防御同 UID 恶意进程或检查与 unlink 间的竞争。--sealed 表示确认已停写且接受单副本风险。OSS 路由即使开启 allow_evict 也必须命中 release.json 中的具体授权。
- 目录按确定顺序遍历，暂存清单受预算限制。内容流式处理，最终恢复树单独计空间。保守拒绝大小写和 Unicode 等价名、特殊元数据和嵌套路由，避免跨平台损失。敏感内容、运行状态无法仅靠文件名判定，操作人需审查来源和说明。
- Ref 是发现入口，事务才绑定原件。无提交的上传保留原件，重新 archive 创建新事务。隔离清理一旦开始，中断后只允许另址恢复。保留隔离残余供人工核对。

详见 [格式与验收](docs/format.md)。

## 安装和配置

在仓库根运行 `uv tool install '.[oss]'` 可安装带 OSS 支持的命令。也可只在项目虚拟环境安装和验证。

```sh
uv venv --python 3.12
uv pip install '.[oss]'
.venv/bin/agent-archive --help
.venv/bin/python -m unittest discover -s tests -v
```

[示例配置](docs/config.example.yaml) 默认禁止释放。创建其中的工作区、存储目录，再将核准后的配置放到用户配置路径。路径用绝对路径或 ~/，避免符号链接。保护配置、状态、暂存和存储目录的访问权限。不要将项目提交的配置直接用作授权依据。只有本地合成测试才同时设置后端 test_only 为 true、路由 allow_evict 为 true。相同系统用户仍能更改策略，test_only 只声明用途。

使用 OSS 时，将后端替换为以下结构，并让 route.backend 指向该名称。

```yaml
backends:
  work-oss:
    type: oss
    bucket: your-approved-bucket
    prefix: approved/agent-archive/
    credential_profile: OSS
```

默认从环境读取。选用独立凭证文件时，在后端增加 `credential_source: user_file`，文件固定为用户 config.yaml 同级的 credentials.env。只接受当前用户拥有、无组和其他用户权限的单链接普通文件，建议目录 0700、文件 0600。文件只含三行 KEY=VALUE，键名取 credential_profile 加后缀 _ACCESS_KEY_ID、_ACCESS_KEY_SECRET、_ENDPOINT。例如 ARCHIVE_OSS_ACCESS_KEY_ID。禁止将真实值放入仓库或 Skill。文件模式不会读取项目 .env、执行 shell 或回退到环境变量。轮换只需更新独立文件。复制密钥不会创建独立的云端身份，原密钥在云端被停用仍需轮换。

endpoint 仅接受阿里云 OSS 域名并使用 HTTPS。只授予该前缀的列举、获取和创建权限，禁用历史删除，另查生命周期。V1 面向实测支持条件创建的未开启版本控制的桶，单对象上限 5 GiB，无分片上传。不要对版本控制开启或暂停的桶假定同名写入会失败，见 [PutObject](https://www.alibabacloud.com/help/en/oss/developer-reference/putobject)。读写都会产生请求和传输成本。

## 项目流程优先

先查所属项目的文字指令、资源登记与同步工具。专用流程失败、资源归属不清或某个传输方向未配置时停止。CLI 不解释自然语言。项目可在授权路由内放置 `.agent-archive.yaml`，只允许下列限制字段。

```yaml
mode: fallback
managed_by: project-tools
exclude:
  - datasets/**
  - checkpoints/**
  - tests/**
```

mode 为 managed 时整个项目交回项目工具。fallback 的 exclude 接受项目相对路径，可带末尾 /**，同时阻止覆盖其内容的父目录整体操作。多级规则叠加，子目录不能放宽上级限制。策略文件本身不能随目录打包。未知字段、重复键、无效路径或软链接规则会阻止操作。项目不能指定存储、凭证或命令。

用户可在 config.yaml 顶层注册 experiment-helper 的只读适配器，无需改动该项目。

```yaml
projects:
  - root: ~/workspace/experiment-helper
    registry: experiment-helper
```

适配器读取 configs/paths.json 和三类资源的 resource.json，保护实际数据根、登记名称或别名对应的 outputs、登记链接，以及项目 configs、analysis、knowledge、tools 等目录。只比较路径，不调用项目脚本或使用项目远端。登记信息失效时阻止该项目内操作。外部数据根本身仍须独立遵守用户路由，不能靠项目登记扩大权限。未匹配规则的文件可通过 inspect 检查兜底资格，仍须确认备份授权。

inspect、archive、restore 目标、本地释放、事务恢复和受管资源操作共用路径检查。PROJECT_MANAGED 表示应转交项目，PROJECT_POLICY_INVALID 表示规则异常。project_policy.decision 为 fallback 时仍受用户策略和敏感文件保护。已有归档的只读查询、校验和索引重建不授予对项目路径的写权限。

## 操作顺序

```sh
agent-archive doctor --json
agent-archive inspect "$source" --json
agent-archive archive "$source" --reason "实验完成，保留原始轨迹供误差分析" --tag h2 --json
agent-archive verify "$id" --json
agent-archive status "$source.archive-ref" --json
agent-archive restore "$source.archive-ref" --to "$new_target" --json
```

变量 id 使用归档结果的 archive_id。doctor 只检查配置和后端初始化，不访问远端。inspect 的 blockers 含释放限制。status 核对提交和 Manifest，verify 完整回读。原件缺失时省略 --to 即恢复到 Ref 旁。目标父目录须存在。按 ID 恢复必须指定 --to。

```sh
agent-archive reindex --backend work-oss --json
agent-archive list --tag h2 --json
agent-archive restore "$id" --to "$new_target" --json
```

索引缺失时 reindex 枚举提交并合并记录，不恢复释放权限。SQLite 损坏时先保留故障库，再使用空白数据目录重建。保留原始 transactions 目录。后端名称与位置都须匹配原始配置。

## 登记资源并授权 Agent 管理历史

1. 在已有路由上运行 `agent-archive doctor --json`，取对应后端的 storage_ids 值。选定稳定的资源 ID 和唯一源路径。一个资源代表同一个持续维护的成果。
2. 用凭证管理器生成独立的高熵随机令牌，建议各 32 随机字节转十六进制。运行器向负责该资源的 Agent 注入 AGENT_ARCHIVE_MANAGER_TOKEN。需要最终物理清理时，向独立维护环境注入不同的 AGENT_ARCHIVE_MAINTENANCE_TOKEN。令牌不写入配置或命令行。可在对应环境计算摘要，维护环境把变量名换成维护令牌名。

```sh
python3 -c 'import os,hashlib; print(hashlib.sha256(os.environ["AGENT_ARCHIVE_MANAGER_TOKEN"].encode()).hexdigest())'
```

3. 在可信用户配置中追加以下映射，替换占位文本。省略 maintenance_sha256 将禁用最终清理。默认 allow_agent_prune 为 false。不同资源使用不同管理令牌，除非有意授权同一责任范围。

```yaml
resources:
  res_h2:
    source: ~/archive-fixture/work/h2
    storage_id: "<doctor 输出的 64 位十六进制指纹>"
    manager_sha256: "<管理令牌的 SHA-256>"
    maintenance_sha256: "<维护令牌的 SHA-256>"
    allow_agent_prune: true
    keep_last: 2
    min_age_seconds: 2592000
    trash_seconds: 2592000
    active_refs: []
```

4. 在新版本确实替代上一版时显式归档。独立实验使用独立资源。已登记的来源不可省略 --resource。只对授权范围内的历史版本执行 prune。

```sh
agent-archive archive "$source" --resource res_h2 --reason "已修正标注，替代上一版" --json
agent-archive history res_h2 --json
agent-archive pin "$id" --resource res_h2 --json
agent-archive prune res_h2 --dry-run --json
agent-archive prune res_h2 --json
agent-archive trash res_h2 --json
agent-archive untrash "$trashed_id" --resource res_h2 --json
```

pin 在 unpin 前持续保护。把已知依赖的快照 ID 填入 active_refs 可独立阻止淘汰。历史 Ref 仍可作为定位符，无法从文件存在性推断依赖。list 对受管资源会查询远端，仅展示有效版本。trash 展示回收站和未完成的清理。restore 可以读取回收站内容，untrash 才改变状态。历史版本被清理后，其本地 Ref 仅用于审计。

5. 只有维护环境使用以下命令。不会在后台自动执行。dry-run 给出当前策略下的候选，实际执行还要回读校验。清理会删除到期快照的提交、数据和清单，保留 Manifest 和日志。进入 PURGING 后不能撤销，中断后重新运行同一命令。

```sh
agent-archive purge res_h2 --dry-run --json
agent-archive purge res_h2 --json
```

OSS 管理写入另需读取版本控制状态。日常身份不要授予删除权限，维护身份才需要目标范围的删除权限。建议按责任域隔离后端前缀。CLI 令牌只是协作授权，无法限制可直接使用主账号密钥或修改可信配置的进程。不要将主账号密钥分发给 Agent。

### 授权范围内的本地原件释放

下列 evict 示例适用于项目级历史授权。evidence 由负责人根据任务完成记录和依赖检查填写。若只需备份或同步，请保留原件。recover 仅用于中断恢复。

```sh
agent-archive evict "$id" --intent cleanup --history-evidence "$evidence" --dry-run --json
agent-archive evict "$id" --intent cleanup --history-evidence "$evidence" --sealed --json
agent-archive recover --dry-run --json
agent-archive recover --json
```

--sealed 表示确认生产者已停写、无活跃依赖且接受单副本风险。还须有本机事务记录、当前 Ref、同一原件和完整回读。recover 可补写 Ref 或回滚尚未清理的隔离目录，绝不自动继续释放。遇到 RESTORE_TO_NEW_PATH 先 verify，再按 ID 恢复到新目录。遇到 ROLLBACK_CONFLICT 或 CHECK_RESTORE_TARGET_AND_STAGE 保留两处内容，核对日志记录的路径与远端，人工处理。不要把残余目录直接改回原名。无提交记录的旧事务仍会提示 RESTART_ARCHIVE。

### Agent 接入

仓库提供 [Skill](skills/agent-archive/SKILL.md)。需要全局发现时，在确认目标不存在后将 skills/agent-archive 目录安装到 ${CODEX_HOME:-~/.codex}/skills/ 下，确保新会话 PATH 找得到命令。其他运行器可使用同一份指引。安装不自动授权上传或释放。

详见 [验收记录与限制](docs/acceptance.md)。
