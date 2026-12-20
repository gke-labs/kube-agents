package capability

import (
	"go/ast"
	"go/parser"
	"go/token"
	"io/fs"
	"path/filepath"
	"strings"
	"testing"
)

// The signed-since gate rests on one claim: in production only the gateway
// writes capability entries, and it signs them whenever it has the seed
// (its cap_entries_signed series says which). A second minter elsewhere
// could write unsigned entries above a gate, and every task they carry would
// be refused. So the module's non-test source builds a Minter in exactly one
// place, the gateway's capMinter, which attaches the signer. A new minter
// fails here and has to be added with its own signing (#9150 step 2).
func TestOnlyTheGatewayBuildsAMinter(t *testing.T) {
	root := ".." // the a2a module
	fset := token.NewFileSet()
	var sites []string
	err := filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			if name := d.Name(); name == "testdata" || name == "vendor" || (strings.HasPrefix(name, ".") && name != "..") {
				return filepath.SkipDir
			}
			return nil
		}
		if !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
			return nil
		}
		f, err := parser.ParseFile(fset, path, nil, parser.SkipObjectResolution)
		if err != nil {
			return err
		}
		for _, decl := range f.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if !ok || fn.Body == nil {
				continue
			}
			ast.Inspect(fn.Body, func(n ast.Node) bool {
				switch x := n.(type) {
				case *ast.CallExpr:
					if sel, ok := x.Fun.(*ast.SelectorExpr); ok && sel.Sel.Name == "NewMinter" {
						sites = append(sites, filepath.ToSlash(path)+":"+fn.Name.Name)
					}
				case *ast.CompositeLit:
					if id, ok := x.Type.(*ast.Ident); ok && id.Name == "Minter" && fn.Name.Name != "NewMinter" {
						sites = append(sites, filepath.ToSlash(path)+":"+fn.Name.Name+" (literal)")
					}
				}
				return true
			})
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	want := "../gateway/authority.go:capMinter"
	if len(sites) != 1 || sites[0] != want {
		t.Fatalf("Minter built at %v, want only %s", sites, want)
	}
}
