"""
大肥鱼 Talk · 轻量版安装器 / 卸载器（一体）

纯 Python 实现，不依赖 PowerShell / cmd / Inno Setup：
- 安装：选目录 → 解压 payload → 建快捷方式（IShellLink）→ 可选开机自启（winreg）
- 卸载：删快捷方式、删注册表、删程序目录（含 exe），并用 MoveFileEx 延迟删除
  卸载器自己所在的目录，确保"卸载后什么都不剩"。

安装器本身用 PyInstaller 打包，payload 作为 data 塞进来，运行时从 _MEIPASS 解压。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox

APP_NAME = "大肥鱼 Talk"
EXE_NAME = "大肥鱼 Talk.exe"
ICO_NAME = "大肥鱼 Talk.ico"
PAYLOAD = "payload"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
# 自启值名必须和程序里（main.py / app.py）的一模一样，否则面板那个开关
# 管不到安装器写的这一条 —— 用户关了自启，开机照样起来。
RUN_VALUE = "大肥鱼 Talk·发行版"


def is_frozen() -> bool:
    return getattr(sys, "frozen", False)


def app_version() -> str:
    """版本号从 payload 里的 VERSION 读，不再写死在代码里。

    以前写死 "2.3.3"，后面升到 2.3.5 界面还显示 2.3.3，用户会以为下错了包。
    """
    cands = []
    if is_frozen():
        cands.append(Path(sys.executable).parent / PAYLOAD / "VERSION")
        cands.append(Path(sys.executable).parent / "VERSION")
    cands.append(Path(__file__).resolve().parent / "payload" / "VERSION")
    cands.append(Path(__file__).resolve().parent.parent / "VERSION")
    for p in cands:
        try:
            if p.is_file():
                line = p.read_text(encoding="utf-8", errors="replace").splitlines()
                if line and line[0].strip():
                    return line[0].strip()
        except Exception:
            pass
    return "dev"


APP_VERSION = app_version()


def resource_dir() -> Path:
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent


def payload_dir() -> Path:
    """待安装的文件在哪。

    全量 payload 有 1.8G（含 NapCat 和 QQ），塞进 exe 里启动要先解压一遍，
    太慢也占临时空间。所以主交付是「安装器 exe + 旁边的 payload 文件夹」：
    先找 exe 同级的 payload/，没有再退回 exe 内部（旧的轻量版做法）。
    """
    if is_frozen():
        beside = Path(sys.executable).parent / PAYLOAD
        if beside.is_dir():
            return beside
    return resource_dir() / PAYLOAD


def payload_has_qq() -> bool:
    """payload 里是否带了已部署的 NapCat Shell（也就是含 QQ 本体）。

    full 变体带，装完直接能用；lite 变体不带，用户要自己跑一次
    _installer\\NapCatInstaller.exe 把 QQ 装进来。
    """
    try:
        inst = payload_dir() / "agent" / "qq-bridge" / "napcat" / "_installer"
    except Exception:  # noqa: BLE001
        return False
    return inst.is_dir() and any(inst.glob("NapCat*.Shell"))


def qq_setup_exe() -> Path | None:
    """包里带了 QQ 安装包（_installer\\QQ.exe）时，返回 NapCat 官方安装器。

    这种包不含已解压的 QQ（1.2G），只放 301M 的安装包；装程序的时候顺手把 QQ
    装上，体积比 full 变体小一半，又不用用户自己去网上下载。
    """
    try:
        inst = payload_dir() / "agent" / "qq-bridge" / "napcat" / "_installer"
    except Exception:  # noqa: BLE001
        return None
    if (inst / "QQ.exe").is_file() and (inst / "NapCatInstaller.exe").is_file():
        return inst / "NapCatInstaller.exe"
    return None


def run_qq_setup(nap: Path) -> None:
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    proc = subprocess.Popen([str(nap)], cwd=str(nap.parent), creationflags=flags)
    proc.wait()


def check_napcat_deps(target: Path) -> list[str]:
    """装完之后验一遍 NapCat 的运行时依赖，有问题返回说明列表。

    存在的唯一理由：node_modules 里 express 等 66 个包一旦缺失，NapCat 会在
    启动瞬间崩一屏英文堆栈（Cannot find package 'express'），普通用户完全没法
    处理，也不会想到是杀毒软件干的。在这里提前拦住，给一句中文提示。
    """
    inst = target / "agent" / "qq-bridge" / "napcat" / "_installer"
    shells = sorted(inst.glob("NapCat*.Shell")) if inst.is_dir() else []
    if not shells:
        return []

    problems: list[str] = []
    for sh in shells:
        napcat_dirs = list(sh.glob("versions/*/resources/app/napcat"))
        if not napcat_dirs:
            problems.append(f"{sh.name}: 找不到 versions/*/resources/app/napcat")
            continue
        for nd in napcat_dirs:
            nm = nd / "node_modules"
            if not nm.is_dir():
                problems.append(f"{sh.name}: 缺 node_modules（NapCat 起不来）")
                continue
            if not (nm / "express" / "package.json").is_file():
                problems.append(f"{sh.name}: node_modules 里没有 express")
            else:
                pkgs = [p for p in nm.iterdir() if p.is_dir()]
                if len(pkgs) < 60:
                    problems.append(f"{sh.name}: 依赖包只有 {len(pkgs)} 个（应 66 个）")
    return problems


# ---------------------------------------------------------------- 快捷方式（纯 win32com）

def _make_shortcut(lnk_path: Path, exe: Path, ico: Path, args: str = "") -> bool:
    """用 IShellLink 创建 .lnk，不碰 PowerShell。"""
    try:
        import pythoncom
        from win32com.shell import shell, shellcon
    except Exception:
        return False
    try:
        shortcut = pythoncom.CoCreateInstance(
            shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER,
            shell.IID_IShellLinkW,
        )
        shortcut.SetPath(str(exe))
        shortcut.SetArguments(args)
        shortcut.SetWorkingDirectory(str(exe.parent))
        shortcut.SetIconLocation(str(ico), 0)
        persist = shortcut.QueryInterface(pythoncom.IID_IPersistFile)
        persist.Save(str(lnk_path), True)
        return True
    except Exception:
        return False


def _remove_shortcut(lnk_path: Path) -> None:
    try:
        if lnk_path.exists():
            lnk_path.unlink()
    except Exception:
        pass


def _startmenu_dir() -> Path:
    return Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs"


def _desktop_dir() -> Path:
    return Path(os.environ["USERPROFILE"]) / "Desktop"


def create_shortcuts(target: Path, autostart: bool, desktop: bool = True) -> None:
    exe = target / EXE_NAME
    ico = target / ICO_NAME
    _make_shortcut(_startmenu_dir() / (APP_NAME + ".lnk"), exe, ico)
    if desktop:
        _make_shortcut(_desktop_dir() / (APP_NAME + ".lnk"), exe, ico)
    if autostart:
        _set_autostart(exe)


# ---------------------------------------------------------------- NapCat 开机任务
#
# 为什么安装时就要建：程序自己不提权（免得每次开机弹 UAC），
# 而没有计划任务时它只能非管理员直接拉 QQ —— 会崩在 QQNT.dll（v2:-8），
# 于是新机器上 QQ 永远上不了线。安装器是管理员，正好把这件事一次做掉。
NAPCAT_TASK = "大肥鱼TalkNapCat"


def create_napcat_task(target: Path) -> bool:
    """建一个「登录时触发、最高权限」的任务，跑 系统\\隐藏启动NapCat.vbs。

    用 XML 而不是命令行：/tr 里套引号在中文路径上很容易被 schtasks 切错，
    XML 能原样保留参数；结构照抄本机已验证能跑的那份任务。
    vbs 自己从 .env 读 BOT_QQ，所以任务不带 QQ 号参数。
    """
    vbs = Path(target) / "系统" / "隐藏启动NapCat.vbs"
    if not vbs.is_file():
        return False
    wscript = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "wscript.exe"
    user = "%s\\%s" % (os.environ.get("COMPUTERNAME", ""), os.environ.get("USERNAME", ""))
    xml = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <URI>\\{NAPCAT_TASK}</URI>
  </RegistrationInfo>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <UseUnifiedSchedulingEngine>true</UseUnifiedSchedulingEngine>
  </Settings>
  <Triggers>
    <LogonTrigger>
      <UserId>{user}</UserId>
    </LogonTrigger>
  </Triggers>
  <Actions Context="Author">
    <Exec>
      <Command>{wscript}</Command>
      <Arguments>//nologo //B "{vbs}"</Arguments>
      <WorkingDirectory>{vbs.parent}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""
    tmp = Path(tempfile.gettempdir()) / (NAPCAT_TASK + ".xml")
    try:
        tmp.write_bytes(xml.replace("\n", "\r\n").encode("utf-16"))
        r = subprocess.run(
            ["schtasks", "/create", "/f", "/tn", NAPCAT_TASK, "/xml", str(tmp)],
            capture_output=True, timeout=40,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r.returncode == 0:
            return True
        why = (r.stderr or r.stdout or b"").decode("gbk", "replace").strip()[:400]
        # XML 被系统挑刺时退回命令行（老版本 Windows 上更宽）
        tr = f'"{wscript}" //nologo //B "{vbs}"'
        r2 = subprocess.run(
            ["schtasks", "/create", "/f", "/tn", NAPCAT_TASK, "/tr", tr,
             "/sc", "onlogon", "/rl", "highest"],
            capture_output=True, timeout=40,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r2.returncode == 0:
            return True
        why2 = (r2.stderr or r2.stdout or b"").decode("gbk", "replace").strip()[:400]
        # GUI 安装器没有控制台，失败原因只能落到文件里，不然永远是「装完发现不对劲」
        try:
            d = Path(target) / "agent" / "data" / "logs"
            d.mkdir(parents=True, exist_ok=True)
            with (d / "install.log").open("a", encoding="utf-8") as f:
                f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 计划任务 {NAPCAT_TASK} 创建失败\n"
                        f"  xml 方式：{why}\n  命令行方式：{why2}\n")
        except Exception:  # noqa: BLE001
            pass
        return False
    except Exception:
        return False
    finally:
        try:
            tmp.unlink()
        except Exception:
            pass


def remove_napcat_task() -> None:
    try:
        subprocess.run(["schtasks", "/delete", "/f", "/tn", NAPCAT_TASK],
                       capture_output=True, timeout=30,
                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except Exception:
        pass


def ensure_env(target: Path) -> Path | None:
    """装完给一份空配置：.env.example → .env（已有就不动）。

    程序不会自己从模板生成；没有 .env 时面板里能填的项也少，
    复制一份让用户打开就能改。
    """
    dst = Path(target) / "agent" / "qq-bridge" / ".env"
    src = dst.parent / ".env.example"
    if not dst.exists() and src.is_file():
        shutil.copy2(src, dst)
        return dst
    return None


def write_install_features(target: Path, doubao_draw: bool) -> Path:
    """把安装时勾的「附加能力」写进 data/state/install.json。

    程序启动读它决定是否显示绘图相关入口（不勾就整块藏起来，代码还在）。
    缺这个文件时按「启用」处理，老目录升级上来不会突然少功能。
    """
    state = Path(target) / "agent" / "data" / "state"
    state.mkdir(parents=True, exist_ok=True)
    p = state / "install.json"
    data: dict = {}
    try:
        got = json.loads(p.read_text("utf-8"))
        if isinstance(got, dict):
            data = got
    except Exception:
        data = {}
    data["at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    data["doubao_draw"] = bool(doubao_draw)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")
    return p


def _set_autostart(exe: Path) -> None:
    import winreg
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE)
    except OSError:
        key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY)
    with key:
        winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, f'"{exe}" --tray')


def remove_shortcuts_and_autostart() -> None:
    import winreg
    _remove_shortcut(_startmenu_dir() / (APP_NAME + ".lnk"))
    _remove_shortcut(_desktop_dir() / (APP_NAME + ".lnk"))
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE)
        with key:
            for name in (RUN_VALUE, APP_NAME):
                try:
                    winreg.DeleteValue(key, name)
                except OSError:
                    pass
    except OSError:
        pass


# ---------------------------------------------------------------- 卸载（彻底删干净）

def _delete_self_later(path: Path) -> None:
    """注册一个"系统重启/稍后删除"项，让程序能删掉自己所在的目录。"""
    try:
        k = ctypes.windll.kernel32
        MOVEFILE_REPLACE_EXISTING = 0x1
        MOVEFILE_DELAY_UNTIL_REBOOT = 0x4
        k.MoveFileExW(str(path), None, MOVEFILE_REPLACE_EXISTING | MOVEFILE_DELAY_UNTIL_REBOOT)
    except Exception:
        pass


def _rmtree_force(path: Path) -> None:
    """强制删除目录树，清掉只读属性后重试。"""
    def on_error(func, p, exc_info):
        try:
            os.chmod(p, 0o777)
            func(p)
        except Exception:
            pass
    try:
        shutil.rmtree(path, onerror=on_error)
    except Exception:
        pass


def uninstall(target: Path) -> bool:
    """彻底卸载：快捷方式 + 注册表 + 开机任务 + 整个程序目录。返回是否成功删掉目录。"""
    remove_shortcuts_and_autostart()
    remove_napcat_task()

    exe = target / EXE_NAME
    # 先停掉正在跑的程序（按 exe 名精确匹配，不误杀别的）
    _kill_by_exename(EXE_NAME)

    # 删除整个目录
    _rmtree_force(target)

    # 如果目录没删干净（可能被占用/权限），注册延迟删除兜底
    if target.exists():
        for p in target.rglob("*"):
            _delete_self_later(p)
        _delete_self_later(target)
        return False
    return True


def _kill_by_exename(exe_name: str) -> None:
    """按进程名终止（只杀同名进程，这里就是大肥鱼 Talk.exe）。

    原来用 wmic 枚举 PID —— Windows 11 24H2 起 wmic 被移除了，空白机器上
    卸载会杀不掉进程、删目录失败。taskkill 哪个 Windows 都有。
    """
    try:
        subprocess.run(["taskkill", "/F", "/IM", exe_name],
                       capture_output=True, timeout=20,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


# ---------------------------------------------------------------- 安装

def install(target: Path, progress=None) -> None:
    src = payload_dir()
    target.mkdir(parents=True, exist_ok=True)
    items = [p for p in src.iterdir()]
    total = len(items)
    for i, item in enumerate(items, start=1):
        dst = target / item.name
        if item.is_dir():
            shutil.copytree(item, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(item, dst)
        if progress:
            progress(int(i / total * 90))
    if progress:
        progress(95)


# ---------------------------------------------------------------- GUI

class Wizard(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} 安装/卸载")
        self.geometry("560x450")
        self.resizable(False, False)

        tk.Label(self, text=f"{APP_NAME} 安装向导",
                 font=("Microsoft YaHei UI", 16, "bold")).pack(pady=(24, 4))
        tk.Label(self, text=f"版本 {APP_VERSION}", fg="#666").pack()

        tk.Label(self, text="安装位置：", anchor="w").pack(fill="x", padx=30, pady=(24, 0))
        row = tk.Frame(self)
        row.pack(fill="x", padx=30)
        self.dirvar = tk.StringVar(value=str(Path(os.environ.get("ProgramFiles", "C:/")) / APP_NAME))
        tk.Entry(row, textvariable=self.dirvar).pack(side="left", fill="x", expand=True)
        tk.Button(row, text="浏览…", command=self.browse).pack(side="left", padx=(8, 0))

        self.desktop = tk.BooleanVar(value=True)
        tk.Checkbutton(self, text="创建桌面快捷方式",
                       variable=self.desktop).pack(anchor="w", padx=30, pady=(18, 0))

        self.auto = tk.BooleanVar(value=False)
        tk.Checkbutton(self, text="开机自动启动（后台静默，托盘可打开面板）",
                       variable=self.auto).pack(anchor="w", padx=30, pady=(6, 0))

        self.doubao = tk.BooleanVar(value=False)
        tk.Checkbutton(self, text="启用豆包绘图（网页版生图，装完扫码登录一次）",
                       variable=self.doubao).pack(anchor="w", padx=30, pady=(6, 0))

        self.progress = tk.StringVar(value="")
        tk.Label(self, textvariable=self.progress, fg="#2a7de1").pack(pady=(12, 0))

        btn = tk.Frame(self)
        btn.pack(side="bottom", pady=24)
        tk.Button(btn, text="开始安装", width=12, command=self.do_install).pack(side="left", padx=5)
        tk.Button(btn, text="卸载", width=12, command=self.do_uninstall).pack(side="left", padx=5)
        tk.Button(btn, text="取消", width=12, command=self.destroy).pack(side="left", padx=5)

    def browse(self):
        d = filedialog.askdirectory(initialdir=self.dirvar.get())
        if d:
            self.dirvar.set(d)

    def do_install(self):
        target = Path(self.dirvar.get().strip())
        if not target or target == Path("/"):
            messagebox.showerror("错误", "请选择有效的安装位置")
            return
        if (target / EXE_NAME).exists():
            if not messagebox.askyesno("已存在", "该目录已有程序，是否覆盖安装？"):
                return
        try:
            self.config(cursor="watch")
            self.update()
            install(target, lambda p: self.set_progress(p))
            nap_setup = None if payload_has_qq() else qq_setup_exe()
            if nap_setup:
                messagebox.showinfo(
                    "接着装 QQ",
                    "程序已经装好了。\n\n"
                    "接下来会打开 QQ 安装器，点「开始安装」，等它跑完。\n\n"
                    "装完把那个窗口关掉，回到这里点「确定」继续。")
                run_qq_setup(nap_setup)
            deps = check_napcat_deps(target)
            create_shortcuts(target, self.auto.get(), desktop=self.desktop.get())
            write_install_features(target, self.doubao.get())
            ensure_env(target)
            napcat_ok = create_napcat_task(target)
            self.set_progress(100)
            self.config(cursor="")
            extra = "" if napcat_ok else (
                "\n\n注意：没能创建「开机自动登录 QQ」的计划任务，\n"
                "第一次请到面板「QQ 登录」里点「扫码登录」。")
            if deps:
                extra += (
                    "\n\n【NapCat 依赖不完整，QQ 会起不来】\n  "
                    + "\n  ".join(deps)
                    + "\n\n多半是杀毒软件在解压时拦掉了 node_modules。\n"
                    + "把下面这个目录加入白名单，删掉 _installer\\NapCat*.Shell 后重装一次：\n  "
                    + str(target / "agent" / "qq-bridge" / "napcat"))
            if messagebox.askyesno("完成", f"安装完成！{extra}\n\n是否立即启动 {APP_NAME}？"):
                subprocess.Popen(
                    [str(target / EXE_NAME)], cwd=str(target),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            self.destroy()
        except Exception as e:
            self.config(cursor="")
            messagebox.showerror("安装失败", str(e))

    def do_uninstall(self):
        target = Path(self.dirvar.get().strip())
        if not (target / EXE_NAME).exists():
            # 也许装在别处，尝试从注册表/常见位置找
            if not messagebox.askyesno("提示", "该目录没有找到程序，是否仍尝试清理？"):
                return
        if not messagebox.askyesno("确认卸载", f"确定要卸载 {APP_NAME} 吗？\n\n将删除：\n- 程序目录 {target}\n- 桌面/开始菜单快捷方式\n- 开机自启项"):
            return
        try:
            self.config(cursor="watch")
            self.update()
            ok = uninstall(target)
            self.config(cursor="")
            msg = "卸载完成，已清理干净。"
            if not ok:
                msg += "\n\n有部分文件被占用，已安排系统稍后删除，重启后彻底清除。"
            messagebox.showinfo("完成", msg)
            self.destroy()
        except Exception as e:
            self.config(cursor="")
            messagebox.showerror("卸载失败", str(e))

    def set_progress(self, pct):
        self.progress.set(f"正在处理… {pct}%")


def main():
    if ctypes.windll.shell32.IsUserAnAdmin() == 0:
        try:
            r = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", sys.executable,
                " ".join(f'"{a}"' for a in sys.argv), None, 1,
            )
            # > 32 表示提权请求确实发出去了，本进程退出，交给管理员权限那份跑
            if int(r) > 32:
                return
        except Exception:
            pass
        # 走到这儿 = UAC 被点了「否」。照样能装，但两件事会落空，
        # 必须先说清 —— 不然装完发现 QQ 上不了线，很难自己猜到是这个原因。
        messagebox.showwarning(
            "没有管理员权限",
            "这次会用普通权限安装。程序能装上、也能用，但有两件事做不了：\n\n"
            "· 建「开机自动登录 QQ」的计划任务（开机要手动拉 QQ）\n"
            "· 普通权限拉起 QQ 容易崩在 QQNT.dll（error v2:-8）\n\n"
            "建议：关掉安装器，右键 → 以管理员身份运行，再装一次（会覆盖，"
            "已经填过的配置和聊天记录不会丢）。")
    Wizard().mainloop()


if __name__ == "__main__":
    main()
