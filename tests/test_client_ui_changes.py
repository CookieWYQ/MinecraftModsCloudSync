# -*- coding: utf-8 -*-
"""客户端界面回归（v1.3.5）：变更标注 + 下载/应用按钮 + 自动同步手动拉取。

覆盖用户反馈的三类问题：
1. 客户端检测到新文件后，「下载并应用更新」按钮必须可用且醒目（主按钮配色）；
2. 待办列表首列明确标注「新增 / 修改 / 删除」（新增=本地没有、修改=内容不同、
   已一致的不再显示，避免已同步完的服务器被误报成「还有新更新」）；
3. 自动同步关闭时「立即检测并拉取」仍可手动执行一次，不再是灰色不可用；
4. 托盘启动期间未选中服务器时，检查完成后也能自动兜底选中并启用按钮；
5. 服务端「更新服务端」「发布待办」页的变更文案与客户端一致（新增/修改/删除）。
"""
import hashlib
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtWidgets import QApplication  # noqa: E402

from app_common.app_config import ClientConfig  # noqa: E402
from app_common.profile import build_profile_content, new_server_id  # noqa: E402
from app_common.tasks import TaskItem, TodoManifest  # noqa: E402

APP = QApplication.instance() or QApplication([])

from client_app.ui.main_window import (  # noqa: E402
    CHANGE_ADD,
    CHANGE_DEL,
    CHANGE_MOD,
    ClientMainWindow,
)

TMP = tempfile.mkdtemp(prefix="client_ui_changes_")


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _make_window():
    cfg = ClientConfig(os.path.join(TMP, "client.json"))
    sid = new_server_id()
    cfg.add_profile("测试服", sid,
                    build_profile_content("测试服", sid, {
                        "host": "127.0.0.1", "port": 22,
                        "username": "u", "password": "p"}))
    game = os.path.join(TMP, "game")
    os.makedirs(os.path.join(game, "mods"), exist_ok=True)
    with open(os.path.join(game, "mods", "existing.jar"), "wb") as f:
        f.write(b"old")
    with open(os.path.join(game, "mods", "same.jar"), "wb") as f:
        f.write(b"same")
    with open(os.path.join(game, "mods", "old.jar"), "wb") as f:
        f.write(b"remove me")
    cfg.local_mc_dir = game
    win = ClientMainWindow(cfg)
    return cfg, win, sid, game


def _manifest():
    m = TodoManifest(version="test-1")
    m.tasks = [
        TaskItem(action="install", category="mods", target="mods/existing.jar",
                 description="替换已有", hash=_md5(b"new")),
        TaskItem(action="install", category="mods", target="mods/new.jar",
                 description="全新模组", hash=_md5(b"brand new")),
        TaskItem(action="delete", category="mods", target="mods/old.jar",
                 description="删除旧模组"),
        TaskItem(action="download", category="mods", target="mods/shared.jar",
                 description="共享区下载", hash=_md5(b"shared")),
        TaskItem(action="install", category="mods", target="mods/same.jar",
                 description="本地已一致", hash=_md5(b"same")),
    ]
    return m


def main() -> None:
    cfg, win, sid, game = _make_window()
    m = _manifest()

    # 1) 变更类型判定：内容不同 → 修改；本地没有 → 新增；已一致 → 不显示；delete → 删除
    kinds = [win._task_change_kind(t) for t in m.tasks]
    assert kinds == [CHANGE_MOD, CHANGE_ADD, CHANGE_DEL, CHANGE_ADD, ""], kinds
    rows, same, unknown = win._collect_changes(m.tasks)
    assert len(rows) == 4 and same == 1 and unknown == 0, (len(rows), same, unknown)
    print("变更类型判定：新增/修改/删除 正确（内容不同=修改，已一致不显示）")

    # 2) 检测到更新后：按钮可用 + 主按钮配色 + 变更概览 + 表格首列标注
    win._manifests[sid] = m
    win._has_new[sid] = True
    win._refresh_detail()
    assert win.btn_apply.isEnabled(), "检测到更新后「下载并应用更新」必须可用"
    assert win.btn_apply.objectName() == "primary", "有更新时按钮应使用主按钮配色"
    assert win.btn_apply.text() == "下载并应用更新", win.btn_apply.text()
    summary = win.lbl_change_summary.text()
    assert "新增 2" in summary and "修改 1" in summary and "删除 1" in summary, summary
    assert "已一致" in summary, summary
    assert win.table.rowCount() == 4, win.table.rowCount()
    assert win.table.horizontalHeaderItem(0).text() == "变更"
    col0 = [win.table.item(r, 0).text() for r in range(4)]
    assert sorted(col0) == sorted([CHANGE_MOD, CHANGE_ADD, CHANGE_DEL, CHANGE_ADD]), col0
    # 颜色：新增绿、修改蓝、删除红，且不同变更类型颜色不同
    colors = {win.table.item(r, 0).text(): win.table.item(r, 0).foreground().color().name()
              for r in range(4)}
    assert colors[CHANGE_ADD] != colors[CHANGE_DEL]
    assert colors[CHANGE_MOD] != colors[CHANGE_DEL]
    print("更新按钮/概览/表格标注：通过", colors)

    # 3) 没有新更新：按钮不可用、无主按钮配色、概览清空
    win._has_new[sid] = False
    win._refresh_detail()
    assert not win.btn_apply.isEnabled()
    assert win.btn_apply.objectName() == ""
    assert win.table.rowCount() == 0, "已是最新时不应再铺任务行，避免误以为还有更新"
    assert win.lbl_change_summary.text() == "", win.lbl_change_summary.text()
    print("无更新时按钮状态：正确")

    # 4) 自动同步关闭时，手动「立即检测并拉取」仍可用，且状态提示说明可手动同步
    win.config.auto_sync_enabled = False
    win._refresh_auto_status()
    assert win.btn_auto_now.isEnabled(), "自动同步关闭不应禁用一次性手动拉取"
    assert "立即检测并拉取" in win.lbl_auto_status.text(), win.lbl_auto_status.text()
    print("自动同步关闭时手动拉取：可用")

    # 5) 兜底：当前没有选中服务器（托盘启动期间完成检查）时也能恢复按钮
    win._current_sid = None
    win._has_new[sid] = True
    win._refresh_detail()
    assert win._current_sid == sid, "应兜底选中第一台服务器"
    assert win.btn_apply.isEnabled(), "兜底后按钮应可用"
    print("未选中服务器兜底：通过")

    win.tray.hide()
    win.close()
    win.deleteLater()
    APP.processEvents()

    # 6) 服务端变更文案与颜色（与客户端统一：新增 / 修改 / 删除）
    from server_app.ui.remote_page import STATUS_COLORS, STATUS_LABELS, STATUS_TIPS
    from server_app.ui.todo_page import CHANGE_COLORS, CHANGE_LABELS

    assert "新增" in STATUS_LABELS["new"]
    assert "修改" in STATUS_LABELS["update"]
    assert "删除" in STATUS_LABELS["obsolete"] and "删除" in STATUS_LABELS["junk"]
    for key in ("new", "update", "obsolete", "junk"):
        assert key in STATUS_COLORS, key
        assert key in STATUS_TIPS, key
    assert "新增" in CHANGE_LABELS["new"]
    assert "修改" in CHANGE_LABELS["update"]
    assert "删除" in CHANGE_LABELS["deleted"] and "删除" in CHANGE_LABELS["obsolete"]
    for key in ("new", "update", "deleted", "obsolete"):
        assert key in CHANGE_COLORS, key
    print("服务端变更文案：与客户端一致（新增/修改/删除）")

    print("\nCLIENT UI CHANGES OK")


if __name__ == "__main__":
    main()
