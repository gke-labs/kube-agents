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
			owner := "<package-level>"
			if fn, ok := decl.(*ast.FuncDecl); ok {
				owner = fn.Name.Name
			}
			site := filepath.ToSlash(path) + ":" + owner
			ast.Inspect(decl, func(n ast.Node) bool {
				switch x := n.(type) {
				case *ast.CallExpr:
					if isNamed(x.Fun, "NewMinter") {
						sites = append(sites, site)
					}
					if id, ok := x.Fun.(*ast.Ident); ok && id.Name == "new" && len(x.Args) == 1 && isNamed(x.Args[0], "Minter") {
						sites = append(sites, site+" (new)")
					}
				case *ast.CompositeLit:
					// The one literal is NewMinter's own.
					if isNamed(x.Type, "Minter") && site != "../capability/store.go:NewMinter" {
						sites = append(sites, site+" (literal)")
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

// isNamed reports whether e is the identifier name, bare or qualified.
func isNamed(e ast.Expr, name string) bool {
	switch x := e.(type) {
	case *ast.Ident:
		return x.Name == name
	case *ast.SelectorExpr:
		return x.Sel.Name == name
	}
	return false
}
