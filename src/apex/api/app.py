"""HTTP API and the review UI. Start with `apex serve`."""

from __future__ import annotations

import hashlib
import hmac
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from apex import queries, reviews
from apex.config import ConfigError, get_settings
from apex.models import Outcome, ReviewAction, ReviewResponse, RunRecord, State
from apex.runtime import open_orchestrator

COOKIE = "apex_session"
INLINE_TYPES = {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/gif"}
templates = Jinja2Templates(Path(__file__).parent / "templates")


def _session_value(api_key: str) -> str:
    """The cookie proves knowledge of the key without containing it."""
    return hmac.new(api_key.encode(), b"apex-ui-session", hashlib.sha256).hexdigest()


def _same(given: str | None, expected: str) -> bool:
    return hmac.compare_digest((given or "").encode(), expected.encode())


class LoginRequired(Exception):
    pass


def require_key(request: Request) -> None:
    if not _same(request.headers.get("X-APEX-Key"), request.app.state.api_key):
        raise HTTPException(401, "Missing or wrong X-APEX-Key header")


def require_login(request: Request) -> None:
    if not _same(request.cookies.get(COOKIE), _session_value(request.app.state.api_key)):
        raise LoginRequired


class ReviewAnswer(BaseModel):
    reviewer: str = Field(min_length=1, max_length=100)
    action: ReviewAction
    comment: str = Field("", max_length=2000)


class Reviewer(BaseModel):
    reviewer: str = Field(min_length=1, max_length=100)


def create_app(*, in_process_tools: bool = False) -> FastAPI:
    api_key = get_settings().api_key
    if not api_key:
        raise ConfigError("Set APEX_API_KEY before starting the API")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Resuming after a review needs no model, so the API process does not get one.
        async with open_orchestrator(
            workers=4, with_llm=False, in_process_tools=in_process_tools
        ) as orchestrator:
            app.state.orchestrator = orchestrator
            yield

    app = FastAPI(title="APex", lifespan=lifespan)
    app.state.api_key = api_key
    api = [Depends(require_key)]
    ui = [Depends(require_login)]

    def db(request: Request):
        return request.app.state.orchestrator.db

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        if request.url.path.startswith("/ui/documents/"):
            # Only PDFs and images are shown inline; a stricter policy breaks browser PDF viewers.
            response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
            response.headers["Cache-Control"] = "no-store"
        elif request.url.path.startswith("/ui"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-src 'self'; "
                "form-action 'self'; frame-ancestors 'self'; base-uri 'none'"
            )
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    @app.exception_handler(LoginRequired)
    async def to_login(request: Request, exc: LoginRequired) -> Response:
        return RedirectResponse("/ui/login", 303)

    @app.exception_handler(reviews.ReviewError)
    async def review_error(request: Request, exc: reviews.ReviewError) -> Response:
        if request.url.path.startswith("/ui"):
            return templates.TemplateResponse(
                request, "message.html", {"message": exc.message}, status_code=exc.status
            )
        return JSONResponse({"detail": exc.message}, exc.status)

    async def answer(request: Request, review_id: str, a: ReviewAnswer) -> ReviewResponse:
        response, message_id = await run_in_threadpool(
            reviews.respond, db(request), review_id, a.reviewer, a.action, a.comment
        )
        # The answer is stored. If this is interrupted, the next worker finishes the job.
        await request.app.state.orchestrator.process_one(message_id)
        return response

    async def reopen_invoice(request: Request, invoice_id: str, reviewer: str) -> None:
        message_id = await run_in_threadpool(reviews.reopen, db(request), invoice_id, reviewer)
        await request.app.state.orchestrator.process_one(message_id)

    # --- API -------------------------------------------------------------------------------------

    @app.get("/health")
    def health(request: Request) -> dict[str, str]:
        with db(request).tx() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}

    @app.get("/invoices", dependencies=api)
    def invoices(
        request: Request,
        state: State | None = None,
        outcome: Outcome | None = None,
        limit: Annotated[int, Query(ge=1, le=5000)] = 500,
    ) -> list[RunRecord]:
        return queries.list_runs(db(request), state, outcome, limit)

    @app.get("/invoices/{invoice_id}", dependencies=api)
    def invoice(request: Request, invoice_id: str) -> dict[str, Any]:
        detail = queries.invoice_detail(db(request), invoice_id)
        if not detail:
            raise HTTPException(404, f"No invoice {invoice_id}")
        return detail

    @app.post("/invoices/{invoice_id}/reopen", dependencies=api)
    async def reopen(request: Request, invoice_id: str, body: Reviewer) -> dict[str, str]:
        await reopen_invoice(request, invoice_id, body.reviewer)
        return {"status": "reopened"}

    def review_rows(request: Request, status: str | None) -> list[dict[str, Any]]:
        with db(request).tx() as conn:
            return conn.execute(
                "SELECT review_id, invoice_id, request, status, reviewer, action, comment, "
                "created_at, responded_at FROM reviews "
                "WHERE (%(s)s::text IS NULL OR status = %(s)s) ORDER BY created_at",
                {"s": status},
            ).fetchall()

    @app.get("/reviews", dependencies=api)
    def review_queue(
        request: Request,
        status: Annotated[str | None, Query(pattern="^(PENDING|RESOLVED)$")] = None,
    ) -> list[dict[str, Any]]:
        return review_rows(request, status)

    @app.post("/reviews/{review_id}", dependencies=api)
    async def answer_review(request: Request, review_id: str, body: ReviewAnswer) -> ReviewResponse:
        return await answer(request, review_id, body)

    @app.get("/metrics", dependencies=api)
    def metrics(request: Request) -> dict[str, Any]:
        return queries.metrics(db(request))

    # --- UI --------------------------------------------------------------------------------------

    @app.get("/", include_in_schema=False)
    @app.get("/ui", include_in_schema=False)
    def home() -> Response:
        return RedirectResponse("/ui/reviews", 303)

    @app.get("/ui/login", include_in_schema=False)
    def login_page(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "login.html", {})

    @app.post("/ui/login", include_in_schema=False)
    def login(request: Request, key: Annotated[str, Form()]) -> Response:
        if not _same(key, api_key):
            return templates.TemplateResponse(
                request, "login.html", {"error": "That key is not correct."}, status_code=401
            )
        response = RedirectResponse("/ui/reviews", 303)
        response.set_cookie(
            COOKIE,
            _session_value(api_key),
            httponly=True,
            samesite="strict",  # also what stops cross-site form posts
            secure=request.url.scheme == "https",
            max_age=8 * 3600,
        )
        return response

    @app.get("/ui/reviews", dependencies=ui, include_in_schema=False)
    def ui_queue(request: Request, show: str = "PENDING") -> HTMLResponse:
        show = show if show in ("PENDING", "RESOLVED") else "PENDING"
        context = {"rows": review_rows(request, show), "show": show}
        return templates.TemplateResponse(request, "reviews.html", context)

    @app.get("/ui/reviews/{review_id}", dependencies=ui, include_in_schema=False)
    def ui_review(request: Request, review_id: str) -> HTMLResponse:
        with db(request).tx() as conn:
            row = conn.execute(
                "SELECT r.*, w.state, w.message, w.errors, d.body AS decision FROM reviews r "
                "JOIN workflow_runs w USING (invoice_id) LEFT JOIN decisions d USING (decision_id) "
                "WHERE r.review_id = %s",
                (review_id,),
            ).fetchone()
        if not row:
            raise reviews.ReviewError(404, f"No review {review_id}")
        return templates.TemplateResponse(
            request, "review.html", {"r": row, "e": row["request"]["evidence"]}
        )

    @app.post("/ui/reviews/{review_id}", dependencies=ui, include_in_schema=False)
    async def ui_answer(
        request: Request,
        review_id: str,
        reviewer: Annotated[str, Form(max_length=100)],
        action: Annotated[ReviewAction, Form()],
        comment: Annotated[str, Form(max_length=2000)] = "",
    ) -> Response:
        if not reviewer.strip():
            raise reviews.ReviewError(422, "Reviewer name is required")
        await answer(
            request, review_id, ReviewAnswer(reviewer=reviewer, action=action, comment=comment)
        )
        return RedirectResponse(f"/ui/reviews/{review_id}", 303)

    @app.post("/ui/invoices/{invoice_id}/reopen", dependencies=ui, include_in_schema=False)
    async def ui_reopen(
        request: Request, invoice_id: str, reviewer: Annotated[str, Form(max_length=100)]
    ) -> Response:
        await reopen_invoice(request, invoice_id, reviewer)
        return RedirectResponse("/ui/reviews", 303)

    @app.get("/ui/documents/{invoice_id}/{index}", dependencies=ui, include_in_schema=False)
    def document(request: Request, invoice_id: str, index: int) -> Response:
        """Original attachment. The path comes from our own record, never from the URL."""
        with db(request).tx() as conn:
            row = conn.execute(
                "SELECT message FROM workflow_runs WHERE invoice_id = %s", (invoice_id,)
            ).fetchone()
        files = ((row or {}).get("message") or {}).get("attachments", [])
        if not 0 <= index < len(files) or not Path(files[index]["path"]).is_file():
            raise HTTPException(404, "No such document")
        kind = files[index]["content_type"]
        inline = kind in INLINE_TYPES  # anything else, e.g. HTML or SVG, is download-only
        return FileResponse(
            files[index]["path"],
            media_type=kind if inline else "application/octet-stream",
            filename=files[index]["filename"],
            content_disposition_type="inline" if inline else "attachment",
        )

    return app
