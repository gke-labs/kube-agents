// Command chart-release-size prints the size of the Secret data Helm would
// store for a release, given that release as `helm install --dry-run=client
// -o json` prints it on stdin.
//
// Helm's storage driver stores a release as base64(gzip(json.Marshal(release)))
// at gzip.BestCompression (pkg/storage/driver/util.go, encodeRelease), and
// Kubernetes refuses a Secret whose data passes 1 MiB. `-o json` prints the
// same struct through a json.Encoder with HTML escaping on, so its bytes are
// json.Marshal's plus a trailing newline. This trims that newline and encodes
// the bytes as the driver does. The gzip has to be Go's: another deflate
// implementation at the same level compresses the same bytes to a different
// size, by about a kilobyte on this chart.
//
// A dry-run install differs from a stored upgrade only in its info (status
// and description strings) and version, tens of bytes.
package main

import (
	"bytes"
	"compress/gzip"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"os"
)

// storedSize is the length of the Secret data Helm's storage driver writes
// for release, the release's JSON as Helm marshals it.
func storedSize(release []byte) (int, error) {
	release = bytes.TrimSpace(release)
	if !json.Valid(release) {
		return 0, fmt.Errorf("stdin is not a release's JSON")
	}
	var buf bytes.Buffer
	w, err := gzip.NewWriterLevel(&buf, gzip.BestCompression)
	if err != nil {
		return 0, err
	}
	if _, err := w.Write(release); err != nil {
		return 0, err
	}
	if err := w.Close(); err != nil {
		return 0, err
	}
	return base64.StdEncoding.EncodedLen(buf.Len()), nil
}

func main() {
	release, err := io.ReadAll(os.Stdin)
	if err == nil {
		var n int
		if n, err = storedSize(release); err == nil {
			fmt.Println(n)
			return
		}
	}
	fmt.Fprintln(os.Stderr, "chart-release-size:", err)
	os.Exit(1)
}
