# -*- coding: utf-8 -*-
"""客户端分发来源清单：哪些文件由服务端目录「直接下发」，不再复制到客户端仓库。

背景（为什么需要这份清单）
---------------------------
服务端上有两类位置：

- ``server_root``：服务端实际运行目录（``mods``、``config`` …），服务端从这里加载文件；
- ``files_dir``：面向客户端的文件仓库（``client_files``），客户端从这里下载。

「双端」文件（例如双端模组）既必须留在服务端 ``mods`` 里供服务端加载，又需要下发给
客户端。以前的做法是两边各存一份（``server_root/mods/x.jar`` 与
``client_files/mods/x.jar``），等于把每个文件存了两遍。现在改为**只存服务端一份**，
待办清单里直接记录绝对路径（``TaskItem.source_abs``），客户端从服务端目录下载。

本模块维护这份「从服务端目录下发」的清单，存放在待办目录：

    {todo_dir}/client_sources.json

```json
{"schema": 1, "updated_at": "2026-12-12T10:00:00+08:00",
 "files": ["mods/foo.jar", "config/bar.toml"]}
```

维护时机
--------
- C2S「发送」：目标为「双端」的文件上传到 ``server_root`` 后登记；改成「仅客户端 /
  仅服务端」或从服务端删除时移除；
- C2S 清理重复副本：保留服务端那份、删掉客户端仓库里的旧副本，同时登记；
- S2C「发布待办」：清单里的文件从 ``server_root`` 读取（路径 = ``server_root/rel``），
  生成带 ``source_abs`` 的 install 任务；
- 自动同步策略：保存策略时把清单并入 ``server_files``，客户端据此扫描/下载。

安全约定：清单内容只保存相对路径（经过 ``safe_target`` 规范化，拒绝 ``..`` / 绝对路径），
使用方再用 ``SFTPManager.join`` 拼到具体根目录下。
"""
import json
from datetime import datetime

from .logger import get_logger
from .sftp import SFTPError, SFTPManager
from .tasks import safe_target

log = get_logger("client_sources")

FILENAME = "client_sources.json"
SCHEMA = 1


def sources_path(todo_dir: str) -> str:
    """清单文件在服务器上的绝对路径。"""
    return SFTPManager.join(todo_dir, FILENAME)


def _normalize(rels) -> set[str]:
    """规范化路径集合：去空、去重、拒绝路径穿越与隐藏项。"""
    out: set[str] = set()
    for item in rels or ():
        text = str(item or "").replace("\\", "/").strip()
        if not text:
            continue
        if text.startswith("/"):
            # 清单只存相对路径；绝对路径一律拒绝（避免拼出清单外的服务端路径）
            log.warning("客户端分发清单忽略了绝对路径: %s", item)
            continue
        text = text.strip("/")
        if not text:
            continue
        try:
            text = safe_target(text)
        except ValueError:
            log.warning("客户端分发清单忽略了不合法路径: %s", item)
            continue
        if not text or text.startswith("."):
            continue
        out.add(text)
    return out


def load(sftp: SFTPManager, todo_dir: str) -> set[str]:
    """读取分发清单；文件不存在返回空集合，内容损坏时记录告警并返回空集合。"""
    path = sources_path(todo_dir)
    if not sftp.exists(path):
        return set()
    try:
        data = json.loads(sftp.read_text(path))
    except SFTPError:
        raise
    except Exception as exc:
        log.warning("读取客户端分发清单失败（按空清单处理）: %s", exc)
        return set()
    if isinstance(data, list):  # 兼容只存数组的早期格式
        return _normalize(data)
    if not isinstance(data, dict):
        return set()
    return _normalize(data.get("files"))


def save(sftp: SFTPManager, todo_dir: str, rels) -> None:
    """写回分发清单（空集合也会写入空数组，表示「没有服务端下发的文件」）。"""
    files = sorted(_normalize(rels), key=str.lower)
    payload = {
        "schema": SCHEMA,
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "files": files,
    }
    sftp.mkdirs(todo_dir)
    sftp.write_text(sources_path(todo_dir),
                    json.dumps(payload, ensure_ascii=False, indent=2))


def update(sftp: SFTPManager, todo_dir: str, add=(), remove=()) -> set[str]:
    """在现有清单上增删若干路径并写回；返回更新后的集合。

    先读后写，避免把别处刚写入的条目覆盖掉。增删为空且文件已存在时不做写操作。
    """
    add_set = _normalize(add)
    remove_set = _normalize(remove)
    if not add_set and not remove_set:
        return load(sftp, todo_dir)
    current = load(sftp, todo_dir)
    # 先减后加：同一路径同时出现在 add/remove 时以「加」为准
    # （例如「双端」文件上传后清理客户端旧副本：文件仍在服务端，仍应下发）
    merged = (current - remove_set) | add_set
    if merged == current and sftp.exists(sources_path(todo_dir)):
        return current
    save(sftp, todo_dir, merged)
    if merged != current:
        log.info("客户端分发清单更新：+%d / -%d（共 %d 个文件由服务端目录直接下发）",
                 len(add_set - current), len(remove_set & current), len(merged))
    return merged


def rename(sftp: SFTPManager, todo_dir: str, mapping: dict[str, str]) -> set[str]:
    """把清单里已登记的旧路径替换为新路径（重命名 / 启用禁用后缀变化时用）。

    只替换**已经登记**的条目：没有登记的路径不会被顺带加入清单（避免把普通服务端文件
    误当成要发给客户端的内容）。返回更新后的集合。
    """
    current = load(sftp, todo_dir)
    if not current:
        return current
    merged = set(current)
    changed = False
    for old, new in (mapping or {}).items():
        try:
            old_rel = safe_target(str(old).replace("\\", "/").strip().strip("/"))
            new_rel = safe_target(str(new).replace("\\", "/").strip().strip("/"))
        except ValueError:
            log.warning("客户端分发清单忽略了不合法重命名: %s → %s", old, new)
            continue
        if not old_rel or not new_rel or old_rel == new_rel:
            continue
        if old_rel in merged:
            merged.discard(old_rel)
            merged.add(new_rel)
            changed = True
            log.info("客户端分发清单重命名：%s → %s", old_rel, new_rel)
    if not changed:
        return current
    save(sftp, todo_dir, merged)
    return merged
