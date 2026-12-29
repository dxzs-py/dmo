"""审批模块 Redis key 常量（单一真相源，Task 10.4）。

集中管理审批流程中所有 Redis key 前缀与 TTL，禁止在其他文件重复定义。

锁常量（SET NX EX 原子获取 / DEL 释放，均带 TTL 防死锁）：
- APPROVAL_LOCK_PREFIX：审批操作锁（防止并发 resume/timeout 同一审批）
"""

# 审批操作锁
APPROVAL_LOCK_TTL = 300
APPROVAL_LOCK_PREFIX = "approval:lock:"
