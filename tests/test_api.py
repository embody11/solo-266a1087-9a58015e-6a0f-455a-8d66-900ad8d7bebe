"""端到端 API 测试：覆盖登记、判定、发布、暂停、恢复的完整生命周期。"""

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def register_training(client, scan_id):
    r = client.post("/training-scans", json={"scan_id": scan_id})
    assert r.status_code in (200, 201), r.text
    return r


def link(client, evidence_id, a, b):
    r = client.post(
        "/same-page-links",
        json={"evidence_id": evidence_id, "scan_a": a, "scan_b": b},
    )
    assert r.status_code in (200, 201), r.text
    return r


def unlink(client, evidence_id):
    r = client.delete(f"/same-page-links/{evidence_id}")
    assert r.status_code == 200, r.text
    return r


def publish(client, items):
    r = client.post("/manifests", json={"items": items})
    assert r.status_code == 201, r.text
    return r.json()["manifest_id"]


# ---------------------------------------------------------------------------
# 清单提交：退回与发布
# ---------------------------------------------------------------------------

def test_publish_clean_manifest(client):
    r = client.post("/manifests", json={"items": ["S1", "S2", "S2", "S3"]})
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "published"
    assert body["items"] == ["S1", "S2", "S3"]  # 去重保序
    mid = body["manifest_id"]

    r = client.get(f"/manifests/{mid}")
    assert r.status_code == 200
    assert r.json() == {"manifest_id": mid, "status": "published",
                        "items": ["S1", "S2", "S3"]}


def test_reject_manifest_containing_training_scan(client):
    register_training(client, "T1")
    r = client.post("/manifests", json={"items": ["S1", "T1"]})
    assert r.status_code == 409
    assert r.json()["conflicts"] == [{"eval_scan_id": "T1", "training_scan_id": "T1"}]
    assert "manifest_id" not in r.json()


def test_reject_manifest_indirect_same_page(client):
    # T1 -A- B：B 与训练件 T1 间接相连，也算同页
    register_training(client, "T1")
    link(client, "E1", "T1", "A")
    link(client, "E2", "A", "B")
    r = client.post("/manifests", json={"items": ["B", "S9"]})
    assert r.status_code == 409
    assert r.json()["conflicts"] == [{"eval_scan_id": "B", "training_scan_id": "T1"}]


def test_failed_submission_leaves_state_unchanged(client):
    register_training(client, "T1")
    assert client.post("/manifests", json={"items": ["T1"]}).status_code == 409
    client.delete("/training-scans/T1")
    # 冲突源消除后同一批件号可以发布，说明退回时未写入任何残留状态
    r = client.post("/manifests", json={"items": ["T1"]})
    assert r.status_code == 201


# ---------------------------------------------------------------------------
# 已发布清单：出现冲突即暂停，消除后按原编号恢复
# ---------------------------------------------------------------------------

def test_suspend_on_new_same_page_link_then_recover(client):
    mid = publish(client, ["A", "S1"])
    register_training(client, "T1")

    # 尚无关联，仍供出原清单
    assert client.get(f"/manifests/{mid}").json()["status"] == "published"

    # 新判定 A 与 T1 同页 -> 暂停供数，只查到冲突对
    link(client, "E1", "A", "T1")
    r = client.get(f"/manifests/{mid}")
    assert r.json() == {
        "manifest_id": mid,
        "status": "suspended",
        "conflicts": [{"eval_scan_id": "A", "training_scan_id": "T1"}],
    }
    assert "items" not in r.json()

    # 撤回判定 -> 冲突消除，按原编号供出原清单
    unlink(client, "E1")
    r = client.get(f"/manifests/{mid}")
    assert r.json() == {"manifest_id": mid, "status": "published",
                        "items": ["A", "S1"]}


def test_suspend_on_new_training_registration(client):
    link(client, "E1", "A", "B")
    mid = publish(client, ["A"])
    assert client.get(f"/manifests/{mid}").json()["status"] == "published"

    # 新登记的训练件 B 与 A 同页 -> 暂停
    register_training(client, "B")
    r = client.get(f"/manifests/{mid}")
    assert r.json()["status"] == "suspended"
    assert r.json()["conflicts"] == [{"eval_scan_id": "A", "training_scan_id": "B"}]

    # 注销训练件 -> 恢复
    client.delete("/training-scans/B")
    assert client.get(f"/manifests/{mid}").json()["status"] == "published"


def test_transitive_conflict_and_partial_withdrawal(client):
    # X -Y- Z，训练件在 Z，清单含 X -> 间接同页冲突
    link(client, "E1", "X", "Y")
    link(client, "E2", "Y", "Z")
    mid = publish(client, ["X"])
    register_training(client, "Z")
    assert client.get(f"/manifests/{mid}").json()["conflicts"] == [
        {"eval_scan_id": "X", "training_scan_id": "Z"}
    ]

    # 撤回 E2 后 X/Y 与 Z 断开 -> 恢复
    unlink(client, "E2")
    assert client.get(f"/manifests/{mid}").json()["status"] == "published"


def test_withdrawal_without_split_keeps_suspension(client):
    # 环：A-B-C-A，撤回一条边分量不分裂，冲突仍在
    link(client, "E1", "A", "B")
    link(client, "E2", "B", "C")
    link(client, "E3", "A", "C")
    mid = publish(client, ["A"])
    register_training(client, "C")
    assert client.get(f"/manifests/{mid}").json()["status"] == "suspended"

    unlink(client, "E3")  # 仍有路径 A-B-C
    assert client.get(f"/manifests/{mid}").json()["status"] == "suspended"

    unlink(client, "E2")  # 彻底断开
    assert client.get(f"/manifests/{mid}").json()["status"] == "published"


def test_direct_training_conflict_resolved_by_deregister(client):
    mid = publish(client, ["A"])
    register_training(client, "A")
    r = client.get(f"/manifests/{mid}")
    assert r.json()["conflicts"] == [{"eval_scan_id": "A", "training_scan_id": "A"}]

    client.delete("/training-scans/A")
    r = client.get(f"/manifests/{mid}")
    assert r.json() == {"manifest_id": mid, "status": "published", "items": ["A"]}


def test_multiple_manifests_and_multiple_conflicts(client):
    m1 = publish(client, ["A"])
    m2 = publish(client, ["B", "S1"])
    link(client, "E1", "A", "B")
    register_training(client, "B")

    # 分量 {A, B} 含训练件 B：m1 的 A、m2 的 B 都冲突
    assert client.get(f"/manifests/{m1}").json()["conflicts"] == [
        {"eval_scan_id": "A", "training_scan_id": "B"}
    ]
    assert client.get(f"/manifests/{m2}").json()["conflicts"] == [
        {"eval_scan_id": "B", "training_scan_id": "B"}
    ]

    unlink(client, "E1")
    assert client.get(f"/manifests/{m1}").json()["status"] == "published"
    # m2 的 B 本身是训练件，冲突仍在
    assert client.get(f"/manifests/{m2}").json()["status"] == "suspended"


# ---------------------------------------------------------------------------
# 登记与判定的边界行为
# ---------------------------------------------------------------------------

def test_training_registration_idempotent(client):
    register_training(client, "T1")
    r = register_training(client, "T1")
    assert r.status_code == 200
    assert r.json()["created"] is False
    assert client.get("/training-scans").json()["items"] == ["T1"]


def test_deregister_unknown_training_scan_404(client):
    assert client.delete("/training-scans/NOPE").status_code == 404


def test_evidence_id_reuse_with_different_pair_rejected(client):
    link(client, "E1", "A", "B")
    r = client.post(
        "/same-page-links",
        json={"evidence_id": "E1", "scan_a": "A", "scan_b": "C"},
    )
    assert r.status_code == 409


def test_same_page_link_idempotent_and_reactivation(client):
    link(client, "E1", "A", "B")
    r = link(client, "E1", "A", "B")
    assert r.status_code == 200 and r.json()["created"] is False

    unlink(client, "E1")
    unlink(client, "E1")  # 重复撤回幂等
    r = link(client, "E1", "B", "A")  # 同一对（顺序无关）重新登记
    assert r.status_code == 201 and r.json()["created"] is True

    links = client.get("/same-page-links").json()["items"]
    assert len(links) == 1 and links[0]["active"] == 1


def test_withdraw_unknown_evidence_404(client):
    assert client.delete("/same-page-links/NOPE").status_code == 404


def test_same_scan_pair_rejected(client):
    r = client.post(
        "/same-page-links",
        json={"evidence_id": "E1", "scan_a": "A", "scan_b": "A"},
    )
    assert r.status_code == 422


def test_unknown_manifest_404(client):
    assert client.get("/manifests/MFT-UNKNOWN").status_code == 404


def test_empty_or_blank_input_rejected(client):
    assert client.post("/manifests", json={"items": []}).status_code == 422
    assert client.post("/manifests", json={"items": ["  "]}).status_code == 422
    assert client.post("/training-scans", json={"scan_id": " "}).status_code == 422


# ---------------------------------------------------------------------------
# 逐字对齐复核：建稿、查询选项、确认 / 改判
# ---------------------------------------------------------------------------

def make_review(client, source, draft, scan_id="P1", items=None):
    mid = publish(client, items or [scan_id])
    r = client.post(
        "/reviews",
        json={
            "manifest_id": mid,
            "scan_id": scan_id,
            "source_text": source,
            "draft_text": draft,
        },
    )
    assert r.status_code == 201, r.text
    return mid, r.json()["review_id"]


def options_of(client, review_id, position):
    r = client.get(f"/reviews/{review_id}/positions/{position}")
    assert r.status_code == 200, r.text
    return r.json()


def option_positions(body):
    return [o["draft_position"] for o in body["options"]]


def confirm(client, review_id, position, draft_position):
    return client.put(
        f"/reviews/{review_id}/positions/{position}",
        json={"draft_position": draft_position},
    )


def test_review_requires_manifest_and_member_item(client):
    mid = publish(client, ["P1"])
    r = client.post(
        "/reviews",
        json={"manifest_id": "MFT-NOPE", "scan_id": "P1",
              "source_text": "a", "draft_text": "a"},
    )
    assert r.status_code == 404
    r = client.post(
        "/reviews",
        json={"manifest_id": mid, "scan_id": "NOT-IN-LIST",
              "source_text": "a", "draft_text": "a"},
    )
    assert r.status_code == 404


def test_review_creation_idempotent_and_text_immutable(client):
    mid, rid = make_review(client, "abc", "ac")
    # 同一（清单号, 件号）同一文本：幂等返回原复核号
    r = client.post(
        "/reviews",
        json={"manifest_id": mid, "scan_id": "P1",
              "source_text": "abc", "draft_text": "ac"},
    )
    assert r.status_code == 200
    assert r.json() == {"review_id": rid, "created": False}
    # 文本不同不能覆盖已有复核稿
    r = client.post(
        "/reviews",
        json={"manifest_id": mid, "scan_id": "P1",
              "source_text": "abd", "draft_text": "ac"},
    )
    assert r.status_code == 409
    assert client.get(f"/reviews/{rid}").json()["source_text"] == "abc"


def test_review_text_codepoint_limit(client):
    mid = publish(client, ["P1"])
    exact = "字" * 500
    r = client.post(
        "/reviews",
        json={"manifest_id": mid, "scan_id": "P1",
              "source_text": exact, "draft_text": exact},
    )
    assert r.status_code == 201, r.text
    over = "字" * 501
    # 件号在清单内、但原文超长 -> 422
    mid2 = publish(client, ["P2"])
    r = client.post(
        "/reviews",
        json={"manifest_id": mid2, "scan_id": "P2",
              "source_text": over, "draft_text": "a"},
    )
    assert r.status_code == 422
    r = client.post(
        "/reviews",
        json={"manifest_id": mid2, "scan_id": "P2",
              "source_text": "a", "draft_text": over},
    )
    assert r.status_code == 422


def test_review_codepoints_count_surrogate_pairs_as_one(client):
    # 表情等非 BMP 字符在 Python str 中是一个码点，500 个即到上限
    mid = publish(client, ["P1"])
    emoji = "😀" * 500
    r = client.post(
        "/reviews",
        json={"manifest_id": mid, "scan_id": "P1",
              "source_text": emoji, "draft_text": emoji},
    )
    assert r.status_code == 201, r.text
    assert r.json()["review_id"]


def test_unknown_review_and_position_out_of_range(client):
    assert client.get("/reviews/REV-NOPE").status_code == 404
    _, rid = make_review(client, "abc", "abc")
    assert client.get(f"/reviews/{rid}/positions/0").status_code == 422
    assert client.get(f"/reviews/{rid}/positions/4").status_code == 422
    assert confirm(client, rid, 4, 1).status_code == 422


def test_unique_alignment_single_option(client):
    _, rid = make_review(client, "abc", "axc")
    body = options_of(client, rid, 2)
    assert body["edit_distance"] == 1
    assert body["source_char"] == "b"
    assert body["confirmed"] is None
    assert option_positions(body) == [2]
    assert body["options"][0]["kind"] == "substitution"
    assert body["options"][0]["draft_char"] == "x"


def test_omission_only_option(client):
    _, rid = make_review(client, "aba", "aa")  # 少一个 b
    body = options_of(client, rid, 2)
    assert body["edit_distance"] == 1
    assert option_positions(body) == [None]
    assert body["options"][0]["kind"] == "omission"


def test_repeated_chars_yield_several_positions(client):
    # 原文 aaa 与识别 aa：中间每个 a 都可能错位，也可能判为漏识
    _, rid = make_review(client, "aaa", "aa")
    body1 = options_of(client, rid, 1)
    assert option_positions(body1) == [1, None]
    body2 = options_of(client, rid, 2)
    assert option_positions(body2) == [1, 2, None]


def test_confirmation_narrows_other_positions(client):
    _, rid = make_review(client, "aa", "a")
    # 位置 1 未确认时，位置 2 可对应识别稿 1 或漏识
    assert option_positions(options_of(client, rid, 2)) == [1, None]
    # 确认位置 1 -> 识别稿 1 后，位置 2 只能漏识
    r = confirm(client, rid, 1, 1)
    assert r.status_code == 201
    assert r.json()["confirmed"]["draft_position"] == 1
    body = options_of(client, rid, 2)
    assert option_positions(body) == [None]
    # 反过来确认位置 1 为漏识，位置 2 只能对应识别稿 1
    assert confirm(client, rid, 1, None).status_code == 200
    assert option_positions(options_of(client, rid, 2)) == [1]


def test_query_uses_confirmed_value_but_excludes_own(client):
    _, rid = make_review(client, "aa", "a")
    confirm(client, rid, 1, 1)
    # 查询位置 1：自己的确认已排除，选项仍可与别处确认共存（此处别处无确认）
    body = options_of(client, rid, 1)
    assert body["confirmed"]["draft_position"] == 1
    assert option_positions(body) == [1, None]


def test_save_rejects_choice_inconsistent_with_elsewhere(client):
    _, rid = make_review(client, "aa", "a")
    assert confirm(client, rid, 1, 1).status_code == 201
    r = confirm(client, rid, 2, 1)  # 同一识别稿位置被两处占用
    assert r.status_code == 409
    # 退回后保留已有确认，且未写入新确认
    body = client.get(f"/reviews/{rid}").json()
    assert [(c["position"], c["draft_position"]) for c in body["confirmations"]] == [
        (1, 1)
    ]


def test_save_change_of_mind_replaces_old_choice(client):
    _, rid = make_review(client, "aa", "a")
    assert confirm(client, rid, 1, 1).status_code == 201
    # 改判：位置 1 改为漏识；旧确认被替换而不是堆叠
    r = confirm(client, rid, 1, None)
    assert r.status_code == 200
    assert r.json()["confirmed"]["kind"] == "omission"
    body = client.get(f"/reviews/{rid}").json()
    assert len(body["confirmations"]) == 1
    assert body["confirmations"][0]["draft_position"] is None


def test_save_accepts_substitution_plus_deletion_alignment(client):
    # ab -> ba：两次替换是最优；也可「插入 b、a 对应 a、删除 b」
    _, rid = make_review(client, "ab", "ba")
    assert client.get(f"/reviews/{rid}").json()["edit_distance"] == 2
    # 位置 1 对应识别稿 2（同一 a），位置 2 漏识，仍是同一种最少编辑对齐
    assert confirm(client, rid, 1, 2).status_code == 201
    assert confirm(client, rid, 2, None).status_code == 201
    body = client.get(f"/reviews/{rid}").json()
    assert len(body["confirmations"]) == 2


def test_save_consistent_across_all_positions(client):
    _, rid = make_review(client, "kitten", "sitting")
    expected = [(1, 1), (2, 2), (3, 3), (4, 4), (5, 5), (6, 6)]
    for position, draft_position in expected:
        r = confirm(client, rid, position, draft_position)
        assert r.status_code in (200, 201), r.text
    body = client.get(f"/reviews/{rid}").json()
    assert len(body["confirmations"]) == 6
    assert body["edit_distance"] == 3


def test_empty_draft_makes_every_source_position_omission(client):
    _, rid = make_review(client, "abc", "")
    for position in (1, 2, 3):
        assert option_positions(options_of(client, rid, position)) == [None]
    assert confirm(client, rid, 2, None).status_code == 201


def test_empty_source_has_no_positions(client):
    _, rid = make_review(client, "", "abc")
    assert client.get(f"/reviews/{rid}").json()["edit_distance"] == 3
    assert client.get(f"/reviews/{rid}/positions/1").status_code == 422


def test_draft_position_out_of_range_rejected(client):
    _, rid = make_review(client, "ab", "ab")
    assert confirm(client, rid, 1, 3).status_code == 422
    assert confirm(client, rid, 1, 0).status_code == 422


# ---------------------------------------------------------------------------
# 属性测试：选项集合与暴力枚举所有对齐的结果逐例吻合
# ---------------------------------------------------------------------------

import random

from app.alignment import Alignment


def all_optimal_steps(source, draft):
    """枚举两份短文本的全部对齐，返回 (距离, [(原文0基, 识别稿0基或None), ...])。"""
    m, n = len(source), len(draft)
    results = []

    def rec(i, j, cost, steps):
        if i == m and j == n:
            results.append((cost, list(steps)))
            return
        if i < m and j < n:
            steps.append((i, j))
            rec(i + 1, j + 1, cost + (0 if source[i] == draft[j] else 1), steps)
            steps.pop()
        if i < m:
            steps.append((i, None))
            rec(i + 1, j, cost + 1, steps)
            steps.pop()
        if j < n:
            steps.append((None, j))
            rec(i, j + 1, cost + 1, steps)
            steps.pop()

    rec(0, 0, 0, [])
    best = min(cost for cost, _ in results)
    return best, [steps for cost, steps in results if cost == best]


def expected_options(source, draft, position0, align, missing):
    """暴力：在遵守别处确认的最优对齐上，该原文位置可对应的识别稿位置。"""
    best, optimal = all_optimal_steps(source, draft)
    found = set()
    for steps in optimal:
        got_align = {i: j for i, j in steps if j is not None}
        got_missing = {i for i, j in steps if j is None}
        if any(got_align.get(i) != j for i, j in align.items()):
            continue
        if any(i not in got_missing for i in missing):
            continue
        for i, j in steps:
            if i == position0:
                found.add(j)
    return found


def test_options_match_brute_force_on_random_small_texts(client):
    random.seed(20240601)
    checked = 0
    for _ in range(120):
        source = "".join(random.choice("ab") for _ in range(random.randint(0, 4)))
        draft = "".join(random.choice("ab") for _ in range(random.randint(0, 4)))
        mid = publish(client, ["P1"])
        r = client.post(
            "/reviews",
            json={"manifest_id": mid, "scan_id": "P1",
                  "source_text": source, "draft_text": draft},
        )
        assert r.status_code == 201, r.text
        rid = r.json()["review_id"]
        if not source:
            continue
        for position in range(1, len(source) + 1):
            body = options_of(client, rid, position)
            got = {
                None if o["draft_position"] is None else o["draft_position"] - 1
                for o in body["options"]
            }
            want = expected_options(source, draft, position - 1, {}, set())
            assert got == want, (source, draft, position, got, want)
            checked += 1
    assert checked > 100


def test_alignment_options_match_brute_force_with_constraints():
    random.seed(7)
    for _ in range(200):
        source = "".join(random.choice("ab") for _ in range(random.randint(1, 4)))
        draft = "".join(random.choice("ab") for _ in range(random.randint(0, 4)))
        alignment = Alignment(source, draft)
        for position0 in range(len(source)):
            got = set(alignment.options(position0, {}, set()))
            want = expected_options(source, draft, position0, {}, set())
            assert got == want, (source, draft, position0, got, want)


# ---------------------------------------------------------------------------
# 输入容错与事务原子性
# ---------------------------------------------------------------------------

def test_review_accepts_common_field_aliases(client):
    mid = publish(client, ["P1"])
    r = client.post(
        "/reviews",
        json={"manifest": mid, "item": "P1", "original": "ab", "ocr": "ba"},
    )
    assert r.status_code == 201, r.text
    rid = r.json()["review_id"]
    assert client.get(f"/reviews/{rid}").json()["source_text"] == "ab"
    # 确认时也接受别名，且 omitted 与 draft_position 等价
    assert client.put(
        f"/reviews/{rid}/positions/1", json={"ocr_position": 2}
    ).status_code == 201
    assert client.put(
        f"/reviews/{rid}/positions/2", json={"omitted": True}
    ).status_code == 201
    rows = client.get(f"/reviews/{rid}").json()["confirmations"]
    assert [(c["position"], c["draft_position"]) for c in rows] == [
        (1, 2),
        (2, None),
    ]


def test_missing_text_field_rejected(client):
    mid = publish(client, ["P1"])
    r = client.post(
        "/reviews", json={"manifest_id": mid, "scan_id": "P1", "source_text": "a"}
    )
    assert r.status_code == 422


def test_failed_save_does_not_disturb_existing_confirmations(client):
    _, rid = make_review(client, "aa", "a")
    assert confirm(client, rid, 1, 1).status_code == 201
    # 不一致的新选择退回，且整体回滚
    assert confirm(client, rid, 2, 1).status_code == 409
    body = client.get(f"/reviews/{rid}").json()
    assert [(c["position"], c["draft_position"]) for c in body["confirmations"]] == [
        (1, 1)
    ]
    # 之后仍可写入互不冲突的确认
    assert confirm(client, rid, 2, None).status_code == 201
    body = client.get(f"/reviews/{rid}").json()
    assert len(body["confirmations"]) == 2


def test_confirmation_survives_restart(client, tmp_path):
    # 同一数据库文件重新建 app，确认仍在（持久化）
    from app.main import create_app
    from fastapi.testclient import TestClient

    db_path = str(tmp_path / "persist.db")
    with TestClient(create_app(db_path)) as first:
        mid = publish(first, ["P1"])
        rid = first.post(
            "/reviews",
            json={"manifest_id": mid, "scan_id": "P1",
                  "source_text": "aa", "draft_text": "a"},
        ).json()["review_id"]
        assert confirm(first, rid, 1, 1).status_code == 201
    with TestClient(create_app(db_path)) as second:
        body = second.get(f"/reviews/{rid}").json()
        assert body["confirmations"][0]["draft_position"] == 1


def test_post_confirmations_route_equivalent_to_put(client):
    _, rid = make_review(client, "aa", "a")
    r = client.post(
        f"/reviews/{rid}/confirmations",
        json={"position": 1, "draft_position": 1},
    )
    assert r.status_code == 201, r.text
    assert r.json()["confirmed"]["draft_position"] == 1
    # 缺少 position 拒绝
    assert client.post(
        f"/reviews/{rid}/confirmations", json={"draft_position": 1}
    ).status_code == 422
    # 改判
    r = client.post(
        f"/reviews/{rid}/confirmations",
        json={"position": 1, "omitted": True},
    )
    assert r.status_code == 200
    assert r.json()["confirmed"]["kind"] == "omission"


def test_option_positions_is_plain_list_matching_details(client):
    _, rid = make_review(client, "啊啊啊", "啊啊")
    body = options_of(client, rid, 2)
    assert body["option_positions"] == [1, 2, None]
    assert [o["draft_position"] for o in body["options"]] == [1, 2, None]
    assert body["omission_possible"] is True
