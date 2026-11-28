# 大肥鱼 Talk

一个跑在自己电脑上的 QQ 陪伴型 AI：她住在你的桌面（Web 面板 + 托盘），通过 NapCat 接进 QQ，有自己的记忆、日记、日程和性格设定，能聊天、能画图、能出声。

> **本仓库不含 QQ 客户端。** 程序和 NapCat 一起发，QQ 需要你自己装一次（见 [安装QQ教程](docs/安装QQ教程.md)），版本固定 **QQ 9.9.33**。

---

## 截图

| 首页 | 日程本 |
|---|---|
| ![首页](docs/screenshots/screenshot-home.png) | ![日程本](docs/screenshots/screenshot-calendar.png) |

| 设置 · 模型链 | 设置 · QQ 登录 |
|---|---|
| ![模型链](docs/screenshots/screenshot-models.png) | ![QQ 登录](docs/screenshots/screenshot-qq.png) |

---

## 她能做什么

- **聊 QQ**：私聊、群聊，认主（只有主人能触发敏感操作），群里不泄露私聊内容
- **记得住**：本地向量检索 + 重排，聊过的内容会被抽取成事实存进记忆库，可以按关键词回查
- **有自己的一天**：日程页能编她的作息，她会在对应时段「做自己的事」，也会主动找你
- **会写日记**：每天记一篇，面板里能翻
- **能画图**：接豆包网页版生图，画完能自动归档成表情包，聊天时按情绪发
- **能出声**：Edge 云端语音（免费）/ 千问 / 自填通用接口；你发的 QQ 语音消息也能本地转文字（离线）
- **模型不锁死**：设置页可以填多家接口、排序、测通断，哪家不通自动换下一家，也支持本地 Ollama
- **记忆可打包**：设置页一键导出/恢复，换电脑不丢

---

## 系统要求

| 项 | 要求 |
|---|---|
| 系统 | Windows 10 / 11，64 位 |
| 磁盘 | 约 1.6 GB（安装包 1.4 GB + 运行后数据） |
| 内存 | 4 GB 起，建议 8 GB |
| 运行库 | **不需要**装 Python、Node、VC++ 运行库，全部自带 |
| 网络 | 安装和首次登录 QQ 需要联网；记忆检索和语音转文字是离线的 |

---

## 安装

1. 到 [Releases](../../releases) 下载两个文件：
   - `大肥鱼 Talk 安装器.exe`
   - `payload.zip`
2. 把 `payload.zip` 解压到**和安装器同一个文件夹**（安装器会读同级的 `payload\` 目录）
3. 双击 `大肥鱼 Talk 安装器.exe`，UAC 点「是」
4. 选安装位置，勾选需要的东西：
   - 创建桌面快捷方式（默认勾）
   - 开机自动启动（默认不勾）
   - 启用豆包绘图（默认不勾，勾了才有画图功能）
5. 装完会问要不要立刻启动

安装器还会顺手登记一个「登录 Windows 就静默启动 QQ」的计划任务 —— 这一步必须成功，否则 QQ 起不来。

## 装完必做三件事

### 1. 装 QQ（只做一次）

程序**不带 QQ**。第一次用之前，按 [安装QQ教程](docs/安装QQ教程.md) 跑一遍：

```
<安装目录>\agent\qq-bridge\napcat\_installer\NapCatInstaller.exe
```

它会自动下载 QQ 9.9.33 并部署好，全程不用你操作，等它跑完关掉窗口即可。

### 2. 填两个 QQ 号

打开面板（托盘图标 → 打开面板，或浏览器访问 `http://127.0.0.1:8766`）→ 设置 → **QQ 登录**：

- 她的 QQ 号
- 你的 QQ 号（主人）

点保存，再点「扫码登录」，用手机 QQ 扫面板上的二维码。登录态会被 NapCat 记住，之后开机自动上线。

### 3. 填模型接口

设置 → **模型**：填接口地址（OpenAI 兼容格式，DeepSeek / 通义 / 本地 Ollama 都行）、Key、模型名，点「测通断」。

想配多家？点「添加」，按顺序排好，不通的会自动跳过。

---

## 常见问题

**Q：面板打不开 / 双击没反应**
程序在托盘里。右下角托盘图标右键 → 打开面板。若还是不行，看 `agent\data\logs\shell.log`。
如果日志里写着「内嵌窗口起不来」，说明系统缺 WebView2 运行时，程序会自动改用浏览器打开面板，装上 [WebView2](https://developer.microsoft.com/microsoft-edge/webview2/) 就能恢复内嵌窗口。

**Q：QQ 一直不上线**
先确认按教程装过 QQ：`<安装目录>\agent\qq-bridge\napcat\_installer\` 下应该有 `NapCat.52230.Shell` 目录。没有就重跑一次 `NapCatInstaller.exe`。
再看计划任务 `大肥鱼TalkNapCat` 在不在（任务计划程序里搜）。

**Q：她记不住昨天说的话**
检查设置 → 记忆里的条数是否在增长；向量模型在 `agent\memory\vector\models\`，缺了会从镜像下载。

**Q：想换台电脑**
设置 → 记忆打包 → 导出，把 zip 带走；新机器装好后在同一页导入。密钥、聊天记录、日记、表情包都会迁过去。

**Q：能不能不带桌宠？**
这个版本就是不带桌宠的（发行版），只有面板和托盘。

---

## 目录结构

```
大肥鱼 Talk\
├─ 大肥鱼 Talk.exe              主程序（自带 Python 运行时）
├─ agent\
│  ├─ SOUL.md                   她的性格设定（可以自己改）
│  ├─ USER.md                   你的设定
│  ├─ data\                     聊天记录、记忆库、日记、表情包（隐私）
│  ├─ memory\vector\models\     记忆检索模型（离线）
│  └─ qq-bridge\
│     ├─ .env                   配置（QQ 号、接口 Key 都在这）
│     ├─ napcat\                NapCat + 你装的 QQ
│     └─ asr-runtime\           语音转文字运行时（离线）
├─ 系统\                        静默启动脚本、提示条
└─ 资源\                        图标
```

## 第三方组件

见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。简单说：

- [NapCat](https://github.com/NapNeko/NapCatQQ) — AGPL-3.0，QQ 协议端
- faster-whisper / ctranslate2 / av — MIT，语音转写
- BAAI bge-small-zh-v1.5、bge-reranker-v2-m3 — MIT，检索模型
- Edge TTS — 微软在线语音

## 免责声明

- 本项目与腾讯无关，不是官方产品。
- 用非官方客户端登录 QQ **存在账号风险**，请自行评估，不要用主号。
- 请勿用于骚扰、群发、刷屏等违反 QQ 用户协议的行为。
- 本项目仅供个人学习和自用，**禁止任何形式的售卖**。

## License

代码部分 MIT。随包分发的第三方组件遵循各自协议（见 THIRD_PARTY_NOTICES.md）。
