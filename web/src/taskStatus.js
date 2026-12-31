// 运行中心、任务中心和对话卡片使用同一组状态和结束条件。
export const STATUS_TEXT = {
  pending: "待处理", planning: "规划中", executing: "执行中", awaiting_user: "等待确认",
  verifying: "验证中", completed: "已完成", partial: "部分完成", failed: "失败", cancelled: "已取消",
};
export const isTerminal = status => ["completed", "partial", "failed", "cancelled"].includes(status);
