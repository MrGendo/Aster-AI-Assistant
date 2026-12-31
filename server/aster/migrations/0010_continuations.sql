-- 只为明确加入后台队列的任务记录策略。原任务、审批和检查点结构不变。
CREATE TABLE IF NOT EXISTS continuations (
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    request_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK(kind IN ('local','planned')),
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL,
    ttl_minutes INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    next_run_at INTEGER NOT NULL,
    max_tokens INTEGER NOT NULL,
    model_calls INTEGER NOT NULL DEFAULT 0,
    checkpoints TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_continuations_due ON continuations(next_run_at, task_id);

-- 与终态在同一事务落库，服务被中断也不会遗漏或重复发送。通知只含编号和状态。
CREATE TRIGGER IF NOT EXISTS notify_continuation
AFTER UPDATE OF status ON tasks
WHEN NEW.status IN ('completed','partial','failed','cancelled')
     AND OLD.status NOT IN ('completed','partial','failed','cancelled')
     AND EXISTS(SELECT 1 FROM continuations WHERE task_id = NEW.id)
BEGIN
    INSERT INTO notifications(kind,text,ref_task_id,created_at)
    VALUES('task_done','后台任务 #' || NEW.id ||
      CASE NEW.status WHEN 'completed' THEN ' 已完成' WHEN 'partial' THEN ' 部分完成，请核对结果'
      WHEN 'cancelled' THEN ' 已取消' ELSE ' 失败，请查看任务详情' END,NEW.id,NEW.updated_at);
END;
