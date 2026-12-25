"""The scan page and what it asks: GET /scan is the page, everything else is JSON or a picture under /v1."""

import threading
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import HTMLResponse

import control._def
from control.acquisition_yaml_loader import parse_acquisition_yaml
from squid_service.models import FocusCheckRequest, FocusStepRequest, LivePictureRequest, PlateScanRequest
from squid_service.plate_scan import PlateScan
from squid_service.wells import parse_well_names

SCAN_PAGE_PATH = "/scan"
_PAGE = Path(__file__).with_name("scan_page.html")
_making = threading.Lock()


def plate_scan_of(app: FastAPI) -> PlateScan:
    """The app's one PlateScan, made when the page is first used: a server without a microscope never needs it."""
    with _making:
        if getattr(app.state, "plate_scan", None) is None:
            app.state.plate_scan = PlateScan(app.state.service)
        return app.state.plate_scan


def close_plate_scan(app: FastAPI) -> None:
    with _making:
        scan = getattr(app.state, "plate_scan", None)
    if scan is not None:
        scan.close()


def _methods(service) -> list:
    """The saved methods, each with the wells it was saved with, by name."""
    methods = []
    for method in service.list_methods()["methods"]:
        names = []
        if "error" not in method:
            data = parse_acquisition_yaml(str(service.methods.path_for(method["name"])))
            try:
                names = parse_well_names(data.wells) if data.wells else []
            except ValueError as e:
                method["error"] = str(e)
            names = names or [region.get("name", "") for region in data.wellplate_regions or []]
        methods.append({**method, "well_names": names})
    return methods


def build_scan_router() -> APIRouter:
    router = APIRouter(tags=["scan page"])

    def scan_of(request: Request) -> PlateScan:
        return plate_scan_of(request.app)

    @router.get(SCAN_PAGE_PATH, response_class=HTMLResponse, include_in_schema=False)
    def page():
        return HTMLResponse(
            _PAGE.read_text(encoding="utf-8"),
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "img-src 'self' blob:; frame-ancestors 'none'",
            },
        )

    @router.get("/v1/scan/options")
    def options(request: Request):
        service = request.app.state.service
        return {
            "methods": _methods(service),
            "formats": [{k: f[k] for k in ("name", "rows", "cols")} for f in service.sample_formats()["formats"]],
            "channels": [c["name"] for c in service.list_channels()["channels"]],
            "methods_dir": request.app.state.config.methods_dir,
            "output_path": getattr(control._def, "DEFAULT_SAVING_PATH", None),
        }

    @router.get("/v1/scan")
    def status(request: Request):
        return scan_of(request).status()

    @router.post("/v1/scan", status_code=202)
    def start(request: Request, body: PlateScanRequest):
        return scan_of(request).start(body)

    @router.post("/v1/scan/stop")
    def stop(request: Request):
        return scan_of(request).stop()

    @router.post("/v1/focus/check", status_code=202)
    def check_focus(request: Request, body: FocusCheckRequest):
        return scan_of(request).check_focus(body.method, body.wells)

    @router.post("/v1/focus/step")
    def step(request: Request, body: FocusStepRequest):
        return scan_of(request).step(body.um)

    @router.post("/v1/focus/use")
    def use_focus(request: Request):
        return scan_of(request).use_this_focus()

    @router.post("/v1/focus/forget")
    def forget_focus(request: Request):
        return scan_of(request).forget_focus()

    @router.post("/v1/live")
    def live(request: Request, body: LivePictureRequest):
        return scan_of(request).live(body.on, body.channel)

    @router.get("/v1/live/frame")
    def frame(request: Request, after: Optional[int] = 0):
        """The newest camera frame as a small JPEG; 204 when there is none after that number within 2 s."""
        newest = scan_of(request).frame(after or 0)
        if newest is None:
            return Response(status_code=204)
        number, jpeg, sharp = newest
        headers = {"X-Frame-Number": str(number), "X-Sharpness": f"{sharp:.6g}", "Cache-Control": "no-store"}
        return Response(jpeg, media_type="image/jpeg", headers=headers)

    return router
