package controller

import (
	"regexp"
	"strings"
	"sync/atomic"
)

// The stager's image (#9327): the operator's own image, by the digest its
// pod runs. Staging containers run the static copier the stager installs from
// it (profilepod.StagerInitContainer), so the copier in a staged pod is always
// the running operator's, and no image the operator stages needs a shell.
//
// Unset (off the cluster, the operator's pod unreadable, or no digest in its
// status yet) the render stages with the /bin/sh scripts, as before the
// stager: staging keeps working for every image that ships a shell, and only
// a shell-less image fails, as it always did.
var stagerImage atomic.Pointer[string]

// SetStagerImage records the stager's image, a digest reference, or clears it
// with "".
func SetStagerImage(ref string) {
	stagerImage.Store(&ref)
}

// stagerImageRef is the recorded stager image, or "".
func stagerImageRef() string {
	if p := stagerImage.Load(); p != nil {
		return *p
	}
	return ""
}

var digestRE = regexp.MustCompile(`@(sha256:[0-9a-f]{64})$`)

// StagerImageRef is the digest reference to pin the stager to, from the
// operator container's spec image and the imageID its status reports: the
// spec image's repository at the running digest. A spec image already pinned
// by digest is used as it is. It is "" when neither carries a sha256 digest,
// so the render keeps the shell scripts rather than pin a tag that can move.
func StagerImageRef(specImage, imageID string) string {
	specImage = strings.TrimSpace(specImage)
	if digestRE.MatchString(specImage) {
		return specImage
	}
	m := digestRE.FindStringSubmatch(strings.TrimSpace(imageID))
	if m == nil || specImage == "" {
		return ""
	}
	return imageRepository(specImage) + "@" + m[1]
}

// imageRepository is ref without its tag or digest. A ':' after the last '/'
// starts a tag; one before it is a registry port.
func imageRepository(ref string) string {
	if i := strings.Index(ref, "@"); i >= 0 {
		ref = ref[:i]
	}
	if i := strings.LastIndex(ref, ":"); i > strings.LastIndex(ref, "/") {
		ref = ref[:i]
	}
	return ref
}

// stagerFallbackNote is what a "missing /bin/sh" staging failure adds when
// this operator renders the shell staging scripts because it has no stager:
// it couldn't read its own pod, or the pod reported no image digest, at
// startup. Without it, an image that has dropped its shell fails to stage
// with nothing pointing at the operator. "" while the stager is in use.
func stagerFallbackNote() string {
	if stagerImageRef() != "" {
		return ""
	}
	return "; this operator stages with a shell script because it has no image digest for its own copier: it couldn't read its own pod at startup (check that its ServiceAccount may get its own pod), or the pod reported no digest, so see its startup log and restart it once that is fixed"
}
