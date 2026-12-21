package lib

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"encoding/json"
	"os"
	"path/filepath"
	"syscall"
	"testing"
)

func TestRoomWorkspaceSubjects(t *testing.T) {
	t.Parallel()
	const pod = "chat-otter-a001"
	ask := RoomWorkspaceAskSubject(pod)
	if ask != "workspace.session.ask.chat-otter-a001" {
		t.Fatalf("RoomWorkspaceAskSubject = %q", ask)
	}
	gotPod, err := ParseRoomWorkspaceAskSubject(ask)
	if err != nil || gotPod != pod {
		t.Fatalf("ParseRoomWorkspaceAskSubject(%q) = (%q, %v), want (%q, nil)", ask, gotPod, err, pod)
	}
	for _, bad := range []string{
		"",
		"workspace.session.ask.",
		"workspace.session.ask.a.b",
		"workspace.session.ask.*",
		"workspace.session.ask.>",
		"credential.session.turn.chat-otter-a001",
	} {
		if _, err := ParseRoomWorkspaceAskSubject(bad); err == nil {
			t.Errorf("ParseRoomWorkspaceAskSubject(%q) succeeded, want error", bad)
		}
	}

	reply := RoomWorkspaceReplySubject(pod, "r1")
	if reply != "workspace.session.reply.chat-otter-a001.r1" {
		t.Fatalf("RoomWorkspaceReplySubject = %q", reply)
	}
	if !ValidRoomWorkspaceReplySubject(pod, reply) {
		t.Fatalf("ValidRoomWorkspaceReplySubject(%q, %q) = false, want true", pod, reply)
	}
	for _, tc := range []struct {
		pod, reply string
	}{
		{pod, "workspace.session.reply.chat-otter-b002.r1"},
		{pod, "workspace.session.reply.chat-otter-a001."},
		{pod, "workspace.session.reply.chat-otter-a001.r1.extra"},
		{pod, "workspace.session.reply.chat-otter-a001.*"},
		{pod, "workspace.session.reply.chat-otter-a001.>"},
		{"", "workspace.session.reply..r1"},
		{"a.b", "workspace.session.reply.a.b.r1"},
		{pod, "_INBOX.chat-otter-a001.r1"},
	} {
		if ValidRoomWorkspaceReplySubject(tc.pod, tc.reply) {
			t.Errorf("ValidRoomWorkspaceReplySubject(%q, %q) = true, want false", tc.pod, tc.reply)
		}
	}
}

func TestHasRoomWorkspacePart(t *testing.T) {
	t.Parallel()
	part := RoomWorkspacePart()
	found, err := HasRoomWorkspacePart([]Part{{Kind: "text", Text: "hi"}, part})
	if err != nil || !found {
		t.Fatalf("HasRoomWorkspacePart = (%v, %v), want (true, nil)", found, err)
	}
	found, err = HasRoomWorkspacePart([]Part{{Kind: "text", Text: "hi"}})
	if err != nil || found {
		t.Fatalf("HasRoomWorkspacePart(absent) = (%v, %v), want (false, nil)", found, err)
	}
	// Duplicate marker rejected.
	if _, err := HasRoomWorkspacePart([]Part{part, part}); err == nil {
		t.Error("duplicate roomWorkspace parts accepted")
	}
	// Extra wrapper key rejected.
	if _, err := HasRoomWorkspacePart([]Part{{Kind: "data", Data: json.RawMessage(`{"roomWorkspace":{},"extra":1}`)}}); err == nil {
		t.Error("extra wrapper key accepted")
	}
	// Unknown field inside marker rejected.
	if _, err := HasRoomWorkspacePart([]Part{{Kind: "data", Data: json.RawMessage(`{"roomWorkspace":{"room":"x"}}`)}}); err == nil {
		t.Error("unknown field inside roomWorkspace accepted")
	}
	// Null or non-object marker value rejected.
	for _, raw := range []string{`{"roomWorkspace":null}`, `{"roomWorkspace":[]}`, `{"roomWorkspace":true}`} {
		if _, err := HasRoomWorkspacePart([]Part{{Kind: "data", Data: json.RawMessage(raw)}}); err == nil {
			t.Errorf("non-object marker %s accepted", raw)
		}
	}
}

func TestPackUnpackSnapshotDeterministicRoundTrip(t *testing.T) {
	t.Parallel()
	src := t.TempDir()
	if err := os.MkdirAll(filepath.Join(src, "notes", "sub"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(src, "empty-dir"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(src, "README.md"), []byte("hello room\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(src, "notes", "sub", "plan.txt"), []byte("step 1\nstep 2\n"), 0o700); err != nil {
		t.Fatal(err)
	}

	packed1, err := PackRoomDir(src, RoomWorkspaceMaxCompressedBytes, RoomWorkspaceMaxUnpackedBytes, RoomWorkspaceMaxFiles)
	if err != nil {
		t.Fatalf("PackRoomDir(1): %v", err)
	}
	packed2, err := PackRoomDir(src, RoomWorkspaceMaxCompressedBytes, RoomWorkspaceMaxUnpackedBytes, RoomWorkspaceMaxFiles)
	if err != nil {
		t.Fatalf("PackRoomDir(2): %v", err)
	}
	if !bytes.Equal(packed1, packed2) {
		t.Fatal("PackRoomDir is not deterministic across identical trees")
	}

	if err := ValidateRoomArchive(packed1, RoomWorkspaceMaxCompressedBytes, RoomWorkspaceMaxUnpackedBytes, RoomWorkspaceMaxFiles); err != nil {
		t.Fatalf("ValidateRoomArchive: %v", err)
	}
	if err := ValidateRoomArchive(nil, RoomWorkspaceMaxCompressedBytes, RoomWorkspaceMaxUnpackedBytes, RoomWorkspaceMaxFiles); err != nil {
		t.Fatalf("ValidateRoomArchive(nil): %v", err)
	}

	dst := t.TempDir()
	if err := UnpackRoomDir(packed1, dst, RoomWorkspaceMaxUnpackedBytes, RoomWorkspaceMaxFiles); err != nil {
		t.Fatalf("UnpackRoomDir: %v", err)
	}

	// Permissions are normalized to 0600/0700 (owner-only; no execute or group/other bits on files).
	fi, err := os.Stat(filepath.Join(dst, "notes", "sub", "plan.txt"))
	if err != nil {
		t.Fatal(err)
	}
	if fi.Mode().Perm() != 0o600 {
		t.Errorf("unpacked file mode = %o, want 0600", fi.Mode().Perm())
	}
	di, err := os.Stat(filepath.Join(dst, "empty-dir"))
	if err != nil {
		t.Errorf("empty-dir not preserved: %v", err)
	} else if di.Mode().Perm() != 0o700 {
		t.Errorf("unpacked dir mode = %o, want 0700", di.Mode().Perm())
	}

	srcSnap, err := SnapshotRoomDir(src)
	if err != nil {
		t.Fatalf("SnapshotRoomDir(src): %v", err)
	}
	dstSnap, err := SnapshotRoomDir(dst)
	if err != nil {
		t.Fatalf("SnapshotRoomDir(dst): %v", err)
	}
	if srcSnap.Digest != dstSnap.Digest {
		t.Fatalf("digests differ: src=%x dst=%x", srcSnap.Digest, dstSnap.Digest)
	}
	if len(srcSnap.Files) != 2 || len(dstSnap.Files) != 2 {
		t.Fatalf("files count src=%d dst=%d, want 2", len(srcSnap.Files), len(dstSnap.Files))
	}
	if string(dstSnap.Files["README.md"]) != "hello room\n" || string(dstSnap.Files["notes/sub/plan.txt"]) != "step 1\nstep 2\n" {
		t.Fatalf("unexpected unpacked contents: %+v", dstSnap.Files)
	}
	if len(dstSnap.Dirs) != 3 {
		t.Fatalf("dirs = %v, want 3 (empty-dir, notes, notes/sub)", dstSnap.Dirs)
	}

	// Adding or removing an empty directory changes the snapshot digest.
	extraDir := filepath.Join(dst, "another-empty")
	if err := os.MkdirAll(extraDir, 0o755); err != nil {
		t.Fatal(err)
	}
	afterMkdir, err := SnapshotRoomDir(dst)
	if err != nil {
		t.Fatalf("SnapshotRoomDir(after mkdir): %v", err)
	}
	if afterMkdir.Digest == dstSnap.Digest {
		t.Fatal("creating an empty directory did not change snapshot digest")
	}
	if err := os.Remove(extraDir); err != nil {
		t.Fatal(err)
	}
	afterRmdir, err := SnapshotRoomDir(dst)
	if err != nil {
		t.Fatalf("SnapshotRoomDir(after rmdir): %v", err)
	}
	if afterRmdir.Digest != dstSnap.Digest {
		t.Fatal("removing the added empty directory did not restore original digest")
	}

	// Non-existent dir snapshots cleanly as empty.
	emptySnap, err := SnapshotRoomDir(filepath.Join(t.TempDir(), "missing"))
	if err != nil {
		t.Fatalf("SnapshotRoomDir(missing): %v", err)
	}
	if len(emptySnap.Files) != 0 || len(emptySnap.Dirs) != 0 || emptySnap.Digest == srcSnap.Digest {
		t.Fatalf("unexpected missing snapshot: files=%d dirs=%d digest=%x", len(emptySnap.Files), len(emptySnap.Dirs), emptySnap.Digest)
	}

	// Empty data unpacks as no-op.
	emptyDst := filepath.Join(t.TempDir(), "empty")
	if err := UnpackRoomDir(nil, emptyDst, RoomWorkspaceMaxUnpackedBytes, RoomWorkspaceMaxFiles); err != nil {
		t.Fatalf("UnpackRoomDir(nil): %v", err)
	}
}

func makeRawTarGz(t *testing.T, write func(tw *tar.Writer)) []byte {
	t.Helper()
	var buf bytes.Buffer
	gw := gzip.NewWriter(&buf)
	tw := tar.NewWriter(gw)
	write(tw)
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	if err := gw.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func TestUnpackRoomDirRejectsMaliciousArchives(t *testing.T) {
	t.Parallel()
	goodArchive := makeRawTarGz(t, func(tw *tar.Writer) {
		_ = tw.WriteHeader(&tar.Header{Name: "ok.txt", Typeflag: tar.TypeReg, Mode: 0o644, Size: 2})
		_, _ = tw.Write([]byte("hi"))
	})
	badCRC := append([]byte(nil), goodArchive...)
	badCRC[len(badCRC)-5] ^= 0xff // corrupt CRC32 trailer
	truncatedTrailer := goodArchive[:len(goodArchive)-3]
	trailingBytes := append(append([]byte(nil), goodArchive...), []byte("junk")...)

	cases := map[string][]byte{
		"symlink": makeRawTarGz(t, func(tw *tar.Writer) {
			_ = tw.WriteHeader(&tar.Header{Name: "escape", Typeflag: tar.TypeSymlink, Linkname: "/etc/passwd"})
		}),
		"hardlink": makeRawTarGz(t, func(tw *tar.Writer) {
			_ = tw.WriteHeader(&tar.Header{Name: "a.txt", Typeflag: tar.TypeReg, Mode: 0o644, Size: 1})
			_, _ = tw.Write([]byte("x"))
			_ = tw.WriteHeader(&tar.Header{Name: "b.txt", Typeflag: tar.TypeLink, Linkname: "a.txt"})
		}),
		"fifo": makeRawTarGz(t, func(tw *tar.Writer) {
			_ = tw.WriteHeader(&tar.Header{Name: "pipe", Typeflag: tar.TypeFifo, Mode: 0o644})
		}),
		"char device": makeRawTarGz(t, func(tw *tar.Writer) {
			_ = tw.WriteHeader(&tar.Header{Name: "dev", Typeflag: tar.TypeChar, Mode: 0o644})
		}),
		"absolute path": makeRawTarGz(t, func(tw *tar.Writer) {
			_ = tw.WriteHeader(&tar.Header{Name: "/etc/evil", Typeflag: tar.TypeReg, Mode: 0o644, Size: 1})
			_, _ = tw.Write([]byte("x"))
		}),
		"dotdot traversal": makeRawTarGz(t, func(tw *tar.Writer) {
			_ = tw.WriteHeader(&tar.Header{Name: "sub/../../escape", Typeflag: tar.TypeReg, Mode: 0o644, Size: 1})
			_, _ = tw.Write([]byte("x"))
		}),
		"leading dot slash": makeRawTarGz(t, func(tw *tar.Writer) {
			_ = tw.WriteHeader(&tar.Header{Name: "./a.txt", Typeflag: tar.TypeReg, Mode: 0o644, Size: 1})
			_, _ = tw.Write([]byte("x"))
		}),
		"backslash path": makeRawTarGz(t, func(tw *tar.Writer) {
			_ = tw.WriteHeader(&tar.Header{Name: `a\b.txt`, Typeflag: tar.TypeReg, Mode: 0o644, Size: 1})
			_, _ = tw.Write([]byte("x"))
		}),
		"duplicate path": makeRawTarGz(t, func(tw *tar.Writer) {
			_ = tw.WriteHeader(&tar.Header{Name: "a.txt", Typeflag: tar.TypeReg, Mode: 0o644, Size: 1})
			_, _ = tw.Write([]byte("1"))
			_ = tw.WriteHeader(&tar.Header{Name: "a.txt", Typeflag: tar.TypeReg, Mode: 0o644, Size: 1})
			_, _ = tw.Write([]byte("2"))
		}),
		"exceeds max unpacked bytes": makeRawTarGz(t, func(tw *tar.Writer) {
			body := bytes.Repeat([]byte("A"), 2048)
			_ = tw.WriteHeader(&tar.Header{Name: "big.txt", Typeflag: tar.TypeReg, Mode: 0o644, Size: int64(len(body))})
			_, _ = tw.Write(body)
		}),
		"exceeds max files": makeRawTarGz(t, func(tw *tar.Writer) {
			for _, name := range []string{"1.txt", "2.txt", "3.txt"} {
				_ = tw.WriteHeader(&tar.Header{Name: name, Typeflag: tar.TypeReg, Mode: 0o644, Size: 1})
				_, _ = tw.Write([]byte("x"))
			}
		}),
		"implicit intermediate directories exceed max files": makeRawTarGz(t, func(tw *tar.Writer) {
			_ = tw.WriteHeader(&tar.Header{Name: "a/b/c/leaf.txt", Typeflag: tar.TypeReg, Mode: 0o644, Size: 1})
			_, _ = tw.Write([]byte("x"))
		}),
		"file and directory collision": makeRawTarGz(t, func(tw *tar.Writer) {
			_ = tw.WriteHeader(&tar.Header{Name: "clash", Typeflag: tar.TypeReg, Mode: 0o644, Size: 1})
			_, _ = tw.Write([]byte("x"))
			_ = tw.WriteHeader(&tar.Header{Name: "clash/nested.txt", Typeflag: tar.TypeReg, Mode: 0o644, Size: 1})
			_, _ = tw.Write([]byte("y"))
		}),
		"corrupted gzip crc32 trailer": badCRC,
		"truncated gzip trailer":       truncatedTrailer,
		"trailing bytes after gzip":    trailingBytes,
	}
	for name, archive := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			if err := UnpackRoomDir(archive, t.TempDir(), 1024, 2); err == nil {
				t.Errorf("UnpackRoomDir(%s) succeeded, want error", name)
			}
			if err := ValidateRoomArchive(archive, RoomWorkspaceMaxCompressedBytes, 1024, 2); err == nil {
				t.Errorf("ValidateRoomArchive(%s) succeeded, want error", name)
			}
		})
	}
	t.Run("validate rejects over maxCompressed", func(t *testing.T) {
		t.Parallel()
		if err := ValidateRoomArchive(goodArchive, 4, 1024, 2); err == nil {
			t.Error("ValidateRoomArchive accepted archive over maxCompressed")
		}
	})
}

func TestPackAndSnapshotRejectSymlinksHardlinksFifosAndCaps(t *testing.T) {
	t.Parallel()
	t.Run("symlink", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.Symlink("/etc/hosts", filepath.Join(dir, "link")); err != nil {
			t.Fatal(err)
		}
		if _, err := PackRoomDir(dir, RoomWorkspaceMaxCompressedBytes, RoomWorkspaceMaxUnpackedBytes, RoomWorkspaceMaxFiles); err == nil {
			t.Error("PackRoomDir accepted symlink")
		}
		if _, err := SnapshotRoomDir(dir); err == nil {
			t.Error("SnapshotRoomDir accepted symlink")
		}
	})
	t.Run("hardlink", func(t *testing.T) {
		outside := t.TempDir()
		outsideFile := filepath.Join(outside, "external.txt")
		if err := os.WriteFile(outsideFile, []byte("outside"), 0o644); err != nil {
			t.Fatal(err)
		}
		dir := t.TempDir()
		if err := os.Link(outsideFile, filepath.Join(dir, "smuggled.txt")); err != nil {
			t.Fatal(err)
		}
		if _, err := PackRoomDir(dir, RoomWorkspaceMaxCompressedBytes, RoomWorkspaceMaxUnpackedBytes, RoomWorkspaceMaxFiles); err == nil {
			t.Error("PackRoomDir accepted hardlink")
		}
		if _, err := SnapshotRoomDir(dir); err == nil {
			t.Error("SnapshotRoomDir accepted hardlink")
		}
	})
	t.Run("fifo", func(t *testing.T) {
		dir := t.TempDir()
		if err := syscall.Mkfifo(filepath.Join(dir, "pipe"), 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := PackRoomDir(dir, RoomWorkspaceMaxCompressedBytes, RoomWorkspaceMaxUnpackedBytes, RoomWorkspaceMaxFiles); err == nil {
			t.Error("PackRoomDir accepted FIFO")
		}
		if _, err := SnapshotRoomDir(dir); err == nil {
			t.Error("SnapshotRoomDir accepted FIFO")
		}
		// Direct readRootFileBounded on a writer-less FIFO must return an error
		// immediately (O_NONBLOCK) rather than blocking on open.
		root, err := os.OpenRoot(dir)
		if err != nil {
			t.Fatal(err)
		}
		defer func() { _ = root.Close() }()
		if _, err := readRootFileBounded(root, "pipe", 1024); err == nil {
			t.Error("readRootFileBounded accepted FIFO")
		}
	})
	t.Run("backslash filename", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, `bad\file.txt`), []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := PackRoomDir(dir, RoomWorkspaceMaxCompressedBytes, RoomWorkspaceMaxUnpackedBytes, RoomWorkspaceMaxFiles); err == nil {
			t.Error("PackRoomDir accepted backslash filename")
		}
		if _, err := SnapshotRoomDir(dir); err == nil {
			t.Error("SnapshotRoomDir accepted backslash filename")
		}
	})
	t.Run("compressed cap", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "a.txt"), bytes.Repeat([]byte("hello "), 100), 0o644); err != nil {
			t.Fatal(err)
		}
		if _, err := PackRoomDir(dir, 10, RoomWorkspaceMaxUnpackedBytes, RoomWorkspaceMaxFiles); err == nil {
			t.Error("PackRoomDir accepted archive over maxCompressed")
		}
	})
	t.Run("unpacked cap", func(t *testing.T) {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "a.txt"), bytes.Repeat([]byte("a"), 200), 0o644); err != nil {
			t.Fatal(err)
		}
		if _, err := PackRoomDir(dir, RoomWorkspaceMaxCompressedBytes, 100, RoomWorkspaceMaxFiles); err == nil {
			t.Error("PackRoomDir accepted tree over maxUnpacked")
		}
	})
	t.Run("file cap", func(t *testing.T) {
		dir := t.TempDir()
		for _, name := range []string{"a.txt", "b.txt", "c.txt"} {
			if err := os.WriteFile(filepath.Join(dir, name), []byte("x"), 0o644); err != nil {
				t.Fatal(err)
			}
		}
		if _, err := PackRoomDir(dir, RoomWorkspaceMaxCompressedBytes, RoomWorkspaceMaxUnpackedBytes, 2); err == nil {
			t.Error("PackRoomDir accepted tree over maxFiles")
		}
	})
}
