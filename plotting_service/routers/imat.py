import logging
import os
import re
import sys
import typing
from http import HTTPStatus
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from PIL import Image
from starlette.responses import JSONResponse, Response

from plotting_service.services import volume_service
from plotting_service.services.image_service import (
    IMAGE_SUFFIXES,
    convert_image_to_rgb_array,
    find_latest_image_in_directory,
)
from plotting_service.utils import safe_check_filepath

ImatRouter = APIRouter()

IMAT_DIR: Path = Path(os.getenv("IMAT_DIR", "/imat")).resolve()
CEPH_DIR = os.environ.get("CEPH_DIR", "/ceph")

stdout_handler = logging.StreamHandler(stream=sys.stdout)
logging.basicConfig(
    handlers=[stdout_handler],
    format="[%(asctime)s]-%(name)s-%(levelname)s: %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)


@ImatRouter.get("/imat/latest-image", summary="Fetch the latest IMAT image")
async def get_latest_imat_image(
    downsample_factor: typing.Annotated[
        int,
        Query(
            ge=1,
            le=64,
            description="Integer factor to reduce each dimension by (1 keeps original resolution).",
        ),
    ] = 8,
) -> JSONResponse:
    """Return the latest image from any RB folder within the IMAT directory."""
    # Find RB* folders under the IMAT root
    rb_dirs = [d for d in IMAT_DIR.iterdir() if d.is_dir() and re.fullmatch(r"RB\d+", d.name)]

    if not rb_dirs:
        raise HTTPException(HTTPStatus.NOT_FOUND, "No RB folders under IMAT_DIR")

    latest_path: Path | None = None
    latest_mtime: float = 0.0

    # Find latest image across all RB folders
    for rb_dir in rb_dirs:
        rb_latest = find_latest_image_in_directory(rb_dir)
        if rb_latest is None:
            continue

        rb_mtime = rb_latest.stat().st_mtime

        # Track the single most recent image across all RB folders
        if rb_mtime > latest_mtime:
            latest_path = rb_latest
            latest_mtime = rb_mtime

    if latest_path is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, "No images found in IMAT_DIR")

    # Convert the image to RGB array
    try:
        data, original_width, original_height, sampled_width, sampled_height = convert_image_to_rgb_array(
            latest_path, downsample_factor
        )
    except Exception as exc:
        logger.error("Failed to convert IMAT image at %s", latest_path, exc_info=exc)
        raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, "Unable to convert IMAT image") from exc

    # Calculate effective downsample factor
    effective_downsample = original_width / sampled_width if sampled_width else 1

    payload = {
        "data": data,
        "shape": [sampled_height, sampled_width, 3],
        "originalWidth": original_width,
        "originalHeight": original_height,
        "sampledWidth": sampled_width,
        "sampledHeight": sampled_height,
        "downsampleFactor": effective_downsample,
    }
    return JSONResponse(payload)


@ImatRouter.get("/imat/list-images", summary="List images in a directory")
async def list_imat_images(
    path: typing.Annotated[
        str, Query(..., description="Path to the directory containing images, relative to CEPH_DIR")
    ],
) -> list[str]:
    """Return a sorted list of TIFF images in the given directory."""

    dir_path = (Path(CEPH_DIR) / path).resolve()
    # Security: Ensure path is within CEPH_DIR
    try:
        safe_check_filepath(dir_path, CEPH_DIR)
    except FileNotFoundError as err:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Directory not found") from err

    if not dir_path.exists() or not dir_path.is_dir():
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Directory not found")

    images = [entry.name for entry in dir_path.iterdir() if entry.is_file() and entry.suffix.lower() in IMAGE_SUFFIXES]

    return sorted(images)


@ImatRouter.get("/imat/image", summary="Fetch a specific TIFF image as raw data")
async def get_imat_image(
    path: typing.Annotated[str, Query(..., description="Path to the TIFF image file, relative to CEPH_DIR")],
    downsample_factor: typing.Annotated[
        int,
        Query(
            ge=1,
            le=64,
            description="Integer factor to reduce each dimension by (1 keeps original resolution).",
        ),
    ] = 1,
) -> Response:
    """Return the raw data of a specific TIFF image as binary."""

    image_path = (Path(CEPH_DIR) / path).resolve()
    # Security: Ensure path is within CEPH_DIR
    try:
        safe_check_filepath(image_path, CEPH_DIR)
    except FileNotFoundError as err:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Directory not found") from err

    if not image_path.exists() or not image_path.is_file():
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Image not found")

    try:
        with Image.open(image_path) as img:
            original_width, original_height = img.size

            if downsample_factor > 1:
                target_width = max(1, round(original_width / downsample_factor))
                target_height = max(1, round(original_height / downsample_factor))
                display_img = img.resize((target_width, target_height), Image.Resampling.NEAREST)
            else:
                display_img = img

            sampled_width, sampled_height = display_img.size
            # For 16-bit TIFFs, tobytes() returns raw 16-bit bytes
            data_bytes = display_img.tobytes()

        headers = {
            "X-Image-Width": str(sampled_width),
            "X-Image-Height": str(sampled_height),
            "X-Original-Width": str(original_width),
            "X-Original-Height": str(original_height),
            "X-Downsample-Factor": str(downsample_factor),
            "Access-Control-Expose-Headers": (
                "X-Image-Width, X-Image-Height, X-Original-Width, X-Original-Height, X-Downsample-Factor"
            ),
        }

        return Response(content=data_bytes, media_type="application/octet-stream", headers=headers)

    except Exception as exc:
        logger.error(f"Failed to process image {image_path}: {exc}")
        raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, "Unable to process image") from exc


# A run-relative asset path: ordinary characters, no traversal, no absolute path, bounded length and depth.
# Rejected before the string reaches the filesystem - the containment below is the fallback, not the plan.
VOLUME_PATH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,63}){0,7}")


def _volume_file(path: str) -> Path:
    """
    Resolve a volume file relative to CEPH_DIR, or fail with what the viewer can act on.

    A missing file is 404 rather than 403 because "this run has no 3D preview" is an ordinary answer the
    UI shows, while an escape attempt is an attack; conflating them would also tell an attacker which
    paths exist.
    """
    if not VOLUME_PATH_RE.fullmatch(path):
        raise HTTPException(status_code=HTTPStatus.FORBIDDEN, detail="Invalid path being accessed.")

    candidate = Path(CEPH_DIR) / path
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as err:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Volume file not found") from err
    except OSError as err:
        raise HTTPException(status_code=HTTPStatus.FORBIDDEN, detail="Invalid path being accessed.") from err

    safe_check_filepath(resolved, CEPH_DIR)
    if not resolved.is_file():  # codeql[py/path-injection] the value safe_check_filepath put inside the mount
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Volume file not found")
    return resolved


def _volume_headers(blob: volume_service.VolumeBlob) -> dict[str, str]:
    """Response headers for a volume payload, including the size the progress bar is measured against."""
    exposed = "ETag, X-Volume-Shape, X-Volume-Dtype, X-Volume-Bytes, X-Cache"
    headers = {
        # Private, and short: pods are replaceable and a re-reduction changes the ETag anyway, so
        # revalidation is cheap and the CDN learns nothing it must purge.
        "Cache-Control": "private, max-age=300, must-revalidate",
        "ETag": blob.etag,
        # Always set, so the fetch progress is a real fraction rather than an indeterminate spinner.
        "Content-Length": str(len(blob.body)),
        "X-Volume-Shape": ",".join(str(v) for v in blob.shape),
        "X-Volume-Dtype": blob.dtype,
        "X-Volume-Bytes": str(blob.uncompressed_bytes),
        "X-Cache": "HIT" if blob.cache_hit else "MISS",
        "Access-Control-Expose-Headers": exposed,
    }
    if blob.encoding == "gzip":
        headers["Content-Encoding"] = "gzip"
    return headers


@ImatRouter.get("/imat/volume", summary="Fetch a whole volume dataset as one compressed blob")
async def get_imat_volume(
    request: Request,
    # Named `file`, like h5grove and unlike /imat/image's `path`: check_permissions locates the
    # experiment by reading the `file` query parameter, so any other name skips the check silently.
    file: typing.Annotated[str, Query(..., description="HDF5 file relative to CEPH_DIR")],
    dataset: typing.Annotated[
        str, Query(description="Dataset inside the file, e.g. /entry/data/tomography")
    ] = "/entry/data/tomography",
    encoding: typing.Annotated[
        typing.Literal["gzip", "identity"], Query(description="Transfer encoding of the payload")
    ] = "gzip",
) -> Response:
    """
    Return one whole 3D volume dataset, read once and served with the same compressed bytes every time.

    Whole-dataset rather than h5grove's per-slice reads because a volume viewer needs the whole volume and
    wants an honest `Content-Length`; the h5grove routes still serve metadata, attributes and arbitrary slices
    for everything else. A `HEAD` answers the size and the very existence of the file, which is how the viewer
    plans its download before a single voxel byte is asked for.
    """
    resolved = _volume_file(file)
    blob = await run_in_threadpool(volume_service.get_volume_blob, resolved, dataset, encoding)
    headers = _volume_headers(blob)

    if request.headers.get("if-none-match") == blob.etag:
        return Response(status_code=HTTPStatus.NOT_MODIFIED, headers=headers)

    return Response(content=blob.body, media_type="application/octet-stream", headers=headers)


@ImatRouter.head("/imat/volume", summary="Ask for a volume's size and fingerprint without its bytes")
async def head_imat_volume(
    file: typing.Annotated[str, Query(..., description="HDF5 file relative to CEPH_DIR")],
    dataset: typing.Annotated[str, Query()] = "/entry/data/tomography",
    encoding: typing.Annotated[typing.Literal["gzip", "identity"], Query()] = "gzip",
) -> Response:
    """Size and ETag only, so a viewer can price the download and the texture upload before fetching."""
    resolved = _volume_file(file)
    blob = await run_in_threadpool(volume_service.get_volume_blob, resolved, dataset, encoding)
    return Response(status_code=HTTPStatus.OK, headers=_volume_headers(blob))
