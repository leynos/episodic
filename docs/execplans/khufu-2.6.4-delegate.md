# Prepare Episodic for the Khufu delegate (2.6.4)

## Purpose and constraints

Status is approved for implementation under the Khufu marathon. Khufu roadmap
2.6.4 and design sections 6.2 and 12 require a thin consumer with an explicit
application contract. The current entry point in the Makefile still runs
Episodic's local preview. The Khufu candidate at
`b4c5f4a362432c412d511a04492a9ff02e419c3c` (leynos/khufu#94) exposes discovery
through its installed Python API. It cannot yet execute the complete public
validation workflow. Keep this check separate from the operational targets.

## Plan and acceptance criteria

- [x] M1. Add the checkout contract and a read-only Makefile target. Require
  an explicitly selected virtual environment and an installed wheel. Use
  isolated Python, reject missing candidates and wrong applications, and verify
  the chart's image and Secret references by rendering local values. Use only
  dummy names, never actual Secret contents. Exercise failure using a
  mismatched application in a disposable copy. Document the command.
- [ ] M2. After Khufu 2.6.1 to 2.6.3, the preview migration fix in Episodic
  PR 505 and ADR 0001 release conditions, pin the immutable published
  `khufu-cli` release and delegate validation. Verify protected tags, trusted
  publishing and public FemtoLogging availability. Prove a cold and repeat run
  with migrations, authenticated profile creation and read-back, failure
  diagnostics and scoped teardown. Keep legacy deletion separate until 5.3.1.

## Procedure and recovery

Build and install the candidate wheel in a separate CPython 3.14 environment
with its locked dependencies. Run the following in the Episodic checkout, where
`CANDIDATE` is the absolute environment directory.

```sh
make khufu-contract KHUFU_VENV="$CANDIDATE"
make khufu-contract KHUFU_VENV=
make fmt
make check-fmt
make typecheck
make lint
make test PYTEST_XDIST_WORKERS=1
make markdownlint
make nixie
make validate
```

The empty selection must fail. All other commands must succeed. A missing wheel
or invalid contract blocks the check. Correct the input and rerun. Revert M1 to
withdraw the check without any cluster cleanup. No publication, deployment,
provider selection, credentials or application migration occurs.

## Decisions and evidence

Review required an isolated installation, a negative control and a clear
distinction between discovery and adoption. Keep the candidate environment
outside the application environment. M2 remains blocked pending the release and
live acceptance receipts above.

The installed candidate rejected a job reference to
`API_AUTHORIZATION_BEARER_TOKEN` at
`/checks/declarations/series-profile-create-read/secret_refs/0`. Khufu design
section 6.2 accepts only service bindings. Agree a generated application
credential mapping before the authenticated operation. A binary session file or
a database URI cannot supply the chart’s required `api-bearer-token`.

M1 exercised the isolated 3.14 candidate wheel with SHA-256
`becd10512f8444779bcb6edbcb36f734cc32ed24c650e67da594e3736c4e5d5c`. The
checkout used Episodic base `c34cf2dd` plus this change. Discovery accepted the
application. An empty environment selection, a virtual environment without
Khufu and a different application ID each failed. Redirecting the Secret
binding to an unused chart field left the Deployment pointing to the legacy
Secret and the test failed on `DATABASE_URL`. Restoring the declared field
passed the required image, pull policy and Secret checks. No cluster, image
build, platform lock or credentials were involved.
