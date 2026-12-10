"""Tests for `/imat/volume`, the whole-dataset route behind the 3D preview.

The properties worth pinning are the ones the viewer depends on and the ones a reviewer would worry
about: an honest `Content-Length` and `ETag`, the file being read and encoded once rather than per
request, and permissions behaving exactly as they do for every other route - including a missing asset
being a 404 the UI can explain and a path escape being a 403.
"""

import gzip
import os
import threading
import types
import typing
from http import HTTPStatus
from pathlib import Path
from unittest import mock

import h5py
import numpy as np
import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as ValkeyDown
from starlette.datastructures import Headers

from plotting_service import plotting_api
from plotting_service.routers import imat
from plotting_service.services import volume_service

USER_TOKEN = (
    "eyJhbGciOiJIU2I1NiIsInR5cCI6IkpXVCJ9"  # noqa: S105
    ".eyJ1c2VybnVtYmVyIjoxMjM0LCJyb2xlIjoidXNlciIsInVzZXJuYW1lIjoiZm9vIiwiZXhwIjoyMTUxMzA1MzA0fQ"
    ".placeholder"
)
VOLUME = "/entry/data/tomography"
SURFACE = "/entry/data/surface"
# A volume big enough that gzip is a saving, and a second size small enough to exercise value limits cheaply.
COMPRESSIBLE_SHAPE = (64, 32, 32)
ONE_KILOBYTE_VOXELS = (8, 8, 8)


@pytest.fixture(autouse=True)
def _api_key() -> str:
    os.environ["API_KEY"] = "foo"
    yield "foo"
    os.environ.pop("API_KEY")


@pytest.fixture(autouse=True)
def _no_valkey(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing reaches a real Valkey: no connection, and no cool-down left over from the test before."""
    volume_service.reset_cache_state()
    monkeypatch.setattr(volume_service, "_connect", lambda: None)
    yield
    volume_service.reset_cache_state()


@pytest.fixture
def auth() -> dict[str, str]:
    return {"Authorization": "Bearer foo"}


def write_asset(path, shape=(4, 3, 2), dtype="u2", values=None) -> np.ndarray:
    """Write a minimal volume asset and return the array it holds."""
    array = np.arange(int(np.prod(shape)), dtype=np.uint16).reshape(shape) if values is None else values
    with h5py.File(path, "w") as handle:
        handle.create_dataset(VOLUME, data=array, compression="gzip", compression_opts=4)
    return array


async def _receive() -> dict:
    return {"type": "http.request", "body": b"", "more_body": False}


def raw_http(method: str, path: str, query: str = "", headers: dict | None = None) -> tuple[int, dict, bytes]:
    """
    Drive the app at the ASGI level, so nothing decodes the wire on the way back.

    An HTTP client transparently inflates a gzip body, which would hide exactly the two things this route
    is relied upon for: that the bytes on the wire are compressed and that `Content-Length` describes
    them. The progress bar is measured against that header, so it has to be tested against the real thing.
    """
    import anyio  # noqa: PLC0415 - only needed to drive one ASGI request

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    messages: list[dict] = []

    async def send(message: dict) -> None:
        messages.append(message)

    async def call() -> None:
        await plotting_api.app(scope, _receive, send)

    anyio.run(call)
    start = next(message for message in messages if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
    return start["status"], dict(Headers(raw=start["headers"])), body


def client_get(client, relative: str):
    return client.get("/imat/volume", params={"file": relative}, headers={"Authorization": f"Bearer {USER_TOKEN}"})


def counting_h5py(monkeypatch) -> mock.MagicMock:
    """Count file opens, so 'read once' is an assertion rather than a hope."""
    counter = mock.MagicMock()
    real = h5py.File

    class CountingFile(real):
        def __init__(self, *args, **kwargs) -> None:
            counter()
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(volume_service.h5py, "File", CountingFile)
    return counter


class FakeValkey:
    """Just enough of the redis client to see what the route asks of a shared cache."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.store: dict[str, dict[bytes, bytes]] = {}
        self.ttls: dict[str, int] = {}
        self.attempts = 0
        self.fail = fail

    def _check(self) -> None:
        self.attempts += 1
        if self.fail is not None:
            raise self.fail

    def hset(self, key: str, mapping: dict[str, typing.Any]) -> int:
        self._check()
        # Field names come back as bytes from a client without decode_responses, as the code expects.
        self.store[key] = {
            name.encode(): value.encode() if isinstance(value, str) else value for name, value in mapping.items()
        }
        return len(mapping)

    def expire(self, key: str, seconds: int) -> bool:
        self._check()
        self.ttls[key] = seconds
        return True

    def hgetall(self, key: str) -> dict[bytes, bytes]:
        self._check()
        return self.store.get(key, {})


@pytest.fixture
def valkey(monkeypatch: pytest.MonkeyPatch, _no_valkey: None) -> FakeValkey:
    """A shared cache the test can read back, replacing the no-connection default."""
    fake = FakeValkey()
    volume_service.reset_cache_state()
    monkeypatch.setattr(volume_service, "_connect", lambda: fake)
    return fake


def test_get_imat_volume_returns_the_dataset(tmp_path, monkeypatch, auth):
    """The gzip payload inflates to exactly the dataset's C-ordered bytes, with sizes the UI can use."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    # Big enough that compression is a saving, since the point of one assertion below is that the wire
    # carries fewer bytes than the volume.
    array = write_asset(tmp_path / "IMAT00040959_3d.nxs", shape=COMPRESSIBLE_SHAPE)

    status, headers, wire = raw_http(
        "GET",
        "/imat/volume",
        f"file=IMAT00040959_3d.nxs&dataset={VOLUME}",
        {"Authorization": "Bearer foo", "Accept-Encoding": "gzip"},
    )
    decompressed = gzip.decompress(wire)

    assert status == HTTPStatus.OK
    assert wire[:2] == b"\x1f\x8b", "the payload on the wire is gzip"
    assert decompressed == array.tobytes(order="C")
    assert headers["content-encoding"] == "gzip"
    # The progress bar's denominator: the length of the bytes actually sent, not of the volume.
    assert headers["content-length"] == str(len(wire))
    assert int(headers["content-length"]) < len(decompressed)
    assert headers["x-volume-shape"] == "64,32,32"
    assert headers["x-volume-dtype"] == "uint16"
    assert headers["x-volume-bytes"] == str(array.nbytes), "uncompressed size, for the upload estimate"
    assert headers["x-cache"] == "MISS"
    assert headers["etag"]


def test_get_imat_volume_can_send_it_uncompressed(tmp_path, monkeypatch, auth):
    """`identity` is available for clients that would rather inflate nothing, and claims no encoding."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    array = write_asset(tmp_path / "a.nxs")

    response = TestClient(plotting_api.app).get(
        "/imat/volume", params={"file": "a.nxs", "dataset": VOLUME, "encoding": "identity"}, headers=auth
    )

    assert response.status_code == HTTPStatus.OK
    assert response.content == array.tobytes(order="C")
    assert "content-encoding" not in response.headers


def test_get_imat_volume_reads_the_file_once(tmp_path, monkeypatch, auth, valkey):
    """The whole point of the route: the second view costs neither a read nor an encode."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    write_asset(tmp_path / "a.nxs")
    opens = counting_h5py(monkeypatch)
    client = TestClient(plotting_api.app)

    first = client.get("/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth)
    second = client.get("/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth)

    assert first.headers["x-cache"] == "MISS"
    assert second.headers["x-cache"] == "HIT"
    assert second.content == first.content
    assert opens.call_count == 1


def test_concurrent_first_view_builds_once(tmp_path, monkeypatch, auth, valkey):
    """A viewer that asks for preview and full level at once must not start duplicate encodes."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    write_asset(tmp_path / "a.nxs", shape=(32, 32, 32))
    opens = counting_h5py(monkeypatch)
    client = TestClient(plotting_api.app)
    results: list = []

    def fetch() -> None:
        results.append(client.get("/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth))

    threads = [threading.Thread(target=fetch) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert opens.call_count == 1
    assert {response.headers["x-cache"] for response in results} == {"MISS", "HIT"}
    assert len({response.content for response in results}) == 1


def test_etag_revalidation_sends_no_body(tmp_path, monkeypatch, auth):
    """A reload of the same run must not move 26 MB again."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    write_asset(tmp_path / "a.nxs")
    client = TestClient(plotting_api.app)
    etag = client.get("/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth).headers["etag"]

    response = client.get(
        "/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers={**auth, "If-None-Match": etag}
    )

    assert response.status_code == HTTPStatus.NOT_MODIFIED
    assert response.content == b""
    assert response.headers["etag"] == etag


def test_a_rewritten_asset_is_not_served_stale(tmp_path, monkeypatch, auth, valkey):
    """Re-running the reduction must be visible without restarting the service."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    path = tmp_path / "a.nxs"
    client = TestClient(plotting_api.app)
    write_asset(path)
    before = client.get("/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth)

    rewritten = write_asset(path, values=np.full((4, 3, 2), 4242, dtype=np.uint16))
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))  # a rewrite inside the same ns would be unfaithful
    after = client.get("/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth)

    assert after.headers["etag"] != before.headers["etag"]
    assert after.content == rewritten.tobytes(order="C")


def test_head_reports_size_without_bytes(tmp_path, monkeypatch, auth):
    """The viewer prices the download and the upload before it asks for either."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    array = write_asset(tmp_path / "a.nxs")

    response = TestClient(plotting_api.app).head(
        "/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth
    )

    assert response.status_code == HTTPStatus.OK
    assert response.content == b""
    assert int(response.headers["content-length"]) > 0
    assert response.headers["x-volume-bytes"] == str(array.nbytes)


def test_missing_asset_is_a_404(tmp_path, monkeypatch, auth):
    """ "This run has no 3D preview" is an ordinary answer, and the UI says so rather than erroring."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))

    response = TestClient(plotting_api.app).get("/imat/volume", params={"file": "nope.nxs"}, headers=auth)

    assert response.status_code == HTTPStatus.NOT_FOUND


def test_missing_dataset_is_a_404(tmp_path, monkeypatch, auth):
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    write_asset(tmp_path / "a.nxs")

    response = TestClient(plotting_api.app).get(
        "/imat/volume", params={"file": "a.nxs", "dataset": "/entry/data/other"}, headers=auth
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


def test_path_escape_is_forbidden(tmp_path, monkeypatch, auth):
    """Outside CEPH_DIR is forbidden, not 'not found', matching the other IMAT routes."""
    ceph = tmp_path / "ceph"
    ceph.mkdir()
    monkeypatch.setattr(imat, "CEPH_DIR", str(ceph))
    write_asset(tmp_path / "outside.nxs")

    response = TestClient(plotting_api.app).get("/imat/volume", params={"file": "../outside.nxs"}, headers=auth)

    assert response.status_code == HTTPStatus.FORBIDDEN


def test_a_symlink_out_of_the_ceph_dir_is_refused(tmp_path, monkeypatch, auth):
    """The name is inside the mount and the file it opens is not - the case a containment test on the
    unresolved path waves through, and the reason the test runs on the resolved one."""
    ceph = tmp_path / "ceph"
    ceph.mkdir()
    write_asset(tmp_path / "outside.nxs")
    (ceph / "link.nxs").symlink_to(tmp_path / "outside.nxs")
    monkeypatch.setattr(imat, "CEPH_DIR", str(ceph))

    response = TestClient(plotting_api.app).get("/imat/volume", params={"file": "link.nxs"}, headers=auth)

    assert response.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize(
    "path",
    ["../outside.nxs", "/etc/passwd", "IMAT/../../secrets.nxs", "IMAT//a.nxs", "IMAT/RB 1/a.nxs", ".hidden.nxs"],
)
def test_paths_that_are_not_run_relative_are_refused(path, tmp_path, monkeypatch, auth):
    """The viewer is handed paths out of the job record, so the accepted shape is stated rather than
    assumed: segments of ordinary characters, no traversal, no absolute path, no empty segment."""
    ceph = tmp_path / "ceph"
    (ceph / "IMAT" / "RB123").mkdir(parents=True)
    monkeypatch.setattr(imat, "CEPH_DIR", str(ceph))

    response = TestClient(plotting_api.app).get("/imat/volume", params={"file": path}, headers=auth)

    assert response.status_code == HTTPStatus.FORBIDDEN


def test_a_run_relative_asset_path_is_served(tmp_path, monkeypatch, auth):
    """The shape a job record actually holds - instrument, run folder, file - must survive the rules above."""
    ceph = tmp_path / "ceph"
    (ceph / "IMAT" / "RB2620013").mkdir(parents=True)
    write_asset(ceph / "IMAT" / "RB2620013" / "IMAT00040959_3d.nxs")
    monkeypatch.setattr(imat, "CEPH_DIR", str(ceph))

    response = TestClient(plotting_api.app).get(
        "/imat/volume", params={"file": "IMAT/RB2620013/IMAT00040959_3d.nxs"}, headers=auth
    )

    assert response.status_code == HTTPStatus.OK


def test_non_volume_dataset_is_rejected(tmp_path, monkeypatch, auth):
    """The route serves 3D volumes and nothing else; h5grove remains the general reader."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    with h5py.File(tmp_path / "a.nxs", "w") as handle:
        handle.create_dataset(VOLUME, data=np.zeros((4, 4), dtype=np.uint16))

    response = TestClient(plotting_api.app).get(
        "/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST


def write_asset_with_mesh(path) -> dict[str, np.ndarray]:
    """
    Write an asset the way the reduction writer used to: a volume plus the baked surface.

    Assets written before the isosurface was dropped still carry three rank-2 datasets under `surface/` on
    the mount, so this route's behaviour towards them has to be stated somewhere: they are refused, and
    readable through h5grove like any other dataset in a file the caller can already name.
    """
    arrays = {
        VOLUME: np.arange(4 * 3 * 2, dtype=np.uint16).reshape((4, 3, 2)),
        f"{SURFACE}/vertices": np.linspace(-1.0, 6.0, 5 * 3, dtype=np.float32).reshape((5, 3)),
        f"{SURFACE}/triangles": np.arange(4 * 3, dtype=np.uint32).reshape((4, 3)),
    }
    with h5py.File(path, "w") as handle:
        for name, array in arrays.items():
            handle.create_dataset(name, data=array)
    return arrays


@pytest.mark.parametrize("name", ["vertices", "triangles"])
def test_surface_mesh_datasets_are_refused(tmp_path, monkeypatch, auth, name):
    """
    Assets written while the format still carried an isosurface hold `(rows, 3)` vertex, normal and triangle
    arrays at `entry/surface/`. They are rank 2, so this route refuses them and h5grove serves them.
    """
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    write_asset_with_mesh(tmp_path / "a.nxs")
    dataset = f"{SURFACE}/{name}"

    response = TestClient(plotting_api.app).get(
        "/imat/volume", params={"file": "a.nxs", "dataset": dataset}, headers=auth
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "3D volume" in response.json()["detail"]


def test_a_two_dimensional_array_of_any_shape_is_refused(tmp_path, monkeypatch, auth):
    """(rows, 3) and (rows, 2) are both rank 2, and neither is a volume."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    with h5py.File(tmp_path / "a.nxs", "w") as handle:
        handle.create_dataset(f"{SURFACE}/vertices", data=np.zeros((5, 2), dtype=np.float32))

    response = TestClient(plotting_api.app).get(
        "/imat/volume", params={"file": "a.nxs", "dataset": f"{SURFACE}/vertices"}, headers=auth
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "3D volume" in response.json()["detail"]


def test_the_histogram_arrays_stay_with_h5grove(tmp_path, monkeypatch, auth):
    """The histogram is 1D and small; the route that streams whole volumes is not for it."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    write_asset_with_mesh(tmp_path / "a.nxs")
    with h5py.File(tmp_path / "a.nxs", "a") as handle:
        handle.create_dataset("/entry/histogram/counts", data=np.arange(64, dtype=np.uint32))

    response = TestClient(plotting_api.app).get(
        "/imat/volume", params={"file": "a.nxs", "dataset": "/entry/histogram/counts"}, headers=auth
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST


def test_oversized_volume_is_refused(tmp_path, monkeypatch, auth):
    """The route decompresses into memory, so there has to be a ceiling on what it will read."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    monkeypatch.setattr(volume_service, "MAX_VOXELS", 8)
    write_asset(tmp_path / "a.nxs", shape=(4, 3, 2))  # 24 voxels

    response = TestClient(plotting_api.app).get(
        "/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE


def test_the_cached_payload_carries_an_expiry(tmp_path, monkeypatch, auth, valkey):
    """Freshness comes from mtime and size in the key, so the TTL is there to give RAM back."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    write_asset(tmp_path / "a.nxs")

    response = TestClient(plotting_api.app).get(
        "/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth
    )

    assert response.headers["x-cache"] == "MISS"
    assert len(valkey.store) == 1
    body = next(iter(valkey.store.values()))[b"body"]
    assert body[:2] == b"\x1f\x8b", "the shared cache holds the gzip stream, not the raw volume"
    assert list(valkey.ttls.values()) == [volume_service.CACHE_TTL_SECONDS]


def test_a_payload_over_the_cache_limit_is_served_but_not_stored(tmp_path, monkeypatch, auth, valkey):
    """A freak dataset costs the request that asked for it, and not the RAM every other run shares."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    monkeypatch.setattr(volume_service, "MAX_VALUE_BYTES", 10)
    array = write_asset(tmp_path / "a.nxs", shape=ONE_KILOBYTE_VOXELS)

    response = TestClient(plotting_api.app).get(
        "/imat/volume", params={"file": "a.nxs", "dataset": VOLUME, "encoding": "identity"}, headers=auth
    )

    assert response.status_code == HTTPStatus.OK
    assert response.content == array.tobytes(order="C")
    assert valkey.store == {}, "an oversized payload must not go into the shared cache"


def test_a_valkey_outage_costs_time_to_first_byte_and_not_the_picture(tmp_path, monkeypatch, auth):
    """The cache is an optimisation. While it is down, one request tries it and the rest are served directly."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    write_asset(tmp_path / "a.nxs")
    valkey = FakeValkey(fail=ValkeyDown("valkey is down"))
    monkeypatch.setattr(volume_service, "_connect", lambda: valkey)
    client = TestClient(plotting_api.app)

    first = client.get("/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth)
    second = client.get("/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth)

    assert first.status_code == second.status_code == HTTPStatus.OK
    assert second.content == first.content
    assert valkey.attempts == 1, "the failure parks Valkey rather than being retried on every view"


def test_an_unreadable_cache_entry_is_a_miss_and_not_an_error(tmp_path, monkeypatch, auth, valkey):
    """A half-written or older-format entry costs a rebuild, because a wrong body would draw a wrong volume."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    write_asset(tmp_path / "a.nxs")
    opens = counting_h5py(monkeypatch)
    client = TestClient(plotting_api.app)

    first = client.get("/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth)
    opened_after_first = opens.call_count
    key = next(iter(valkey.store))
    valkey.store[key] = {b"body": b"truncated", b"meta": b"{not json"}
    second = client.get("/imat/volume", params={"file": "a.nxs", "dataset": VOLUME}, headers=auth)

    assert second.status_code == HTTPStatus.OK
    assert second.headers["x-cache"] == "MISS"
    assert second.content == first.content
    assert opens.call_count == opened_after_first + 1, "the unreadable entry was rebuilt from the file"


def test_unauthorized_request_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    write_asset(tmp_path / "a.nxs")

    response = TestClient(plotting_api.app).get("/imat/volume", params={"file": "a.nxs"})

    assert response.status_code == HTTPStatus.UNAUTHORIZED


def make_run_dir(tmp_path, rb: str = "123") -> tuple[Path, str, np.ndarray]:
    """An asset where autoreduction puts it: IMAT/RBNumber/RB<id>/autoreduced/run-<runno>."""
    run = tmp_path / "IMAT" / "RBNumber" / f"RB{rb}" / "autoreduced" / "run-40959"
    run.mkdir(parents=True)
    array = write_asset(run / "IMAT00040959_3d.nxs")
    return run, f"IMAT/RBNumber/RB{rb}/autoreduced/run-40959/IMAT00040959_3d.nxs", array


def test_a_user_may_read_volumes_from_their_own_experiment(tmp_path, monkeypatch):
    """
    The ownership check that applies to h5grove applies here too, and nothing else.

    The live-experiment check is patched to answer 999, a run this user is not on, and asserted not
    to have been consulted: a preview of a finished run has nothing to do with what is live now.
    """
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    _, relative, array = make_run_dir(tmp_path)
    user = types.SimpleNamespace(role="user", username="foo", user_number=1234)
    live = mock.AsyncMock(return_value=999)
    client = TestClient(plotting_api.app)

    with (
        mock.patch("plotting_service.plotting_api.get_user_from_token", return_value=user),
        mock.patch("plotting_service.plotting_api.get_experiments_for_user", return_value=[123]),
        mock.patch("plotting_service.plotting_api.get_current_rb_async", live),
    ):
        response = client.get(
            "/imat/volume", params={"file": relative}, headers={"Authorization": f"Bearer {USER_TOKEN}"}
        )

    assert response.status_code == HTTPStatus.OK
    assert response.content == array.tobytes(order="C")
    live.assert_not_awaited()


def test_a_user_cannot_read_volumes_from_someone_elses_experiment(tmp_path, monkeypatch):
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    _, relative, _ = make_run_dir(tmp_path, rb="123")
    user = types.SimpleNamespace(role="user", username="foo", user_number=1234)

    with (
        mock.patch("plotting_service.plotting_api.get_user_from_token", return_value=user),
        mock.patch("plotting_service.plotting_api.get_experiments_for_user", return_value=[456, 789]),
    ):
        response = client_get(client=TestClient(plotting_api.app), relative=relative)

    assert response.status_code == HTTPStatus.FORBIDDEN


def test_needs_an_identifiable_experiment(tmp_path, monkeypatch):
    """A volume request the middleware cannot attribute to an experiment is refused, not guessed at."""
    monkeypatch.setattr(imat, "CEPH_DIR", str(tmp_path))
    write_asset(tmp_path / "a.nxs")
    user = types.SimpleNamespace(role="user", username="foo", user_number=1234)

    with mock.patch("plotting_service.plotting_api.get_user_from_token", return_value=user):
        response = TestClient(plotting_api.app).get(
            "/imat/volume", params={"file": "a.nxs"}, headers={"Authorization": f"Bearer {USER_TOKEN}"}
        )

    assert response.status_code == HTTPStatus.BAD_REQUEST
