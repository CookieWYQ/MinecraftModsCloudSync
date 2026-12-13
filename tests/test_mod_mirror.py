# -*- coding: utf-8 -*-
"""客户端「对齐服务端模组」回归测试。

覆盖：
1. 模组分组键：中文标签、版本段、.jar 后缀处理；
2. 可下发文件过滤：.disabled/.bak/隐藏文件不参与；
3. 镜像计划：缺少/大小不同→下载，同名旧版本→备份，客户端独有→保留；
4. 实际执行：从服务端 mods 下载、旧版本移到 mods_backup_mc_sync 备份、
   客户端独有模组不动；dry_run 不改本地。

运行：.venv/Scripts/python.exe tests/test_mod_mirror.py
"""
import contextlib
import logging
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
logging.getLogger("paramiko").setLevel(logging.CRITICAL)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import app_common.constants as constants_mod  # noqa: E402
from app_common.app_config import ClientConfig  # noqa: E402
from app_common.profile import build_profile_content, new_client_id  # noqa: E402
from app_common.sftp import SFTPManager, _invalidate_scan_cache  # noqa: E402
from client_app import engine as engine_mod  # noqa: E402
from client_app.mod_mirror import (  # noqa: E402
    BACKUP_DIRNAME,
    is_usable_jar,
    mirror_server_mods,
    mod_group,
    plan_mod_mirror,
)
from tests.fake_sftp import FakeSFTPServer  # noqa: E402

REMOTE = tempfile.mkdtemp(prefix="mc_sync_mm_remote_")
DATA = tempfile.mkdtemp(prefix="mc_sync_mm_data_")
GAME = tempfile.mkdtemp(prefix="mc_sync_mm_game_")
SFTP_USER, SFTP_PASS = "tester", "secret"

# ClientConfig 会把档案写到 config_dir()；指到临时目录，别碰真实数据
from pathlib import Path  # noqa: E402

constants_mod.config_dir = lambda: Path(DATA)


def remote(*parts):
    return os.path.join(REMOTE, *parts)


def write_remote(rel, data: bytes):
    path = remote(*rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    _invalidate_scan_cache()


def write_local(rel, data: bytes):
    path = os.path.join(GAME, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def read_local(rel) -> bytes:
    with open(os.path.join(GAME, *rel.split("/")), "rb") as f:
        return f.read()


def local_exists(rel) -> bool:
    return os.path.isfile(os.path.join(GAME, *rel.split("/")))


def step(title):
    print(f"\n=== {title} ===")


def test_grouping():
    assert mod_group("[精妙背包] sophisticatedbackpacks-1.21.1-3.26.23.2263.jar") == "sophisticatedbackpacks"
    assert mod_group("createnuclear-2.0.1-neoforge.jar") == "createnuclear"
    assert mod_group("rs_create_compat-1.2.5.jar") == "rs_create_compat"
    assert mod_group("copycats-3.0.6+mc1.21.1-neoforge.jar") == "copycats"
    # 同一个模组的两个版本，分组键一致
    assert mod_group("rs_create_compat-1.2.4.jar") == mod_group("rs_create_compat-1.2.5.jar")
    assert mod_group("xaeros_minimap_1.21.1_NeoForge_25.2.0.jar") == "xaeros_minimap"
    # 非 jar / 无版本段
    assert mod_group("readme.txt") == ""
    # 可加载文件过滤
    for name in ("a.jar", "中文 模组-1.0.jar"):
        assert is_usable_jar(name), name
    for name in ("a.jar.disabled", "a.jar.bak-20261205-230243", "a.jar.tmp",
                 "a.txt", ".hidden.jar"):
        assert not is_usable_jar(name), name
    print("分组键/过滤正确")


def test_plan():
    server = [
        ("a-1.0.jar", 50),
        ("b-1.2.jar", 60),
        ("c-2.0.jar.disabled", 10),   # 服务端已禁用，不下发
        ("junk.jar.bak-20261205", 5),  # 垃圾备份，不下发
    ]
    local_dir = os.path.join(GAME, "plan_mods")
    os.makedirs(local_dir, exist_ok=True)
    for name, data in (("a-1.0.jar", b"A" * 50),
                       ("b-1.0.jar", b"old"),
                       ("clientonly.jar", b"C" * 20)):
        with open(os.path.join(local_dir, name), "wb") as f:
            f.write(data)

    plan = plan_mod_mirror(server, local_dir)
    assert plan["server_count"] == 2, plan
    # a 大小相同 → 不下载；b 缺新版文件 → 下载 b-1.2.jar 并备份旧的 b-1.0.jar
    assert plan["download"] == [("b-1.2.jar", 60)], plan
    assert plan["backup"] == ["b-1.0.jar"], plan
    assert plan["keep"] == 1, plan            # clientonly.jar

    # a 大小变了 → 需要下载
    with open(os.path.join(local_dir, "a-1.0.jar"), "wb") as f:
        f.write(b"A" * 10)
    plan = plan_mod_mirror(server, local_dir)
    assert ("a-1.0.jar", 50) in plan["download"], plan
    assert ("b-1.2.jar", 60) in plan["download"], plan
    assert plan["keep"] == 1, plan
    print("镜像计划正确")


def main():
    srv = FakeSFTPServer(REMOTE)
    host, port = srv.start()

    def sftp_conn():
        return SFTPManager(host, port, SFTP_USER, SFTP_PASS)

    @contextlib.contextmanager
    def fake_connect(_info):
        with sftp_conn() as sftp:
            yield sftp

    info = {"host": host, "port": port, "username": SFTP_USER,
            "password": SFTP_PASS, "todo_dir": "/todo",
            "files_dir": "/client_files", "c2c_dir": "/c2c",
            "server_root": "/"}
    engine_mod.profile_sftp_info = lambda _profile: dict(info)
    engine_mod._connect = fake_connect

    try:
        step("1. 分组键与文件过滤")
        test_grouping()

        step("2. 镜像计划")
        test_plan()

        step("3. 实际镜像：下载 + 备份旧版本 + 保留客户端独有")
        write_remote("mods/a-1.0.jar", b"A" * 50)
        write_remote("mods/b-1.2.jar", b"B" * 60)
        write_remote("mods/foo.jar.disabled", b"X" * 10)
        write_remote("mods/junk.jar.bak-20261205", b"J" * 5)
        write_local("mods/a-1.0.jar", b"A" * 10)     # 旧内容，需要更新
        write_local("mods/b-1.0.jar", b"old" * 5)    # 旧版本，需要备份
        write_local("mods/clientonly.jar", b"C" * 20)

        client_id = new_client_id()
        profile = {
            "name": "模组镜像测试服", "id": "srv-mm",
            "sftp": dict(info),
            "client_id": client_id,
        }
        cfg = ClientConfig(os.path.join(DATA, "client_config.json"))
        cfg.local_mc_dir = GAME

        dry = mirror_server_mods(cfg, profile, dry_run=True)
        assert dry["download_planned"] == 2, dry
        assert os.path.getsize(os.path.join(GAME, "mods", "a-1.0.jar")) == 10
        assert local_exists("mods/b-1.0.jar"), "dry_run 不应改本地"

        summary = mirror_server_mods(cfg, profile)
        assert summary["errors"] == [], summary
        assert summary["downloaded"] == ["a-1.0.jar", "b-1.2.jar"], summary
        assert summary["backed_up"] == ["b-1.0.jar"], summary
        assert summary["keep"] == 1, summary
        assert summary["server_count"] == 2, summary
        # 下载内容正确
        assert read_local("mods/a-1.0.jar") == b"A" * 50
        assert read_local("mods/b-1.2.jar") == b"B" * 60
        # 旧版本进了备份目录，mods 里不再有
        assert not local_exists("mods/b-1.0.jar")
        backup_root = os.path.join(GAME, BACKUP_DIRNAME)
        backup_dirs = [d for d in os.listdir(backup_root)
                       if os.path.isdir(os.path.join(backup_root, d))]
        assert len(backup_dirs) == 1, backup_dirs
        backup_dir = os.path.join(backup_root, backup_dirs[0])
        assert os.path.isfile(os.path.join(backup_dir, "b-1.0.jar"))
        # 客户端独有保留，禁用/垃圾文件不下发
        assert read_local("mods/clientonly.jar") == b"C" * 20
        assert not local_exists("mods/foo.jar.disabled")
        assert not local_exists("mods/junk.jar.bak-20261205")

        step("4. 再跑一次应为空操作")
        again = mirror_server_mods(cfg, profile)
        assert again["downloaded"] == [], again
        assert again["backed_up"] == [], again
        assert again["errors"] == [], again
        print("重复执行幂等")
    finally:
        srv.stop()

    print("\n全部通过 ✔")


if __name__ == "__main__":
    main()
