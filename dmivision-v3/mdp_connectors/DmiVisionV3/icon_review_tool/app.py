"""HTTP boundary for the local icon review tool."""

from pathlib import Path
import sqlite3

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from dmi_vision_v3 import IconReview


STATIC = Path(__file__).with_name("static")


class Approval(BaseModel):
    name: str = Field(min_length=1, max_length=64)


def _require_tool(x_icon_review: str | None = Header(default=None)):
    if x_icon_review != "1":
        raise HTTPException(403, "Use the Unknown Icon Review tool")


def create_app(directory):
    review = IconReview(directory)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.mount("/assets", StaticFiles(directory=STATIC))

    @app.exception_handler(OSError)
    @app.exception_handler(sqlite3.Error)
    async def unavailable(_, error):
        return JSONResponse({"detail": "Icon storage is unavailable. Check its path and permissions."}, status_code=503)

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/health")
    def health():
        return {"ready": True}

    @app.get("/api/pending")
    def pending():
        return review.pending()

    @app.get("/api/pending/{candidate_id}/image")
    def preview(candidate_id: int):
        crop = review.crop(candidate_id)
        if crop is None:
            raise HTTPException(404, "This icon is no longer available")
        return Response(crop, media_type="image/png", headers={"Cache-Control": "no-store"})

    def review_candidate(candidate_id, name=None):
        try:
            review.review(candidate_id, name)
        except LookupError as error:
            raise HTTPException(404, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        return Response(status_code=204)

    @app.post("/api/pending/{candidate_id}/approve", dependencies=[Depends(_require_tool)])
    def approve(candidate_id: int, approval: Approval):
        return review_candidate(candidate_id, approval.name)

    @app.post("/api/pending/{candidate_id}/dismiss", dependencies=[Depends(_require_tool)])
    def dismiss(candidate_id: int):
        return review_candidate(candidate_id)

    return app
