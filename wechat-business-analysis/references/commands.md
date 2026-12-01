# 命令与产物

在下例中把 `<skill>` 换成本整合 skill 的绝对目录（通常是用户安装目录中的 `wechat-business-analysis`）；示例的 `C:\PrivateData` 和账号路径可改为本机其他私密本地目录，无需特定盘符。参数内账号路径、PID、联系人均为示例占位，不要原样执行。只读导出需要微信已登录且相关材料在内存中；没有用户授权时只能做 doctor 或已获准输入的离线操作；从在线 AI 工具返回聊天正文也属于在线处理，须先确定获准的模型与数据范围。本人授权不替代平台许可，销售和使用条件见 [商业与数据处理边界](commercial-boundaries.md)。电脑端必须已有目标聊天记录；只在手机上且未存到电脑的记录暂不支持，不恢复缺失历史。

## 安装与依赖

解压后保留 `wechat-business-analysis` 文件夹完整结构。需要 AI 自动发现时，将该文件夹放进所用客户端的 skill 安装目录；也可让 AI 显式读取 `SKILL.md`，或直接运行脚本。不要把真实导出存进此目录。

先确认已安装 Python 3.12+ 64 位。以下示例创建独立虚拟环境，不修改全局依赖；环境目录可按需调整：

```powershell
python -m venv "C:\PrivateTools\wechat-business-analysis-env"
& "C:\PrivateTools\wechat-business-analysis-env\Scripts\python.exe" -m pip install -r "<skill>\scripts\requirements.txt"
& "C:\PrivateTools\wechat-business-analysis-env\Scripts\python.exe" -X utf8 -B "<skill>\scripts\wechat_history.py" doctor
```

下文 `python` 指该虚拟环境解释器；未激活环境时，将它替换为 `& "C:\PrivateTools\wechat-business-analysis-env\Scripts\python.exe"`。依赖为 cryptography、zstandard、psutil、Pillow，版本范围见 `scripts/requirements.txt`。在线 AI 处理方式由操作者按业务与组织规定选择，脚本不会连接模型服务。

## v0.2 查人、搜索、上下文

所有命令输出结构化JSON。无需修改微信客户端、启动HTTP服务或配置外部模型。索引是含明文消息的私密文件，不能与博客代码放在一起。

### 已有导出建立索引

```powershell
python -X utf8 -B "<skill>\scripts\wechat_history.py" index --library "C:\PrivateData\WeChatExports\library-本人账号" --account-id "本人的微信数据库username" --input "C:\PrivateData\WeChatExports\某次导出\conversation-甲" --input "C:\PrivateData\WeChatExports\某次导出\conversation-乙"
python -X utf8 -B "<skill>\scripts\wechat_history.py" status --library "C:\PrivateData\WeChatExports\library-本人账号"
```

`--input` 指包含chat.json、chat.html、chat.md和verification.json的会话目录，不是任意JSON，也不是批次根目录。一次最多50个显式目录，不递归寻找聊天。初次新建库，后续重复运行index导入其他快照；单源失败不回滚其他成功来源。退出0全成功、2部分失败、1全部失败。

status保留全库汇总，但来源明细默认只返回20项，可用 `--limit`（最多100）及返回的next_offset分页，避免把大量来源元数据一次塞入模型上下文。索引SQLite格式为v2；此前开发试验的v1索引不是正式v0.1产品能力，不能直接混用，需在新目录重建。

每个库只属于一个 `--account-id`，这里是自己的账号，不是对方联系人。新导出携带owner_username供比对；旧导出缺少此字段时只能记录“操作者声明”，不能凭文件名验证账号归属。

### 模糊找联系人

```powershell
python -X utf8 -B "<skill>\scripts\wechat_history.py" contacts --library "C:\PrivateData\WeChatExports\library-本人账号" --query "Plus" --kind person --limit 10
```

默认支持规范化后的完整/前缀/包含匹配。近似拼写加 `--fuzzy`，近似比较要求规范化后至少4字符，短名字仍可包含匹配；不支持拼音转写或按业务语义自动识别人。`--kind` 可为all/person/group。返回候选及username，不自动读取他们的消息。多候选先确认；分页按返回next_offset继续，不一次取整本通讯录。单页最多50、offset最多1000；过宽查询应加关键词或类型缩小范围。

离线contacts仅涵盖已经导入的会话。若需要在当前微信联系人中找人，需用户对该账号联系人元数据的明确授权：

```powershell
python -X utf8 -B "<skill>\scripts\wechat_history.py" contacts --account "C:\WeChatData\wxid_example_abcd" --pid 12345 --exe "C:\Program Files\Tencent\Weixin\Weixin.exe" --authorized-contact-read --query "Plus" --limit 10
```

实时模式仅解密contact.db及其WAL，不打开消息分片；不写出完整联系人库。进程内存方法与export相同，但联系人搜索的授权不等于候选聊天导出的授权。`--library` 与 `--account` 互斥。

### 搜索消息与查看上下文

```powershell
python -X utf8 -B "<skill>\scripts\wechat_history.py" search --library "C:\PrivateData\WeChatExports\library-本人账号" --query "报价" --conversation "已确认的username" --since "2026-09-01" --until "2026-10-01" --limit 10
python -X utf8 -B "<skill>\scripts\wechat_history.py" search --library "C:\PrivateData\WeChatExports\library-本人账号" --query "报价" --conversation "已确认的username" --since "2026-09-01" --until "2026-10-01" --limit 10 --offset 10
python -X utf8 -B "<skill>\scripts\wechat_history.py" context --library "C:\PrivateData\WeChatExports\library-本人账号" --ref "上一步返回的ref" --before 3 --after 3
```

conversation省略时检索该库所有已导入会话，不会搜索未导入的真实微信聊天。可增加 `--sender` 或 `--message-type "文本"`。正文查询按NFKC及大小写折叠后的字面文本匹配，例如pro可命中Pro；不执行SQL、正则或FTS表达式。多个概念由Agent分开检索并按ref汇总。日期区间仍为左闭右开，北京时间为缺省时区。search单页最多100、offset最多10000，关键词最多128字符；大范围查询应按日期或会话分段。

search返回片段与出处，context读取同一快照内的前后文，前/后各最多20条；内容达到上限会标记truncated。不要忽略截断标记。来源时间未知就保留未知，不能用index时间伪装采集时间。具体整理准则见 [检索与整理](retrieval.md)。

search按可解析的消息时间倒序，不是按语义相关性排序。has_more为true时，用返回的next_offset继续同条件分页（上例第二行仅演示offset=10），或收窄关键词/时间；不能仅看第一页就断言没有更早相关记录。时间未知的消息排在后面。

v0.2不自动增量采集或监听。需要最新消息时export到新目录，再index；此前已索引的快照仍保留。导入相同快照不重复增加记录；同文不同ID的消息不合并，内容变化作为不同版本保留。旧消息没有稳定ID时不猜测跨快照去重。

## 命令

```powershell
python -X utf8 -B "<skill>\scripts\wechat_history.py" doctor
python -X utf8 -B "<skill>\scripts\wechat_history.py" doctor --account "C:\WeChatData\wxid_example_abcd" --pid 12345
python -X utf8 -B "<skill>\scripts\wechat_history.py" export --account "C:\WeChatData\wxid_example_abcd" --pid 12345 --exe "C:\Program Files\Tencent\Weixin\Weixin.exe" --conversation "明确的联系人备注" --output "C:\PrivateData\WeChatExports\run-新的时间戳" --authorized-local-read
```

同一个 export 可追加 `--conversation "精确群名"`；最多 50 个显式选择。没有列出全体联系人的命令，没有 `--all`。

username 优先按原值精确匹配。备注/昵称按 Unicode NFKC、去空白及大小写规范化后做整串匹配，不做包含或模糊匹配；规范化后出现多个候选仍拒绝选择。

日期例：`--since "2026-09-01" --until "2026-10-01"` 导出整个9月，结束日期不包含。也可使用带时区的 ISO 日期时间。明确本人数据库 username 时可使用 `--owner`；脚本只对 `wxid_…_四位十六进制后缀` 的账号目录推导用户名，其他目录命名需要显式 owner。

添加 `--media images` 会尝试目标会话本地图片缓存及可直接定位的视频；没有在线下载或格式转换。图片密钥需至少两份不同目标缩略图独立验证，不足时仅报告限制。

相同参数加 `--resume` 续做未完成会话，保留旧成功快照。已完成但想获取新消息时使用新输出路径。partial 结果视为已交付的有限快照，不在 resume 中自动补齐；补齐附件也用新 run。

第一次成功解析会话后，读取消息前即把唯一 username 固定在 manifest。以后重试按该ID进行，不会因昵称/备注被别人使用而换人；固定ID已不存在时停止。完成项也会核对导出文件里的会话ID。旧的无身份绑定 manifest 不作为已验证恢复依据。

```powershell
python -X utf8 -B "<skill>\scripts\wechat_history.py" verify --input "C:\PrivateData\WeChatExports\run-示例\conversation-…"
python -X utf8 -B "<skill>\scripts\wechat_history.py" render --input "C:\PrivateData\WeChatExports\已有会话\chat.json" --output "C:\PrivateData\WeChatExports\重新排版-新目录"
python -X utf8 -B -m unittest discover -s "<skill>\tests" -v
```

render 接受本工具以及首轮单联系人脚本的 JSON，只重新生成文字展示；忽略输入的附件路径，不操作原文件。verify 兼容首轮校验清单。

## 输出

每个批次一个 `manifest.json`，每个会话一个不可覆盖子目录，含 `chat.html`、`chat.md`、`chat.json`、`verification.json` 和可选 `media/`。HTML 仅引用同目录媒体，不加载外部资源/脚本；将整个会话目录拷贝才能保留图片。

JSON 消息包含稳定 `id`（会话、消息分片、本地ID哈希）、server_id、时间、发送方、方向、类型、正文、媒体状态。重复 server_id 保留并计数，不按相同文字去重。完整性报告包含每库认证/哈希、时间筛选账本、未知发送方、文件哈希。

状态：completed 表示所选范围的消息导出完成，不等于手机完整历史；partial 表示存在未知发送方、未解析正文、会话表缺失或请求的附件不全；failed 表示该范围失败。中断留下 `.pending-*` 只用于诊断，不能当最终交付；恢复产生新尝试，不覆盖中间残留。`.run.lock` 表示可能有任务正在写入，确认进程已结束再处理过期锁，不在运行中删除。

## 常见错误

| 错误码 | 下一步 |
|---|---|
| explicit_local_read_authorization_required | 核对用户对本人账号、会话和只读内存方法的授权 |
| ambiguous_contact_use_exact_username | 获取唯一微信数据库username；不要猜同名用户 |
| selected_process_not_running | 重新确认当前微信主进程PID |
| source_validation_or_format_failed | 可能是版本/密钥/页面/WAL不兼容；停止，不使用损坏快照 |
| bounded_operation_timeout | 达到时间上限，保留失败；不无限重复扫描 |
| resume_configuration_mismatch | 参数与原任务不符，使用新的输出目录 |
| artifact_integrity_mismatch | 文件已变更或损坏，不能复用为已验证成功 |
| record_limit_exceeded_narrow_time_range | 缩小日期范围分批导出，每批保留时间账本 |
| private_acl_setup_or_check_failed | 输出权限不符合私密要求；先修正新输出位置，不带着宽松权限写聊天 |

正常完成退出0，有限/部分结果退出2，失败退出1，中断退出130。argparse 参数错误也退出2，因此使用结构化 stage/state 判断是否生成了 partial 结果。
