package main

import (
	"bytes"
	"compress/gzip"
	"encoding/base64"
	"encoding/json"
	"io"
	"testing"
)

// The size is the length of exactly what Helm's encodeRelease writes, and
// the stored data decodes back to the release.
func TestStoredSizeIsHelmsEncoding(t *testing.T) {
	release, err := json.Marshal(map[string]any{"name": "kube-agents", "manifest": "kind: A\n<&>", "version": 1})
	if err != nil {
		t.Fatal(err)
	}
	// What encodeRelease does.
	var buf bytes.Buffer
	w, _ := gzip.NewWriterLevel(&buf, gzip.BestCompression)
	w.Write(release)
	w.Close()
	want := base64.StdEncoding.EncodeToString(buf.Bytes())

	// -o json adds a newline after the object.
	got, err := storedSize(append(append([]byte(nil), release...), '\n'))
	if err != nil {
		t.Fatal(err)
	}
	if got != len(want) {
		t.Fatalf("stored size %d, want %d", got, len(want))
	}
	raw, _ := base64.StdEncoding.DecodeString(want)
	r, _ := gzip.NewReader(bytes.NewReader(raw))
	back, _ := io.ReadAll(r)
	if !bytes.Equal(back, release) {
		t.Fatal("the encoding doesn't decode back to the release")
	}
}

func TestStoredSizeRefusesWhatIsNotJSON(t *testing.T) {
	if _, err := storedSize([]byte("Error: INSTALLATION FAILED")); err == nil {
		t.Fatal("a helm error message was measured as a release")
	}
}
