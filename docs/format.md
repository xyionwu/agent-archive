# V1 格式与验收计划

## 并发与超时

0.4.1 保持原有 Ref、索引、事务与 OSS 对象格式。并发保护限同一台设备、同一用户状态目录和遵守协议的 CLI。它不协调不同设备、不同状态目录、外部生产者或手写 OSS 操作。

| 操作 | 并发约束 |
|---|---|
| doctor | 只初始化配置和后端，不触碰事务锁，不探测网络 |
| inspect、shard-status | 可并行读，与重叠路径的恢复、释放互斥。SQLite 和生产锁仍有效 |
| archive | 重叠路径的归档互斥，同一资源不并发追加版本。普通检查可并行 |
| restore、evict | 保护恢复目标或原件，包含父子路径。同一快照可恢复到不同空闲位置 |
| list、status、verify、history、trash | 读取已发布状态，不保证多次查询得到同一视图。同一资源的淘汰等操作可能阻塞读取 |
| pin、unpin、prune、untrash、purge | 按资源串行，与依赖该资源的恢复和版本发布互斥 |
| recover、reindex | 含 recover --dry-run，独占维护锁。doctor 可继续执行 |

状态目录下的 lock 兼容旧版排他锁。新版普通任务共享，维护操作独占。locks/gate 仅在检查活动记录和登记时短暂独占。每个任务以 flock 持有独立的 .active 文件，进程退出后内核释放，下次登记清理失效记录。路径按 Unicode NFD 和大小写折叠保守比较。共用授权清单中同一生产锁的任务也排队。登记后重新解析锁范围，固定本次使用的输入 Ref。索引插入使用 SQLite 短事务，网络读写不占索引写锁。

命令可附加 `--lock-timeout 60`。默认 10 秒，0 仅尝试一次，最长 3600 秒。带随机间隔的退避仅限操作准入，不重试已经开始的事务，不保证先进先出，也不限制网络或 SQLite 执行时间。lock_wait_seconds 和 lock_attempts 给出等待时间及尝试次数。超时返回 BUSY 与 lock_conflict，其中 scope 为 path、resource、producer、maintenance、legacy 或 admission。能确认活动记录时提供 pid、operation，不输出其他任务的路径和参数。legacy 或短暂的 admission 冲突可能没有持有者信息。不要手删锁。SOURCE_BUSY、PRODUCER_BUSY 及 SQLite 自身的锁错误仍需按[释放手册](release.md)核对。

## 存储格式

0.2 扩展见[资源设计](resource-design.md)。受管快照的 Ref 和 Manifest 同时增加 resource_id、supersedes，首版前驱为空字符串。远端 v1/resources/<resource_id>/events/ 下按 16 位十进制序号写 JSON 文件，序号从 1 开始，previous 为上条记录字节摘要。ADD、PIN、UNPIN、TRASH、UNTRASH、PURGING、PURGED 为事件类型，added、trashed_at、until 为 Unix 秒。history 按首次登记顺序返回版本，current 表示最新登记，撤销不重排。历史操作返回 items，dry-run 的 count 和 logical_bytes 表示候选数量和逻辑体积。传输量字段不含资源日志请求。

按设计第 5 节布局。JSON 均为 UTF-8、键排序、紧凑分隔符、LF 结尾，Ref 使用 YAML 的 JSON 子集。inventory.jsonl 以 . 表示根，先父后子，mode 为八进制 0777 范围内的整数，mtime_ns 为 Unix 纳秒。对象键为归档内相对路径。提交记录绑定 manifest_sha256，manifest 绑定 inventory_sha256，文件逐个绑定 sha256。storage_id 绑定后端位置。校验链依赖受信存储，不提供签名。

1. M1 在独立 XDG 环境跨进程生成目录快照，移走原件后按 Ref 恢复，再丢弃本地状态按 ID 恢复，比较全树。
2. M2 在同一夹具注入崩溃、并发、源变化、配额失败和远端损坏，重复 recover 检查原件与隔离目录。
3. M3 使用独立授权前缀测试条件写、完整回读与索引重建，禁止清理远端。
4. M4 从无会话上下文的 CLI 按操作手册恢复。

## CLI JSON 契约

--json 输出单个 JSON 对象，成功返回 0，失败返回 1。schema_version 当前为 1。operation 表示命令，state 表示已到达的阶段，archive_id、ref_path 和 next_action 不适用时为 null。logical_bytes 表示文件内容大小。blockers 为限制或错误码数组。error_code 只在失败时出现。错误消息不转发原始 SDK 响应、环境变量或堆栈。

| 状态或错误 | 处置 |
| --- | --- |
| REFERENCED | 归档已完成，保留原件。后续 evict 失败时检查退出码 |
| COMMITTED | 已有提交证据，Ref 或索引仍可能待补写 |
| EVICTED | 已清空隔离内容。free_bytes_delta 为同盘可用空间差，允许负值 |
| RESTORING / RESTORED | 以退出码和目标路径共同确认发布结果 |
| POLICY_DENIED / INSUFFICIENT_COPIES / SEAL_REQUIRED | 保留原件，不放宽策略 |
| BUSY / SOURCE_CHANGED / TARGET_EXISTS | 等待已有操作结束，重新确认输入或选择空闲目标 |
| VERIFY_FAILED / NOT_FOUND / OSS_IO_ERROR / OSS_HTTP_* | 核查对象完整性、权限和可达性 |
| RECOVERY_REQUIRED | 检查 items 中的 action、source、quarantine、target 和 stage |
| NO_SPACE / QUOTA_EXCEEDED | 分别检查卷剩余空间与清单暂存预算 |

upload_bytes 和 download_bytes 计成功读写的有效载荷，不含列举、重试和 HTTP 头。elapsed_seconds 为进程内命令时间。peak_staging_bytes 是同时存活的清单或清理计划的最大逻辑长度，不含内存、原生对象后端、SQLite、事务、Ref 和最终恢复树。清单使用系统临时目录，按 1 MiB 块传输。按目录排序会在内存中保留该层文件名。恢复暂存位于目标同卷，最终树另行预检可用空间。
