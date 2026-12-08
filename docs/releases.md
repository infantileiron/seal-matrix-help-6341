# 变更发布

导入采用按记录单调递增的序列号。同序列重放只允许内容完全相同。撤回使用 withdrawn=true。
把一页的 ceiling 和返回的 after 带到下一页，可以稳定遍历一次相同的草稿输入区间。

线上返回 generation、revision 和 snapshot，可复核实际使用的发布、策略和文档快照。
预览在同一事务上读取草稿输入和策略。发布可以比较 expected_high_water、expected_checksum 或 expected_preview_checksum。
同时指定 examples 和 require_match=true 时，发布要求每条业务样例命中预期首条结果。
发生写竞争时，先读当前发布，再由操作人决定是否重新提交。

回滚使用目标历史版本的成员范围，在里面使用现行记录和现行策略。已撤回的数据继续保持撤回。

可观察查询把命中结果挂到当时的 generation。回执只接受实际曝光的条目及同一身份，重复事件计一次。

## 读取一致性

- 一次搜索在单个读事务里固定线上 generation、revision、snapshot 和记录集合，之后只对这份不可变副本求值；期间提交的补录、撤回或发布不会混入本次答复。
- 每个发布版本编译一次索引并按 (generation, revision, checksum) 共享，仅保留最近两个版本；相同快照的并发冷查询合并为一次构建，不同快照各自独立。
- 曝光写入在查询固定快照之后单独提交，只把命中挂到当时的 generation。

## 发布失败

- 发布校验或快照校验失败时事务回滚，线上指针不移动，旧版答复继续可读（同一 generation/revision/snapshot）。
- 回滚同样生成新的 generation，历史答复不被复用为新版答复。

如果导入草稿或回滚后的在线成员范围与输入不一致，业务操作返回版本冲突。发布员明确发布后，业务操作才会继续。
