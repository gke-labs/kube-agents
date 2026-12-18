package taskgate

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"reflect"
	"slices"
	"sync/atomic"
	"time"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
)

// The tier permission rule (#9367, phase one of the per-tier permission sets on #9329).
// A Tier may carry read rules (spec.permissions.kubernetes.rules). The operator renders
// them into tier-permissions.json in the <agent>-a2a-tier-permissions ConfigMap, and this
// rule holds a worker's request to its tier's rules there. The proxy's own policy still
// runs after the gate, so what a worker gets is the intersection of the two: a tier can
// narrow what its tasks read, never widen it. A tier the file doesn't list is unchanged.
const (
	// TierPermissionsFileEnv names the tier permissions file. Unset or blank turns the rule
	// off: no tier is narrowed.
	TierPermissionsFileEnv = "KUBE_PROXY_TIER_PERMISSIONS_FILE"

	// ReasonTierPermissions is the audit reason of a worker request its tier's rules don't
	// cover. It is the broker's rule id (RULE_TIER_PERMISSIONS), which refuses a narrowed
	// tier's kubectl when the request can't come here.
	ReasonTierPermissions k8sapiproxy.RejectionReason = "caller.tier-permissions"

	messageTierPermissionsFormat = "kube-proxy: tier %q doesn't allow this request: its permissions in the Tier resource don't cover it."
	messageTierDenyAllFormat     = "kube-proxy: tier %q refuses every request: its permissions couldn't be rendered (see the PlatformAgent's TierPermissionsRendered condition)."
	messageTierFileUnreadable    = "kube-proxy: the tier permissions file couldn't be read, so no profile task's request can be checked against its tier."

	tierPermissionsLoadedMessage   = "loaded the tier permissions file"
	tierPermissionsFailedMessage   = "the tier permissions file couldn't be loaded; the last good one stays in effect"
	tierPermissionsRemovedMessage  = "the tier permissions file is gone; tiers that had permissions fall back to the proxy's read-only policy"
	logKeyTiers                    = "tiers"
	defaultTierPermissionsInterval = time.Second
)

// tierPermissionsFile is the operator's tier-permissions.json (#9366). The hash is
// opaque: it's compared with a target cluster's ClusterRole annotation once the
// per-cluster tier identity exists, and not read in phase one.
type tierPermissionsFile struct {
	Tiers []tierPermissionsEntry `json:"tiers"`
}

type tierPermissionsEntry struct {
	Name       string                `json:"name"`
	Hash       string                `json:"hash"`
	Error      string                `json:"error,omitempty"`
	Kubernetes tierKubernetesRuleSet `json:"kubernetes"`
}

type tierKubernetesRuleSet struct {
	Rules []tierRule `json:"rules"`
}

type tierRule struct {
	APIGroups     []string `json:"apiGroups"`
	Resources     []string `json:"resources"`
	ResourceNames []string `json:"resourceNames,omitempty"`
	Verbs         []string `json:"verbs"`
}

// tierFileKeys are the keys each object of the file may hold, spelled exactly. Go's
// decoder matches a key without case and lets a repeated key win, where the broker's
// Python reader matches exactly; checkTierFileKeys refuses both, so the two read one table.
var tierFileKeys = map[string][]string{
	"file":       {"tiers"},
	"tier":       {"name", "hash", "error", "kubernetes"},
	"kubernetes": {"rules"},
	"rule":       {"apiGroups", "resources", "resourceNames", "verbs"},
}

// tierFileChild is the kind of object under a key of an object of kind parent ("" for
// none), and whether the key holds a list of them.
func tierFileChild(parent, key string) (string, bool) {
	switch {
	case parent == "file" && key == "tiers":
		return "tier", true
	case parent == "tier" && key == "kubernetes":
		return "kubernetes", false
	case parent == "kubernetes" && key == "rules":
		return "rule", true
	}
	return "", false
}

// checkTierFileKeys walks raw's tokens and refuses a key outside tierFileKeys, one
// repeated in its object, and a null anywhere: Go's decoder takes null as an empty
// object, list or string, where the broker's Python reader refuses it.
func checkTierFileKeys(raw []byte) error {
	dec := json.NewDecoder(bytes.NewReader(raw))
	var walk func(kind string) error
	walk = func(kind string) error {
		tok, err := dec.Token()
		if err != nil {
			return err
		}
		if tok == nil {
			return errors.New("null where the tier permissions file has a value")
		}
		switch tok {
		case json.Delim('{'):
			seen := map[string]bool{}
			for dec.More() {
				keyTok, err := dec.Token()
				if err != nil {
					return err
				}
				key, _ := keyTok.(string)
				if kind != "" && !slices.Contains(tierFileKeys[kind], key) {
					return fmt.Errorf("key %q isn't one the tier permissions file has here", key)
				}
				if seen[key] {
					return fmt.Errorf("key %q is repeated", key)
				}
				seen[key] = true
				child, list := tierFileChild(kind, key)
				if list {
					if err := walkList(dec, func() error { return walk(child) }); err != nil {
						return err
					}
					continue
				}
				if err := walk(child); err != nil {
					return err
				}
			}
			_, err := dec.Token() // }
			return err
		case json.Delim('['):
			return walkListBody(dec, func() error { return walk("") })
		}
		return nil
	}
	return walk("file")
}

// walkList reads a list, each element read by elem, and refuses any other value.
func walkList(dec *json.Decoder, elem func() error) error {
	tok, err := dec.Token()
	if err != nil {
		return err
	}
	if tok != json.Delim('[') {
		return errors.New("a list in the tier permissions file isn't a list")
	}
	return walkListBody(dec, elem)
}

func walkListBody(dec *json.Decoder, elem func() error) error {
	for dec.More() {
		if err := elem(); err != nil {
			return err
		}
	}
	_, err := dec.Token() // ]
	return err
}

// parseTierPermissions reads the file strictly: an unknown field may be a limit this
// proxy doesn't know, and ignoring it could let a request through that the tier meant
// to refuse. A tier listed twice is refused for the same reason. Invalid UTF-8, which
// Go's decoder would read as U+FFFD, and anything after the object but whitespace are
// refused too, as the broker's reader refuses them.
func parseTierPermissions(raw []byte) (map[string]tierPermissionsEntry, error) {
	if !utf8.Valid(raw) {
		return nil, errors.New("the tier permissions file isn't valid UTF-8")
	}
	if err := checkTierFileKeys(raw); err != nil {
		return nil, err
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	var f tierPermissionsFile
	if err := dec.Decode(&f); err != nil {
		return nil, err
	}
	if _, err := dec.Token(); err != io.EOF {
		return nil, errors.New("trailing data after the tier permissions")
	}
	if f.Tiers == nil {
		return nil, errors.New(`no "tiers" list`)
	}
	out := make(map[string]tierPermissionsEntry, len(f.Tiers))
	for _, e := range f.Tiers {
		if e.Name == "" {
			return nil, errors.New("a tier with no name")
		}
		if _, dup := out[e.Name]; dup {
			return nil, fmt.Errorf("tier %q is listed twice", e.Name)
		}
		out[e.Name] = e
	}
	return out, nil
}

// tierSnapshot is the table the gate decides with. unreadable is a file that exists but
// has never loaded: the gate can't tell which tiers are narrowed, so it refuses every
// worker request until one loads.
type tierSnapshot struct {
	entries    map[string]tierPermissionsEntry
	unreadable bool
}

// TierPermissions is the tier table the gate reads on every request. The zero value
// narrows nothing.
type TierPermissions struct {
	cur atomic.Pointer[tierSnapshot]
}

func (t *TierPermissions) snapshot() *tierSnapshot {
	if t == nil {
		return nil
	}
	return t.cur.Load()
}

// FileTierPermissions keeps a TierPermissions in step with TierPermissionsFileEnv's file.
//
//   - Missing: no tier is narrowed, since the operator renders the ConfigMap only while
//     some tier sets permissions. If the file was there and goes, that's logged once.
//   - Unreadable or bad: the last good table stays. With none loaded yet, every worker
//     request is refused, since the gate can't tell which tiers are narrowed.
//
// Never a reason to exit: a kube-proxy that stops takes every agent's kubectl with it.
type FileTierPermissions struct {
	path     string
	interval time.Duration
	live     *TierPermissions
	logger   *slog.Logger

	lastStat    fileStat
	lastBytes   []byte
	present     bool
	lastFailure string

	// onChange, when set, is called after a reload with the tiers whose entry changed,
	// or all when every tier's answer may have (the file turned unreadable or readable).
	onChange func(tiers map[string]struct{}, all bool)
}

// OnChange sets the func a reload calls with the tiers whose entry it changed: the
// binary closes those tiers' workers' open streams with it, so a watch or a log follow
// opened under the old rules doesn't outlive them. Set it before Run.
func (f *FileTierPermissions) OnChange(fn func(tiers map[string]struct{}, all bool)) { f.onChange = fn }

// publish makes next the table the gate decides with, and reports what it changed.
func (f *FileTierPermissions) publish(next *tierSnapshot) {
	prev := f.live.cur.Swap(next)
	if f.onChange == nil || prev == nil {
		return
	}
	if prev.unreadable != next.unreadable {
		f.onChange(nil, true)
		return
	}
	changed := map[string]struct{}{}
	for name, was := range prev.entries {
		if now, ok := next.entries[name]; !ok || !reflect.DeepEqual(now, was) {
			changed[name] = struct{}{}
		}
	}
	for name := range next.entries {
		if _, ok := prev.entries[name]; !ok {
			changed[name] = struct{}{}
		}
	}
	if len(changed) > 0 {
		f.onChange(changed, false)
	}
}

// NewFileTierPermissions loads path once and returns the reloader.
func NewFileTierPermissions(path string, interval time.Duration, logger *slog.Logger) *FileTierPermissions {
	if interval <= 0 {
		interval = defaultTierPermissionsInterval
	}
	if logger == nil {
		logger = slog.Default()
	}
	f := &FileTierPermissions{path: path, interval: interval, live: &TierPermissions{}, logger: logger}
	f.live.cur.Store(&tierSnapshot{})
	f.check()
	return f
}

// Live is the table the gate decides with.
func (f *FileTierPermissions) Live() *TierPermissions { return f.live }

// Run checks the file every interval until ctx ends.
func (f *FileTierPermissions) Run(ctx context.Context) {
	t := time.NewTicker(f.interval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			f.check()
		}
	}
}

// check reloads the file if it changed. Run is its one caller after the constructor.
func (f *FileTierPermissions) check() {
	st, err := statFile(f.path)
	if errors.Is(err, fs.ErrNotExist) {
		if f.present {
			f.logger.Warn(tierPermissionsRemovedMessage, logKeyPath, f.path)
		}
		f.publish(&tierSnapshot{})
		f.lastStat, f.lastBytes, f.present, f.lastFailure = fileStat{}, nil, false, ""
		return
	}
	if err != nil {
		f.lastStat = fileStat{}
		f.fail(nil, err)
		return
	}
	if f.present && st == f.lastStat {
		return
	}
	raw, err := os.ReadFile(f.path)
	if errors.Is(err, fs.ErrNotExist) {
		// Gone between the stat and the read: the next check takes it as missing.
		f.lastStat = fileStat{}
		return
	}
	if err != nil {
		f.lastStat = fileStat{}
		f.fail(nil, err)
		return
	}
	f.lastStat = st
	if f.present && f.lastBytes != nil && bytes.Equal(raw, f.lastBytes) {
		f.lastFailure = ""
		return
	}
	entries, err := parseTierPermissions(raw)
	if err != nil {
		f.fail(raw, err)
		return
	}
	f.publish(&tierSnapshot{entries: entries})
	f.lastBytes, f.present, f.lastFailure = raw, true, ""
	f.logger.Info(tierPermissionsLoadedMessage, logKeyPath, f.path, logKeyTiers, len(entries))
}

// fail logs a failure once, and with no table loaded yet marks the file unreadable. A
// failure is keyed on the bytes read and the error, as FileIdentities keys one.
func (f *FileTierPermissions) fail(raw []byte, err error) {
	if f.lastBytes == nil {
		f.publish(&tierSnapshot{unreadable: true})
	}
	f.present = true
	key := fmt.Sprint(err)
	if raw != nil {
		sum := sha256.Sum256(raw)
		key = hex.EncodeToString(sum[:]) + " " + key
	}
	if key == f.lastFailure {
		return
	}
	f.lastFailure = key
	f.logger.Warn(tierPermissionsFailedMessage, logKeyPath, f.path, "error", fmt.Sprint(err))
}

// refuseTierRequest builds the tier rule's refusal. detail goes to the audit record.
func refuseTierRequest(message, detail string) error {
	return &refusal{
		authz:  &k8sapiproxy.AuthorizeError{Reason: ReasonTierPermissions, Message: message},
		detail: bound(detail),
	}
}

// checkTierPermissions holds a worker's request to its tier's rules. A tier the table
// doesn't list passes. One rendered deny-all (error set) refuses every request. Otherwise
// a resource request passes only if one rule covers its verb, API group, resource (with
// the subresource as resource/subresource, as RBAC writes it) and, when the rule names
// any, its object name. Groups, resources and names compare exactly, as RBAC compares
// them. The method must be a read method as well, since the classifier gives the verb
// watch to any method on a path with the watch prefix.
//
// A request that isn't for a resource (discovery, /version, /openapi) isn't one a tier's
// rules speak to, so it passes here and the proxy's policy decides it.
func checkTierPermissions(attrs k8sapiproxy.AuthorizeAttributes, tiers *TierPermissions, tier string) error {
	snap := tiers.snapshot()
	if snap == nil {
		return nil
	}
	if snap.unreadable {
		return refuseTierRequest(messageTierFileUnreadable, "the tier permissions file exists but has never loaded")
	}
	entry, ok := snap.entries[tier]
	if !ok {
		return nil
	}
	if entry.Error != "" {
		return refuseTierRequest(fmt.Sprintf(messageTierDenyAllFormat, tier), "tier rendered deny-all: "+entry.Error)
	}
	message := fmt.Sprintf(messageTierPermissionsFormat, tier)
	info := attrs.RequestInfo
	if info == nil {
		return refuseTierRequest(message, "the request has no API classification")
	}
	if !info.IsResourceRequest {
		return nil
	}
	if attrs.Request == nil || !slices.Contains(readMethods, attrs.Request.Method) {
		return refuseTierRequest(message, "a tier's rules allow read methods only")
	}
	resource := info.Resource
	if info.Subresource != "" {
		resource += "/" + info.Subresource
	}
	for _, r := range entry.Kubernetes.Rules {
		if !slices.Contains(r.Verbs, info.Verb) || !slices.Contains(r.APIGroups, info.APIGroup) || !slices.Contains(r.Resources, resource) {
			continue
		}
		if len(r.ResourceNames) > 0 && (info.Name == "" || !slices.Contains(r.ResourceNames, info.Name)) {
			continue
		}
		return nil
	}
	return refuseTierRequest(message, fmt.Sprintf("no rule of tier %q covers %s on %q in group %q", tier, info.Verb, resource, info.APIGroup))
}
