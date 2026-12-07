# Deployment templates

These files illustrate the input schemas; every field is described in the [configuration reference](../../docs/Configuration.md). They are not tested deployment settings.

For the complete first-time setup, follow the [operator guide](../../docs/Deployment.md). It covers image publication and deployment acceptance.

```sh
mkdir -p myproject
cp deployments/examples/opensandbox.toml myproject/platform.toml
```

[`docker.toml`](docker.toml) is the template for a local Docker daemon; it needs only a host directory and local images ([Docker backend](../../docs/backends/docker.md)). The steps below are for OpenSandbox.

Before the first run:

1. Set the server root and export the credential through the environment variable named in the TOML file. The backend adds `/v1` to the server root.
2. Replace the network CIDRs with the actual sandbox and platform ranges.
3. Provide shared storage: either an allowed host path that is backed by the same storage on every worker node (`volumes = "host"`), or an existing volume that every worker can mount read-write (`volumes = "pvc"`). Create the shared root directory before the first run.
4. Build and push the storage image, make it accessible to your deployment, and replace the image digest placeholder with the `pin` returned by `flotilla.storage_build.build_storage_image(..., push=True)`.
5. Declare `[platform]`: the listing delay, any TTL cap, and the label and link limits. A wrong number here refuses nothing and misbehaves later.

Then check the tasks with `flotilla inspect --config myproject/platform.toml <task directories>`: it plans each one exactly as a run would and exits nonzero if any would not open. Whether the platform enforces the network policies and mounts a task declares is the platform's responsibility; Flotilla does not measure it. Keep private deployment inputs outside source control.

See [the backend documentation](../../docs/backends/opensandbox.md) for the implementation and the [deployment guide](../../docs/Deployment.md) for the operator contract.
