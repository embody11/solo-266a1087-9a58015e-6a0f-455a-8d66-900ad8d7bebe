"""FastAPI 路由层。"""

from __future__ import annotations

import os

from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from . import db, store


def _non_empty(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("不能为空")
    return value


class TrainingScanIn(BaseModel):
    scan_id: str = Field(min_length=1, max_length=256)

    @field_validator("scan_id")
    @classmethod
    def _check(cls, v: str) -> str:
        return _non_empty(v)


class SamePageLinkIn(BaseModel):
    evidence_id: str = Field(min_length=1, max_length=256)
    scan_a: str = Field(min_length=1, max_length=256)
    scan_b: str = Field(min_length=1, max_length=256)

    @field_validator("evidence_id", "scan_a", "scan_b")
    @classmethod
    def _check(cls, v: str) -> str:
        return _non_empty(v)

    @field_validator("scan_b")
    @classmethod
    def _distinct(cls, v: str, info) -> str:
        if "scan_a" in info.data and v == info.data["scan_a"]:
            raise ValueError("scan_a 与 scan_b 不能相同")
        return v


class ManifestIn(BaseModel):
    items: list[str] = Field(min_length=1, max_length=100000)

    @field_validator("items")
    @classmethod
    def _check(cls, v: list[str]) -> list[str]:
        return [_non_empty(item) for item in v]


class ReviewIn(BaseModel):
    # 同时接受人工原文/识别稿的常见字段名，输出仍为 source_text / draft_text
    model_config = ConfigDict(populate_by_name=True)

    manifest_id: str = Field(
        min_length=1, max_length=256,
        validation_alias=AliasChoices("manifest_id", "manifest"),
    )
    scan_id: str = Field(
        min_length=1, max_length=256,
        validation_alias=AliasChoices("scan_id", "item", "item_id", "scan"),
    )
    source_text: str = Field(
        validation_alias=AliasChoices(
            "source_text", "source", "original_text", "original",
            "human_text", "human", "ground_truth", "truth",
        ),
    )
    draft_text: str = Field(
        validation_alias=AliasChoices(
            "draft_text", "draft", "ocr_text", "ocr", "recognized_text",
            "ocr_result", "machine_text",
        ),
    )

    @field_validator("manifest_id", "scan_id")
    @classmethod
    def _check(cls, v: str) -> str:
        return _non_empty(v)


class ConfirmationIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    position: int | None = Field(default=None, ge=1)
    draft_position: int | None = Field(
        default=None, ge=1,
        validation_alias=AliasChoices(
            "draft_position", "ocr_position", "recognized_position"
        ),
    )
    omitted: bool | None = Field(
        default=None,
        validation_alias=AliasChoices("omitted", "is_omission", "missing"),
    )


def _resolve_draft_position(body: ConfirmationIn) -> int | None:
    """把「显式 null（判为漏识）」与 omitted 标志统一成 draft_position。"""
    if body.omitted is True:
        return None
    return body.draft_position


def create_app(db_path: str) -> FastAPI:
    db.init_db(db_path)
    app = FastAPI(title="OCR 评测清单 API", version="1.0.0")

    def get_conn():
        conn = db.connect(db_path)
        try:
            yield conn
        finally:
            conn.close()

    conn_dep = Depends(get_conn)

    @app.exception_handler(store.DomainError)
    async def domain_error_handler(_: Request, exc: store.DomainError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": str(exc), **exc.extra},
        )

    @app.get("/health")
    def health():
        return {"status": "ok"}

    # -- 训练件登记 ---------------------------------------------------------

    @app.post("/training-scans", status_code=201)
    def post_training_scan(body: TrainingScanIn, response: Response, conn=conn_dep):
        """登记曾用于训练的扫描件号（重复登记幂等）。"""
        with db.write_tx(conn):
            created = store.register_training_scan(conn, body.scan_id)
        if not created:
            response.status_code = 200
        return {"scan_id": body.scan_id, "registered": True, "created": created}

    @app.delete("/training-scans/{scan_id}")
    def delete_training_scan(scan_id: str, conn=conn_dep):
        """注销训练件登记，相关冲突随之消除。"""
        with db.write_tx(conn):
            store.deregister_training_scan(conn, scan_id)
        return {"scan_id": scan_id, "registered": False}

    @app.get("/training-scans")
    def get_training_scans(conn=conn_dep):
        return {"items": store.list_training_scans(conn)}

    # -- 同页判定 -----------------------------------------------------------

    @app.post("/same-page-links", status_code=201)
    def post_same_page_link(body: SamePageLinkIn, response: Response, conn=conn_dep):
        """按证据号登记两件同页的判定；间接相连也算同页。"""
        with db.write_tx(conn):
            created = store.register_same_page(
                conn, body.evidence_id, body.scan_a, body.scan_b
            )
        if not created:
            response.status_code = 200
        return {"evidence_id": body.evidence_id, "active": True, "created": created}

    @app.delete("/same-page-links/{evidence_id}")
    def delete_same_page_link(evidence_id: str, conn=conn_dep):
        """按证据号撤回同页判定（重复撤回幂等）。"""
        with db.write_tx(conn):
            changed = store.withdraw_same_page(conn, evidence_id)
        return {"evidence_id": evidence_id, "active": False, "changed": changed}

    @app.get("/same-page-links")
    def get_same_page_links(conn=conn_dep):
        return {"items": store.list_same_page_links(conn)}

    # -- 评测清单 -----------------------------------------------------------

    @app.post("/manifests", status_code=201)
    def post_manifest(body: ManifestIn, conn=conn_dep):
        """提交评测件号清单：有冲突则退回（409），均无冲突才发布并发清单号。"""
        with db.write_tx(conn):
            manifest_id, items = store.submit_manifest(conn, body.items)
        return {"manifest_id": manifest_id, "status": "published", "items": items}

    @app.get("/manifests/{manifest_id}")
    def get_manifest(manifest_id: str, conn=conn_dep):
        """凭清单号查询：无冲突供出原清单；有冲突只返回冲突的评测件号与训练件号。"""
        result = store.get_manifest(conn, manifest_id)
        if result is None:
            raise store.NotFound(f"清单 {manifest_id} 不存在")
        return result

    # -- 逐字对齐复核 -------------------------------------------------------

    @app.post("/reviews", status_code=201)
    def post_review(body: ReviewIn, response: Response, conn=conn_dep):
        """按清单号与清单内件号提交人工原文及识别稿，保存后发复核号。

        同一（清单号, 件号）文本相同时幂等返回原复核号（200）；文本不同
        不能覆盖已有复核稿（409）。
        """
        with db.write_tx(conn):
            review_id, created = store.create_review(
                conn,
                body.manifest_id,
                body.scan_id,
                body.source_text,
                body.draft_text,
            )
        if not created:
            response.status_code = 200
        return {"review_id": review_id, "created": created}

    @app.get("/reviews/{review_id}")
    def get_review(review_id: str, conn=conn_dep):
        """凭复核号查询复核稿全文、最少编辑距离与已确认的选择。"""
        return store.get_review(conn, review_id)

    @app.get("/reviews/{review_id}/positions/{position}")
    def get_review_position(review_id: str, position: int, conn=conn_dep):
        """凭复核号查原文某位置（1 基）。

        返回本处已确认的选择，并列出保留别处确认时仍可能对应的全部识别稿
        位置（含错认），漏识也作为选项；每个选项都出现在某个全稿最少编辑
        对齐中。只读同一份已保存的确认，不枚举对齐方案。
        """
        return store.query_review_position(conn, review_id, position)

    def _save(review_id: str, position: int, body: ConfirmationIn, response, conn):
        if body.position is not None and body.position != position:
            raise store.InvalidInput("路径位置与请求体的 position 不一致")
        draft_position = _resolve_draft_position(body)
        with db.write_tx(conn):
            state, created = store.save_confirmation(
                conn, review_id, position, draft_position
            )
        if not created:
            response.status_code = 200
        return state

    @app.put("/reviews/{review_id}/positions/{position}", status_code=201)
    def put_review_position(
        review_id: str,
        position: int,
        body: ConfirmationIn,
        response: Response,
        conn=conn_dep,
    ):
        """确认或改判原文某位置。draft_position 为 null 表示判为漏识。

        新选择必须与当时别处的确认落在同一个全稿最少编辑对齐中，否则退回
        （409）且不改变已有确认。
        """
        return _save(review_id, position, body, response, conn)

    @app.post("/reviews/{review_id}/confirmations", status_code=201)
    def post_review_confirmation(
        review_id: str,
        body: ConfirmationIn,
        response: Response,
        conn=conn_dep,
    ):
        """确认的另一种写法：位置放在请求体中（与 PUT 等价）。"""
        if body.position is None:
            raise store.InvalidInput("缺少 position")
        return _save(review_id, body.position, body, response, conn)

    return app


app = create_app(os.environ.get("DB_PATH", "ocr_eval.db"))
