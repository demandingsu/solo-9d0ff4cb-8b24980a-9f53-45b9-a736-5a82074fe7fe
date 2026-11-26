"""历史页改造的行为测试：

- 现行场次单列、封存记录倒序分页（每页最多 20 条）；
- 按场次号定位（含“不在本轮列表”时的保留当前页 + 原因提示）；
- 快照锚点：本轮定位/翻页只看首次打开时已封存的场次，翻页中途撤场不串页，
  「从头查看」才纳入新封存；翻页链接重启后仍可用；
- 旧数据卷迁移：原有封存按撤场时间倒序、同秒按场次号倒序；
- 封存分页查询走 idx_matches_archive_seq 索引。
"""
import html as html_module
import re
import sqlite3

import pytest

from app import create_app
from app.db import connect


@pytest.fixture()
def app(tmp_path):
    db_path = tmp_path / "referee_test.db"
    app = create_app({"TESTING": True, "DB_PATH": str(db_path)})
    app.config["DB_PATH"] = str(db_path)
    yield app


@pytest.fixture()
def client(app):
    return app.test_client()


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #

ARCHIVE_ROW_RE = re.compile(r'data-testid="history-row-(\d+)"')
ACTIVE_ROW_RE = re.compile(r'data-testid="active-row-(\d+)"')


def archive_ids(page_html: str) -> list[int]:
    """封存表里自上而下的场次号。"""
    return [int(x) for x in ARCHIVE_ROW_RE.findall(page_html)]


def active_ids(page_html: str) -> list[int]:
    return [int(x) for x in ACTIVE_ROW_RE.findall(page_html)]


def page_asof(page_html: str) -> int:
    m = re.search(r'name="asof" value="(\d+)"', page_html)
    assert m, "页面应带 asof 隐藏字段"
    return int(m.group(1))


def pager_href(page_html: str, testid: str) -> str | None:
    m = re.search(rf'data-testid="{testid}"\s+href="([^"]+)"', page_html)
    return html_module.unescape(m.group(1)) if m else None


def get(client, path: str) -> str:
    resp = client.get(path)
    assert resp.status_code == 200, (path, resp.status_code)
    return resp.get_data(as_text=True)


def state(client):
    return client.get("/api/state").get_json()


def withdraw_all_active(client) -> list[int]:
    """撤下全部现行场次，返回被撤下的场次号（按撤场先后排列）。"""
    ids = []
    for m in state(client)["matches"]:
        if m["status"] == "active":
            client.post(f"/matches/{m['id']}/withdraw")
            ids.append(m["id"])
    return ids


def make_archive(client) -> int:
    """新建一对配对再撤下，返回被撤下的场次号（产生一条封存）。"""
    r = client.post("/pairings", json={"player1_id": 1, "player2_id": 5})
    assert r.status_code == 200, r.get_data(as_text=True)
    new_id = r.get_json()["new_match_id"]
    resp = client.post(f"/matches/{new_id}/withdraw")
    assert resp.status_code == 302
    return new_id


def make_archives(client, n: int) -> list[int]:
    """先撤下全部现行场次，再新建并撤下 n 场。

    返回全部封存场次号，按撤场先后（旧→新）排列。
    """
    return withdraw_all_active(client) + [make_archive(client) for _ in range(n)]


# --------------------------------------------------------------------------- #
# 现行场次单列 / 封存倒序
# --------------------------------------------------------------------------- #

def test_active_matches_listed_separately_from_archives(client):
    ids = [m["id"] for m in state(client)["matches"]]
    victim = ids[0]

    client.post(f"/matches/{victim}/withdraw")
    page = get(client, "/history")

    assert active_ids(page) == [i for i in ids if i != victim][::-1]
    assert archive_ids(page) == [victim]
    # 现行场次不出现在封存表，撤下场次不出现在现行表
    assert f'data-testid="active-row-{victim}"' not in page
    for i in ids:
        if i != victim:
            assert f'data-testid="history-row-{i}"' not in page
    # 原场次链接与重配操作保留
    assert f'href="/matches/{victim}"' in page
    assert f'data-testid="history-repair-{victim}"' in page


def test_archives_sorted_by_withdrawal_order_desc(client):
    ids = make_archives(client, 3)  # 旧 → 新
    page = get(client, "/history")
    assert archive_ids(page) == ids[::-1]  # 最新封存在前


# --------------------------------------------------------------------------- #
# 分页：每页最多 20 条，双向翻页
# --------------------------------------------------------------------------- #

def test_pagination_20_per_page_and_bidirectional(client):
    ids = make_archives(client, 23)  # 加上撤下的初始场次，共 25 条封存（旧 → 新）

    page1 = get(client, "/history")
    assert archive_ids(page1) == ids[::-1][:20]  # 最新 20 条
    assert "本页 20 条" in page1
    older = pager_href(page1, "pager-older")
    assert older is not None
    assert pager_href(page1, "pager-newer") is None  # 首页没有更新的
    assert f"asof={page_asof(page1)}" in older

    page2 = get(client, older)
    assert archive_ids(page2) == ids[::-1][20:]  # 余下 5 条更早的
    assert "本页 5 条" in page2
    assert pager_href(page2, "pager-older") is None
    newer = pager_href(page2, "pager-newer")
    assert newer is not None

    back = get(client, newer)  # 还能翻回更新的记录
    assert archive_ids(back) == ids[::-1][:20]


# --------------------------------------------------------------------------- #
# 按场次号定位
# --------------------------------------------------------------------------- #

def test_locate_by_match_number_shows_it_then_older(client):
    ids = make_archives(client, 6)  # 旧 → 新
    target = ids[2]  # 中间偏旧的一场

    page = get(client, "/history")
    asof = page_asof(page)

    resp = client.get(f"/history?match={target}&asof={asof}")
    assert resp.status_code == 302
    location = resp.headers["Location"]
    assert f"asof={asof}" in location and "start=" in location

    landed = get(client, location)
    # 从该场开始，往更早的封存依次列出
    assert archive_ids(landed) == ids[2::-1]
    # 也能往更新的记录翻
    newer = pager_href(landed, "pager-newer")
    assert newer is not None
    assert archive_ids(get(client, newer))[0] == ids[-1]


def test_locate_unknown_match_keeps_page_and_explains(client):
    make_archives(client, 3)
    page = get(client, "/history")
    asof = page_asof(page)

    resp = client.get(f"/history?match=99999&asof={asof}")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/history?asof={asof}")
    landed = get(client, resp.headers["Location"])
    assert "场次 #99999 不存在" in landed
    assert asof == page_asof(landed)  # 保留当前页（同一轮列表）


def test_locate_active_match_keeps_page_and_explains(client):
    make_archives(client, 2)
    # 新建一场但先不撤：它是现行场次
    r = client.post("/pairings", json={"player1_id": 1, "player2_id": 5})
    active_id = r.get_json()["new_match_id"]

    page = get(client, "/history")
    asof = page_asof(page)
    resp = client.get(f"/history?match={active_id}&asof={asof}")
    assert resp.status_code == 302
    landed = get(client, resp.headers["Location"])
    assert "尚未封存" in landed
    assert active_id in active_ids(landed)


def test_locate_failure_preserves_current_paging_position(client):
    ids = make_archives(client, 25)
    page1 = get(client, "/history")
    older = pager_href(page1, "pager-older")

    # 在第 2 页上输入一个不存在的场次号：保留第 2 页
    resp = client.get(older + "&match=99999")
    assert resp.status_code == 302
    assert resp.headers["Location"] == older
    landed = get(client, resp.headers["Location"])
    assert "场次 #99999 不存在" in landed
    assert archive_ids(landed) == ids[::-1][20:]


# --------------------------------------------------------------------------- #
# 快照：翻页中途撤场不串页；「从头查看」纳入新封存；链接重启后可用
# --------------------------------------------------------------------------- #

def test_withdrawal_mid_paging_does_not_leak_into_snapshot(client):
    ids = make_archives(client, 25)

    page1 = get(client, "/history")          # 首次打开，锚定快照
    asof = page_asof(page1)
    older = pager_href(page1, "pager-older")

    # 翻页中途：裁判又撤下一场
    r = client.post("/pairings", json={"player1_id": 1, "player2_id": 5})
    late_id = r.get_json()["new_match_id"]
    client.post(f"/matches/{late_id}/withdraw")

    # 本轮列表（首页与后续页）都看不到刚撤下的场次
    again1 = get(client, f"/history?asof={asof}")
    assert late_id not in archive_ids(again1)
    assert archive_ids(again1) == ids[::-1][:20]
    page2 = get(client, older)
    assert late_id not in archive_ids(page2)
    assert archive_ids(page2) == ids[::-1][20:]

    # 按号定位它：不在本轮列表 -> 保留当前页并说明原因
    resp = client.get(f"/history?match={late_id}&asof={asof}")
    assert resp.status_code == 302
    landed = get(client, resp.headers["Location"])
    assert "本次列表打开之后才封存" in landed
    assert "从头查看" in landed

    # 点「从头查看」：新封存立即出现在最新一页最前面
    fresh = get(client, "/history")
    assert archive_ids(fresh)[0] == late_id
    assert page_asof(fresh) == asof + 1


def test_paging_links_survive_restart(client, app, tmp_path):
    ids = make_archives(client, 25)
    page1 = get(client, "/history")
    older = pager_href(page1, "pager-older")
    expected = archive_ids(get(client, older))

    # 模拟重启：同一数据文件再起一个应用实例，原翻页链接照常可用
    app2 = create_app({"TESTING": True, "DB_PATH": app.config["DB_PATH"]})
    client2 = app2.test_client()
    assert archive_ids(get(client2, older)) == expected
    assert archive_ids(get(client2, "/history")) == ids[::-1][:20]


# --------------------------------------------------------------------------- #
# 旧数据卷迁移：原有封存按撤场时间倒序、同秒按场次号倒序
# --------------------------------------------------------------------------- #

OLD_DDL = """
CREATE TABLE players (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL,
    group_name TEXT NOT NULL, draw_no INTEGER NOT NULL
);
CREATE TABLE matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round TEXT NOT NULL DEFAULT 'SF',
    bracket_code TEXT, table_no INTEGER,
    player1_id INTEGER, player2_id INTEGER,
    score1 INTEGER, score2 INTEGER,
    status TEXT NOT NULL DEFAULT 'active',
    withdraw_reason TEXT, pair_key TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT, withdrawn_at TEXT
);
"""

PLAYERS = [(1, "陈一鸣", "A", 1), (2, "林浩然", "A", 2), (3, "赵子轩", "A", 3),
           (4, "周雨桐", "B", 4), (5, "吴俊杰", "B", 5), (6, "郑晓峰", "B", 6)]


def build_old_volume(path):
    """造一个旧版本（无 archive_seq 列）的数据文件，内含若干已封存记录。"""
    conn = sqlite3.connect(path)
    conn.executescript(OLD_DDL)
    conn.executemany(
        "INSERT INTO players (id, name, group_name, draw_no) VALUES (?,?,?,?)",
        PLAYERS,
    )

    def seal(p1, p2, withdrawn_at, created_at):
        cur = conn.execute(
            """INSERT INTO matches
               (round, player1_id, player2_id, score1, score2, status,
                withdraw_reason, pair_key, created_at, withdrawn_at)
               VALUES ('SF', ?, ?, 3, 1, 'withdrawn', 'manual', ?, ?, ?)""",
            (p1, p2, f"{min(p1, p2)}-{max(p1, p2)}", created_at, withdrawn_at),
        )
        return cur.lastrowid

    ids = {}
    # 同一秒撤下的两场：场次号大的应排在前面
    ids["a"] = seal(1, 5, "2026-11-20T10:00:00+00:00", "2026-11-20T09:00:00+00:00")
    ids["b"] = seal(4, 2, "2026-11-20T10:00:00+00:00", "2026-11-20T09:30:00+00:00")
    # 更新的一场
    ids["c"] = seal(1, 2, "2026-11-21T09:00:00+00:00", "2026-11-21T08:00:00+00:00")
    # 极端旧数据：撤场时间缺失，按创建时间兜底排到最旧
    ids["d"] = seal(2, 3, None, "2026-11-19T08:00:00+00:00")
    conn.commit()
    conn.close()
    return ids


def test_old_volume_backfills_archive_seq_and_orders_correctly(tmp_path):
    db_path = tmp_path / "old_volume.db"
    ids = build_old_volume(str(db_path))

    app = create_app({"TESTING": True, "DB_PATH": str(db_path)})
    page = app.test_client().get("/history").get_data(as_text=True)

    # 撤场时间倒序；同秒按场次号倒序；缺失撤场时间的最旧
    assert archive_ids(page) == [ids["c"], ids["b"], ids["a"], ids["d"]]

    # 回填后的序号本身也严格按这个顺序递增
    conn = connect(str(db_path))
    seq_of = {
        r["id"]: r["archive_seq"]
        for r in conn.execute(
            "SELECT id, archive_seq FROM matches WHERE status='withdrawn'"
        )
    }
    conn.close()
    assert seq_of[ids["d"]] < seq_of[ids["a"]] < seq_of[ids["b"]] < seq_of[ids["c"]]
    assert all(v is not None for v in seq_of.values())

    # 迁移后再撤场：新封存接在旧序号之后，新开列表立即能看到
    client = app.test_client()
    withdraw_all_active(client)  # 启动时自动生成的现行半决赛先撤掉
    new_id = make_archive(client)
    page = get(client, "/history")
    assert archive_ids(page)[0] == new_id


# --------------------------------------------------------------------------- #
# 索引：封存分页/定位用索引直接定位，只取本页 + 1 条
# --------------------------------------------------------------------------- #

def test_archive_page_query_uses_index(app):
    conn = connect(app.config["DB_PATH"])
    try:
        plan = conn.execute(
            """EXPLAIN QUERY PLAN
               SELECT * FROM matches
                WHERE status = 'withdrawn' AND archive_seq IS NOT NULL
                  AND archive_seq <= ?
                ORDER BY archive_seq DESC LIMIT 21""",
            (5,),
        ).fetchall()
        details = " ".join(r["detail"] for r in plan)
        assert "idx_matches_archive_seq" in details
        assert "SCAN" not in details.upper()

        # 按场次号定位走主键
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT id, status, archive_seq"
            " FROM matches WHERE id = ?",
            (1,),
        ).fetchall()
        assert "PRIMARY KEY" in " ".join(r["detail"] for r in plan).upper()
    finally:
        conn.close()
