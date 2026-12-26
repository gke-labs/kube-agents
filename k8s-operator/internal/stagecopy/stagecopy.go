// Package stagecopy is the static copier behind the staging init containers
// (#9327).
//
// On clusters without image volumes (GKE Autopilot, Kubernetes below 1.35) the
// operator stages an AgentPlugin, persona or tools image by running an init
// container from that image that copies its files into an emptyDir. That copy
// used to be a /bin/sh script, so every staged image had to ship a shell. The
// copier ships in the operator's image instead: a first init container, run
// from the operator's own image, installs it into a small emptyDir, and each
// staging container runs it from there. So an image with no shell at all
// (distroless/static) stages the same way.
//
// It has the two scripts' two behaviours, one per mode:
//
//   - Plugin is buildPluginStagingInitContainer's script: the image's /files
//     when it has one, otherwise each top-level entry of the image root that
//     is not a system directory.
//   - Payload is profilepod's script: the entries of one payload directory,
//     which must exist.
//
// Both fail when the copy leaves the destination empty, so a mis-built image
// stops the pod rather than starting it with an empty mount.
//
// It copies the way `cp -a` does as a non-root user: directories, regular
// files and symbolic links, with each entry's permission bits and
// modification time; ownership is kept where the kernel allows and otherwise
// left as the copying user's, as cp leaves it. Hard links between copied files stay
// hard links, as cp -a keeps them. It differs from the scripts on
// purpose in three ways. It never copies a directory onto the destination
// itself, only its entries, so the kubelet-owned mount root keeps its own mode
// and times (the plugin script's `cp -a /files/.` re-applied /files's, which
// GNU cp treats as an error when not root; profilepod's script already copied
// entry by entry for that reason). It drops a source's setuid and setgid
// bits, which cp also drops whenever it cannot keep the owner, the case in a
// non-root staging container; a directory keeps the setgid bit it inherits
// from a setgid parent (an fsGroup volume), as cp -a keeps it. And it refuses a device, FIFO or socket, which a static
// payload has no use for, where cp would have recreated it.
package stagecopy

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
	"time"
)

// pluginFilesDir is the directory an AgentPlugin image may keep its files in.
const pluginFilesDir = "files"

// systemDirs are the image root's entries the plugin mode leaves out when the
// image has no pluginFilesDir: the base image's own tree, never the plugin's.
// The plugin script's case list, entry for entry; "lib" stands for its lib*
// pattern, matched as a prefix (lib, lib32, lib64, libx32).
var systemDirs = []string{
	"bin", "boot", "dev", "etc", "home", "lib", "media", "mnt", "opt",
	"proc", "root", "run", "sbin", "srv", "sys", "tmp", "usr", "var",
}

// ErrEmpty is returned, wrapped, when a copy leaves the destination empty.
var ErrEmpty = errors.New("nothing was staged")

func isSystemDir(name string) bool {
	for _, d := range systemDirs {
		if name == d || (d == "lib" && strings.HasPrefix(name, "lib")) {
			return true
		}
	}
	return false
}

// Plugin stages an AgentPlugin image whose filesystem is rooted at root into
// dst, creating dst first. With root/files a directory, its entries are
// copied, hidden ones included. Otherwise each top-level entry of root is,
// except the system directories and, as the script's /* glob did, hidden
// entries.
func Plugin(root, dst string) error {
	if err := os.MkdirAll(dst, 0o755); err != nil { // #nosec G301 -- the staged plugin tree is read by the agent's own user, as the shell script's mkdir left it
		return err
	}
	files := filepath.Join(root, pluginFilesDir)
	if fi, err := os.Stat(files); err == nil && fi.IsDir() {
		if err := copyEntries(files, dst, func(string) bool { return true }); err != nil {
			return err
		}
		return requireNonEmpty(dst, fmt.Sprintf("the image's /%s is empty", pluginFilesDir))
	}
	keep := func(name string) bool { return !strings.HasPrefix(name, ".") && !isSystemDir(name) }
	if err := copyEntries(root, dst, keep); err != nil {
		return err
	}
	return requireNonEmpty(dst, fmt.Sprintf("the image has no /%s and no top-level entry outside the system directories", pluginFilesDir))
}

// Payload stages the entries of src, hidden ones included, into dst, which
// must exist (it is the emptyDir mount). It fails when src is not a
// directory or holds nothing.
func Payload(src, dst string) error {
	fi, err := os.Stat(src)
	if err != nil || !fi.IsDir() {
		return fmt.Errorf("image has no %s directory; a persona or tools image keeps its payload there", src)
	}
	if err := copyEntries(src, dst, func(string) bool { return true }); err != nil {
		return err
	}
	return requireNonEmpty(dst, fmt.Sprintf("%s is empty", src))
}

// Install copies the running executable to dst, read and execute only, for
// the staging containers to run from a shared emptyDir.
func Install(dst string) error {
	self, err := os.Executable()
	if err != nil {
		return err
	}
	in, err := os.Open(self) // #nosec G304 -- the running executable
	if err != nil {
		return err
	}
	defer func() { _ = in.Close() }()
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil { // #nosec G301 -- the read-only bin volume the staging container runs the copier from
		return err
	}
	// A restarted init container finds its earlier copy, read-only.
	_ = os.Remove(dst)
	out, err := os.OpenFile(dst, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o755) // #nosec G302,G304 -- an executable the staging containers run
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		_ = out.Close()
		return err
	}
	if err := out.Close(); err != nil {
		return err
	}
	return os.Chmod(dst, 0o555) // #nosec G302 -- read and execute for every uid the staging containers run as
}

func requireNonEmpty(dst, why string) error {
	entries, err := os.ReadDir(dst)
	if err != nil {
		return err
	}
	if len(entries) == 0 {
		return fmt.Errorf("%w: %s", ErrEmpty, why)
	}
	return nil
}

// copyEntries copies each entry of src that keep accepts into dst, in name
// order.
func copyEntries(src, dst string, keep func(string) bool) error {
	return (&copier{links: map[fileID]string{}}).entries(src, dst, keep)
}

// fileID names a file by device and inode, to find its other hard links.
type fileID struct{ dev, ino uint64 }

// copier is one copy's state: the first copy of each multiply-linked regular
// file, so its other links are linked to it as cp -a links them, rather
// than each copied in full (a git tools image links dozens of git-* names to
// one binary, which copied out could overrun the staging emptyDir's limit).
type copier struct {
	links map[fileID]string
}

func (c *copier) entries(src, dst string, keep func(string) bool) error {
	entries, err := os.ReadDir(src)
	if err != nil {
		return err
	}
	sort.Slice(entries, func(i, j int) bool { return entries[i].Name() < entries[j].Name() })
	for _, e := range entries {
		if !keep(e.Name()) {
			continue
		}
		if err := c.entry(filepath.Join(src, e.Name()), filepath.Join(dst, e.Name())); err != nil {
			return err
		}
	}
	return nil
}

// copyEntry copies one entry, recursing into a directory. A directory's mode
// and time are applied after its entries, so a read-only directory is still
// filled and its time is not moved by the writes into it.
func (c *copier) entry(src, dst string) error {
	fi, err := os.Lstat(src)
	if err != nil {
		return err
	}
	mode := fi.Mode()
	switch {
	case mode&fs.ModeSymlink != 0:
		target, err := os.Readlink(src)
		if err != nil {
			return err
		}
		if err := removeIfPresent(dst); err != nil {
			return err
		}
		if err := os.Symlink(target, dst); err != nil {
			return err
		}
		keepOwner(dst, fi, true)
		return nil
	case mode.IsDir():
		if dfi, err := os.Lstat(dst); err == nil && !dfi.IsDir() {
			if err := os.Remove(dst); err != nil {
				return err
			}
		}
		if err := os.MkdirAll(dst, 0o700); err != nil {
			return err
		}
		// The setgid bit the kernel gave the new directory from its parent
		// (an fsGroup volume sets it), kept through both chmods as cp -a
		// keeps it: without it, files nested below get the copier's primary
		// group rather than the volume's.
		inherited, err := inheritedSetgid(dst)
		if err != nil {
			return err
		}
		// Writable for the copy, whatever the source's mode.
		if err := os.Chmod(dst, 0o700|inherited); err != nil { // #nosec G302 -- a directory, owner-only while it is filled; its source's mode is set after
			return err
		}
		if err := c.entries(src, dst, func(string) bool { return true }); err != nil {
			return err
		}
		keepOwner(dst, fi, false)
		if err := os.Chmod(dst, permBits(mode)|inherited); err != nil {
			return err
		}
		return os.Chtimes(dst, time.Now(), fi.ModTime())
	case mode.IsRegular():
		id, linked := hardLinkID(fi)
		if linked {
			if first, ok := c.links[id]; ok {
				if err := removeIfPresent(dst); err != nil {
					return err
				}
				return os.Link(first, dst)
			}
			c.links[id] = dst
		}
		if err := copyFile(src, dst); err != nil {
			return err
		}
		keepOwner(dst, fi, false)
		if err := os.Chmod(dst, permBits(mode)); err != nil {
			return err
		}
		return os.Chtimes(dst, time.Now(), fi.ModTime())
	default:
		return fmt.Errorf("%s: unsupported file type %s", src, mode.Type())
	}
}

// hardLinkID is fi's device and inode when it has more than one link.
func hardLinkID(fi fs.FileInfo) (fileID, bool) {
	st, ok := fi.Sys().(*syscall.Stat_t)
	if !ok || st.Nlink < 2 {
		return fileID{}, false
	}
	return fileID{dev: uint64(st.Dev), ino: st.Ino}, true //nolint:unconvert // Dev's type differs by platform
}

func copyFile(src, dst string) error {
	in, err := os.Open(src) // #nosec G304 -- a path inside the image being staged
	if err != nil {
		return err
	}
	defer func() { _ = in.Close() }()
	if err := removeIfPresent(dst); err != nil {
		return err
	}
	out, err := os.OpenFile(dst, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600) // #nosec G304 -- a path under the staging mount
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		_ = out.Close()
		return err
	}
	return out.Close()
}

// removeIfPresent clears a non-directory left at dst by an earlier, partial
// run of a restarted init container.
func removeIfPresent(dst string) error {
	fi, err := os.Lstat(dst)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	if fi.IsDir() {
		return os.RemoveAll(dst)
	}
	return os.Remove(dst)
}

// inheritedSetgid is fs.ModeSetgid when the directory dst has it, as a
// directory created under a setgid parent does, and 0 otherwise.
func inheritedSetgid(dst string) (fs.FileMode, error) {
	fi, err := os.Lstat(dst)
	if err != nil {
		return 0, err
	}
	return fi.Mode() & fs.ModeSetgid, nil
}

// permBits is the mode a copy is given: permission and sticky bits, without
// setuid and setgid.
func permBits(mode fs.FileMode) fs.FileMode {
	return mode & (fs.ModePerm | fs.ModeSticky)
}

// keepOwner gives dst src's owner where the kernel allows it, as cp -a does,
// and is silent where it doesn't (a non-root staging container), as cp is.
func keepOwner(dst string, fi fs.FileInfo, link bool) {
	st, ok := fi.Sys().(*syscall.Stat_t)
	if !ok {
		return
	}
	if link {
		_ = os.Lchown(dst, int(st.Uid), int(st.Gid))
		return
	}
	_ = os.Chown(dst, int(st.Uid), int(st.Gid))
}
