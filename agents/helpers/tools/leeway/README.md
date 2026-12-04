# leeway tools image

The build context of `a2a/Dockerfile.tools-leeway`, the helper scripts'
`leeway` tools image (#5622). Nothing here is copied into the image: the
Dockerfile fetches the leeway release, verifies its checksums file against the
release's sigstore bundle, checks the binary's pinned SHA256, and places it at
`/files/bin/leeway`, which a profile that names it in `spec.tools` mounts at
`/opt/tools/leeway`.
