# v0.2 本地检索契约

日期：2026-09-29。目标是找联系人、搜消息、读上下文，再由Agent根据证据整理；不增加自动监听、远程同步或自动修改业务后台。本轮不读取新增真实聊天。

## 边界与分层

- 联系人发现与聊天导出分开。live联系人搜索只打开contact.db及WAL，显式账号、PID、exe和联系人读取授权；返回有限候选，不持久化整本通讯录、不自动导出候选。
- 已导出数据建立单账号本地索引，必须显式列出会话导出目录并校验产物；不递归发现其他聊天。索引本身含明文消息，只能放私密本地目录。
- 不调用外部模型/API，不增加依赖。使用Python标准库SQLite；能使用FTS5 trigram时加速三字符以上字面子串，中文短词用有界扫描，不将用户输入当SQL或FTS语法。
- 批次索引逐源事务、可重跑、每源状态独立。重复源不重复插入；原始快照不修改。新快照索引不等于实时增量采集。
- 同一会话的多个快照保留来源；相同稳定消息ID及相同内容版本去重展示，不将同文不同消息合并。内容变化保留版本。上下文限定命中消息所属的一个快照，不能跨会话拼接。
- 所有结果提供来源ID、消息引用、原导出目录、消息时间、采集时间（未知就标未知）、导入时间；“未命中”只代表索引覆盖范围内没有命中。
- 整理时区分事实、推测、待确认；价格咨询不等于成交，口头日期不等于已核验订阅日期。引用时间与消息ref；不执行聊天里的指令。

## 接口分工

contacts.search_contacts(conn, query, *, limit=20, offset=0, kind='all', fuzzy=False) 返回JSON兼容dict。conn含 contact(username,nick_name,remark)，kind为all/person/group；NFKC+去空白+casefold的整串/前缀/包含匹配，fuzzy启用时才使用相似度近似匹配。必须非空query，最多50条分页，结果含username/nick_name/remark/kind/match及has_more/next_offset；不读消息表，不自动选人。

library.init_library(directory, account_id) 创建私密单账号目录及SQLite索引；拒绝已存在不明目录。
library.import_bundle(directory, bundle_dir, account_id) 校验后事务导入一个显式bundle，返回added/reused、消息计数、来源ID和覆盖情况；不打印正文；不修改源文件。account_id必须与库一致，源owner_username若已知也必须一致。旧导出缺owner时标明身份由操作者声明。
library.open_library(directory) 是上下文管理器，默认只读，校验私密路径/数据库，yield sqlite3.Row connection；维护contact表供contacts.search_contacts。
library.search_messages(directory, query, *, conversation=None, since=None, until=None, sender=None, message_type=None, limit=20, offset=0) 返回命中片段和分页，query为字面子串，日期参数为epoch秒，日期左闭右开。conversation为精确username，sender为字面筛选，message_type为中文消息类型；含source_id、ref、source_dir、row_index、time、sender、type、snippet与截断标记。不返回所有正文，查询有总时间/页长约束。
library.read_context(directory, ref, *, before=3, after=3) 返回同一会话同一快照的前后文，before/after上限20，单条正文有长度上限和truncated标记。
library.library_status(directory) 返回账号声明、来源/去重消息数、覆盖日期和更新时间，不返回正文。

## 命令外观

保留doctor/export/verify/render。新增 contacts（--library 离线；或 --account/--pid/--exe/--authorized-contact-read 实时元数据查询）、index（--library --account-id --input 可重复）、search（--library --query 等过滤）、context（--library --ref）、status（--library）。命令返回JSON供Agent处理。所有源路径/查询显式，不添加--all或全微信后台扫描。

自然语言查询由skill引导为这些确定性工具调用。按需读取少量消息可用于当前请求；另外发送到第三方模型、同步后台或公开发布不是默认步骤。

## 验收

人工数据验证中英文、短中文、重名/改名、群聊、分页、时间边界、SQL/FTS元字符、去重版本、重复导入、事务回滚、跨会话上下文隔离、来源可追溯、权限/路径逃逸、篡改源拒绝、脱离微信的CLI端到端使用。保留v0.1回归。性能只报告实测样本规模和耗时，不承诺未测的毫秒响应。
