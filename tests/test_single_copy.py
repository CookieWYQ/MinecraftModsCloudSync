# -*- coding: utf-8 -*-
"""单份存储（资源不重复）回归测试。

覆盖：
1. 客户端分发清单 client_sources.json 的读写与增删语义（同路径 add 优先）；
2. C2S：双端只上传服务端一份；历史遗留重复副本被列出并清理；内容不一致时默认
   不勾选；仅客户端模组误留在服务端 mods 时清理服务端那份；
3. S2C：只存服务端一份的文件从服务端运行目录下发（source_abs），未登记的服务端
   文件不会下发给客户端；
4. 客户端：按 source_abs 下载；旧清单（只有相对路径）找不到时回退到服务端运行目录；
5. 自动同步：策略 server_files 从服务端运行目录扫描/下载。

运行：.venv/Scripts/python.exe tests/test_single_copy.py
"""
import json
import logging
import os
import shutil
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
logging.getLogger("paramiko").setLevel(logging.CRITICAL)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from pathlib import Path  # noqa: E402

from PySide6.QtWidgets import QApplication  # noqa: E402

import app_common.constants as constants_mod  # noqa: E402
import app_common.snapshot as snapshot_mod  # noqa: E402
import server_app.ui.todo_page as todo_mod  # noqa: E402
from app_common import auto_sync  # noqa: E402
from app_common.app_config import ClientConfig, ServerConfig  # noqa: E402
from app_common.client_sources import load as load_sources  # noqa: E402
from app_common.client_sources import save as save_sources  # noqa: E402
from app_common.client_sources import sources_path  # noqa: E402
from app_common.client_sources import update as update_sources  # noqa: E402
from app_common.license import save_ids  # noqa: E402
from app_common.profile import build_profile_content, new_client_id  # noqa: E402
from app_common.sftp import SFTPManager, _invalidate_scan_cache  # noqa: E402
from app_common.tasks import TaskItem, TodoManifest, manifest_signature  # noqa: E402
from client_app.engine import apply_update, auto_sync_run  # noqa: E402
from server_app.ui.remote_page import RemoteFilePage  # noqa: E402
from server_app.ui.todo_page import TodoPage  # noqa: E402
from tests.fake_sftp import FakeSFTPServer  # noqa: E402

APP = QApplication.instance() or QApplication([])

DATA = tempfile.mkdtemp(prefix="mc_sync_sc_data_")
REMOTE = tempfile.mkdtemp(prefix="mc_sync_sc_remote_")
LOCAL = tempfile.mkdtemp(prefix="mc_sync_sc_local_")
GAME = tempfile.mkdtemp(prefix="mc_sync_sc_game_")
GAME2 = tempfile.mkdtemp(prefix="mc_sync_sc_game2_")

constants_mod.config_dir = lambda: Path(DATA)
snapshot_mod.config_dir = lambda: Path(DATA)
todo_mod.config_dir = lambda: Path(DATA)

SERVER_ID = "srv-single-copy"
SFTP_USER, SFTP_PASS = "tester", "secret"


def remote(*parts):
    return os.path.join(REMOTE, *parts)


def write_remote(rel, data: bytes):
    p = remote(*rel.split("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)
    # 测试直接写本机目录（模拟「绕过工具直接改服务器」），要让扫描缓存失效
    _invalidate_scan_cache()


def read_remote(rel) -> bytes:
    with open(remote(*rel.split("/")), "rb") as f:
        return f.read()


def remote_exists(rel) -> bool:
    return os.path.isfile(remote(*rel.split("/")))


def write_local(rel, data: bytes):
    p = os.path.join(LOCAL, *rel.split("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)


def game_file(rel):
    return os.path.join(GAME, *rel.split("/"))


def sftp_conn():
    return SFTPManager("127.0.0.1", srv.port, SFTP_USER, SFTP_PASS)


def setup_remote():
    write_remote("mods/oldserver-1.0.jar", b"S" * 40)   # 只登记才下发
    write_remote("start.sh", b"#!/bin/sh\n")
    os.makedirs(remote("client_files", "mods"), exist_ok=True)
    os.makedirs(remote("todo"), exist_ok=True)
    os.makedirs(remote("c2c"), exist_ok=True)


def make_server_config() -> ServerConfig:
    cfg = ServerConfig(os.path.join(DATA, "server_config.json"))
    cfg.sftp = {"host": "127.0.0.1", "port": srv.port,
                "username": SFTP_USER, "password": SFTP_PASS}
    cfg.remote = {
        "todo_dir": "/todo", "files_dir": "/client_files",
        "c2c_dir": "/c2c", "server_root": "/",
        "exclude": [], "client_mods": [], "auto_targets": {},
        "env_online": False, "env_version_check": False,
        "target_overrides": {
            "mods/dupe-1.0.jar": "both",
            "mods/conflict-1.0.jar": "both",
            "mods/client-in-server-1.0.jar": "client",
        },
        "sync_scope": [],
    }
    cfg.local_mc_dir = LOCAL
    return cfg


def c2s_scan(page):
    payload = json.loads(page._snapshot_scan_worker())
    rows = payload.get("rows") or []
    page._rows = [dict(r, checked=r.get("checked", r["status"] != "server"))
                  for r in rows]
    page._refresh_tree()
    return rows


def make_client_config() -> ClientConfig:
    client_id = new_client_id()
    with sftp_conn() as sftp:
        save_ids(sftp, [client_id])
    content = build_profile_content("单份存储测试服", SERVER_ID, {
        "host": "127.0.0.1", "port": srv.port, "username": SFTP_USER,
        "password": SFTP_PASS, "todo_dir": "/todo",
        "files_dir": "/client_files", "c2c_dir": "/c2c",
        "server_root": "/",
    }, client_id=client_id)
    cfg = ClientConfig(os.path.join(DATA, "client_config.json"))
    cfg.add_profile("单份存储测试服", SERVER_ID, content, client_id=client_id)
    cfg.local_mc_dir = GAME
    return cfg


def step(title):
    print(f"\n=== {title} ===")


srv = FakeSFTPServer(REMOTE)
host, port = srv.start()
try:
    setup_remote()

    # ---------- 1. 分发清单读写 ----------
    step("1. 客户端分发清单 client_sources.json")
    with sftp_conn() as sftp:
        assert load_sources(sftp, "/todo") == set()
        save_sources(sftp, "/todo", ["mods/a.jar", "config/b.toml"])
        assert load_sources(sftp, "/todo") == {"mods/a.jar", "config/b.toml"}
        data = json.loads(sftp.read_text(sources_path("/todo")))
        assert data["files"] == ["config/b.toml", "mods/a.jar"], data
        # add 优先：同一路径同时增删时仍保留
        merged = update_sources(sftp, "/todo", add=["mods/a.jar"],
                                remove=["mods/a.jar", "config/b.toml"])
        assert merged == {"mods/a.jar"}, merged
        # 非法路径被忽略，不会写出 .. / 绝对路径
        update_sources(sftp, "/todo", add=["../escape.jar", "/abs/x.jar",
                                           "mods/a.jar"])
        assert load_sources(sftp, "/todo") == {"mods/a.jar"}
        # 重命名：只替换已登记条目，不会把未登记的路径顺带加入
        from app_common.client_sources import rename as rename_sources
        update_sources(sftp, "/todo", add=["mods/keep.jar"])
        renamed = rename_sources(sftp, "/todo",
                                 {"mods/keep.jar": "mods/keep.jar.disabled",
                                  "mods/never.jar": "mods/never2.jar"})
        assert renamed == {"mods/a.jar", "mods/keep.jar.disabled"}, renamed
        save_sources(sftp, "/todo", [])  # 清空，后面的步骤只验证真实下发流程
    print("分发清单读写/增删语义正确")

    # ---------- 2. C2S：双端只上传服务端一份 ----------
    step("2. C2S 双端只存服务端一份")
    write_local("mods/dupe-1.0.jar", b"D" * 100)
    write_local("mods/fresh-both-1.0.jar", b"F" * 80)
    cfg = make_server_config()
    page = RemoteFilePage(cfg)
    page._snapshot_busy = True
    page._load_config()
    page._snapshot_busy = False
    rows = c2s_scan(page)
    by_rel = {r["rel"]: r for r in rows}
    assert by_rel["mods/fresh-both-1.0.jar"]["status"] == "new", rows
    page._rows = [dict(r, checked=True) for r in page._rows]
    uploads, deletes, deletes_client, _obs, renames = page._collect_actions()
    page._send_worker(uploads, deletes, deletes_client, renames)
    assert remote_exists("mods/fresh-both-1.0.jar")
    assert not remote_exists("client_files/mods/fresh-both-1.0.jar"), \
        "双端文件不应再复制到客户端仓库"
    with sftp_conn() as sftp:
        sources = load_sources(sftp, "/todo")
    assert "mods/fresh-both-1.0.jar" in sources, sources
    print("双端文件只上传服务端一份，并登记进分发清单")

    # ---------- 3. 历史遗留重复副本：列出 → 清理 ----------
    step("3. 重复副本检测与清理（历史遗留）")
    write_remote("mods/dupe-1.0.jar", b"D" * 100)
    write_remote("client_files/mods/dupe-1.0.jar", b"D" * 100)
    rows = c2s_scan(page)
    dups = [r for r in rows if r["status"] == "dup"]
    assert dups and dups[0]["rel"] == "mods/dupe-1.0.jar", rows
    assert dups[0]["dup_side"] == "client", dups
    assert dups[0]["checked"] is True, dups
    page._rows = [dict(r, checked=r.get("checked", True)) for r in page._rows]
    uploads, deletes, deletes_client, _obs, renames = page._collect_actions()
    assert "mods/dupe-1.0.jar" in deletes_client, (deletes, deletes_client)
    page._send_worker(uploads, deletes, deletes_client, renames)
    assert remote_exists("mods/dupe-1.0.jar")
    assert not remote_exists("client_files/mods/dupe-1.0.jar"), \
        "重复副本应只保留服务端那份"
    with sftp_conn() as sftp:
        sources = load_sources(sftp, "/todo")
    assert "mods/dupe-1.0.jar" in sources, sources
    print("重复副本清理后只留一份，并登记进分发清单")

    # ---------- 4. 内容不一致的重复副本：默认不勾选 ----------
    step("4. 重复副本内容不一致 → 默认不勾选")
    write_local("mods/conflict-1.0.jar", b"C" * 100)
    write_remote("mods/conflict-1.0.jar", b"C" * 100)
    write_remote("client_files/mods/conflict-1.0.jar", b"X" * 120)  # 大小不同
    rows = c2s_scan(page)
    conflicts = [r for r in rows if r["status"] == "dup_conflict"]
    assert conflicts and conflicts[0]["rel"] == "mods/conflict-1.0.jar", rows
    assert conflicts[0]["checked"] is False, conflicts
    checked = [r for r in page._rows if r.get("checked")]
    assert all(r["status"] != "dup_conflict" for r in checked), checked
    print("内容不一致的重复副本默认不勾选，不会误删")

    # 仅客户端模组误留在服务端 mods → 清理服务端那份
    step("4b. 仅客户端模组误留在服务端 mods → 清理服务端那份")
    write_local("mods/client-in-server-1.0.jar", b"K" * 60)
    write_remote("mods/client-in-server-1.0.jar", b"K" * 60)
    write_remote("client_files/mods/client-in-server-1.0.jar", b"K" * 60)
    rows = c2s_scan(page)
    dups = [r for r in rows if r["rel"] == "mods/client-in-server-1.0.jar"
            and r["status"] == "dup"]
    assert dups and dups[0]["dup_side"] == "server", rows
    page._rows = [dict(r, checked=r.get("checked", True)) for r in page._rows]
    uploads, deletes, deletes_client, _obs, renames = page._collect_actions()
    page._send_worker(uploads, deletes, deletes_client, renames)
    assert not remote_exists("mods/client-in-server-1.0.jar"), \
        "仅客户端模组不能留在服务端 mods（服务端会加载报错）"
    assert remote_exists("client_files/mods/client-in-server-1.0.jar")
    print("服务端 mods 里的客户端模组副本已清理")

    # ---------- 4c. 文件管理操作同步刷新分发清单 ----------
    step("4c. 文件管理：启用/禁用/重命名/删除后分发清单同步")
    from server_app.ui.file_manager_page import FileManagerPage

    write_remote("mods/fm-both-1.0.jar", b"F" * 40)
    with sftp_conn() as sftp:
        update_sources(sftp, "/todo", add=["mods/fm-both-1.0.jar"])
    info = {
        "server_id": SERVER_ID, "host": "127.0.0.1", "port": srv.port,
        "username": SFTP_USER, "password": SFTP_PASS,
        "root": "/", "kind": "server", "show_hidden": False,
        "history_enabled": False, "history_keep": 3, "history_max_mb": 0,
        "files_dir": "/client_files", "todo_dir": "/todo",
    }
    FileManagerPage._toggle_worker(None, info, ["mods/fm-both-1.0.jar"], False)
    assert remote_exists("mods/fm-both-1.0.jar.disabled")
    with sftp_conn() as sftp:
        assert "mods/fm-both-1.0.jar.disabled" in load_sources(sftp, "/todo")
        assert "mods/fm-both-1.0.jar" not in load_sources(sftp, "/todo")
    FileManagerPage._rename_worker(None, info, "mods/fm-both-1.0.jar.disabled",
                                   "fm-both-final.jar")
    with sftp_conn() as sftp:
        assert load_sources(sftp, "/todo") == {
            "mods/dupe-1.0.jar", "mods/fresh-both-1.0.jar",
            "mods/fm-both-final.jar"}
    FileManagerPage._delete_worker(None, info, ["mods/fm-both-final.jar"])
    assert not remote_exists("mods/fm-both-final.jar")
    with sftp_conn() as sftp:
        assert load_sources(sftp, "/todo") == {
            "mods/dupe-1.0.jar", "mods/fresh-both-1.0.jar"}
    print("文件管理操作后分发清单同步正确")

    # ---------- 5. S2C：只下发已登记的服务端文件 ----------
    step("5. S2C 只下发已登记的服务端文件（source_abs）")
    todo = TodoPage(cfg)
    payload = json.loads(todo._detect_worker())
    rows = payload["rows"]
    rels = {r["rel"]: r for r in rows}
    assert "mods/fresh-both-1.0.jar" in rels, rows
    assert rels["mods/fresh-both-1.0.jar"]["root"] == "server", rows
    assert "mods/oldserver-1.0.jar" not in rels, \
        "未登记的服务端 mods 文件不应下发给客户端"
    # 仅客户端模组（含清理掉服务端副本的）走客户端仓库下发
    assert rels["mods/client-in-server-1.0.jar"]["root"] == "client", rows
    assert payload["server_source_count"] == 2, payload  # dupe + fresh
    todo._rows = rows
    todo._build_changes_tree(rows)
    items = todo._collect_publish_items()
    todo._publish_worker("sc-v1", items, {}, {}, "单份存储测试", False, False, [])
    with sftp_conn() as sftp:
        manifest = TodoManifest.from_dict(json.loads(sftp.read_text("/todo/manifest.json")))
    task_map = {t.target: t for t in manifest.tasks}
    assert task_map["mods/fresh-both-1.0.jar"].source_abs == \
        "/mods/fresh-both-1.0.jar", task_map["mods/fresh-both-1.0.jar"]
    assert task_map["mods/dupe-1.0.jar"].source_abs == "/mods/dupe-1.0.jar"
    assert "mods/oldserver-1.0.jar" not in task_map
    print("待办清单记录服务端绝对路径，未登记文件不下发")

    # ---------- 6. 客户端按 source_abs 下载 + 旧清单回退 ----------
    step("6. 客户端：source_abs 下载 / 旧清单回退")
    client_cfg = make_client_config()
    profile = client_cfg.profile_by_id(SERVER_ID)
    summary = apply_update(client_cfg, profile, manifest)
    assert not summary["errors"], summary
    with open(game_file("mods/fresh-both-1.0.jar"), "rb") as f:
        assert f.read() == b"F" * 80
    print("客户端按 source_abs 从服务端运行目录下载成功")

    # 旧清单（没有 source_abs，只有相对路径）→ 客户端仓库找不到时回退服务端运行目录
    legacy = TodoManifest.new("legacy-v1")
    legacy.tasks = [TaskItem(action="install", category="mods",
                             target="mods/oldserver-1.0.jar",
                             source="mods/oldserver-1.0.jar")]
    summary2 = apply_update(client_cfg, profile, legacy)
    assert not summary2["errors"], summary2
    with open(game_file("mods/oldserver-1.0.jar"), "rb") as f:
        assert f.read() == b"S" * 40
    print("旧清单回退：客户端仓库没有 → 从服务端运行目录找到并安装")

    # ---------- 7. 自动同步：server_files 从服务端运行目录读取 ----------
    step("7. 自动同步策略 server_files")
    with sftp_conn() as sftp:
        policy = auto_sync.new_policy(enabled=True, include=["mods"])
        auto_sync.save_policy(sftp, "/todo", policy)
        changed = auto_sync.sync_policy_server_files(
            sftp, "/todo", load_sources(sftp, "/todo"))
        assert changed
        saved = auto_sync.load_policy(sftp, "/todo")
        assert saved["server_files"] == ["mods/dupe-1.0.jar",
                                         "mods/fresh-both-1.0.jar"], saved
        # 客户端扫描：主来源 client_files（已没有 dupe），server_files 从服务端目录补齐
        remote_files = auto_sync.scan_remote(sftp, "/client_files", saved,
                                             workers=2, server_root="/")
        assert remote_files["mods/dupe-1.0.jar"]["root"] == "server", remote_files
        assert remote_files["mods/fresh-both-1.0.jar"]["root"] == "server"
        # 黑名单优先：排除掉的 server_files 不参与自动同步
        blocked = auto_sync.normalize_policy(
            {**saved, "exclude": ["mods/fresh-both-*"]})
        blocked_files = auto_sync.scan_remote(sftp, "/client_files", blocked,
                                              workers=2, server_root="/")
        assert "mods/fresh-both-1.0.jar" not in blocked_files, blocked_files
        # 下载：从服务端运行目录取文件
        plan = auto_sync.plan_sync(sftp, "/client_files", GAME2, saved,
                                   workers=2, server_root="/")
        assert any(d["rel"] == "mods/dupe-1.0.jar" and d["root"] == "server"
                   for d in plan["downloads"]), plan["downloads"]
        summary = auto_sync.apply_sync(sftp, "/client_files", GAME2,
                                       plan["downloads"], server_root="/")
        assert not summary["errors"], summary
    assert os.path.isfile(os.path.join(GAME2, "mods", "dupe-1.0.jar"))
    # 客户端入口（auto_sync_run）也能跑通（换一个空游戏目录，确保真的下载）
    client_cfg.local_mc_dir = GAME2
    result = auto_sync_run(client_cfg, profile, apply=True)
    assert not result["errors"], result
    with open(os.path.join(GAME2, "mods", "fresh-both-1.0.jar"), "rb") as f:
        assert f.read() == b"F" * 80
    print("自动同步从服务端运行目录扫描/下载，黑名单仍然生效")

    # ---------- 8. 清单指纹兼容：老清单指纹不受 source_abs 影响 ----------
    step("8. 清单指纹兼容（旧客户端不会误判新更新）")
    old_style = TodoManifest(version="v", tasks=[
        TaskItem(action="install", category="mods", target="mods/a.jar",
                 source="mods/a.jar")])
    with_abs = TodoManifest(version="v", tasks=[
        TaskItem(action="install", category="mods", target="mods/a.jar",
                 source="mods/a.jar", source_abs="/mods/a.jar")])
    assert manifest_signature(old_style) == manifest_signature(
        TodoManifest(version="v", tasks=[
            TaskItem(action="install", category="mods", target="mods/a.jar",
                     source="mods/a.jar")]))
    assert manifest_signature(with_abs) != manifest_signature(old_style)
    print("老清单指纹保持不变；带服务端源路径的清单指纹正常变化")

    print("\n单份存储测试全部通过")
finally:
    srv.stop()
    for d in (DATA, REMOTE, LOCAL, GAME, GAME2):
        shutil.rmtree(d, ignore_errors=True)
