# Security policy

## Reporting a vulnerability

Please do not report security vulnerabilities through public issues, discussions, or pull requests.

Report them privately through GitHub's [private vulnerability reporting](https://github.com/pjlab-model-safety/flotilla/security/advisories/new), or by email to **matrix72c@gmail.com**. Include:

- the affected version or commit,
- a description of the issue and its impact,
- a minimal reproduction, preferably with synthetic tasks and configuration.

Do not include real credentials, private endpoints, task contents, or instance identifiers. You should receive an acknowledgement within 7 days. We will keep you informed while a fix is prepared and credit you in the release notes unless you prefer otherwise.

## Supported versions

Flotilla is pre-1.0. Security fixes are made on the default branch and included in the next release; older releases are not patched.

## Scope

Flotilla relies on the sandbox platform for isolation. Whether a `none` egress policy actually blocks traffic, whether a sandbox is unreachable from outside, and who may use its command channel are the platform's responsibility, and Flotilla does not verify them: it sends the network policy and the mounts a task and its deployment declare, and reports what the platform answers. The `[platform]` facts in a deployment file are the operator's assertions, not certifications, and passing unit tests says nothing about a real deployment. Reports about Flotilla weakening the platform's isolation, for example by compiling a network policy more permissive than the task and the deployment declare, are in scope; vulnerabilities in OpenSandbox itself should be reported to that project.
