# Local quick start

This is a local infrastructure reference for OpenSandbox's Docker runtime, not evidence that your deployment enforces its network policies or filesystem contracts. Flotilla does not measure either; see [What this setup does not provide](#what-this-setup-does-not-provide).

Tasks are published as static directories and resolved where they run. The storage image is a scratch BusyBox image; no Compose executable, builder or Docker socket is needed anywhere, and a client needs registry read access only. Container `localhost` is not the host registry. See [Deployment](Deployment.md) for installed-package provisioning.

## Prerequisites

- Linux x86_64 with a kernel that has nf_tables. OpenSandbox's egress sidecar enforces network policies with nftables.
- Docker, able to pull from Docker Hub. The commands use `docker`; if you need `sudo`, see [Using sudo](#using-sudo).
- Python 3.12 and Flotilla installed (`python -m pip install .` in a checkout).
- `curl` and `openssl`.

Everything goes into one working directory:

```sh
export FLOTILLA_REPO=$PWD             # the Flotilla checkout
export LOCAL=$HOME/flotilla-local
mkdir -p "$LOCAL/shared" "$LOCAL/opensandbox"
cd "$LOCAL"
```

`$LOCAL/shared` is the shared storage. The OpenSandbox server bind-mounts subdirectories of it into sandboxes, so it must have the same path inside and outside the server container.

## 1. Start a registry

The storage image you build below needs a registry the platform can pull from. Flotilla itself never builds or pushes task images; it only reads them. Docker treats `localhost` registries as trusted, so a plain local registry works:

```sh
docker run -d --name flotilla-registry -p 127.0.0.1:5000:5000 registry:2
```

## 2. Start OpenSandbox

Write the server configuration to `$LOCAL/opensandbox/sandbox.toml`:

```toml
[server]
host = "127.0.0.1"
port = 8080
max_sandbox_timeout_seconds = 86400

[proxy]
resolve_internal = true

[runtime]
type = "docker"
execd_image = "opensandbox/execd:release-1.1.1"

[docker]
network_mode = "bridge"        # network policies need bridge networking
publish_host = "127.0.0.1"
port_range_min = 40000
port_range_max = 41000

[ingress]
mode = "direct"

[egress]
image = "opensandbox/egress:release-1.1.1"
mode = "dns+nft"

[storage]
allowed_host_paths = ["/path/to/flotilla-local/shared"]   # replace with the value of $LOCAL/shared

[store]
type = "sqlite"
path = "/var/lib/opensandbox/opensandbox.db"
```

Generate an API key and start the server on the host network, with access to the Docker socket and the shared directory:

```sh
openssl rand -hex 32 > api_key && chmod 600 api_key
docker run -d --name flotilla-opensandbox --network host \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$LOCAL/opensandbox/sandbox.toml:/etc/opensandbox/config.toml:ro" \
  -v "$LOCAL/shared:$LOCAL/shared" \
  -v flotilla-opensandbox-state:/var/lib/opensandbox \
  -e OPENSANDBOX_SERVER_API_KEY="$(cat api_key)" \
  opensandbox/server:release-1.1.1
until curl -sf http://127.0.0.1:8080/health; do sleep 1; done
```

Flotilla reads the same key from an environment variable. Export it in every shell you run Flotilla from:

```sh
export FLOTILLA_OPENSANDBOX_CREDENTIAL="$(cat "$LOCAL/api_key")"
```

## 3. Build the storage image

Build the storage image: a scratch image with the verified BusyBox. For this local HTTP registry, build locally and push through the locally configured Docker daemon:

```sh
python -c 'from flotilla.storage_build import StorageBuildOptions, build_storage_image
build_storage_image(StorageBuildOptions(image="localhost:5000/flotilla/storage:local"))'
docker push localhost:5000/flotilla/storage:local
```

Record the pushed remote manifest digest, not a local image ID. The storage image build and self-test need no framework checkout.

## 4. Write the platform file

Find the address range of Docker's default bridge:

```sh
docker network inspect bridge --format '{{(index .IPAM.Config 0).Subnet}} {{(index .IPAM.Config 0).Gateway}}'
# 172.17.0.0/16 172.17.0.1
```

Write `$LOCAL/platform.toml`, replacing the bridge subnet and gateway, the shared path, and the storage image digest:

```toml
backend = "opensandbox"

[opensandbox]
endpoint = "http://127.0.0.1:8080"
credential_env = "FLOTILLA_OPENSANDBOX_CREDENTIAL"

[opensandbox.network]
link = "cidr"
sandbox_cidrs = ["172.17.0.0/16"]      # bridge subnet
platform_cidrs = ["172.17.0.1/32"]     # bridge gateway

[storage]
volumes = "host"
host_path = "/path/to/flotilla-local/shared"

[network]
external = []                          # sandboxes get no internet access

[storage_sandbox]
image = "localhost:5000/flotilla/storage@sha256:REPLACE_WITH_STORAGE_DIGEST"

[limits]
trial_concurrency = 4
instance_budget = 25

[resources.default]
cpu = "1"
memory = "1Gi"

[platform]
list_visibility_s = 30.0
```

A task's images must be published where the sandboxes can pull from, by digest or by tag.

Nothing here declares what the platform can do: every capability is assumed until a request is refused. A single Docker host does not provide inbound isolation or verified exec authentication; see [What this setup does not provide](#what-this-setup-does-not-provide).

## 5. Run a task

Create the [README example](../README.md#example), a two-service task with Redis:

```sh
mkdir -p task/environment
printf '[environment]\n' > task/task.toml
printf 'Check Redis connectivity.\n' > task/instruction.md
cat > task/environment/docker-compose.yaml <<'EOF'
services:
  main:
    image: alpine@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc   # alpine:3.20
    depends_on:
      cache:
        condition: service_healthy
  cache:
    image: redis@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe    # redis:7-alpine
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 2s
      retries: 15
EOF
```

Add a verifier script under `task/tests/test.sh` for the task's verification contract. Publish the task directory under a dataset path in `$LOCAL/shared`, preserving file modes, and declare it as `[datasets.example]` with that local root and its platform root. Follow [Quick start](Quick_Start.md) for the exact binding form.

Check the dataset before running anything, which plans each task exactly as `open` would:

```sh
flotilla inspect --config "$LOCAL/platform.toml"
```

Save the README's Python example as `example.py` in `$LOCAL`, pointing at that dataset, then run it from `$LOCAL`, where `platform.toml` is:

```sh
cd "$LOCAL"
python example.py
# PONG
```

Continue with the [quick start](Quick_Start.md), which uses the same file.

## Clean up

A Flotilla client deletes what it created when it exits normally. `flotilla gc` collects what a crashed client left behind. It waits a few minutes between two observations so it never collects a live client:

```sh
flotilla gc --config "$LOCAL/platform.toml"
docker ps -a --filter name=sandbox-     # should list nothing
```

To remove the local deployment:

```sh
docker rm -f flotilla-opensandbox flotilla-registry
docker volume rm flotilla-opensandbox-state
sudo rm -rf "$LOCAL"   # sandboxes create root-owned files under shared/
```

## What this setup does not provide

- **Inbound isolation.** Any container on the Docker bridge can connect to any sandbox, including sandboxes of other environments.
- **Verified exec authentication.** Flotilla gives each sandbox's exec daemon an access token, but its ports are published on the host and this setup has not verified that requests without the token are rejected.
- **Verified egress isolation.** `external = []` sends a deny-all egress policy; whether this Docker runtime enforces it, for TCP, UDP and DNS alike, is not checked here.
- **Verified UDP between services.** Whether directed UDP between linked services survives a disconnect and reconnect is not checked here.

For a deployment that does provide these, follow the [deployment guide](Deployment.md).

## Using sudo

If host Docker needs `sudo`, prefix the infrastructure commands above, or pass `docker=("sudo", "docker")` to `StorageBuildOptions`. Do not pass host credentials or a privileged Docker socket into task sandboxes.
