"""移动单个文件（PLAN 3.12.2）：小本本与悄悄话之间，先写目标再移来源。

三种同名处理：保留两份（新名字加序号）、覆盖（旧版进历史）、取消。
取消是页面上的选择，不发请求，由页面运行时场景测试。
"""

from __future__ import annotations

import json
import os
import time

from support import pkg_memstore, pkg_tidy, pkg_whisper_state, thing

from test_web_api import body, call, query, route, setup


def make(tmp_path):
    plugin, dashboard = setup(tmp_path)
    key = pkg_memstore.safe_key("Bot-A:FriendMessage:10001")
    # 搬到悄悄话的目标默认是「开」：授权不足时的拦截另有用例（PLAN 3.13.3）
    plugin._whisper_grants.set_state("Bot-A", "10001", "on")
    whisper = plugin._store.whisper_scope_by_key(key)
    notebook = plugin._store.notebook_scope("Bot-A")
    return plugin, dashboard, key, whisper, notebook


def move(dashboard, **payload):
    body(payload)
    return route(dashboard, "migrate_file")


def from_whisper(key, name, conflict="overwrite", dry_run=False):
    return {
        "from": {"scope": "whisper", "key": key},
        "to": {"scope": "notebook", "platform": "Bot-A"},
        "file": name,
        "conflict": conflict,
        "dryRun": dry_run,
    }


def test_move_whisper_to_notebook_keeps_content_source_and_timestamps(tmp_path):
    plugin, dashboard, key, whisper, notebook = make(tmp_path)
    content = thing("health", description="小红的健康", body="最近睡得不好")
    call(whisper.write("health.md", content, source="10001", actor="Bot-A"))
    written = whisper.root / "health.md"
    original = call(whisper.read("health.md"))
    stamp = time.time() - 3 * 86400
    os.utime(written, (stamp, stamp))

    dry = move(dashboard, **from_whisper(key, "health.md", dry_run=True))
    assert dry["status"] == "ok"
    assert dry["data"]["conflict"] is False
    assert dry["data"]["counts"]["added"] == 1
    assert written.is_file()
    assert not (notebook.root / "health.md").exists()

    done = move(dashboard, **from_whisper(key, "health.md"))
    assert done["status"] == "ok", done
    assert done["data"]["moved"] == 1
    assert not written.exists()
    assert [item.file for item in whisper.trash_entries()] == ["health.md"]

    target = notebook.root / "health.md"
    assert target.read_text("utf-8") == original
    assert abs(target.stat().st_mtime - stamp) < 1
    moved = call(notebook.read("health.md"))
    assert "created:" in moved and "updated:" in moved
    assert "source: 10001" in moved
    # 两处都要作废开头块快照
    assert ("notebook", "Bot-A") in plugin.invalidated
    assert ("whisper", key) in plugin.invalidated


def test_move_notebook_to_whisper_lands_only_in_that_conversation(tmp_path):
    _, dashboard, key, whisper, notebook = make(tmp_path)
    call(notebook.write("plans.md", thing("plans", description="计划", body="周三评审")))
    other_key = pkg_memstore.safe_key("Bot-A:FriendMessage:20002")
    payload = {
        "from": {"scope": "notebook", "key": "Bot-A"},
        "to": {"scope": "whisper", "key": key},
        "file": "plans.md",
        "conflict": "overwrite",
    }
    done = move(dashboard, **payload)
    assert done["status"] == "ok", done
    assert done["data"]["moved"] == 1
    assert done["data"]["to"]["key"] == key
    assert "周三评审" in call(whisper.read("plans.md"))
    assert not (notebook.root / "plans.md").exists()
    assert not (tmp_path / "memories" / "whisper" / other_key / "plans.md").exists()


def test_move_conflict_keep_both_uses_numbered_name(tmp_path):
    _, dashboard, key, whisper, notebook = make(tmp_path)
    call(notebook.write("health.md", thing("health", description="目标旧版", body="目标里的旧内容")))
    call(notebook.write("health-2.md", thing("health", description="目标第二份", body="目标里的另一份")))
    call(whisper.write("health.md", thing("health", description="搬来的", body="搬来的内容")))

    done = move(dashboard, **from_whisper(key, "health.md", conflict="keep"))
    assert done["status"] == "ok", done
    data = done["data"]
    assert data["conflict"] is True
    assert data["moved"] == 1
    assert data["renamed"] == [{"from": "health.md", "to": "health-3.md"}]
    assert "目标里的旧内容" in call(notebook.read("health.md"))
    assert "目标里的另一份" in call(notebook.read("health-2.md"))
    assert "搬来的内容" in call(notebook.read("health-3.md"))
    assert not (whisper.root / "health.md").exists()
    assert [item.file for item in whisper.trash_entries()] == ["health.md"]


def test_move_conflict_overwrite_puts_old_version_into_history(tmp_path):
    _, dashboard, key, whisper, notebook = make(tmp_path)
    call(notebook.write("health.md", thing("health", description="目标旧版", body="目标里的旧内容")))
    call(whisper.write("health.md", thing("health", description="搬来的", body="搬来的内容")))

    done = move(dashboard, **from_whisper(key, "health.md", conflict="overwrite"))
    assert done["status"] == "ok", done
    assert done["data"]["moved"] == 1
    assert done["data"]["renamed"] == []
    assert "搬来的内容" in call(notebook.read("health.md"))
    versions = notebook.history_versions("health.md")
    assert any(
        "目标里的旧内容" in notebook.read_history("health.md", version.version)
        for version in versions
    )
    assert not (whisper.root / "health.md").exists()


def test_move_dry_run_reports_conflict_and_writes_nothing(tmp_path):
    _, dashboard, key, whisper, notebook = make(tmp_path)
    call(notebook.write("health.md", thing("health", description="目标旧版", body="目标里的旧内容")))
    call(whisper.write("health.md", thing("health", description="搬来的", body="搬来的内容")))

    dry = move(dashboard, **from_whisper(key, "health.md", conflict="keep", dry_run=True))
    assert dry["status"] == "ok", dry
    assert dry["data"]["conflict"] is True
    assert dry["data"]["renamed"] == [{"from": "health.md", "to": "health-2.md"}]
    assert (whisper.root / "health.md").is_file()
    assert not (notebook.root / "health-2.md").exists()


def test_move_rejects_board_same_scope_and_missing_file(tmp_path):
    plugin, dashboard, key, whisper, _ = make(tmp_path)
    call(whisper.write("health.md", thing("health", body="内容")))
    board_notice = thing("welcome", description="告示", body="正文", signature="管理员")
    call(plugin._store.board_scope().write("welcome.md", board_notice))

    from_board = move(
        dashboard,
        **{
            "from": {"scope": "board", "key": ""},
            "to": {"scope": "notebook", "platform": "Bot-A"},
            "file": "welcome.md",
            "conflict": "overwrite",
        },
    )
    assert from_board["status"] == "error" and "留言板" in from_board["message"]

    to_board = move(
        dashboard,
        **{
            "from": {"scope": "whisper", "key": key},
            "to": {"scope": "board", "key": ""},
            "file": "health.md",
            "conflict": "overwrite",
        },
    )
    assert to_board["status"] == "error" and "留言板" in to_board["message"]

    same = move(
        dashboard,
        **{
            "from": {"scope": "whisper", "key": key},
            "to": {"scope": "whisper", "key": key},
            "file": "health.md",
            "conflict": "overwrite",
        },
    )
    assert same["status"] == "error"

    missing = move(dashboard, **from_whisper(key, "nope.md"))
    assert missing["status"] == "error" and "来源里没有" in missing["message"]

    bad = move(dashboard, **from_whisper(key, "health.md", conflict="rename"))
    assert bad["status"] == "error"
    assert whisper.root.joinpath("health.md").is_file()


def test_move_overwrite_same_content_moves_source_without_error(tmp_path):
    """目标里已经是一模一样的内容：来源照样移进回收站，回执不能说没写进去。"""
    _, dashboard, key, whisper, notebook = make(tmp_path)
    content = thing("health", description="一样", body="一样的内容")
    call(notebook.write("health.md", content))
    call(whisper.write("health.md", content))

    done = move(dashboard, **from_whisper(key, "health.md", conflict="overwrite"))
    assert done["status"] == "ok", done
    assert done["data"]["counts"]["same"] == 1
    assert done["data"]["moved"] == 1
    assert "没有写入目标" not in done["message"]
    assert "相同内容" in done["message"]
    assert not (whisper.root / "health.md").exists()
    assert "一样的内容" in call(notebook.read("health.md"))
    assert not (notebook.root / "health-2.md").exists()


def test_move_overwrite_forgotten_copy_goes_to_trash_not_history(tmp_path):
    """目标里只有已遗忘的同名副本：覆盖时旧版进回收站，页面据此换一种说法。"""
    _, dashboard, key, whisper, notebook = make(tmp_path)
    call(notebook.write("health.md", thing("health", description="旧版", body="遗忘区的旧内容")))
    call(notebook.forget("health.md"))
    call(whisper.write("health.md", thing("health", description="搬来的", body="搬来的内容")))

    dry = move(dashboard, **from_whisper(key, "health.md", dry_run=True))
    assert dry["status"] == "ok", dry
    assert dry["data"]["conflict"] is True
    assert dry["data"]["forgotten"] is True

    done = move(dashboard, **from_whisper(key, "health.md"))
    assert done["status"] == "ok", done
    assert done["data"]["forgotten"] is True
    assert done["data"]["moved"] == 1
    assert "搬来的内容" in call(notebook.read("health.md"))
    assert notebook.history_versions("health.md") == []
    assert not notebook.has_forgotten("health.md")
    assert any(
        "遗忘区的旧内容" in (notebook.read_trash(item.entry) or "")
        for item in notebook.trash_entries()
    )
    assert not (whisper.root / "health.md").exists()


def test_move_keep_both_rejects_names_that_cannot_take_a_suffix(tmp_path):
    """名字已经到长度上限时加不上序号：报错、两份原样不动，不返回非法的新名字。"""
    _, dashboard, key, whisper, notebook = make(tmp_path)
    name = "a" * 118 + ".md"
    assert pkg_memstore.ScopeStore.is_valid_name(name)
    call(notebook.write(name, thing("long", description="目标", body="目标内容")))
    call(whisper.write(name, thing("long", description="来源", body="来源内容")))

    done = move(dashboard, **from_whisper(key, name, conflict="keep"))
    assert done["status"] == "error", done
    assert "加不上序号" in done["message"]
    assert (whisper.root / name).is_file()
    assert "目标内容" in call(notebook.read(name))
    assert call(notebook.read("a" * 118 + "-2.md")) is None


def test_move_keeps_source_when_target_write_is_rejected(tmp_path):
    _, dashboard, key, whisper, notebook = make(tmp_path)
    huge = thing("huge", description="太大", body="x" * pkg_memstore.MAX_FILE_BYTES)
    whisper.root.mkdir(parents=True, exist_ok=True)
    (whisper.root / "huge.md").write_text(huge, encoding="utf-8")

    done = move(dashboard, **from_whisper(key, "huge.md"))
    assert done["status"] == "ok", done
    assert done["data"]["moved"] == 0
    assert done["data"]["counts"]["added"] == 0
    assert (whisper.root / "huge.md").is_file()
    assert not (notebook.root / "huge.md").exists()
    assert "没有写入目标" in done["message"]


# ------------------------------------------------------------ 移动后的整理记录


def _tidy_run(dashboard, key):
    """在悄悄话里跑一次整理并等它结束，返回公开的方案。"""
    body({"scope": "whisper", "key": key})
    started = route(dashboard, "tidy_start")
    assert started["status"] == "ok", started
    query(scope="whisper", key=key)
    task = route(dashboard, "tidy_task")["data"]["task"]
    assert task is not None and task["state"] == "ready", task
    return task


def test_move_drops_source_tidy_plan_with_moved_content(tmp_path):
    """方案还没应用就把文件搬走：源作用域的方案不能留着这份正文。"""
    plugin, dashboard, key, whisper, notebook = make(tmp_path)
    secret = "待整理私密内容-ABC"
    call(whisper.write("health.md", thing("health", body=secret)))

    async def model(prompt, selected=None):
        return (
            json.dumps(
                [
                    {
                        "op": "write",
                        "file": "health.md",
                        "type": "note",
                        "description": "私密",
                        "content": "方案里的" + secret,
                        "reason": "改写",
                    }
                ]
            ),
            [],
        )

    plugin.call_tidy_model = model
    task = _tidy_run(dashboard, key)
    assert "方案里的" + secret in json.dumps(task, ensure_ascii=False)
    sid = f"whisper-{key}"

    done = move(dashboard, **from_whisper(key, "health.md"))
    assert done["status"] == "ok", done
    assert plugin._tidy.task(sid) is None
    # 之后在目标处彻底删除（含历史），两边的 tidy 文件都不该再有正文
    body({"scope": "notebook", "key": "Bot-A", "file": "health.md"})
    purged = route(dashboard, "file_purge")
    assert purged["status"] == "ok", purged
    for path in (tmp_path / "tidy").glob("*.json"):
        text = path.read_text("utf-8")
        assert secret not in text and "方案里的" + secret not in text, path.name


def test_move_clears_source_tidy_run_with_moved_content(tmp_path):
    """应用过的整理记录里留着改动前原文，搬走文件后也要清掉。"""
    plugin, dashboard, key, whisper, notebook = make(tmp_path)
    secret = "私密健康内容-XYZ"
    call(whisper.write("health.md", thing("health", description="私密", body=secret)))

    async def model(prompt, selected=None):
        return (
            json.dumps(
                [
                    {
                        "op": "write",
                        "file": "health.md",
                        "type": "note",
                        "description": "私密",
                        "content": "整理后的" + secret,
                        "reason": "改写",
                    }
                ]
            ),
            [],
        )

    plugin.call_tidy_model = model
    task = _tidy_run(dashboard, key)
    body(
        {
            "scope": "whisper",
            "key": key,
            "operations": task["plan"]["operations"],
        }
    )
    applied = route(dashboard, "consolidate_apply")
    assert applied["status"] == "ok", applied
    sid = f"whisper-{key}"
    assert any(
        op.get("file") == "health.md"
        for run in plugin._tidy.runs(sid)
        for op in run.get("ops") or []
    )

    done = move(dashboard, **from_whisper(key, "health.md"))
    assert done["status"] == "ok", done
    assert plugin._tidy.task(sid) is None
    assert all(
        op.get("file") != "health.md"
        for run in plugin._tidy.runs(sid)
        for op in run.get("ops") or []
    )
    body({"scope": "notebook", "key": "Bot-A", "file": "health.md"})
    purged = route(dashboard, "file_purge")
    assert purged["status"] == "ok", purged
    for path in (tmp_path / "tidy").glob("*.json"):
        assert secret not in path.read_text("utf-8"), path.name


# ------------------------------------------------------------ 无冲突移动的竞态


def test_move_create_refuses_when_target_file_appears_after_preview(tmp_path):
    """预览时没有冲突、真正写入前目标里多了同名文件：拒绝，不能直接覆盖。"""
    _, dashboard, key, whisper, notebook = make(tmp_path)
    call(whisper.write("health.md", thing("health", description="搬来的", body="搬来的内容")))
    dry = move(dashboard, **from_whisper(key, "health.md", dry_run=True))
    assert dry["status"] == "ok"
    assert dry["data"]["conflict"] is False

    call(notebook.write("health.md", thing("health", description="刚出现", body="刚出现的目标内容")))
    done = move(dashboard, **from_whisper(key, "health.md", conflict="create"))
    assert done["status"] == "error", done
    assert "刚出现同名文件" in done["message"]
    assert (whisper.root / "health.md").is_file()
    assert "刚出现的目标内容" in call(notebook.read("health.md"))


def test_move_create_writes_when_target_is_still_free(tmp_path):
    _, dashboard, key, whisper, notebook = make(tmp_path)
    call(whisper.write("health.md", thing("health", description="搬来的", body="搬来的内容")))

    done = move(dashboard, **from_whisper(key, "health.md", conflict="create"))
    assert done["status"] == "ok", done
    assert done["data"]["moved"] == 1
    assert "搬来的内容" in call(notebook.read("health.md"))
    assert not (whisper.root / "health.md").exists()


# ------------------------------------------------------------ 悄悄话按人授权


def test_move_into_private_whisper_requires_open_state(tmp_path):
    """「移动到悄悄话」只能移到状态为「开」的私聊（PLAN 3.13.3）。"""
    plugin, dashboard, key, whisper, notebook = make(tmp_path)
    call(notebook.write("plans.md", thing("plans", description="计划", body="周三评审")))
    payload = {
        "from": {"scope": "notebook", "key": "Bot-A"},
        "to": {"scope": "whisper", "key": key},
        "file": "plans.md",
        "conflict": "overwrite",
    }
    for state in (
        pkg_whisper_state.STATE_READONLY,
        pkg_whisper_state.STATE_NONE,
    ):
        plugin._whisper_grants.set_state("Bot-A", "10001", state)
        result = move(dashboard, **payload)
        assert result["status"] == "error", result
        assert "「开」" in result["message"]
        assert not (whisper.root / "plans.md").exists()
        assert (notebook.root / "plans.md").is_file()

    plugin._whisper_grants.set_state(
        "Bot-A", "10001", pkg_whisper_state.STATE_ON
    )
    done = move(dashboard, **payload)
    assert done["status"] == "ok", done
    assert "周三评审" in call(whisper.read("plans.md"))


def test_move_into_group_whisper_is_not_restricted(tmp_path):
    """群聊没有授权状态，搬到群聊悄悄话的行为与以前一样。"""
    plugin, dashboard, _, _, notebook = make(tmp_path)
    group_key = pkg_memstore.safe_key("Bot-A:GroupMessage:900")
    call(notebook.write("plans.md", thing("plans", description="计划", body="群里的事")))
    done = move(
        dashboard,
        **{
            "from": {"scope": "notebook", "key": "Bot-A"},
            "to": {"scope": "whisper", "key": group_key},
            "file": "plans.md",
            "conflict": "overwrite",
        },
    )
    assert done["status"] == "ok", done
    assert done["data"]["moved"] == 1
    assert not (notebook.root / "plans.md").exists()


def test_move_old_whisper_journal_into_notebook_never_keeps_two_copies(tmp_path):
    """旧悄悄话日记搬回小本本时不能保留两份，避免同一天 -2 篇。"""
    plugin, dashboard, key, whisper, notebook = make(tmp_path)
    call(
        whisper.write(
            "journal-2026-11-27.md",
            thing("journal-2026-11-27", body="旧日记", mem_type="journal"),
        )
    )
    call(
        notebook.write(
            "journal-2026-11-27.md",
            thing("journal-2026-11-27", body="新日记", mem_type="journal"),
        )
    )
    payload = {
        "from": {"scope": "whisper", "key": key},
        "to": {"scope": "notebook", "platform": "Bot-A"},
        "file": "journal-2026-11-27.md",
        "conflict": "keep",
        "dryRun": True,
    }
    result = move(dashboard, **payload)
    assert result["status"] == "error"
    assert "不能保留两份" in result["message"]
    assert not notebook.exists("journal-2026-11-27-2.md")


def test_move_oversized_whisper_journal_into_notebook_is_refused(tmp_path):
    plugin, dashboard, key, whisper, notebook = make(tmp_path)
    call(
        whisper.write(
            "journal-2026-11-27.md",
            thing(
                "journal-2026-11-27",
                body="字" * 3001,
                mem_type="journal",
            ),
        )
    )
    result = move(
        dashboard,
        **{
            "from": {"scope": "whisper", "key": key},
            "to": {"scope": "notebook", "platform": "Bot-A"},
            "file": "journal-2026-11-27.md",
            "conflict": "overwrite",
            "dryRun": True,
        },
    )
    assert result["status"] == "error"
    assert "超过 3000" in result["message"]
    assert not notebook.exists("journal-2026-11-27.md")
