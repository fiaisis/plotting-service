# plotting-service
The plotting service provides a [h5-grove](https://github.com/silx-kit/h5grove) fastapi implementation    
![License: GPL-3.0](https://img.shields.io/github/license/fiaisis/run-detection)
[![Code style: black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/psf/black)
[![linting: pylint](https://img.shields.io/badge/linting-pylint-yellowgreen)](https://github.com/PyCQA/pylint)

## Local Install
`pip install .[all]`
You may need to escape the square brackets e.g. \[all\]


## Running Directly for development

The following environment variables can be set:
- `CEPH_DIR`: Directory containing reduced data (default: `/ceph`)
- `IMAT_DIR`: Directory for IMAT data (default: `/imat`)
- `API_KEY`: API key required for updating settings and cache keys.
- `DEV_MODE`: Set to `True` for development mode (default: `False`).
- `JWT_SECRET`: Secret used for JWT authentication (default: `shh`).
- `FIA_AUTH_URL`: URL for the FIA authentication service.
- `FIA_AUTH_API_KEY`: API key for the FIA authentication service.
- `VALKEY_URL`: Valkey used to cache `/imat/volume` payloads - the same deployment FIA-API caches through
  (default `redis://valkey.valkey.svc.cluster.local:6379/0`).
- `VOLUME_CACHE_PREFIX`: namespace of the `/imat/volume` cache keys (default `imat-volume`). Bump it to
  invalidate every payload already cached; the old entries then expire on their own TTL.
- `VOLUME_CACHE_TTL_SECONDS`: how long a cached `/imat/volume` payload is kept (default `86400`). A
  re-reduction is never served stale: the cache key carries the file's mtime and size.
- `VOLUME_CACHE_SOCKET_TIMEOUT_SECONDS`: how long one Valkey call may block before the request is answered
  from disk instead (default `10`). An outage costs a slow request, never a failed one.
- `VOLUME_MAX_VALUE_BYTES`: a payload over this is served but not cached, so one enormous dataset cannot
  take over the shared cache (default `134217728`, i.e. 128 MiB).
- `VOLUME_GZIP_LEVEL`: gzip level used when `/imat/volume` compresses a dataset (default `6`).
- `VOLUME_MAX_VOXELS`: largest dataset `/imat/volume` will read, since it holds it in memory
  (default `64000000`).

### Fetching a whole volume: `/imat/volume`

`GET /imat/volume?file=<path relative to CEPH_DIR>&dataset=/entry/data/tomography&encoding=gzip|identity`
returns one 3D dataset as a single blob; `HEAD` gives its size and `ETag` without the bytes. It exists
for the 3D stack preview, which needs the whole volume in one go and needs a real `Content-Length` so
the browser can show progress. The dataset is read once, compressed once, and stored in Valkey; every
view after that streams the same bytes. Valkey rather than process memory because the service runs three
replicas of an asset that is the same for all of them, and a per-process cache would spend 256 MB in each
and pay the read again after every rollout. If Valkey is down, or an entry cannot be read back, the route
reads the file and serves it: an outage costs time to first byte, not the picture. h5grove still serves
metadata, attributes and arbitrary slices.

Permissions are the same as every other route: the token must be for a user with access to the
experiment, which is read from the `file` parameter - so call the parameter `file` and keep the
`.../RBNumber/RB<id>/...` segment in it, or the request cannot be permission checked.

It is assumed that the directory structure for reduced data is as follows:  
`<CEPH_DIR>/<instrument>/RBNumber/RB<RBNUMBER>/autoreduced/<NEXUS FILE>`
E.g  `/ceph/mari/RBNumber/RB12345/autoreduced/MAR_1231231.nxspe`

```shell
uvicorn plotting_service.plotting_api:app --reload  
```

The reload option will reload the api on code changes.
