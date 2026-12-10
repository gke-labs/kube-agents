# leeway tools image

The build context of `a2a/Dockerfile.tools-leeway`, the helper scripts'
`leeway` tools image (#5622). Only `third_party/` is copied into the image; the
Dockerfile fetches the leeway release, verifies its checksums file against the
release's sigstore bundle, checks the binary's pinned SHA256, and places it at
`/files/bin/leeway`, which a profile that names it in `spec.tools` mounts at
`/opt/tools/leeway`.

`third_party/` holds the licence texts and NOTICE files of the Go modules
built into the leeway binary, and Go's own LICENSE and PATENTS (under `go/`).
The image ships them at `/files/share/licenses/leeway/third_party`. They're
the output of go-licenses v2.0.1 (the pin in `hack/licenses`) over leeway's
source at the release tag.

Notices generated from leeway v0.1.9.

A version bump regenerates them and updates that line, which a test holds to the
Dockerfile's `LEEWAY_VERSION`:

```sh
git clone --branch v<version> https://github.com/go-steer/leeway <dir>
cd <dir> && go-licenses save ./cmd/leeway --save_path=<context>/third_party
cp "$(go env GOROOT)"/LICENSE "$(go env GOROOT)"/PATENTS <context>/third_party/go/
```

Rename any `LICENSE.md` it saves to `LICENSE` (today, `github.com/google/s2a-go`'s):
the docs link check reads a Markdown file in the repository as a page.

Check that `go version -m` on the release binary lists the same modules.
