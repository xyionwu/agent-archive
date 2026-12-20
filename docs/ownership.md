# 任务意图与责任范围

从 0.7.0 起先做[四类判断](value.md)。本页新归档和 inspect 示例须按实际情况加上 --value 和 --value-evidence。已有 ID 的 evict 不重复上传，不接收这两个参数。

## 0.6.0 项目级历史资源

在用户私有 release.json 的单个责任策略中设置 `"project_history": true`。原有 owner_sha256、project 和 storage_id 仍生效。rules 可以是空数组。缺省情况下保留 0.5 的逐路径行为。项目模式下，未命中具体规则的项目内资源按通用安全检查判断。命中具体规则时仍需符合成员约束。多个策略同时命中会拒绝，精确授权和项目专管保护继续生效。

当前会话运行 `agent-archive doctor --json`，检查 history_projects 中的项目绝对路径和 release_policies 中的策略名。本设备将 ant-poc-history 绑定给指定的 POC 协调者 Codex 线程，范围为 ~/workspace/ant_poc_exp。新日期和新任务不需要增补规则。线程更换、运行器未传入身份或另行注入令牌时，检查实际匹配结果。不得手填他人线程 ID。

负责人应核对项目记录，确认任务已完成或产物已被替代，生产者和调度已停，后续读者已迁移。将可复核的任务编号、完成依据和依赖结论作为 --history-evidence 的值，最多 512 个可打印字符。只写不含凭证的说明。它由负责人提供，CLI 无法独立判明业务依赖。执行释放时依据写入本机事务，不追加到 OSS 清单。--reason 仍会写入远端。不得以年龄、文件名或磁盘紧张代替检查。

```sh
agent-archive doctor --json
agent-archive inspect "$source" --intent cleanup --value "$fact" --value-evidence "$basis" --history-evidence "$evidence" --json
agent-archive archive "$source" --intent cleanup --sealed --reason "$reason" --value "$fact" --value-evidence "$basis" --history-evidence "$evidence" --json
```

已有备份只执行以下流程。先核对归档 ID、路径、内容及当前 Ref。对每个快照分别核查，演练和实际执行均完整下载。

```sh
agent-archive evict "$id" --intent cleanup --dry-run --history-evidence "$evidence" --json
agent-archive evict "$id" --intent cleanup --sealed --history-evidence "$evidence" --json
```

新旧任务均要检查退出码和状态。缺少依据会出现 HISTORY_EVIDENCE_REQUIRED。命令行未提供清理意图时，普通备份依然保留本地原件。历史清单组和 SQLite 的额外参数按释放手册执行。

通用授权覆盖单个数据文件、同目录普通文件选择组和停写 SQLite。普通文件限 part 加数字、tar 分片、zip、tar、gz、tgz、zst、xz、bz2、bin、u32、parquet、arrow、jsonl、npy、npz、safetensors、pt、ckpt 和 log。保留项目根、目录树、未选择的文件、在线库、恢复材料和不明确的类型。仅原有明确成员授权允许将 manifest.json、SHA256SUMS 纳入对应选择组。

受保护名称、活动标记、项目内仓库的 Git 跟踪文件或无法核实的 Git 状态都会阻止项目级释放。普通数据文件的扩展名不能证明内容安全，责任人仍要检查压缩包、日志和数据库是否含敏感或仍在使用的数据。单独归档和恢复分片不授予删除整包的权限。不要改名、拆分策略或移除活动标记绕过检查。

## 备份或清理

下表为基础用法。项目级清理和预检按上一节加上 --history-evidence。具体规则授权和旧精确授权继续支持原有流程。

| 任务 | 命令 | 成功结果 |
|---|---|---|
| 只读检查 | `agent-archive doctor --json` | CONFIGURED，release_policies 列出当前身份的责任策略 |
| 预检 | `agent-archive inspect "$source" --intent cleanup --json` | 检查 release_basis、cleanup_eligible 和 blockers。仍需实际停写、占用及存储检查 |
| 只备份 | `agent-archive archive "$source" --reason "$reason" --intent backup --json` | REFERENCED，保留原件。省略意图时也走此流程 |
| 清理新产物 | `agent-archive archive "$source" --reason "$reason" --intent cleanup --sealed --json` | EVICTED，已发布 Ref、完整异址恢复验证并释放 |
| 已有备份演练 | `agent-archive evict "$id" --intent cleanup --dry-run --json` | DRY_RUN，不释放 |
| 已有备份执行 | `agent-archive evict "$id" --intent cleanup --sealed --json` | EVICTED，复用快照，不重新上传 |

两种意图都要先检查项目专用规则。用户只要求同步时，不得据此推断清理授权。清理需要用户已批准上传、单副本风险与清理范围，调用方确认生产者和调度已停、无活跃依赖。只读检查不证明未来无写入。选择组使用相同的 --select 或 --from-commit，停写库使用 --sqlite exact。commit.json 清单组执行时还需 --consumers-guarded，详见[释放手册](release.md)。在线库仅能备份。单个 OSS 对象最大 5 GiB。

清理使用同一条路径锁覆盖备份与释放，两个事务仍有独立状态。EXISTING_REF 时先核对 Ref、归档 ID、历史版本与源文件。旧备份仍需当前 Ref、本机 REFERENCED 事务、后端指纹、原件指纹和内容一致。只持有远端索引无法释放。每次显式清理（含演练）把快照下载到私有临时目录，核验清单、重读恢复内容、复查策略和原件。SQLite 还会检查恢复库。临时空间至少需要一个快照的大小及元数据开销。核算流量时把演练和执行分别计入。失败时先核对实际状态，部分清理中断按释放手册处理，不重复上传，不手删。

## 用户级授权

原有 release.json 的 storage_id、entries、project_managed 保留。新增可选 policies 数组。以下是单项结构示意。只由用户或获授权的安装流程配置，不能从项目文件自动授予权限。

```json
{
  "name": "project-history",
  "owner_sha256": "<运行器身份的 SHA-256 十六进制摘要>",
  "project": "/absolute/workspace/project",
  "rules": [
    {"type":"file","path":"archive/202612/part[0-9][0-9][0-9][0-9]"},
    {"type":"selection","path":"archive/run-[0-9]","members":["rows.gz","ids.u32"]},
    {"type":"sqlite-exact","path":"history/202612/*.sqlite"}
  ]
}
```

项目必须在授权路由之下。相对路径按段匹配，首段必须固定，禁止 **。文件限数据产物名称和扩展名。选择集只允许规则匹配的成员，manifest.json、SHA256SUMS 需逐名列入。拒绝整个目录递归释放、歧义规则、受保护名称、越界路径、在线库和项目专管内容。精确授权优先，策略不能放宽精确摘要约束。旧精确授权的独立 evict 命令保持兼容。责任规则要求显式 cleanup，0.5 新事务还检查已有的创建者绑定。0.4 旧事务没有创建者，只有被用户授予该路径和类型的负责人才能通过新策略接管。

Codex 默认读取运行器提供的 CODEX_THREAD_ID，摘要输入为 UTF-8 编码的 `codex:<线程 ID>`。其他脚手架可由可信运行器注入单独的 AGENT_ARCHIVE_RELEASE_TOKEN（至少 32 字符的高熵随机值），使用 `token:<令牌>` 的摘要，优先于线程身份。不要把令牌写入项目、共享启动器、命令行、归档理由或日志。缺少匹配身份时停止。名称、项目路径、Multica 显示名不授予权限。环境变量和用户私有配置只能约束遵守协议的同 UID 进程，不能抵御恶意冒充。需要强隔离时用独立系统身份或受信代理。

## ant_poc_exp 的 2026-12-17 旧批次

原清理会话先检查 doctor 中是否有 `ant-poc-history`，缺失时停止并报告运行器身份未匹配。读取项目内 `.docker-recovery/oss-1217-index.tsv` 和 `.docker-recovery/oss-1217-restore.md`。逐项核对原路径、ID、清单摘要，按 0.6.0 的已有备份流程提供历史依据并先小批演练。不要整目录清理。

- Docker 允许 20261217/0.tar 与 oss-1217-parts 下的 1、2 号 tar 分片。保留映射、校验清单、1.tar 和 2.tar 整包。
- 金融任务仅允许 MED-35、MED-38 的 oss-versions-1217/partNNNN。保留索引、恢复程序、candidates 和当前交付物。
- MED-35 的 15 个历史 QC 组限 v3 至 v13、v15、v17 至 v19 的三个附件。保留未选中的大 ZIP。恢复单个分片和完整重组验收是两个独立步骤，按项目手册验证重组后再批量推进。
- 未完成的 UPLOADING 记录不能用于释放。报告中区分逻辑大小、分片副本、原始整包与实测可用空间变化。
