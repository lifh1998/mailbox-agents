export const jobLabels = {
    waiting_user_input: "待回答", waiting_assistance: "等待协助",
    queued: "排队中", running: "进行中", waiting_approval: "待审批", cancelling: "停止中",
    succeeded: "已完成", failed: "失败", interrupted: "已中断", cancelled: "已停止",
};

export const terminal = new Set(["succeeded", "failed", "interrupted", "cancelled"]);
