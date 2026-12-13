// Command stage-files copies the contents of a payload directory (for example
// /files inside a distroless persona or tools image) into a mounted emptyDir
// without requiring /bin/sh or cp.
package main

import (
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
)

const (
	expectedArgs   = 3
	exitFailure    = 1
	dirModeMask    = fs.ModePerm
	defaultDirMode = fs.FileMode(0o755)
)

func main() {
	if err := run(os.Args); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(exitFailure)
	}
}

func run(args []string) error {
	if len(args) != expectedArgs {
		return fmt.Errorf("usage: %s <src-dir> <dst-dir>", args[0])
	}
	srcDir, dstDir := args[1], args[2]
	info, err := os.Stat(srcDir)
	if err != nil || !info.IsDir() {
		return fmt.Errorf("image has no %s directory; a persona or tools image keeps its payload there", srcDir)
	}
	entries, err := os.ReadDir(srcDir)
	if err != nil {
		return fmt.Errorf("read %s: %w", srcDir, err)
	}
	if len(entries) == 0 {
		return fmt.Errorf("%s is empty", srcDir)
	}
	if err := os.MkdirAll(dstDir, defaultDirMode); err != nil {
		return fmt.Errorf("mkdir %s: %w", dstDir, err)
	}
	for _, entry := range entries {
		srcPath := filepath.Join(srcDir, entry.Name())
		dstPath := filepath.Join(dstDir, entry.Name())
		if err := copyEntry(srcPath, dstPath); err != nil {
			return err
		}
	}
	dstEntries, err := os.ReadDir(dstDir)
	if err != nil {
		return fmt.Errorf("verify %s: %w", dstDir, err)
	}
	if len(dstEntries) == 0 {
		return fmt.Errorf("%s is empty", srcDir)
	}
	return nil
}

func copyEntry(srcPath, dstPath string) error {
	info, err := os.Lstat(srcPath)
	if err != nil {
		return fmt.Errorf("stat %s: %w", srcPath, err)
	}
	if info.Mode()&os.ModeSymlink != 0 {
		target, err := os.Readlink(srcPath)
		if err != nil {
			return fmt.Errorf("readlink %s: %w", srcPath, err)
		}
		if err := os.Symlink(target, dstPath); err != nil {
			return fmt.Errorf("symlink %s -> %s: %w", dstPath, target, err)
		}
		return nil
	}
	if info.IsDir() {
		if err := os.MkdirAll(dstPath, defaultDirMode); err != nil {
			return fmt.Errorf("mkdir %s: %w", dstPath, err)
		}
		children, err := os.ReadDir(srcPath)
		if err != nil {
			return fmt.Errorf("readdir %s: %w", srcPath, err)
		}
		for _, child := range children {
			if err := copyEntry(filepath.Join(srcPath, child.Name()), filepath.Join(dstPath, child.Name())); err != nil {
				return err
			}
		}
		if err := os.Chmod(dstPath, info.Mode()&dirModeMask); err != nil {
			return fmt.Errorf("chmod %s: %w", dstPath, err)
		}
		return nil
	}
	return copyFile(srcPath, dstPath, info.Mode()&dirModeMask)
}

func copyFile(srcPath, dstPath string, mode fs.FileMode) error {
	in, err := os.Open(srcPath)
	if err != nil {
		return fmt.Errorf("open %s: %w", srcPath, err)
	}
	defer in.Close()

	out, err := os.OpenFile(dstPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, mode)
	if err != nil {
		return fmt.Errorf("create %s: %w", dstPath, err)
	}
	if _, err := io.Copy(out, in); err != nil {
		out.Close()
		return fmt.Errorf("copy %s -> %s: %w", srcPath, dstPath, err)
	}
	if err := out.Close(); err != nil {
		return fmt.Errorf("close %s: %w", dstPath, err)
	}
	return nil
}
