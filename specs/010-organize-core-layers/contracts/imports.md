# 兼容约定
保留 core、core.team、core.session、core.runtime、core.schemas、service、api 的公开使用方式，以及 SQLiteStorage 和消息总线的旧驱动入口。内部实现文件随分层调整，项目内导入、测试与示例统一迁移。无 HTTP、事件、SQL 表结构或模型提示变更。
