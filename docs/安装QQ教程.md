# 安装 QQ（NapCat 部分）

> **正常安装用不到这一篇。** 安装器装完程序会弹出提示、自动打开下面的官方安装器，
> 点「开始安装」等它跑完就行。
>
> 这一篇留给「当时点了取消 / 装失败了」的情况，照着手动跑一次。

**版本固定：QQ 9.9.33**（对应 NapCat 52230）。别用官网最新的其他版本，协议端只适配这个版本。

整个流程大约 2～3 分钟，主要是在等它解压部署。

---

## 装之前务必先做：加杀毒白名单

NapCat 的原理是往 QQ 里注入模块，行为上确实像外挂，很容易被误报。**一定要在装之前**把整个目录加进白名单：

```
<安装目录>\agent\qq-bridge\napcat\
```

Windows Defender 的位置：设置 → 隐私和安全性 → Windows 安全中心 → 病毒和威胁防护 → 管理设置 → 排除项 → 添加文件夹。装了 360 / 火绒的话，在各自的「信任区 / 白名单」里加同一个目录。

不加的后果：解压 `node_modules` 时会被拦掉一部分文件，QQ 起不来，并弹一个
`Cannot find package 'express'` 的英文报错。遇到这个报错就是被拦了 —— 加完白名单，删掉 `NapCat.52230.Shell` 整个目录重跑一次安装器。

---

## 方式一：跑一次安装器（推荐）

### 1. 找到它

```
<安装目录>\agent\qq-bridge\napcat\_installer\NapCatInstaller.exe
```

默认安装目录是 `C:\Program Files\大肥鱼 Talk`，所以完整路径是：

```
C:\Program Files\大肥鱼 Talk\agent\qq-bridge\napcat\_installer\NapCatInstaller.exe
```

### 2. 双击运行

会弹一个**黑色控制台窗口**（这是正常的，不要关）。它会依次做：

1. `检查QQ安装包...`
2. 没找到就从腾讯服务器下载 QQ 9.9.33 安装包（约 300 MB）—— 下载地址是 `qqdl.gtimg.cn`，失败会自动换 GitHub 镜像
3. 解压 QQ 到 `NapCat.52230.Shell`
4. 把 NapCat 装进同一个目录

看到类似下面的输出就说明完成了：

```
文件复制完成
```

### 3. 关掉窗口，回面板

窗口出现「按任意键退出」之类的提示就按一下回车。然后：

1. 面板 → 设置 → **QQ 登录**
2. 填她的 QQ 号和你的 QQ 号
3. 点「保存」，再点「扫码登录」
4. 手机 QQ 扫码

### 4. 验证装好了没

到这个目录看一眼，应该有 `NapCat.52230.Shell` 文件夹，里面有 `NapCatWinBootMain.exe` 和 `QQ.exe`：

```
<安装目录>\agent\qq-bridge\napcat\_installer\NapCat.52230.Shell\
```

有就说明装好了。

---

## 方式二：手动放安装包再跑

如果方式一的下载老是失败（网络问题），可以自己把 QQ 安装包下下来：

### 1. 下载 QQ 9.9.33 的安装包

任选一个来源：

- NapCat 社区的版本归档：<https://github.com/Rodert/qq-versions/releases>
  找文件名形如 `QQ_9.9.33_xxxxxx_x64.exe` 的（`9.9.33` 这一段必须对得上）
- 或者你自己的旧安装包，只要是 **9.9.33 x64** 版

### 2. 改名为 `QQ.exe`

把下载到的文件**重命名成 `QQ.exe`**（注意是大写 Q、小写 exe）。

### 3. 放进 `_installer` 目录

```
<安装目录>\agent\qq-bridge\napcat\_installer\QQ.exe
```

### 4. 再跑一次 `NapCatInstaller.exe`

它检测到安装包已存在，会跳过下载直接部署（控制台会显示 `QQ安装包已存在，跳过下载步骤`）。

---

## 常见问题

**安装器窗口一闪就没了**
说明有报错。用「命令提示符」进到 `_installer` 目录手动运行 `NapCatInstaller.exe`，这样窗口不会自动关，能看到报错内容。

**下载一直卡住 / 失败**
换方式二。或者挂个代理再跑安装器（它优先走腾讯 CDN）。

**杀毒软件报毒 / 拦截**
NapCat 的原理是往 QQ 里注入模块，行为上确实像外挂，容易被误报。需要把 `<安装目录>\agent\qq-bridge\napcat\` 整个目录加进白名单。
如果被拦截过，QQ 可能装了一半，删掉 `NapCat.52230.Shell` 目录重跑一次。

**装完 QQ 还是不上线**
1. 确认目录在：`_installer\NapCat.52230.Shell\QQ.exe`
2. 确认计划任务 `大肥鱼TalkNapCat` 存在（任务计划程序里搜这个名字）
3. 面板点「扫码登录」看有没有报错，或看 `系统\NapCat启动日志.txt`

**能装在别的盘吗**
可以。NapCat 跟着程序目录走，程序装哪它就在哪。但路径里**不要有特殊符号**，中文和空格是没问题的。

**以后想升级 QQ 版本**
不建议。协议端和 QQ 版本是绑定的，换版本得连 NapCat 一起换。真要换，去 NapCat 仓库下对应版本的一键包，替换 `_installer` 下的 `NapCat.Shell.zip` 后重跑安装器。
