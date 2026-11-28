# 第三方组件声明

本项目（大肥鱼 Talk）自身代码以 MIT 协议发布。发布包和安装包内包含下列第三方组件，它们分别遵循自己的协议。**对外分发前请阅读本节，尤其是标注 ⚠️ 的两项。**

## 协议端

### NapCat
- 项目：<https://github.com/NapNeko/NapCatQQ>
- 协议：**AGPL-3.0**
- 用途：把 QQ 协议转成 OneBot 11 接口，本项目的 QQ 桥接通过 WebSocket 连它
- 我们**没有修改** NapCat 源码，只做原样分发（`agent/qq-bridge/napcat/`）
- ⚠️ **注意**：AGPL-3.0 要求分发时提供完整对应源码。仓库里保留了原包的 `NapCat.Shell.zip`，其中含 NapCat 的 LICENSE；如对外公开发布，请在 Release 说明里附上 NapCat 官方仓库地址与版本号（52230）、并说明"未修改"。
- ⚠️ 如果你的桥接代码与 NapCat 被视作同一作品分发，AGPL 的传染性可能要求你的桥接部分也开源。保守做法：README 明确"桥接部分独立进程、通过标准 OneBot 协议通信"。

### QQ 客户端
- **不在本仓库、不在发布包内分发。**
- 用户需自行安装 **QQ 9.9.33**（见 [安装QQ教程](docs/安装QQ教程.md)）。
- QQ 版权归腾讯所有。本项目的安装脚本只负责把用户自己下载的安装包部署到指定目录。

## 语音

### edge-tts
- 项目：<https://github.com/rany2/edge-tts>
- 协议：**GPL-3.0**
- 用途：调用微软 Edge 的在线语音合成
- ⚠️ 打包进 exe 属于二进制分发，GPL-3.0 要求可获取对应源码。对外发布时建议在 Release 说明中列出 `edge-tts` 版本号与源码地址。

### faster-whisper
- 项目：<https://github.com/SYSTRAN/faster-whisper>
- 协议：MIT

### CTranslate2
- 项目：<https://github.com/OpenNMT/CTranslate2>
- 协议：MIT

### PyAV (av)
- 项目：<https://github.com/PyAV-Org/PyAV>
- 协议：BSD-3-Clause

### OpenAI Whisper base 模型
- 来源：Systran/faster-whisper-base（CT2 转换版）
- 协议：MIT（原始 Whisper 权重）

## 记忆检索模型

### BAAI/bge-small-zh-v1.5
- 项目：<https://huggingface.co/BAAI/bge-small-zh-v1.5>
- 协议：MIT

### BAAI/bge-reranker-v2-m3
- 项目：<https://huggingface.co/BAAI/bge-reranker-v2-m3>
- 协议：MIT

### fastembed / onnxruntime
- <https://github.com/qdrant/fastembed> (Apache-2.0)
- <https://github.com/microsoft/onnxruntime> (MIT)

## 运行时与界面

| 组件 | 协议 | 用途 |
|---|---|---|
| CPython 3.13 / 3.11 | PSF License | 程序运行时（已打包进 exe 与 asr-runtime） |
| pywebview | BSD-3-Clause | 面板窗口 |
| WebView2 Runtime | 微软专有（免费分发） | pywebview 的渲染内核，系统缺失时会退回浏览器 |
| FastAPI / Starlette / uvicorn | MIT / BSD-3-Clause | 本地 HTTP 服务 |
| pystray | LGPL-3.0 | 托盘图标 |
| Pillow | HPND | 图像处理 |
| httpx / aiohttp | BSD-3-Clause / Apache-2.0 | 网络请求 |
| 7-Zip (7z.exe / 7z.dll) | LGPL-2.1 | NapCat 安装器解压用 |

## 字体与图标

程序内使用的图标为项目自制。若后续引入第三方图标或字体，需在此补充来源与协议。

## 免责

以上信息按"尽力核实"整理，不构成法律意见。**商业使用、二次分发、上架应用商店前，请自行确认各组件协议的合规性**，特别是 NapCat（AGPL-3.0）与 edge-tts（GPL-3.0）。
