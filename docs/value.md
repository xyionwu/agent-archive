# 0.7.0 资源的保留价值与清理顺序

先检查项目规则、用户意图和管理边界。只有清理任务才考虑释放。只要求评估时不上传、不删除。原生清理工具可以在没有 OSS 的情况下使用。分类由 CLI 提供建议，实际责任、依赖和保留义务由负责人核实。

| classification | 示例或依据 | 清理任务中的下一步 |
|---|---|---|
| DISPOSABLE | 已结束的临时任务、无留存要求的过期日志、有独立可靠副本且无需保留的文件 | 先检查删除授权和影响范围，再用项目原生清理流程回收并复核。不调用 archive 或 evict |
| ARCHIVABLE | 唯一结果、重建成本高、有明确复用或审计需要 | 先找现有备份，有当前 Ref 时复用 ID。新归档再核对权限、占用和恢复验证 |
| PROTECTED | 在用、敏感、受管理、身份不符或受保护的资源 | 保留，遵守专用管理流程。在线 SQLite 只可按明确备份意图获取一致快照 |
| REVIEW | 未知价值、依据不足、混合资源、结论冲突 | 保留并列明缺少的信息。不得自动归档或删除 |

## 提供依据

清理时逐项运行以下预检。根据文件类型另加 --select、--from-commit 或 --sqlite exact。

```sh
agent-archive inspect "$source" --intent cleanup --value "$fact" \
  --value-evidence "$basis" --history-evidence "$history" --json
```

--value 可重复。cheap-rebuild 表示验证过低成本再生，redownload 表示原版本仍可按合理成本取得，verified-duplicate 表示已验证独立副本与内容，temporary 表示任务结束后不再需要，expired-log 表示留存期限已过且无审计要求。高重建代价用 expensive，唯一性用 unique，需复用用 reuse，审计用 audit。明确要求备份该对象时可用 requested-backup，仅用于备份。active 优先保护，unknown 或相互冲突的价值事实转入 REVIEW。

--value-evidence 记录具体判断依据，如核对副本的摘要、重建方式与成本。--history-evidence 记录任务完结、停写和依赖迁移情况。各限 512 个可打印字符。CLI 不会验证自然语言陈述的真实性，也不自动检查下载地址或副本哈希。不得填写秘密。归档成功时价值依据保存在本机事务，--reason 则进入远端清单。

项目级新归档需要保留依据。临时、缓存、日志等名称仅触发核实，文件名和目录名不会单独产生 DISPOSABLE。未提供价值事实时，旧精确授权、具体路径授权和无临时线索的普通备份保留兼容行为。已有 Ref、选择组、数据库及整棵目录不建议作为单个可丢弃文件处理。混合目录应拆分评估。

## 阅读结果

inspect 返回 classification_reasons、recommendation、blockers。direct_delete_authorized 固定为 false。cleanup_eligible 和 estimated_reclaimable_bytes 只指归档释放，不能用它们判断直接清理权限或统计原生工具的释放量。USE_PROJECT_CLEANUP 表示停止归档，VALUE_REVIEW_REQUIRED 表示需要继续核实。权限、路径或占用错误优先处理，不能通过改名、伪造证据或直接删除绕过。

仅 ARCHIVABLE 且完成授权预检的新产物可走以下清理路径。用相同依据和相同选择参数再次执行。已有 ID 的流程见[责任与授权](ownership.md)。

```sh
agent-archive archive "$source" --intent cleanup --sealed --reason "$reason" \
  --value "$fact" --value-evidence "$basis" --history-evidence "$history" --json
```

清理报告按直接清理、归档释放、保护、待核实分列数量、逻辑大小、执行结果与依据。使用原生工具或 EVICTED 的实际结果计入已处理项。记录同一卷清理前后实测可用空间变化，避免重复累计并发写入、硬链接和副本。未执行清理的检查不能计为已释放。
