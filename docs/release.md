# 0.4 单 OSS 副本、分片和 SQLite

0.5.0 沿用本页的精确授权和分步事务。新增的责任策略需要显式清理意图，历史备份与批量操作见[责任范围和任务意图](ownership.md)。

归档与释放仍是两个事务。旧版 Ref 和索引可读。仅本机有完整事务的当前快照可用于释放。不要手工删除原件或将测试开关用于生产。OSS 回读和恢复会产生下载流量。一个存储位置无法防止高权限主体误删、密钥泄漏或将来新增的生命周期规则。

## 授权

用户 config.yaml 顶层设置 `release_scope: release.json`。允许的路由需设置 allow_evict 为 true，required_verified_copies 为 1，verification 为 full_readback_sha256。默认不开放。与 config.yaml 同级的 release.json 为用户私有普通文件，权限 0600，结构如下。以下是占位示例。

```json
{
  "version": 1,
  "storage_id": "<doctor 中的后端指纹>",
  "entries": {
    "/absolute/shards/000": {
      "type": "selection",
      "files": {"ids.u32": "<sha256>", "rows.gz": "<sha256>", "terms.gz": "<sha256>"},
      "commit_sha256": "<commit.json 原始字节摘要>",
      "locks": ["/absolute/state/scan.lock"]
    },
    "/absolute/history.sqlite": {"type": "sqlite-exact", "sha256": "<sha256>"},
    "/absolute/history.bin": {"type": "file", "sha256": "<sha256>"}
  },
  "project_managed": ["/absolute/pool.sqlite"]
}
```

只授权逐项匹配的绝对路径、类型和摘要。没有目录递归释放授权。通用选择集省略 commit_sha256。locks 列出现有生产者的 flock 文件，须能获得全部非阻塞排他锁。project_managed 保护项目证据及其覆盖目录，并与项目规则叠加。凭证、普通 OSS 归档权限和可重建的远端索引均不能代替释放清单。此机制只约束遵循 CLI 的调用者。

释放前核对项目归属、用户对内容和目的地的上传授权、停写和依赖证据。临时目录和恢复目的卷需有空间。先用一组做异址恢复比对，之后再按组执行。evict 每次重查授权、Ref、事务、后端、版本状态与生命周期，重新完整回读并比对原件。未开启版本控制且未发现命中前缀的自动过期规则才允许继续。OSS 账号需有 GetBucketVersioning 和 GetBucketLifecycle 查询权限。缺失权限、占用、硬链接、变化、校验错误或需要两个副本均停止。生产环境需要 lsof 和支持 POSIX 锁的本地文件系统。

## 选择性归档

对同一目录的直接普通文件重复传入 `--select 文件名`，或用 `--from-commit` 读取 commit.json 的 files 映射，每个值为 [字节数, SHA-256]。每组最多 256 项，Ref 和 Manifest 仍受 64 KiB 限制。快照只含所选文件，未选文件和 commit.json 留在原位。独立保存 commit.json 的备份是项目的责任。每组一个快照，Ref 位于目录旁，如 shards/000.archive-ref。不会给每个文件创建单独 Ref。

```sh
agent-archive inspect "$group" --from-commit --json
agent-archive archive "$group" --from-commit --reason "$reason" --json
agent-archive restore "$id" --to "$unused_review_dir" --json
agent-archive evict "$id" --dry-run --json
agent-archive evict "$id" --sealed --consumers-guarded --json
agent-archive restore "$group.archive-ref" --json
agent-archive shard-status "$group" --json
```

最后两步仅在需要恢复时执行。按组 Ref 原位恢复时，目标目录可存在，但必须没有任一待恢复文件，原清单摘要也必须匹配。异址恢复用空闲的新路径。发布多个文件依赖逐件无覆盖改名，不能保证不遵守锁的其他进程看到原子切换。隔离后核对全部文件再开始清理，遇到占用或变化停止。recover 只对完整可验证的未清理组尝试回滚。CLEANING 中断后保留现场，先按 ID 恢复到新目录，逐个比对，不能直接把残缺隔离目录改回原名。

## conservative 旧入口

旧 scan.py 看见 commit.json 会直接跳过，groups.py 和 long_rows.py 依赖 rows.gz。保留原始脚本和证据摘要，不能把 commit.json 的存在当作分片可用。先停用旧入口或让任务启动器在同一项目互斥协议下执行以下检查，失败时禁止继续。不要直接运行未加保护的旧脚本。

```sh
agent-archive shard-status "$shards" --count 168 --json
```

该命令逐组读取并核验，首次异常即停止，报告 shard。只有退出码 0 且 LOCAL 可复用。ARCHIVED 表示原位只剩匹配清单与 Ref，仍须恢复。PARTIAL、摘要错误或其他异常都需核查。--consumers-guarded 是调用方对入口保护已落实的声明，CLI 不会去改写或拦截其他项目脚本。工作区中 scan、groups、pipeline、long-candidates 的现有锁由释放清单指定。日常检查不能替代项目级互斥。

## SQLite

```sh
agent-archive inspect "$db" --sqlite exact --json
agent-archive archive "$db" --sqlite exact --reason "$reason" --json
agent-archive evict "$id" --dry-run --json
agent-archive evict "$id" --sealed --json
```

exact 仅处理停写的 .db、.sqlite、.sqlite3 文件。主文件须可获得排他锁。额外进程持有 SQLite 锁区的 POSIX 写锁，避免在哈希读取关闭文件时提前释放锁。拒绝非空 WAL、回滚日志、其他可见打开句柄和不支持的文件元数据。核对主库及边文件的身份、时间、大小和摘要。允许已停用库旁的空 WAL 和闲置 SHM，隔离后保留这些边文件并返回 retained_sidecars，不上传边文件，不主动执行 checkpoint 或改变源库日志模式。恢复要求目标及其边文件均不存在。验证原字节摘要、integrity_check、foreign_key_check、schema 摘要、user_version 和 application_id。若历史库本身违反外键约束，不自动放宽检查。

```sh
agent-archive archive "$db" --sqlite online --reason "$reason" --json
agent-archive restore "$id" --to "$new_db" --json
```

online 使用 SQLite Online Backup API，读取一个已提交的一致视图，输出独立数据库，备份等待上限约 600 秒。只读连接仍可能由 SQLite 管理共享内存。payload.sha256 对应备份文件，不承诺与原主库物理字节一致。在线库随后可以继续写入，这类事务永远不能用于释放。需要保留原 SHA 的库只走 exact，先正常停写，不能以改名、删 WAL 或复制主文件代替。备份需额外的系统临时空间，单对象上传上限仍为 5 GiB。

## 验收与限制

本地运行 `python3 -m unittest discover -s tests -v`。tests/oss_release.py 是显式云端合成测试，使用新的 agent-archive/smoke/ 随机前缀和临时授权范围。不会使用生产数据。它会产生少量持久远端对象。

普通文件和数据库的检查都无法证明所有未来依赖已解除。lsof 仅能检查当前可见进程。停写、禁用调度和对未遵守锁的消费者的防护仍由负责清理的 Agent 核实。不能在生产者持续重开文件、存在内存映射写入或不可信同 UID 并发修改时释放。
