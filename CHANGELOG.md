# 更新日志

> 版本改动记录。完整功能说明见 README。

## 2.3.8 — 2026-12-09

拿一台干净的机器实测 2.3.7，从「装完就离线」一路挖到「面板聊不了」，七处都修了。
这次改动**动了 main.py，exe 重打了** —— 升级包和成品包都得换。

### 修复

**面板里跟她说话恒 500（最严重）**

`/api/chat/her` 一进函数就 `NameError`，15ms 就返回 500，只有非置顶会话走的 `/api/chat/send` 是好的。

- 根因：`look_intent` / `_grab_screen_shot` / `_screen_desc` 三个函数从桌面版分叉到发行版时，
  调用留下了、定义丢了。整个 payload 里 `grep` 都找不到
- 补回：抓主屏 → 长边缩到 1568 → 存 `data\state\`，另用 ctypes 取前台窗口标题；
  她这一轮沉默时兜底说一句「我看了，你屏幕上这会儿开着 XXX」
- `look_intent` 只认 20 个明确说法，超过 80 字的粘贴文本直接判否，不会每句话都截屏

**配好了还是离线，必须重启整个程序**

桥接 `main()` 发现配置不齐就 `return`，进程直接没了；面板保存 `.env` 只是写文件，拉不起来。

- 改成每 5 秒重读一次 `.env`，齐了自动往下走，`bridge.log` 里能看到
  `[idle] 还差：…` → `[idle] 配置齐了（等了 N 秒），继续启动`
- 面板的 `_set_env()` 写完还会直接调 `bridge.refresh_env()`，把「最多 5 秒」缩到立刻
- 附带好处：事件循环一直活着，面板里跟她说话不会因为 `LOOP is None` 被 503

**面板显示在线，她却在复读「我还没拿到模型 key」**

- 启动门闸 `_cloud_key_ready()` 认模型链，聊天入口 `ask_llm()` 只认 `.env` 的 `DEEPSEEK_API_KEY`
- 两处抽成同一个 `_key_ready_in(env)`：主槽 / 归档槽 / 模型链条目，任一有就算配好
- 和实际发请求的 `_chat_guarded()` 口径一致了 —— 它本来就是「链上有条目就走链」

**QQ 登着也连不上，3000 / 3001 从来没监听**

- NapCat 初次运行给的 `onebot11` 配置是空数组：`httpServers: []`、`websocketServers: []`
- 包里又没带这份模板（2.3.4 说保留的那份，实际没出现）
- 新增 `agent\qq-bridge\napcat_cfg.py`，谁拉起 QQ 谁就在拉之前补一次：
  扫 `_installer\NapCat*.Shell\versions\*\resources\app\napcat\config`，
  补 3000(HTTP) / 3001(WS)，都绑 `127.0.0.1`、`messagePostFormat: array`，
  同时写 `onebot11.json` 当新账号模板；幂等，改之前留 `.bak_dfy`
- 接在两条路上：壳程序拉起前、面板「重新登录」

**发一条消息要等半分钟**

- 嵌入模型只有 0 字节 `.incomplete`，每次检索都去下载，等满 20 秒超时才放弃
- 现在超时一次就冷却 5 分钟，冷却期内直接当没搜到、先回话；那次超时的线程还在后台继续下
- 日志从 `[warn] 记忆检索跳过:`（空的）变成说清原因的 `[recall] 检索 20 秒没回来…`

**两个藏起来的崩溃**

- `_draw_fail_reply` 被调用两次、从未定义 —— 画图失败那一刻必 `NameError`，整轮崩。已补
- `delete_note` 成功分支漏了 `return`（返回 `None`），那两句被误粘到了 `set_public_identity` 末尾。
  已移回

**她离线期间的消息补不回来**

- 新版 NapCat 的 `get_friend_msg_history` 要 `message_id` / `message_seq`，
  只给 `user_id + count` 会回「消息undefined不存在」
- `fetch_recent()` 改成两种参数各试一次，新旧 NapCat 都能补

**安装时没建成「开机自动登录 QQ」的计划任务**

- 建任务失败时把 `schtasks` 两种方式的报错原文写进 `agent\data\logs\install.log`
- UAC 被点「否」时，安装器不再默默用普通权限装完，而是当面说清：
  建不了计划任务、普通权限拉 QQ 会崩在 QQNT.dll，建议右键以管理员身份重装一次

### 还没做

- **嵌入模型没打进包**：`bge-small-zh-v1.5` 90MB + reranker 561MB，加进去包会从 776MB 涨到 1.4GB。
  这次只修了「等太久」，没修「模型没装」。要彻底解决得定包体策略
- 计划任务没建成的根因在权限，代码只能把失败说清楚，替不了「以管理员身份运行」

## 2.3.7 — 2026-12-08

在线更新、问题反馈，外加几个从 2.3.6 一直带过来的老问题。

### 新增

**在线更新（设置 → 更新）**

以后升级不用再重新下载整包。

- 启动 60 秒后**静默**查一次清单，有新版本只在侧栏「设置」上点个红点，不弹窗、不占带宽；点了「下载并更新」才开始下
- **只下变了的文件**：从 2.3.6 升上来是 4.27 MB，不是整包
- 清单带 **Ed25519 签名**，每个文件单独核对 sha256，对不上就不装
- 覆盖前把旧文件备份到 `agent\data\update-backup\<旧版本>\`，设置页可一键回滚
- 换主程序时先改名再写新的，失败自动还原
- **永远不碰** `agent\data`、`.env`、记忆库、相册
- 包分三种：`core-<版本>.zip`（增量）、`corefull-<版本>.zip`（跨版本 / 本地被改坏）、`exe-<版本>.zip`（主程序变了才出）；文件名带内容哈希，避免 CDN 旧缓存给错字节
- 更新源可选：Gitee → Cloudflare R2 → jsDelivr → GitHub，**版本优先、同版本才看源顺序**，选中的排第一、其余兜底
- 接口：`GET /api/update/check|progress|sources`、`POST /api/update/start|rollback|sources|import`

**拖拽导入补丁**

更新卡底部一块虚线区，把 `dfy-update-*.zip` 或任何 `core-*.zip` 拖进去就装。
文件从 QQ 群、网盘、U 盘拿的都行 —— 验签 + 逐文件哈希通过才落地，不认识的包直接拒。
（单个包没有清单时，用面板上已验签的清单按哈希反查归属。）

**问题反馈**

设置 → 问题反馈，QQ 群 **1139501911**，群号点一下就能复制。更新下不动、想要整包，群文件里都有。

### 修复

**装完第一次打开，面板一片红（离线 / 缺 Key / 模型链全「待用」）**

安装包不带 `.env`（Key 和 QQ 号不该跟着包走），桥接按「还没配置」待机是设计如此，以前却显示成故障。
现在顶栏是「**待配置**」而不是「离线」，桥接心跳和语言核心写「等配置」，首页多一张「三步就能聊上」的引导卡，点按钮直接跳到对应设置卡。
桥接自己会把「还差什么」写进 `agent\data\bridge.idle`，面板照着显示。

**只配了模型链、没往 `.env` 塞 key 时桥接起不来**

启动门闸以前只认 `.env` 的槽位（主槽 + 归档槽）。现在模型链上有开着的条目也算配好。

**设置页跳转不切卡**

首页引导卡和更新卡里的跳转按钮点过去是空白 —— 设置页一次只显示一张卡（靠 `.on`），而 `gotoSetup()` 只做「展开 + 滚动」，从没切过卡。现在先按 fold 找索引、调 `showSetting()` 再展开。

**两个残留的 `.bak_235` 被打进更新包**

`agent\memory\ui\app.py.bak_235`、`static\index.html.bak_235` 是 2.3.6 留下的旧备份。更新白名单对 `agent/memory` 是全递归，会把它们写进每个用户的安装目录。
已删除，并在打包脚本里排除 `.old/.tmp/.swp`、名字含 `.bak`、以 `~` 结尾的文件；清单的 `removed` 会带上这两个路径，老机器升级时自动清掉。

### 改动

- 安装包构成调整：下载 **776 MB** / 解压约 1.0 GB / 装完约 2.1 GB
- 安装器界面只显示版本号，装完照提示走即可
- `/api/version` 同时返回版本号与构建日期

## 2.3.6 — 2026-12-06

首页立绘可换、全站图标换新。

### 新增

**设置 → 首页立绘**

可以上传自己的图替换首页左边那张立绘，也能一键「恢复默认」。

- 上传按 **9:16** 居中裁切、最长边缩到 1400 px，20 MB 以内，最短边不小于 200 px
- 存 `agent\data\state\portrait.png` —— 属于数据区，记忆打包会一起带走，重装不丢
- 接口：`POST /api/portrait/upload`、`DELETE /api/portrait`、`GET /portrait`

### 修复

**立绘位比例与图片不一致，导致「要么裁边、要么留缝」**

立绘区宽度原来是面板宽度的 32%，高度由右侧内容撑开，比例在 0.48～0.65 之间漂；
而图片是 0.5625（9:16）。两者不一致时：

- `object-fit: contain` → 装不满，上下或左右留一条（垫底是模糊版，看着像"缝"）
- `object-fit: cover` → 铺满了，但必然裁掉边缘（竖图会被切脚）

现在改成「比例锁 9:16 + 宽度跟着右侧内容高度反算」：页面底部 `__fitPortrait()` 把列宽
临时置 0 量出 `.home-profile` 的自然高度，再按 `H × 9/16` 写回 `--pw`（3 轮内收敛），
于是容器比例恒等于图片比例 —— 图片只做等比缩放，零裁切、零留缝。窗口 resize、
右侧内容变化、从别的页面切回首页都会重算。

纯 CSS 做不到这件事：高度依赖右侧内容、宽度又该由高度反算，是循环依赖，
浏览器会退化成图片固有宽度。之前试过，窄窗口下会把立绘放大到 900 px。

### 改动

- **全站图标换新**：ICO 走 9 档尺寸（16/24/32/40/48/64/128/256…），**每档单独描圆角**
  （4 倍超采样），不是缩一次再蒙遮罩 —— 否则 16×16 会糊成方块。同步到 exe 内嵌、
  托盘、桌面/开始菜单快捷方式、面板头像、`<link rel="icon">`
- **去掉立绘位的压暗渐变**：原来 `.home-portrait:after` 从 46% 起压到底部 62% 黑，
  那是深色主题时代给白字标题垫底的，现在立绘是亮色画，会把下半张压得发闷
- **安装器版本号不再写死**：`installer.py` 里 `APP_VERSION` 原为常量 `"2.3.3"`，
  2.3.4 / 2.3.5 的安装器界面都显示 2.3.3。改为运行时读 `payload\VERSION`

### 说明

改动集中在 `agent\memory\ui\app.py` 与 `static\index.html`（运行时从磁盘读取），
所以换包后重启即生效；主程序 exe 本次只为内嵌新图标重打，逻辑未变。

## 2.3.5 — 2026-12-06

修「模型配好了，面板却说没填 Key、而且一直离线」。

### 修复

**桥接因 key 落在归档槽位而整体待机**

`_apply_key()` 有个条件：保存 key 时如果 `DEEPSEEK_BASE_URL` 还停在魔搭或本地地址，
主槽 `DEEPSEEK_API_KEY` 不写，key 只落到归档槽 `CLOUD_API_KEY` / `CLOUD_LXX_WTW`。
而 `bridge.py` 的启动检查只看主槽，于是判定「配置未完成」直接 `return`。

一个空主槽引出四个症状：

| 表现 | 原因 |
|---|---|
| 首页「没填 Key」 | `d.key` 只读主槽 |
| 状态一直「离线」 | bridge 没跑，`bridge.heartbeat` 不更新 |
| 模型链全显示「待用」 | bridge 从没成功调过模型，`state/model_active.json` 不存在 |
| 设置页却能测通、能选 | 模型页扫全部 5 个槽位，任意一个有 `sk-` 就认 |

### 改动

- `bridge.py` 新增 `_cloud_key_ready()`：主槽有值（`sk-` / `ms-` / `ollama`），
  **或**任一归档槽有 `sk-` / `ms-`，即算配置完成；启动日志分别说明缺什么
- `app.py` 首页 `d.key` 改用 `_has_key(env, "sk")`，与模型页同一口径（本地 ollama 也算可用）
- `index.html` 模型链菜单在 `act.name` 为空时插一句说明
  「桥接还没跑起来，所以没有「在用」标记」

这三处都在主程序 exe 的 hiddenimports 里，**必须换包才生效**，重启旧程序没用。

## 2.3.4 — 2026-12-02

修「装完 QQ 起不来，弹 Cannot find package 'express'」。

### 修复

**安装包内 NapCat 依赖缺失**

源目录 `NapCat.52230.Shell\versions\9.9.33-52230\resources\app\napcat` 里
`napcat.mjs` 和 `package.json` 都在，**唯独缺 `node_modules`**。
`NapCatInstaller.exe` 部署完只打印「文件复制完成」，不做校验，所以装出来是坏的也显示成功。

- 从官方 `NapCat.Shell.zip` 补回 653 个条目（66 个依赖包 / 543 个文件），与本机完好版本 `diff` 无差异
- 打包脚本新增 `check_napcat_payload()`，缺 `express` 直接报错，不再产出坏包
- 安装器装完自检依赖，缺包时给中文提示「可能被杀毒软件拦截，请加白名单后重跑」
- `main.py` 的 `ensure_napcat()` 启动前自检，缺依赖时不拉起，避免弹 Electron 英文堆栈

### 修正

**`config` 目录不能整体排除**

原规则把整个 `config` 目录排掉，连两份通用模板一起删了 —— 用户装完 NapCat 没有 OneBot
配置（3000 / 3001 端口），永远连不上。现在只保留 `onebot11.json` 与 `napcat.json`，
`webui.json`（WebUI token）、`*_<QQ号>.json`、二维码仍然排除。

### 新增

- 打包脚本支持 `--variant lite|full`、`--dry-run`、`--out`
  - `lite`：不带 QQ，payload 约 0.61 GB，公开分发
  - `full`：带已解压 `NapCat*.Shell` + 314 MB 安装包，payload 约 2.09 GB，私域分发

## 2.3.3 — 2026-11-28

为了能公开上传 GitHub：把 QQ 客户端拆出去，并修掉一批「换台机器就出事」的细节。

### 改进

**发布包不再带 QQ**

- 删掉 `napcat/_installer/QQ.exe`（301M）和已部署的 `NapCat.52230.Shell`（1.2G），payload 从 2.8G 降到 **1.3G**。
- 腾讯的客户端不随包分发。留下的 `NapCatInstaller.exe` 会自己去腾讯服务器下载 **QQ 9.9.33** 并部署（失败自动切 GitHub 镜像），用户全程只需双击一次。
- 配套文档：`docs/安装QQ教程.md`（含手动放安装包的后备方案）。

**NapCat 目录自动发现**

- `NapCat.52230.Shell` 这个目录名带版本号，用户自己装出来可能不同。`app.py`、`main.py`、`系统\隐藏启动NapCat.vbs` 三处都改成「先找固定路径，找不到就扫 `NapCat*.Shell`」。
- 好处：以后换 NapCat 版本不用改代码；坏处：一个都没有时会多扫一次目录（可忽略）。

**未装 QQ 时给明确指引**

- `GET /api/qq/login` 新增 `installed` 字段；面板「QQ 登录」卡在没装时显示「还没装 QQ：先运行 NapCatInstaller.exe（见文档 安装QQ教程）」。
- `POST /api/napcat/start` 的 404 文案从「找不到 NapCat 启动器：<路径>」换成同样的操作指引。
- 静默启动脚本找不到 NapCat 时往 `系统\NapCat启动日志.txt` 写一行「还没装 NapCat」，不再只有静默失败。

### 修复

- **`build_payload_full.py` 会把 QQ 和账号配置打进包**：现排除 `QQ.exe`、`*.Shell` 目录、以及 napcat 下的 `config` / `cache`（WebUI token、账号 json、二维码）。注意排除范围只限 napcat 目录 —— 别的第三方库也有 `config` 目录，不能一刀切。
- 安装器版本号还停在 `2.0.0`，副标题写着「含 NapCat + 内置模型」；改为 `2.3.3` + 「不含 QQ（装完按教程装 QQ 9.9.33）」。

### 发布前清掉的本机数据

- `agent/qq-bridge/.env`（含 BOT_QQ）
- `napcat/.../config/webui.json`（WebUI token）、`napcat_<号>.json` ×2、`onebot11_<号>.json` ×3、`cache/qrcode.png`
- `agent/data/state/install.json`（本机安装选项）

## 2.3.2 — 2026-11-28

针对「把安装包拷到一台干净电脑上」逐项排雷。

### 新增

**随包离线语音运行时**

- `agent/qq-bridge/asr-runtime/`：完整 CPython 3.11 + faster-whisper + ctranslate2 + av（327MB）。
- 以前 QQ 语音消息转文字要系统里装 `uv`，空白电脑上没有，转写等于废的；现在直接调包内解释器。
- 实测：在无关目录（无 pyvenv.cfg、无 uv、无系统 Python）跑 `asr-runtime\python.exe asr.py xx.mp3`，2.9 秒返回「今天天气不错,我们下午三点,再楼下见面吧。」。
- 解释器查找顺序：`asr-runtime\python.exe` → `asr-runtime\Scripts\python.exe` → 退回 `uv run`（老目录兼容）。

**随包记忆检索模型**

- `agent/memory/vector/models/`：bge-small-zh-v1.5（91MB）+ bge-reranker-v2-m3-int8（561MB）。
- 以前这两份不在包里，新机器首次检索要联网从 hf-mirror 拉 652MB，没网就废。
- 实测：`HF_HUB_OFFLINE=1` 下能加载，512 维向量正常输出。

**安装器自动登记 NapCat 开机任务**

- 新增 `create_napcat_task()`：写 XML → `schtasks /create /xml`（登录触发 + InteractiveToken + HighestAvailable + IgnoreNew），照抄本机验证过的那份任务结构；XML 被系统挑刺时退回命令行方式。
- 为什么必须安装时做：主程序**故意不提权**（免得每次开机弹 UAC），`first_run_setup()` 发现没有任务时只记一行日志就返回；这时它只能非管理员直接拉 QQ，会崩在 QQNT.dll（`v2:-8`）—— 空白电脑上 QQ 永远上不了线。
- 建不成时安装完成的弹窗会提示「第一次请到面板 QQ 登录里点扫码登录」。

### 改进

- `系统\隐藏启动NapCat.vbs` 改成自己从 `agent\qq-bridge\.env` 读 `BOT_QQ`：安装时不知道用户 QQ 号，任务因此不必带号参数；命令行参数给了仍优先用参数（老任务兼容）。
- 卸载改用 `taskkill /F /IM`：原来用 `wmic process where`，Windows 11 24H2 起 wmic 已被移除，新机器上卸不掉进程、目录删不干净。
- 安装说明补「系统要求 / 体积构成 / 离线能力」几段。
- 安装器体积不变（12MB），payload 从 1.9G 涨到 2.8G。

### 修复

- **内嵌窗口起不来就没有退路**：干净的 Windows 上可能缺 WebView2 运行时（老 Win10 镜像、精简系统），`webview.start()` 抛异常后进程直接退出，用户只看到闪一下。现在捕获异常 → 用系统默认浏览器打开面板 → 进程和托盘继续跑，日志写明原因。

### 未在真机验证的部分

- 计划任务创建：本机非管理员执行返回「拒绝访问」（说明 XML 语法被接受，只差权限）。安装器本身会自我提权到管理员，预期可建，但没有在空白机上跑完整安装。
- 杀软 / 防火墙对 QQ 注入的拦截：无法在开发机上模拟。

## 2.3.1 — 2026-11-28

安装包 + 豆包绘图开关。

### 新增

**安装向导四项选择**

- 安装位置：默认 `C:\Program Files\大肥鱼 Talk`，可以改到任意盘、任意目录；
- 创建桌面快捷方式（默认勾）；
- 开机自动启动（默认不勾）；
- 启用豆包绘图（默认不勾）。

**「启用豆包绘图」开关**

- 勾了就正常；不勾就给 `agent/data/state/install.json` 写 `"doubao_draw": false`；
- 面板读到 false 后：设置页的「绘图」卡整块隐藏（DOM 还在，只是 `display:none`，设置页导航里也不出现这一项），桥接也不再给她 `draw_image` / `draw_sticker` / `ask_owner_draw` 三个工具 —— 表情包只能发库里现成的，不能自己画；
- 缺 `install.json` 时按「启用」处理，老目录升级上来不会突然少功能；想反悔就重装勾上，或手工改那个文件；
- 新增 `GET /api/features` 给前端读。

**设置页「QQ 登录」加「主人 QQ」**

- 一行两个输入框：她的号、主人的号，一次保存同时写 `BOT_QQ` 和 `OWNER_QQ`；
- `GET /api/qq/login` 现在带回 `owner`；
- 装完不用再去手编 `.env`。

### 改进

- 安装器改成「exe + 同目录 payload」交付：`大肥鱼 Talk 安装器.exe`（12MB）+ `payload/`（1.8G，含 NapCat 和 QQ）。以前把 payload 塞进 exe，1.8G 单文件启动要先解压几分钟，还占临时空间；现在 `installer.py` 优先读 exe 旁边的 `payload/`。
- 装完顺手把 `.env.example` 复制成 `.env`（已有就不动），免得装完连配置模板都没有。

### 修复

- **记忆打包带上本机状态**：`setup_done.flag`（首次配置标记）和 `install.json`（安装选项）不再进包。以前换机器恢复后，程序以为「已经配置过」，自启和 NapCat 计划任务都不建；安装选项也会被别人的包覆盖。
- 安装器要用带 tkinter 的 Python 打包（uv 的 cpython-3.13.18），WorkBuddy 自带的 3.13.12 没带 tcl/tk，打出来的安装器一启动就 `No module named 'tkinter'`。

## 2.3.0 — 2026-11-28

改名「大肥鱼 Talk」，补上 QQ 扫码登录。

### 新增

**设置页「QQ 登录」**

- 填 QQ 号 →「保存」写进 `agent/qq-bridge/.env` 的 `BOT_QQ`；
- 「扫码登录」自动拉起 NapCat，面板直接显示二维码，扫完自动变成「已登录 昵称（号）」；
- 登录态由 NapCat 缓存，之后开机自动登录，不用每次扫；
- 接口：`GET /api/qq/login`、`POST /api/qq/uin`；
- 首页「重新登录」保留。

### 改进

- 窗口标题的端口号换成版本号：`大肥鱼 Talk · v2.3.0`。

### 修复 / 变更

- 整体改名：显示名、exe（`大肥鱼 Talk.exe`）、spec、ico、安装器、Inno 脚本、面板、文档全换；目录从 `D:\AI\Dfy发行版` 搬到 `D:\AI\Dfy发行版 Talk`。
- 自启值名改成 `大肥鱼 Talk·发行版`，旧的 `大肥鱼陪伴·发行版` 已删（发行版这次仍保持「关闭自启」，没有替你打开）。
- 计划任务重建为 `大肥鱼TalkNapCat`（登录时触发、最高权限），旧的 `大肥鱼NapCat` 已删。重建要管理员权限，因为 QQ / NapCat 引导进程是最高权限起的，普通权限既杀不掉也搬不动目录。
- 安装器：`RUN_VALUE`、exe 名、ico 名、安装目录名一并改；卸载时新旧自启值都清。

## 2.2.1 — 2026-11-28

修「开机自启关不掉」。

### 修复

- **面板的自启开关点了没反应，自启一直关不掉**：做发行版时按「去桌宠」删代码，把设置页开关要调的 `toggleAutostart()` 一起删了，可按钮上 `onclick="toggleAutostart()"` 还留着。点一下浏览器只报一句「toggleAutostart is not defined」，界面纹丝不动，注册表 `HKCU\...\Run` 里的 `大肥鱼 Talk·发行版` 自然一条也没少。现在函数补回来了（带 `dataset.busy` 防连点），点了会真正 `POST /api/autostart` → 删值 → 徽标变「未开启」。实测：关掉后重启程序，日志里没有「已写入开机自启」，注册表里也没有该值。
- **安装器写的是另一个值名**：`打包/installer.py` 和 `打包/大肥鱼 Talk_轻量版.iss` 用 `APP_NAME`（大肥鱼 Talk）当 Run 值名，指向发行版 exe，而程序自身读写的值名是 `大肥鱼 Talk·发行版`。用安装包装过的机器会多出一条面板管不到的 `大肥鱼 Talk` 自启，同样「关不掉」。现在两处都改成 `大肥鱼 Talk·发行版`；卸载时新旧两个名字一起删（`APP_NAME` 那条只在卸载时清，不碰同机上原版）。
- 本次只改面板静态文件 `agent/memory/ui/static/index.html` 和两个打包脚本，静态文件是运行时从 `agent/` 目录读的，**exe 不用重打**；安装包下次打包才会带上修正。

## 2.2.0 — 2026-11-26

发行版首版：一个干净、可配置、不带桌面的陪伴程序。

### 新增

**聊天模型改成「模型链」**

- 设置 →「模型」不再绑定某一家：自己填 `接口地址 / Key / 模型名`，任意 OpenAI 兼容接口都能接。
- 多条按顺序排，从上到下就是优先级；每一条可以单独开关、单独测通断。
- 某一条不通（超时、401、余额用完）当轮自动跳到下一条，失败的那条记 5 分钟冷却。
- 「拉取模型」直接从接口读模型列表（`/v1/models`），不用手打模型名。
- 「扫本机 Ollama」扫 `127.0.0.1:11434` 已有的模型，点一下就能加进链里，和云端一起轮换；本地那条走显存调度。
- 首页「模型」下拉读的就是这条链，点哪条就把它提到最前。
- 链存在 `agent/data/state/model_chain.json`，改完即时生效，不用重启。
- 新增 `agent/qq-bridge/modelchain.py`：负责链的读写、探活、拉模型、扫 Ollama、冷却。

**语音新增「通用接口」**

- 语音后端三个选项：Edge 云端（免费）、千问 TTS、通用接口。
- 通用接口按 OpenAI 兼容的 `POST {地址}/audio/speech` 发请求，地址 / Key / 模型 / 音色 / 格式都能填。
- 任意后端失败都能退到 Edge（开关在语音卡里）。

**面板**

- 12 页：首页、聊天、日记、日历、表情包、相册、记忆、人格、笔记、体检、用户、设置。
- 设置页「模型」变成链编辑器：加一条、上移下移、开关、测、测全部、拉取模型、扫 Ollama。
- 首页模型卡显示当前链和正在用的那一条。

### 改进

- 打包清单补上 `modelchain`、`chatgpu`、`ctxprof`、`gpusched`、`msquota`、`fileread`、`doubao` 这些延迟导入的模块，发布版里点「测通断」不会因为缺模块报错。

### 修复

- **开机自启一直没写进去**：`ensure_autostart()` 打开注册表时只申请了 `KEY_SET_VALUE`，紧接着又用 `QueryValueEx` 读值，句柄没有查询权限会直接抛 `WinError 5（拒绝访问）`；而首次运行在自启失败之后照样写了「已配置」标记，于是以后再也不会重试。现在两个权限一起申请，失败也不落标记，下次启动接着补。
- 发行版的开机自启用独立的值名 `大肥鱼 Talk·发行版`，不会覆盖同机上另一份同名程序的自启项。

### 注意

- 发行版和原版共用同一个 NapCat 实例（3000 / 3001 端口），**不要同时开**，会抢连接。
- 出厂不带人格：`agent/SOUL.md` 只有「会画图、会出声」，名字、长相、性格、对他的了解都留空，在面板「人格」页自己填。
- 出厂不带形象：`state/characters.json` 是空的，画「你自己」时没有既定长相；想让她有固定形象，在形象库里加一条并标 `"self": true`。
