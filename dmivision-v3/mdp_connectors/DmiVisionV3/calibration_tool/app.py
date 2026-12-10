"""HTTP adapter for still-image recognition and shared calibration services."""

from contextlib import asynccontextmanager
from dataclasses import asdict
from hashlib import sha256
from io import BytesIO
from math import dist
from pathlib import Path
import sqlite3
from threading import Lock
from typing import Annotated, Literal

import cv2
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.trustedhost import TrustedHostMiddleware
import numpy as np
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field, FiniteFloat
from starlette.concurrency import run_in_threadpool

from dmi_vision_v3 import (CalibrationStore, Correspondence, MonitorProfiles, VisionRuntime,
                           MAX_CHECK_ERROR_MM)


STATIC = Path(__file__).with_name("static")
MAX_BYTES = 16 * 1024**2
MAX_PIXELS = 9_000_000
MAX_IMAGES = 12
Point = tuple[FiniteFloat, FiniteFloat]
Name = Annotated[str, Field(min_length=1, max_length=128)]


class Display(BaseModel):
    id: Name
    polygon: Annotated[list[Point], Field(min_length=3, max_length=16)]


class Layout(BaseModel):
    id: Name
    name: Name
    displays: Annotated[list[Display], Field(min_length=1, max_length=2)]
    primary_display_id: Name | None = None
    expected_revision: Annotated[int, Field(ge=0)] = 0


class Reference(BaseModel):
    frame: str
    pixel: Point
    physical_mm: Point
    role: Literal["fit", "check"]


class Evaluation(BaseModel):
    profile_id: Name
    layout_revision: int
    display_id: Name
    references: Annotated[list[Reference], Field(min_length=7, max_length=100)]
    landmark_frame: str
    landmarks: tuple[Point, Point, Point, Point]
    fixed_reference: Literal[True]
    evaluation_max_mm: Annotated[FiniteFloat, Field(gt=0)] = 5.0


def _browser_write(x_calibration_request: Annotated[str | None, Header()] = None):
    # A cross-origin browser cannot set this header without a successful CORS preflight.
    if x_calibration_request != "1":
        raise HTTPException(403, "Use the Calibration Manager interface")


def _native_image(payload, resolution):
    try:
        with Image.open(BytesIO(payload), formats=("PNG", "JPEG")) as image:
            if image.size != resolution or image.width * image.height > MAX_PIXELS:
                raise ValueError(f"Upload an original PNG or JPEG frame at {resolution[0]} × {resolution[1]} pixels")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ValueError("Upload an original PNG or JPEG frame") from error
    image = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
    if image is None or image.shape[1::-1] != resolution:
        raise ValueError("Could not decode the native image")
    return image


def _profile_json(profile):
    return {"id": profile.id, "name": profile.name, "layout_revision": profile.layout_revision,
            "displays": [{"id": scope.display_id, "polygon": scope.polygon} for scope in profile.displays],
            "primary_display_id": profile.primary_display_id}


def _reading(reading):
    element = reading.element
    x1, y1, x2, y2 = element.box
    return {"kind": element.kind, "box": element.box,
            "centre": element.centre_px or ((x1 + x2) / 2, (y1 + y2) / 2),
            "name": reading.name, "value": reading.values}


def create_app(options, source_id, *, runtime=None):
    profiles = MonitorProfiles(options.profile_database)
    store = CalibrationStore(profiles)
    setup = options.calibration_setup
    runtime = runtime if runtime is not None else VisionRuntime(options)
    images = {}
    operation = Lock()

    @asynccontextmanager
    async def lifespan(_):
        try:
            yield
        finally:
            runtime.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.mount("/assets", StaticFiles(directory=STATIC))

    @app.exception_handler(ValueError)
    async def invalid(_, error):
        return JSONResponse({"detail": str(error)}, status_code=422)

    @app.exception_handler(sqlite3.Error)
    async def database_unavailable(_, error):
        return JSONResponse({"detail": "Monitor database unavailable. Check its path and permissions."}, status_code=503)

    def require_setup():
        if setup is None or setup.source_id != source_id:
            raise HTTPException(409, "Configure calibration_setup for the current connector source before uploading")
        return setup

    def frame(frame_id):
        entry = images.get(frame_id)
        if entry is None:
            raise HTTPException(404, "Image is no longer loaded. Upload it again.")
        return entry

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/health")
    def health():
        return {"ready": True}

    @app.get("/api/setup")
    def setup_info():
        return {"setup": asdict(require_setup()), "operational_max_mm": MAX_CHECK_ERROR_MM,
                "alignment_change_threshold_mm": options.alignment_change_threshold_mm}

    @app.post("/api/prepare", dependencies=[Depends(_browser_write)])
    def prepare():
        require_setup()
        with operation:
            if not runtime.ready:
                try:
                    runtime.prepare()
                except TimeoutError as error:
                    raise HTTPException(504, str(error)) from error
        return Response(status_code=204)

    @app.get("/api/profiles")
    def list_profiles():
        return [{"id": profile_id, "name": name} for profile_id, name in profiles.identities()]

    @app.get("/api/profiles/{identity}")
    def get_profile(identity: Name):
        profile = profiles.lookup(identity)
        if profile is None:
            raise HTTPException(404, "Monitor profile not found")
        return _profile_json(profile)

    @app.get("/api/calibrations")
    def calibration_history(profile_id: Name, display_id: Name):
        current_setup = require_setup()
        profile = profiles.lookup(profile_id)
        if profile is None or display_id not in {display.display_id for display in profile.displays}:
            raise HTTPException(404, "Select a registered display")
        managed = store.active(profile, current_setup, source_id, options.alignment_change_threshold_mm)
        active = managed.records.get(display_id)
        history = []
        for doc in store.history(profile.id, display_id, current_setup.id, limit=10):
            result = doc.get("result", {})
            if doc.get("event") == "invalidated":
                status = "Retired"
            elif active and doc["id"] == active[0]:
                status = "Available for Avvia"
            elif result.get("rejection_reason"):
                status = "Rejected"
            elif doc.get("operational", result.get("metrics", {}).get("max_mm", float("inf")) <= MAX_CHECK_ERROR_MM):
                status = "Previous calibration"
            else:
                status = "Evaluation only"
            history.append({"status": status, "created_at": doc["created_at"],
                            "max_mm": result.get("metrics", {}).get("max_mm")})
        return {"available": active is not None, "history": history}

    @app.put("/api/profile", dependencies=[Depends(_browser_write)])
    def save_profile(layout: Layout):
        profile = profiles.save(layout.id, layout.name, [display.model_dump() for display in layout.displays],
                                layout.primary_display_id, expected_revision=layout.expected_revision)
        return _profile_json(profile)

    @app.post("/api/images", dependencies=[Depends(_browser_write)])
    async def upload(request: Request, profile_id: Name | None = None):
        resolution = require_setup().resolution
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, "Image exceeds the 16 MiB upload limit")
            payload.extend(chunk)

        def analyze():
            with operation:
                image = _native_image(payload, resolution)
                frame_id = sha256(memoryview(image)).hexdigest()
                if frame_id not in images and len(images) >= MAX_IMAGES:
                    raise HTTPException(409, "Remove an image before adding more")
                profile = profiles.lookup(profile_id) if profile_id else None
                try:
                    if not runtime.ready:
                        runtime.prepare(warmup=False)
                    analysis = runtime.analyze_image(image, profile=profile)
                except TimeoutError as error:
                    raise HTTPException(504, str(error)) from error
                images[frame_id] = image
            return {"id": frame_id, "width": resolution[0], "height": resolution[1],
                    "elements": [_reading(item) for item in analysis.readings], "timing_ms": analysis.timing_ms}

        return await run_in_threadpool(analyze)

    @app.get("/api/images/{frame_id}")
    def show_image(frame_id: str):
        success, encoded = cv2.imencode(".png", frame(frame_id))
        if not success:
            raise HTTPException(500, "Could not render the frozen image")
        return Response(encoded.tobytes(), media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.delete("/api/images/{frame_id}", dependencies=[Depends(_browser_write)])
    def remove_image(frame_id: str):
        with operation:
            images.pop(frame_id, None)
        return Response(status_code=204)

    @app.post("/api/calibrations", dependencies=[Depends(_browser_write)])
    def save_calibration(draft: Evaluation):
        current_setup = require_setup()
        profile = profiles.lookup(draft.profile_id)
        if profile is None or profile.layout_revision != draft.layout_revision:
            raise HTTPException(409, "Reload the current monitor profile before evaluating")
        fit, checks = [], []
        with operation:
            source_frames = {item.frame: frame(item.frame) for item in draft.references}
            landmark_image = frame(draft.landmark_frame)
        for index, item in enumerate(draft.references):
            for other_index, other in enumerate(draft.references[:index], start=1):
                if dist(item.pixel, other.pixel) < 2 or dist(item.physical_mm, other.physical_mm) < .1:
                    raise ValueError(f"References {other_index} and {index + 1} "
                                     "are too close to serve as independent measurements")
            target = fit if item.role == "fit" else checks
            target.append(Correspondence(item.pixel, item.physical_mm))
        revision, result = store.save(profile, draft.display_id, current_setup, current_setup.physical_frame,
                                      fit, checks, landmark_image, draft.landmarks, fixed_reference=True,
                                      evaluation_max_mm=draft.evaluation_max_mm,
                                      reference_images=[image for key, image in source_frames.items()
                                                        if key != draft.landmark_frame])
        status = "rejected"
        if result.accepted:
            status = "active" if result.metrics.max_mm <= MAX_CHECK_ERROR_MM else "evaluation_only"
        return {"revision": revision, "status": status, **asdict(result)}

    return app
