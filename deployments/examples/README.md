# Deployment templates

These files illustrate the input schemas; every field is described in the [configuration reference](../../docs/Configuration.md). They are not tested deployment settings.

For the complete first-time setup, follow the [operator guide](../../docs/Deployment.md). It covers image publication and deployment acceptance.

```sh
mkdir -p myproject
cp deployments/examples/opensandbox.toml myproject/platform.toml
```

Before running `flotilla probe`:

1. Set the server root and export the credential through the environment variable named in the TOML file. The backend adds `/v1` to the server root.
2. Replace the network CIDRs with the actual sandbox and platform ranges.
3. Provide shared storage: either an allowed host path that is backed by the same storage on every worker node (`volumes = "host"`), or an existing volume that every worker can mount read-write (`volumes = "pvc"`). Create the shared root directory before running the probe.
4. Build and push the storage and probe images, make them accessible to your deployment, and replace the image digest placeholders with the `pin` returned by `flotilla.storage_build.build_storage_image(..., push=True)` and the probe image's digest.
5. Declare `[platform]`: the listing delay, any TTL cap, label and link limits, and the implicit egress with its resolver IPs. A wrong number here refuses nothing and misbehaves later.
6. Set `[probe]` inputs: pinned ordinary and privileged images, controlled TCP/UDP targets, DNS name and budgets. A missing control is reported as not-shown, never as isolation.

Run `flotilla probe --config myproject/platform.toml`. It reports each isolation property with what it observed and exits nonzero when one did not hold without being waived, or when cleanup was not confirmed. Nothing is written, so there is no report to review later or promote: read the output of the run. The probe makes real sandbox requests only when explicitly invoked, and a failed deletion is reported rather than disguised as a successful TTL cleanup. Keep private deployment inputs outside source control.

See [the backend documentation](../../docs/backends/opensandbox.md) for the implementation and the [deployment guide](../../docs/Deployment.md) for the operator contract.
