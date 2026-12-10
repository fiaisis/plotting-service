# Held at 3.14 because h5py, which this service imports directly, publishes wheels up to cp314 only: on
# python:3.15-slim pip compiles it from a tarball, and a -slim image has no compiler and no HDF5 headers.
FROM python:3.14-slim

WORKDIR /plotting-service

# Install fia_api to the container
COPY . /plotting-service
RUN python -m pip install --upgrade pip \
    && python -m pip install --no-cache-dir .

CMD ["uvicorn", "plotting_service.plotting_api:app", "--host", "0.0.0.0", "--port", "80"]