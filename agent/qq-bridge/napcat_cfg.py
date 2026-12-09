# -*- coding: utf-8 -*-
"""给 NapCat 补 OneBot 网络配置（3000 HTTP / 3001 WS）。

发行包里不带这份模板，NapCat 第一次跑给的是空数组：

    "network": {"httpServers": [], "websocketServers": [], ...}

端口一个都不监听，桥接就一直 WinError 1225（远程计算机拒绝连接），
面板永远显示离线。谁拉起 NapCat，谁就在拉之前调一次 ensure()。

幂等：已经有 httpServers / websocketServers 就不动，只补缺的那半边。
壳程序（main.py）和面板（app.py 的「重新登录」）都调这里，别各写一份。
"""
from __future__ import annotations

import json
from pathlib import Path

HTTP_PORT = 3000
WS_PORT = 3001


def network() -> dict:
    """桥接连的那两个口。messagePostFormat 必须是 array —— 换成 string 整条线都乱。"""
    return {
        "httpServers": [{
            "name": "dfy-http", "enable": True, "port": HTTP_PORT, "host": "127.0.0.1",
            "enableCors": True, "enableWebsocket": False,
            "messagePostFormat": "array", "token": "", "debug": False,
            "postUrls": [],
        }],
        "httpSseServers": [],
        "httpClients": [],
        "websocketServers": [{
            "name": "dfy-ws", "enable": True, "host": "127.0.0.1", "port": WS_PORT,
            "messagePostFormat": "array", "reportSelfMessage": False, "token": "",
            "enableForcePushEvent": True, "debug": False, "heartInterval": 30000,
        }],
        "websocketClients": [],
        "plugins": [],
    }


def shells(agent: Path) -> list[Path]:
    """NapCat 自己那份 QQ 的根目录（_installer 下 NapCat*.Shell）。"""
    inst = Path(agent) / "qq-bridge" / "napcat" / "_installer"
    out: list[Path] = []
    fixed = inst / "NapCat.52230.Shell"
    if fixed.is_dir():
        out.append(fixed)
    try:
        for d in sorted(inst.glob("NapCat*.Shell"), reverse=True):
            if d.is_dir() and d not in out:
                out.append(d)
    except OSError:
        pass
    return out


def config_dirs(agent: Path) -> list[Path]:
    """config 目录可能在哪 —— 按几种装法扫一遍。不存在的不返回。"""
    out: list[Path] = []
    for shell in shells(agent):
        try:
            for p in shell.glob("versions/*/resources/app/napcat"):
                if p.is_dir() and (p / "config") not in out:
                    out.append(p / "config")
        except OSError:
            pass
        for rel in (("resources", "app", "napcat", "config"),
                    ("napcat", "config"),
                    ("config",)):
            p = shell.joinpath(*rel)
            if p.is_dir() and p not in out:
                out.append(p)
    return out


def ensure(agent: Path, bot_qq: int) -> str:
    """补 3000/3001，返回一句人话（空串=没东西可补/找不到目录）。

    onebot11_<QQ>.json 是这个账号真正用的那份；onebot11.json 是通用模板，
    新账号第一次登录时 NapCat 会抄它，所以两份都写。
    """
    if not bot_qq:
        return ""
    dirs = config_dirs(agent)
    if not dirs:
        return ""                     # QQ 还没装，等它解压出来下次再补
    want = network()
    done: list[str] = []
    for cfg in dirs:
        try:
            cfg.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        targets = [cfg / f"onebot11_{int(bot_qq)}.json"]
        if not (cfg / "onebot11.json").exists():
            targets.append(cfg / "onebot11.json")
        for p in targets:
            try:
                doc = json.loads(p.read_text("utf-8")) if p.exists() else {}
            except Exception:         # noqa: BLE001
                doc = {}
            if not isinstance(doc, dict):
                doc = {}
            net = doc.get("network")
            if not isinstance(net, dict):
                net = {}
            changed = False
            if not net.get("httpServers"):
                net["httpServers"] = want["httpServers"]
                changed = True
            if not net.get("websocketServers"):
                net["websocketServers"] = want["websocketServers"]
                changed = True
            if not changed and p.exists():
                continue
            doc["network"] = net
            for k, v in want.items():
                if k != "network":
                    doc.setdefault(k, v)
            try:
                if p.exists():
                    bak = p.with_suffix(p.suffix + ".bak_dfy")
                    if not bak.exists():
                        bak.write_bytes(p.read_bytes())   # 只留第一次的原始备份
                p.write_text(json.dumps(doc, ensure_ascii=False, indent=2), "utf-8")
                done.append(p.name)
            except OSError:
                continue
    return ("补齐 OneBot 端口 3000/3001：" + "、".join(done)) if done else ""
