package controller

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func mustBusVersion(t *testing.T, s string) a2aBusServerVersion {
	t.Helper()
	v, ok := parseA2ABusServerVersion(s)
	if !ok {
		t.Fatalf("bad version %q", s)
	}
	return v
}

func TestTheHopEnvParses(t *testing.T) {
	hops, err := parseA2ABusHops("2.11.17=a@sha256:x, 2.12.15=b@sha256:y")
	if err != nil {
		t.Fatal(err)
	}
	want := []a2aBusHop{
		{Version: mustBusVersion(t, "2.11.17"), Image: "a@sha256:x"},
		{Version: mustBusVersion(t, "2.12.15"), Image: "b@sha256:y"},
	}
	if !reflect.DeepEqual(hops, want) {
		t.Fatalf("hops = %+v, want %+v", hops, want)
	}
}

func TestABadHopEnvIsRefused(t *testing.T) {
	for _, s := range []string{
		"2.12.15",              // no image
		"2.12=b",               // not a release
		"2.12.15=",             // empty image
		"2.12.15=b,2.11.17=a",  // out of order
		"2.12.15=b,2.12.15=c",  // a version twice
		"v2.12.15-rc.1=b",      // not the plain form
		"2.12.15=b c",          // a space inside an image
		"2.12.15=b,,2.14.11=c", // an empty entry
	} {
		if hops, err := parseA2ABusHops(s); err == nil {
			t.Errorf("%q parsed as %+v, want an error", s, hops)
		}
	}
}

func TestABadHopEnvFallsBackToTheDefaults(t *testing.T) {
	for _, s := range []string{"junk", "", "2.12.15=b,2.11.17=a"} {
		t.Setenv(a2aNATSHopImagesEnvVar, s)
		if got := a2aBusHops(); !reflect.DeepEqual(got, defaultA2ANATSHopImages) {
			t.Errorf("%s=%q: hops = %+v, want the compiled defaults", a2aNATSHopImagesEnvVar, s, got)
		}
	}
	t.Setenv(a2aNATSHopImagesEnvVar, "2.11.17=mirror.example/x/nats-hop-2-11-17:2.11.17-alpine,2.12.15=mirror.example/x/nats-hop-2-12-15:2.12.15-alpine,2.14.11=mirror.example/x/nats-hop-2-14-11:2.14.11-alpine")
	if got := a2aBusHops(); len(got) != 3 || got[1].Image != "mirror.example/x/nats-hop-2-12-15:2.12.15-alpine" {
		t.Errorf("a valid env value is not used: %+v", got)
	}
}

func TestTheWalkVisitsEveryHopBelowTheTarget(t *testing.T) {
	target, _ := a2aBusImageVersion(defaultA2ANATSImage)
	hopImage := func(v string) string {
		for _, h := range defaultA2ANATSHopImages {
			if h.Version.String() == v {
				return h.Image
			}
		}
		t.Fatalf("no default hop %s", v)
		return ""
	}
	for _, c := range []struct {
		rec, want string
	}{
		{"2.10.29", hopImage("2.11.17")},
		{"2.11.17", hopImage("2.12.15")},
		{"2.11.20", hopImage("2.12.15")},
		{"2.12.15", defaultA2ANATSImage},
		{"2.14.9", defaultA2ANATSImage},
		// The pin before this one: one step, straight to the pin.
		{"2.14.10", defaultA2ANATSImage},
	} {
		got, ok := nextA2ABusStep(mustBusVersion(t, c.rec), target, defaultA2ANATSImage, defaultA2ANATSHopImages)
		if !ok || got.Image != c.want {
			t.Errorf("after %s: next = %+v (%v), want %s", c.rec, got, ok, c.want)
		}
	}
	for _, rec := range []string{"2.14.11", "2.15.0"} {
		if got, ok := nextA2ABusStep(mustBusVersion(t, rec), target, defaultA2ANATSImage, defaultA2ANATSHopImages); ok {
			t.Errorf("after %s: next = %+v, want none", rec, got)
		}
	}
}

func TestTheLastStepTakesTheTargetsVersion(t *testing.T) {
	target, _ := a2aBusImageVersion(defaultA2ANATSImage)
	got, ok := nextA2ABusStep(mustBusVersion(t, "2.12.15"), target, defaultA2ANATSImage, defaultA2ANATSHopImages)
	if !ok || got.Version != target {
		t.Errorf("last step = %+v, want version %s", got, target)
	}
}

// The compiled hops are the inventory's: an operator rendered outside the
// chart walks through the same images a mirror holds.
func TestTheCompiledHopsMatchTheInventory(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "images.json"))
	if err != nil {
		t.Fatal(err)
	}
	var inv struct {
		Images []struct {
			Name       string `json:"name"`
			Repository string `json:"repository"`
			Tag        string `json:"tag"`
		} `json:"images"`
	}
	if err := json.Unmarshal(raw, &inv); err != nil {
		t.Fatal(err)
	}
	listed := map[string]string{}
	for _, img := range inv.Images {
		if strings.HasPrefix(img.Name, "nats-hop-") {
			listed[img.Name] = a2aBusImageRepository(img.Repository) + ":" + img.Tag
		}
	}
	compiled := map[string]string{}
	for _, h := range defaultA2ANATSHopImages {
		name := "nats-hop-" + strings.ReplaceAll(h.Version.String(), ".", "-")
		ref, digest, _ := strings.Cut(h.Image, "@")
		colon := strings.LastIndex(ref, ":")
		compiled[name] = a2aBusImageRepository(h.Image) + ":" + ref[colon+1:] + "@" + digest
		if v, ok := a2aBusImageVersion(h.Image); !ok || v != h.Version {
			t.Errorf("hop %s: image %s says version %v", h.Version, h.Image, v)
		}
	}
	if !reflect.DeepEqual(listed, compiled) {
		t.Errorf("images.json hop rows %v, compiled hops %v", listed, compiled)
	}
}

func TestThePinIsAtLeast2148(t *testing.T) {
	v, ok := a2aBusImageVersion(defaultA2ANATSImage)
	if !ok || v.Less(a2aBusServerVersion{Major: 2, Minor: 14, Patch: 8}) {
		t.Fatalf("the A2A bus pin must be NATS server 2.14.8 or later: earlier servers can hang an ephemeral consumer create with one server down (#7104, fixed upstream in nats-server#8643); pin is %s", defaultA2ANATSImage)
	}
}

func TestAnOverriddenImageIsPinned(t *testing.T) {
	for _, c := range []struct {
		image             string
		pinned, versioned bool
	}{
		{defaultA2ANATSImage, false, true},
		{"mirror.example/x/nats:2.14.11-alpine", false, true},
		{"mirror.example/x/nats:2.14.10-alpine", true, true},
		{"nats:2.12.15-alpine", true, true},
		{"nats:latest", true, false},
	} {
		pinned, _, versioned := a2aBusPinned(c.image)
		if pinned != c.pinned || versioned != c.versioned {
			t.Errorf("%s: pinned %v versioned %v, want %v %v", c.image, pinned, versioned, c.pinned, c.versioned)
		}
	}
}
