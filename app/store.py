"""核心领域逻辑：训练件登记、同页判定、清单发布与冲突物化。

不变量：
1. scan_components 始终等于 active 同页边的连通分量（传递闭包），
   按清单号查询时无需重新串联同页判定。
2. conflicts 始终精确等于「清单内评测件所在分量含训练件」的全部
   (清单号, 评测件号, 训练件号) 三元组。
3. 清单供数状态由 conflicts 派生：无冲突 -> 按原编号供出原清单；
   有冲突 -> 暂停供数，凭清单号只返回冲突的评测件号与训练件号。

每个公开写操作都必须包在 db.write_tx 单事务内调用：
登记/判定变动与供数结论一并生效，任一步失败整体回滚，沿用原状态。
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone

from .alignment import MAX_CODEPOINTS, Alignment


class DomainError(Exception):
    """领域错误，status_code 映射为 HTTP 状态码。"""

    status_code = 400

    def __init__(self, message: str = "", **extra):
        super().__init__(message or self.__class__.__name__)
        self.extra = extra


class NotFound(DomainError):
    status_code = 404


class EvidenceMismatch(DomainError):
    status_code = 409


class InvalidInput(DomainError):
    status_code = 422


class InconsistentConfirmation(DomainError):
    status_code = 409


class ManifestConflict(DomainError):
    status_code = 409

    def __init__(self, conflicts: list[dict]):
        super().__init__("清单中存在曾用于训练或与训练件同页的件号，已退回", conflicts=conflicts)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 连通分量（增量维护）
# ---------------------------------------------------------------------------

def _component_of(conn: sqlite3.Connection, scan_id: str) -> int | None:
    row = conn.execute(
        "SELECT component_id FROM scan_components WHERE scan_id = ?", (scan_id,)
    ).fetchone()
    return None if row is None else row["component_id"]


def _ensure_component(conn: sqlite3.Connection, scan_id: str) -> int:
    comp = _component_of(conn, scan_id)
    if comp is not None:
        return comp
    comp = conn.execute("INSERT INTO components DEFAULT VALUES").lastrowid
    conn.execute(
        "INSERT INTO scan_components (scan_id, component_id) VALUES (?, ?)",
        (scan_id, comp),
    )
    return comp


def _component_members(conn: sqlite3.Connection, component_id: int) -> list[str]:
    return [
        r["scan_id"]
        for r in conn.execute(
            "SELECT scan_id FROM scan_components WHERE component_id = ?",
            (component_id,),
        )
    ]


def _merge_components(conn: sqlite3.Connection, c1: int, c2: int) -> int:
    """合并两个分量，返回保留的分量号。"""
    keep, drop = min(c1, c2), max(c1, c2)
    conn.execute(
        "UPDATE scan_components SET component_id = ? WHERE component_id = ?",
        (keep, drop),
    )
    conn.execute("DELETE FROM components WHERE component_id = ?", (drop,))
    return keep


def _split_after_withdrawal(
    conn: sqlite3.Connection, a: str, b: str, members: list[str]
) -> bool:
    """撤回边 (a, b) 后检查原分量是否分裂。

    仅在原分量成员范围内做 BFS；若 a 到 b 不再连通，把 a 所在侧迁往新分量。
    返回是否发生了分裂。
    """
    placeholders = ",".join("?" * len(members))
    edges = conn.execute(
        f"SELECT scan_a, scan_b FROM same_page_edges "
        f"WHERE active = 1 AND scan_a IN ({placeholders}) AND scan_b IN ({placeholders})",
        (*members, *members),
    ).fetchall()
    adjacency: dict[str, list[str]] = {}
    for e in edges:
        adjacency.setdefault(e["scan_a"], []).append(e["scan_b"])
        adjacency.setdefault(e["scan_b"], []).append(e["scan_a"])

    seen = {a}
    stack = [a]
    while stack:
        x = stack.pop()
        for y in adjacency.get(x, ()):
            if y not in seen:
                seen.add(y)
                stack.append(y)
    if b in seen:
        return False  # 仍有其他路径相连，分量不变

    new_comp = conn.execute("INSERT INTO components DEFAULT VALUES").lastrowid
    conn.executemany(
        "UPDATE scan_components SET component_id = ? WHERE scan_id = ?",
        [(new_comp, s) for s in seen],
    )
    return True


# ---------------------------------------------------------------------------
# 冲突物化
# ---------------------------------------------------------------------------

def _trainings_in_component(conn: sqlite3.Connection, component_id: int) -> list[str]:
    return [
        r["scan_id"]
        for r in conn.execute(
            "SELECT t.scan_id FROM training_scans t "
            "JOIN scan_components c ON c.scan_id = t.scan_id "
            "WHERE c.component_id = ? ORDER BY t.scan_id",
            (component_id,),
        )
    ]


def _recompute_conflicts(conn: sqlite3.Connection, scan_ids: list[str]) -> None:
    """对受影响的评测件号重建其全部冲突对（先删后插，幂等）。"""
    scan_ids = list(dict.fromkeys(scan_ids))
    if not scan_ids:
        return
    conn.executemany(
        "DELETE FROM conflicts WHERE eval_scan_id = ?", [(s,) for s in scan_ids]
    )
    for scan_id in scan_ids:
        comp = _component_of(conn, scan_id)
        if comp is None:
            continue
        trainings = _trainings_in_component(conn, comp)
        if not trainings:
            continue
        manifest_ids = [
            r["manifest_id"]
            for r in conn.execute(
                "SELECT manifest_id FROM manifest_items WHERE scan_id = ?",
                (scan_id,),
            )
        ]
        conn.executemany(
            "INSERT OR IGNORE INTO conflicts (manifest_id, eval_scan_id, training_scan_id)"
            " VALUES (?, ?, ?)",
            [(m, scan_id, t) for m in manifest_ids for t in trainings],
        )


# ---------------------------------------------------------------------------
# 训练件登记
# ---------------------------------------------------------------------------

def register_training_scan(conn: sqlite3.Connection, scan_id: str) -> bool:
    """登记曾用于训练的扫描件号。返回是否新登记（重复登记幂等）。"""
    comp = _ensure_component(conn, scan_id)
    cur = conn.execute(
        "INSERT OR IGNORE INTO training_scans (scan_id, created_at) VALUES (?, ?)",
        (scan_id, _now()),
    )
    created = cur.rowcount > 0
    if created:
        # 该分量内所有评测件都可能新增与它的冲突
        _recompute_conflicts(conn, _component_members(conn, comp))
    return created


def deregister_training_scan(conn: sqlite3.Connection, scan_id: str) -> None:
    """注销训练件登记（冲突随之消除）。"""
    comp = _component_of(conn, scan_id)
    cur = conn.execute("DELETE FROM training_scans WHERE scan_id = ?", (scan_id,))
    if cur.rowcount == 0:
        raise NotFound(f"训练件 {scan_id} 未登记")
    if comp is not None:
        _recompute_conflicts(conn, _component_members(conn, comp))


def list_training_scans(conn: sqlite3.Connection) -> list[str]:
    return [
        r["scan_id"]
        for r in conn.execute("SELECT scan_id FROM training_scans ORDER BY scan_id")
    ]


# ---------------------------------------------------------------------------
# 同页判定（按证据号登记 / 撤回）
# ---------------------------------------------------------------------------

def register_same_page(
    conn: sqlite3.Connection, evidence_id: str, scan_a: str, scan_b: str
) -> bool:
    """按证据号登记两件同页的判定。间接相连（传递）也算同页。

    返回是否发生了状态变化（重复登记同一有效判定为幂等）。
    已撤回的同一证据号可重新登记；证据号不得改指其他件号对。
    """
    row = conn.execute(
        "SELECT scan_a, scan_b, active FROM same_page_edges WHERE evidence_id = ?",
        (evidence_id,),
    ).fetchone()
    if row is not None:
        if {row["scan_a"], row["scan_b"]} != {scan_a, scan_b}:
            raise EvidenceMismatch(f"证据号 {evidence_id} 已用于其他件号对")
        if row["active"]:
            return False
        conn.execute(
            "UPDATE same_page_edges SET active = 1, withdrawn_at = NULL"
            " WHERE evidence_id = ?",
            (evidence_id,),
        )
    else:
        conn.execute(
            "INSERT INTO same_page_edges (evidence_id, scan_a, scan_b, active, created_at)"
            " VALUES (?, ?, ?, 1, ?)",
            (evidence_id, scan_a, scan_b, _now()),
        )

    comp_a = _ensure_component(conn, scan_a)
    comp_b = _ensure_component(conn, scan_b)
    if comp_a != comp_b:
        keep = _merge_components(conn, comp_a, comp_b)
        _recompute_conflicts(conn, _component_members(conn, keep))
    return True


def withdraw_same_page(conn: sqlite3.Connection, evidence_id: str) -> bool:
    """按证据号撤回同页判定。返回是否发生了状态变化（重复撤回幂等）。"""
    row = conn.execute(
        "SELECT scan_a, scan_b, active FROM same_page_edges WHERE evidence_id = ?",
        (evidence_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"证据号 {evidence_id} 不存在")
    if not row["active"]:
        return False
    conn.execute(
        "UPDATE same_page_edges SET active = 0, withdrawn_at = ? WHERE evidence_id = ?",
        (_now(), evidence_id),
    )
    comp = _component_of(conn, row["scan_a"])
    if comp is not None:
        members = _component_members(conn, comp)
        if _split_after_withdrawal(conn, row["scan_a"], row["scan_b"], members):
            # 分量分裂后，原分量两侧的评测件冲突都可能变化
            _recompute_conflicts(conn, members)
    return True


def list_same_page_links(conn: sqlite3.Connection) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT evidence_id, scan_a, scan_b, active, created_at, withdrawn_at"
            " FROM same_page_edges ORDER BY evidence_id"
        )
    ]


# ---------------------------------------------------------------------------
# 评测清单
# ---------------------------------------------------------------------------

def _new_manifest_id(conn: sqlite3.Connection) -> str:
    while True:
        manifest_id = "MFT-" + uuid.uuid4().hex[:12].upper()
        exists = conn.execute(
            "SELECT 1 FROM manifests WHERE manifest_id = ?", (manifest_id,)
        ).fetchone()
        if exists is None:
            return manifest_id


def submit_manifest(conn: sqlite3.Connection, items: list[str]) -> tuple[str, list[str]]:
    """提交评测件号清单。

    任一件曾用于训练或与训练件（直接或间接）同页 -> 抛出 ManifestConflict，
    事务回滚，清单不发布。均无冲突才发布并返回清单号。
    """
    items = list(dict.fromkeys(items))  # 去重保序
    conflicts: list[dict] = []
    for scan_id in items:
        comp = _component_of(conn, scan_id)
        if comp is None:
            continue  # 从未出现过的件号：无训练登记、无同页判定，必无冲突
        for training_id in _trainings_in_component(conn, comp):
            conflicts.append(
                {"eval_scan_id": scan_id, "training_scan_id": training_id}
            )
    if conflicts:
        raise ManifestConflict(conflicts)

    manifest_id = _new_manifest_id(conn)
    conn.execute(
        "INSERT INTO manifests (manifest_id, created_at) VALUES (?, ?)",
        (manifest_id, _now()),
    )
    for position, scan_id in enumerate(items):
        conn.execute(
            "INSERT INTO manifest_items (manifest_id, scan_id, position)"
            " VALUES (?, ?, ?)",
            (manifest_id, scan_id, position),
        )
        # 让评测件进入分量表，后续训练登记/同页判定变动才能定位到它
        _ensure_component(conn, scan_id)
    return manifest_id, items


def get_manifest(conn: sqlite3.Connection, manifest_id: str) -> dict | None:
    """凭清单号查询。只读 SELECT，无需重新串联同页判定。

    无冲突：供出原清单；有冲突：暂停供数，只返回冲突的评测件号与训练件号。
    """
    manifest = conn.execute(
        "SELECT manifest_id FROM manifests WHERE manifest_id = ?", (manifest_id,)
    ).fetchone()
    if manifest is None:
        return None
    conflicts = conn.execute(
        "SELECT eval_scan_id, training_scan_id FROM conflicts"
        " WHERE manifest_id = ? ORDER BY eval_scan_id, training_scan_id",
        (manifest_id,),
    ).fetchall()
    if conflicts:
        return {
            "manifest_id": manifest_id,
            "status": "suspended",
            "conflicts": [dict(r) for r in conflicts],
        }
    items = conn.execute(
        "SELECT scan_id FROM manifest_items WHERE manifest_id = ? ORDER BY position",
        (manifest_id,),
    ).fetchall()
    return {
        "manifest_id": manifest_id,
        "status": "published",
        "items": [r["scan_id"] for r in items],
    }


# ---------------------------------------------------------------------------
# 逐字对齐复核
# ---------------------------------------------------------------------------

def _review_row(conn: sqlite3.Connection, review_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT review_id, manifest_id, scan_id, source_text, draft_text, created_at"
        " FROM reviews WHERE review_id = ?",
        (review_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"复核号 {review_id} 不存在")
    return row


def _confirmations(conn: sqlite3.Connection, review_id: str) -> list[sqlite3.Row]:
    """一次查询取同一份已保存的确认集合（单条 SELECT）。"""
    return conn.execute(
        "SELECT position, draft_position, updated_at FROM review_confirmations"
        " WHERE review_id = ? ORDER BY position",
        (review_id,),
    ).fetchall()


def _constraints(
    confirmations: list[sqlite3.Row], exclude_position: int | None = None
) -> tuple[dict[int, int], set[int]]:
    """把 1 基确认转换为 0 基对齐约束；exclude_position 为 1 基原文位置。"""
    aligned: dict[int, int] = {}
    omitted: set[int] = set()
    for row in confirmations:
        position = row["position"]
        if exclude_position is not None and position == exclude_position:
            continue
        if row["draft_position"] is None:
            omitted.add(position - 1)
        else:
            aligned[position - 1] = row["draft_position"] - 1
    return aligned, omitted


def _option_payload(
    source: str, draft: str, position0: int, draft_position0: int | None
) -> dict:
    """选项：识别稿位置为 1 基；漏识时 draft_position 为 null。"""
    if draft_position0 is None:
        return {
            "draft_position": None,
            "draft_char": None,
            "kind": "omission",
        }
    return {
        "draft_position": draft_position0 + 1,
        "draft_char": draft[draft_position0],
        "kind": (
            "match"
            if source[position0] == draft[draft_position0]
            else "substitution"
        ),
    }


def _review_state(
    conn: sqlite3.Connection,
    review: sqlite3.Row,
    position: int | None = None,
) -> dict:
    """复核稿快照：原文 / 识别稿、最少编辑距离、确认与（可选）某位置选项。

    position 为 1 基原文位置；选项按「保留别处确认、不计本处确认」计算，
    每个选项都出现在某个全稿最少编辑对齐中。
    """
    source = review["source_text"]
    draft = review["draft_text"]
    confirmations = _confirmations(conn, review["review_id"])
    alignment = Alignment(source, draft)

    payload = {
        "review_id": review["review_id"],
        "manifest_id": review["manifest_id"],
        "scan_id": review["scan_id"],
        "source_text": source,
        "draft_text": draft,
        "source_length": len(source),
        "draft_length": len(draft),
        "edit_distance": alignment.distance,
        "confirmations": [
            {
                "position": row["position"],
                "draft_position": row["draft_position"],
                "updated_at": row["updated_at"],
            }
            for row in confirmations
        ],
    }
    if position is None:
        return payload

    if not 1 <= position <= len(source):
        raise InvalidInput(
            f"原文位置 {position} 超出范围（原文共 {len(source)} 个码点）"
        )

    position0 = position - 1
    confirmed_row = next(
        (row for row in confirmations if row["position"] == position), None
    )
    if confirmed_row is None:
        confirmed = None
    else:
        stored = confirmed_row["draft_position"]
        confirmed = _option_payload(
            source, draft, position0, None if stored is None else stored - 1
        )
        confirmed["position"] = position

    aligned, omitted = _constraints(confirmations, exclude_position=position)
    option_positions = alignment.options(position0, aligned, omitted)

    def to_public(index0: int | None) -> int | None:
        return None if index0 is None else index0 + 1

    payload.update(
        {
            "position": position,
            "source_char": source[position0],
            # 本处已确认的选择（未确认则为 null）
            "confirmed": confirmed,
            # 保留别处确认时，本位置仍可能对应的全部识别稿位置（1 基，
            # null 表示可判作漏识）；按识别稿位置升序，漏识排最后。
            "option_positions": [to_public(p) for p in option_positions],
            # 同上，附字符与类型，便于直接展示
            "options": [
                _option_payload(source, draft, position0, option)
                for option in option_positions
            ],
            "omission_possible": None in option_positions,
        }
    )
    return payload


def _new_review_id(conn: sqlite3.Connection) -> str:
    while True:
        review_id = "REV-" + uuid.uuid4().hex[:12].upper()
        exists = conn.execute(
            "SELECT 1 FROM reviews WHERE review_id = ?", (review_id,)
        ).fetchone()
        if exists is None:
            return review_id


def create_review(
    conn: sqlite3.Connection,
    manifest_id: str,
    scan_id: str,
    source_text: str,
    draft_text: str,
) -> tuple[str, bool]:
    """按清单号与清单内件号保存人工原文及识别稿，发复核号。

    同一（清单号, 件号）只发一个复核号：文本相同则幂等返回原复核号，
    文本不同则拒绝，避免同一件号出现两份互相矛盾的原文/识别稿。
    """
    manifest = conn.execute(
        "SELECT 1 FROM manifests WHERE manifest_id = ?", (manifest_id,)
    ).fetchone()
    if manifest is None:
        raise NotFound(f"清单 {manifest_id} 不存在")
    item = conn.execute(
        "SELECT 1 FROM manifest_items WHERE manifest_id = ? AND scan_id = ?",
        (manifest_id, scan_id),
    ).fetchone()
    if item is None:
        raise NotFound(f"件号 {scan_id} 不在清单 {manifest_id} 内")
    for name, text in (("原文", source_text), ("识别稿", draft_text)):
        if len(text) > MAX_CODEPOINTS:
            raise InvalidInput(
                f"{name}超过 {MAX_CODEPOINTS} 个 Unicode 码点"
            )

    existing = conn.execute(
        "SELECT review_id, source_text, draft_text FROM reviews"
        " WHERE manifest_id = ? AND scan_id = ?",
        (manifest_id, scan_id),
    ).fetchone()
    if existing is not None:
        if (
            existing["source_text"] != source_text
            or existing["draft_text"] != draft_text
        ):
            raise EvidenceMismatch(
                f"件号 {scan_id} 已有复核号 {existing['review_id']}，文本不同不能覆盖"
            )
        return existing["review_id"], False

    review_id = _new_review_id(conn)
    conn.execute(
        "INSERT INTO reviews"
        " (review_id, manifest_id, scan_id, source_text, draft_text, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (review_id, manifest_id, scan_id, source_text, draft_text, _now()),
    )
    return review_id, True


def get_review(conn: sqlite3.Connection, review_id: str) -> dict:
    review = _review_row(conn, review_id)
    return _review_state(conn, review)


def query_review_position(
    conn: sqlite3.Connection, review_id: str, position: int
) -> dict:
    """凭复核号查原文某位置：本处已确认的选择 + 保留别处确认时的全部选项。

    只读单份确认快照，不枚举对齐方案。
    """
    review = _review_row(conn, review_id)
    return _review_state(conn, review, position=position)


def save_confirmation(
    conn: sqlite3.Connection,
    review_id: str,
    position: int,
    draft_position: int | None,
) -> tuple[dict, bool]:
    """确认或改判某原文位置。

    draft_position 为 1 基识别稿位置，null 表示判为漏识。
    新选择必须与当时别处的确认落在同一个全稿最少编辑对齐中，否则抛出
    InconsistentConfirmation（409），不写入任何确认；事务内其他失败同样
    回滚，已有确认保持不变。
    """
    review = _review_row(conn, review_id)
    source, draft = review["source_text"], review["draft_text"]
    if not 1 <= position <= len(source):
        raise InvalidInput(
            f"原文位置 {position} 超出范围（原文共 {len(source)} 个码点）"
        )
    if draft_position is not None and not 1 <= draft_position <= len(draft):
        raise InvalidInput(
            f"识别稿位置 {draft_position} 超出范围"
            f"（识别稿共 {len(draft)} 个码点）"
        )

    position0 = position - 1
    draft_position0 = None if draft_position is None else draft_position - 1
    confirmations = _confirmations(conn, review_id)
    aligned, omitted = _constraints(confirmations, exclude_position=position)
    if draft_position0 is None:
        omitted.add(position0)
    else:
        aligned[position0] = draft_position0

    alignment = Alignment(source, draft)
    if not alignment.feasible(aligned, omitted):
        raise InconsistentConfirmation(
            f"位置 {position} 的新选择与别处确认无法落在同一个"
            f"全稿最少编辑对齐中（最少编辑距离 {alignment.distance}）",
            position=position,
        )

    existed = conn.execute(
        "SELECT 1 FROM review_confirmations WHERE review_id = ? AND position = ?",
        (review_id, position),
    ).fetchone() is not None
    conn.execute(
        "INSERT INTO review_confirmations"
        " (review_id, position, draft_position, updated_at)"
        " VALUES (?, ?, ?, ?)"
        " ON CONFLICT (review_id, position) DO UPDATE SET"
        " draft_position = excluded.draft_position,"
        " updated_at = excluded.updated_at",
        (review_id, position, draft_position, _now()),
    )
    return _review_state(conn, review, position=position), not existed
