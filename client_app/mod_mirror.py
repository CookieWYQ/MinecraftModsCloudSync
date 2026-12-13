"""以服务端运行目录的 ``mods`` 目录为准，对齐客户端模组。

背景：服务端模组只存一份（服务器自己的 ``mods`` 目录），不再往 ``client_files``
里复制。待办清单只覆盖「有改动的文件」；如果客户端很久没同步、或换了一台电脑，
本地模组可能停在旧版本（同一个模组、文件名不同），NeoForge 就会同时加载新旧
两个版本，进服时报「服务端缺少此客户端需要的网络通道」。

这里做一次“镜像”：
- 服务端有、本地没有（或大小不同）→ 从服务端目录下载；
- 本地有同一个模组的其它版本（文件名不同）→ 移到备份目录（不删除）；
- 服务端没有的模组（客户端独有，如小地图/光影/优化）→ 原样保留。

只读取服务端目录，不会修改服务端；本地旧文件进 ``mods_backup_mc_sync`` 备份。
"""

from __future__ import annotations

import os
import re
import shutil
from datetime import datetime

from app_common.logger import get_logger
from app_common.sftp import SFTPManager

log = get_logger("client")

# 文件名前面的中文标签，如「[精妙背包] sophisticatedbackpacks-1.21.1-3.26.23.2263.jar」
_LABEL_RE = re.compile(r"^\[[^\]]*\]\s*")
# 版本段的起点：-1.2.3 / _v1.2 / -neoforge-1.21.1-1.4.2 里的第一段数字
_VERSION_RE = re.compile(r"[-_]v?\d")

# 客户端旧版本备份目录（放在游戏版本目录下，不在 mods 里，游戏不会加载）
BACKUP_DIRNAME = "mods_backup_mc_sync"


def _strip_label(name: str) -> str:
    return _LABEL_RE.sub("", name or "").strip()


def is_usable_jar(name: str) -> bool:
    """是否是可加载、可下发的模组文件（排除 .disabled / .bak / 隐藏文件）。"""
    low = (name or "").lower()
    if not low.endswith(".jar") or low.startswith("."):
        return False
    return not any(bad in low for bad in (".disabled", ".bak", ".old", ".tmp"))


def mod_group(name: str) -> str:
    """模组分组键：去掉中文标签、版本段和 .jar 后缀，用于识别同一模组的不同版本。"""
    base = _strip_label(name)
    if not base.lower().endswith(".jar"):
        return ""
    base = base[:-4]
    match = _VERSION_RE.search(base)
    if match:
        base = base[:match.start()]
    return base.casefold().strip(" ._-")


def plan_mod_mirror(server_entries, local_dir: str) -> dict:
    """对比服务端 mods 与本地 mods，返回镜像计划（纯函数，方便测试）。

    server_entries: [(文件名, 大小)]，服务端 mods 目录里的文件（可含 .disabled）。
    返回：
      download: [(文件名, 大小)] 本地没有或大小不同，需要下载；
      backup:   [本地文件名] 同一模组的其它版本，需移到备份目录；
      keep:     本地独有、服务端没有的模组数量（保留不动）；
      server_count / local_count: 两侧可加载模组数量。
    """
    server_usable: dict[str, int] = {}
    server_groups: set[str] = set()
    for name, size in server_entries:
        group = mod_group(name)
        if not group:
            continue
        server_groups.add(group)
        if is_usable_jar(name):
            server_usable[name] = int(size or 0)

    local: dict[str, int] = {}
    if os.path.isdir(local_dir):
        for name in os.listdir(local_dir):
            path = os.path.join(local_dir, name)
            if os.path.isfile(path):
                local[name] = os.path.getsize(path)

    download: list[tuple[str, int]] = []
    for name, size in sorted(server_usable.items()):
        current = local.get(name)
        if current is None or int(current) != int(size):
            download.append((name, size))

    backup: list[str] = []
    keep = 0
    for name in sorted(local):
        if name in server_usable:
            continue
        group = mod_group(name)
        if group and group in server_groups:
            backup.append(name)
        elif group:
            keep += 1
    return {
        "download": download,
        "backup": backup,
        "keep": keep,
        "server_count": len(server_usable),
        "local_count": len([n for n in local if is_usable_jar(n)]),
    }


def mirror_server_mods(config, profile: dict, progress_cb=None,
                       dry_run: bool = False) -> dict:
    """执行一次模组镜像：下载缺失/变动的模组，把本地旧版本移到备份目录。

    dry_run=True 时只计算计划，不做任何本地修改（用于预览/测试）。
    返回 summary dict：download_planned / downloaded / backed_up / errors 等。
    """
    # 延迟导入，避免 UI 模块与 engine 互相引用
    from .engine import _abs_remote, _connect, profile_sftp_info

    info = profile_sftp_info(profile)
    game_dir = getattr(config, "local_mc_dir", "") or ""
    if not game_dir or not os.path.isdir(game_dir):
        raise RuntimeError("游戏目录无效，请先在主界面选择客户端根目录。")
    local_mods = os.path.join(game_dir, "mods")
    server_root = _abs_remote(info.get("server_root"), "/")
    remote_mods = SFTPManager.join(server_root, "mods")

    summary = {
        "server_count": 0, "local_count": 0, "keep": 0,
        "download_planned": 0, "downloaded": [], "backed_up": [],
        "download": [], "backup": [],
        "errors": [], "backup_dir": "",
    }
    with _connect(info) as sftp:
        if not sftp.is_dir(remote_mods):
            raise RuntimeError(
                f"服务端模组目录不存在：{remote_mods}\n"
                "请确认「服务器设置 → 服务端根目录」或服务器上的 mods 目录。")
        entries = [(name, size) for name, is_dir, size, _mtime
                   in sftp.list_entries(remote_mods) if not is_dir]
        plan = plan_mod_mirror(entries, local_mods)
        summary.update({
            "server_count": plan["server_count"],
            "local_count": plan["local_count"],
            "keep": plan["keep"],
            "download_planned": len(plan["download"]),
            "download": list(plan["download"]),
            "backup": list(plan["backup"]),
        })
        log.info("模组镜像：服务端 %d 个、本地 %d 个，需下载 %d 个，需备份旧版本 %d 个",
                 plan["server_count"], plan["local_count"],
                 len(plan["download"]), len(plan["backup"]))
        if dry_run:
            return summary

        os.makedirs(local_mods, exist_ok=True)
        # 1) 旧版本：移到游戏目录下的备份文件夹（不删除，随时可恢复）
        if plan["backup"]:
            backup_dir = os.path.join(
                game_dir, BACKUP_DIRNAME,
                datetime.now().strftime("%Y%m%d_%H%M%S"))
            os.makedirs(backup_dir, exist_ok=True)
            summary["backup_dir"] = backup_dir
            for index, name in enumerate(plan["backup"]):
                src = os.path.join(local_mods, name)
                try:
                    shutil.move(src, os.path.join(backup_dir, name))
                    summary["backed_up"].append(name)
                    log.info("模组旧版本已移到备份：%s", name)
                except OSError as exc:
                    summary["errors"].append(f"{name}（备份失败：{exc}）")
                    log.warning("备份旧版本失败 %s: %s", name, exc)
                if progress_cb:
                    progress_cb(index + 1, len(plan["download"]) + len(plan["backup"]),
                                f"备份旧版本 {name}")

        # 2) 缺失/变动的模组：从服务端运行目录直接下载
        done = len(summary["backed_up"])
        total = len(plan["download"]) + len(plan["backup"])
        for name, _size in plan["download"]:
            remote = SFTPManager.join(remote_mods, name)
            target = os.path.join(local_mods, name)
            tmp = target + ".mc_sync_tmp"
            try:
                sftp.download(remote, tmp)
                shutil.move(tmp, target)
                summary["downloaded"].append(name)
                log.info("模组已下载：%s", name)
            except Exception as exc:  # noqa: BLE001 - 单个文件失败不中断整体
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                summary["errors"].append(f"{name}（下载失败：{exc}）")
                log.warning("下载模组失败 %s: %s", name, exc)
            done += 1
            if progress_cb:
                progress_cb(done, total, f"下载模组 {name}")
    return summary
