package taskgate

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"os"
	"slices"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/prometheus/client_golang/prometheus"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/tokenreview"
)

const (
	// IdentitiesFileEnv names a file holding the profile identity map, in IdentitiesEnv's
	// format, meant to be mounted from a Secret that is rewritten when a profile is bound or
	// unbound. Set, it is the only source of the map: IdentitiesEnv is ignored even if
	// present, so a rollout never has two maps in play. The file is re-read when it changes,
	// so a binding reaches the proxy without a restart. With it set the gate is on, with or
	// without workers in the file, and ProfileAudienceEnv is required (ErrNoProfileAudience).
	IdentitiesFileEnv = "CREDENTIAL_PROXY_PROFILE_IDENTITIES_FILE" // #nosec G101 -- an environment variable name

	// IdentitiesSHA256Env, when set beside IdentitiesFileEnv, is the hex SHA-256 the file
	// must have to be loaded. The operator renders it, from the map it wrote, only on a
	// proxy in rollout fallback (one it can't confirm from its replicas' gauges). There a
	// file edited in place of the operator's fails the check and the gate keeps the map it
	// runs with, as for any bad file, until the operator writes its own back.
	IdentitiesSHA256Env = "CREDENTIAL_PROXY_PROFILE_IDENTITIES_SHA256" // #nosec G101 -- an environment variable name

	// DefaultIdentitiesCheckInterval is how often the file is checked for a change.
	DefaultIdentitiesCheckInterval = time.Second

	// gateInfoMetric is a gauge set to 1 for the identity map the gate runs with, labelled
	// with its generation: the hex SHA-256 of the file's bytes as last parsed and validated,
	// "" before any map has loaded, or UnconfiguredGeneration without the profile audience. A writer can compute the same hash from what it
	// wrote and wait until every replica reports it.
	gateInfoMetric     = "kubeagents_kube_proxy_profile_gate_info"
	gateGenerationKey  = "generation"
	gateReloadFailures = "kubeagents_kube_proxy_profile_gate_reload_failures_total"

	// UnconfiguredGeneration is the generation reported by a proxy given the identity file
	// without the profile audience. It is no file's hash, so nothing waiting for a replica
	// to report a map ever takes that replica as having loaded one.
	UnconfiguredGeneration = "unconfigured"

	reloadedMessage     = "the profile identity map was reloaded"
	reloadFailedMessage = "the profile identity map file could not be loaded; the gate keeps the map it runs with"
	logKeyPath          = "path"
	logKeyGeneration    = "generation"
	logKeyWorkers       = "workers"
	logKeyClosed        = "closedStreams"
	logKeyRevoked       = "revoked"
)

// ErrNoProfileAudience is LoadFileConfig's error when IdentitiesFileEnv is set and
// ProfileAudienceEnv is not.
var ErrNoProfileAudience = errors.New("the profile identity map file is set without the profile audience, so no worker can be admitted")

// UnconfiguredCollectors are the gate's metrics for a proxy given the identity file without
// the profile audience: the info gauge at UnconfiguredGeneration and a zero reload failure
// count. The proxy serves every other caller as without the gate. No worker can
// authenticate, since there is no profile audience to present.
func UnconfiguredCollectors() []prometheus.Collector {
	info := newGateInfo()
	info.WithLabelValues(UnconfiguredGeneration).Set(1)
	return []prometheus.Collector{info, newGateReloadFailures()}
}

func newGateInfo() *prometheus.GaugeVec {
	return prometheus.NewGaugeVec(prometheus.GaugeOpts{
		Name: gateInfoMetric,
		Help: "1 for the profile identity map the task credential gate runs with, labelled with its generation: the hex SHA-256 of the file as last loaded, empty before any has loaded, or \"unconfigured\" when the profile audience is unset.",
	}, []string{gateGenerationKey})
}

func newGateReloadFailures() prometheus.Counter {
	return prometheus.NewCounter(prometheus.CounterOpts{
		Name: gateReloadFailures,
		Help: "Changes to the profile identity map file that could not be loaded, so the gate kept the map it ran with.",
	})
}

// errEmptyIdentitiesFile is the load failure of a blank identity map file.
var errEmptyIdentitiesFile = errors.New("the identity map file is empty; a map with no workers is written {}")

// identitySnapshot is one loaded map: the workers, the usernames a reload took out or gave
// another profile or tier since the gate started (revoked), and the generation it was
// loaded from. Never changed once published.
type identitySnapshot struct {
	workers    map[string]Identity
	revoked    map[string]struct{}
	generation string
}

// LiveIdentities is an identity map that changes while the gate runs. The gate reads it on
// every request. A username a reload removed stays refused, not passed as a non-worker:
// its request may have been authenticated against the map before the reload, and only a
// worker is ever asked for a credential, so passing it would admit it ungated. It is
// admitted again only if a later map names it. The set is in memory only: it grows by one
// username per worker ever unbound and is empty again after a restart, when a former worker
// is a caller like any other, as with the map in the environment.
type LiveIdentities struct {
	cur atomic.Pointer[identitySnapshot]
}

// lookup is the identity for username, whether it is a worker now, and whether it is a
// former worker the gate must refuse.
func (l *LiveIdentities) lookup(username string) (Identity, bool, bool) {
	snap := l.cur.Load()
	if snap == nil {
		return Identity{}, false, false
	}
	if id, ok := snap.workers[username]; ok {
		return id, true, false
	}
	_, revoked := snap.revoked[username]
	return Identity{}, false, revoked
}

// workers is the current map's usernames, sorted.
func (l *LiveIdentities) workers() []string {
	snap := l.cur.Load()
	if snap == nil {
		return nil
	}
	return slices.Sorted(maps.Keys(snap.workers))
}

// Generation is the generation of the map the gate runs with, "" before any has loaded.
func (l *LiveIdentities) Generation() string {
	if snap := l.cur.Load(); snap != nil {
		return snap.generation
	}
	return ""
}

// publish makes workers, loaded from bytes with that generation, the map the gate runs
// with, and returns the usernames whose admission it takes away: removed, or given another
// profile or tier.
func (l *LiveIdentities) publish(workers map[string]Identity, generation string) map[string]struct{} {
	prev := l.cur.Load()
	revoked := map[string]struct{}{}
	changed := map[string]struct{}{}
	if prev != nil {
		for user := range prev.revoked {
			revoked[user] = struct{}{}
		}
		for user, was := range prev.workers {
			if now, ok := workers[user]; !ok || now != was {
				changed[user] = struct{}{}
			}
		}
	}
	for user := range changed {
		if _, still := workers[user]; !still {
			revoked[user] = struct{}{}
		}
	}
	for user := range workers {
		delete(revoked, user)
	}
	l.cur.Store(&identitySnapshot{workers: workers, revoked: revoked, generation: generation})
	return changed
}

// FileIdentities keeps a LiveIdentities in step with IdentitiesFileEnv's file, and the
// proxy with it: the profile audience's callers (a tokenreview.CallerList, for
// proxyserver.Options.ReloadableAudienceCallers), the open streams of a worker a reload
// revokes (k8sapiproxy.Streams.Close) and the generation gauge.
//
// A file that can't be read or parsed keeps the last good map, as certreload keeps the last
// good certificate: the failure is logged and counted, and the generation reported stays
// the old one, so the operator never takes a bad file as loaded. One that is missing or bad
// at startup leaves the gate on with no workers. Never a reason to exit: a kube-proxy that
// stops takes every agent's kubectl with it.
type FileIdentities struct {
	path     string
	pin      string
	interval time.Duration
	live     *LiveIdentities
	callers  *tokenreview.CallerList
	streams  *k8sapiproxy.Streams
	logger   *slog.Logger

	info     *prometheus.GaugeVec
	failures prometheus.Counter

	lastStat  fileStat
	lastBytes []byte
	loaded    bool
	// lastFailure keys the last failure (fail), so a failure that persists (a missing file
	// checked every interval) is logged and counted once, not every interval.
	lastFailure string
}

// fileStat is what a change is noticed by: size, modification time, device and inode.
// os.Stat follows the symlink a volume swaps on update, so the swap is seen. The file must be
// mounted as a whole volume or directory, not with subPath: a subPath mount is never
// updated, so the proxy would keep the map it started with.
type fileStat struct {
	size  int64
	mtime time.Time
	dev   uint64
	ino   uint64
}

func statFile(path string) (fileStat, error) {
	fi, err := os.Stat(path)
	if err != nil {
		return fileStat{}, err
	}
	st := fileStat{size: fi.Size(), mtime: fi.ModTime()}
	if sys, ok := fi.Sys().(*syscall.Stat_t); ok {
		st.dev, st.ino = uint64(sys.Dev), sys.Ino //nolint:unconvert // Dev is int32 on some platforms
	}
	return st, nil
}

// NewFileIdentities loads path once and returns the reloader. It never fails on the file:
// a missing or bad one is logged and counted, and the gate starts with no workers.
func NewFileIdentities(path string, interval time.Duration, logger *slog.Logger) *FileIdentities {
	return NewPinnedFileIdentities(path, "", interval, logger)
}

// NewPinnedFileIdentities is NewFileIdentities for a file that must have the hex SHA-256
// pin to be loaded (IdentitiesSHA256Env); a blank pin checks nothing. A file with another
// hash is a bad file.
func NewPinnedFileIdentities(path, pin string, interval time.Duration, logger *slog.Logger) *FileIdentities {
	if interval <= 0 {
		interval = DefaultIdentitiesCheckInterval
	}
	if logger == nil {
		logger = slog.Default()
	}
	f := &FileIdentities{
		path:     path,
		pin:      strings.ToLower(strings.TrimSpace(pin)),
		interval: interval,
		live:     &LiveIdentities{},
		callers:  &tokenreview.CallerList{},
		streams:  k8sapiproxy.NewStreams(),
		logger:   logger,
		info:     newGateInfo(),
		failures: newGateReloadFailures(),
	}
	f.live.publish(map[string]Identity{}, "")
	f.info.WithLabelValues("").Set(1)
	f.check()
	return f
}

// Live is the map the gate decides with.
func (f *FileIdentities) Live() *LiveIdentities { return f.live }

// Callers is the profile audience's caller set.
func (f *FileIdentities) Callers() *tokenreview.CallerList { return f.callers }

// Streams is the set of streams a reload closes for revoked workers.
func (f *FileIdentities) Streams() *k8sapiproxy.Streams { return f.streams }

// Collectors are the gauge and the counter, for proxyserver.Options.Collectors.
func (f *FileIdentities) Collectors() []prometheus.Collector {
	return []prometheus.Collector{f.info, f.failures}
}

// Run checks the file every interval until ctx ends.
func (f *FileIdentities) Run(ctx context.Context) {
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

// check reloads the file if it changed. Not safe to call concurrently; Run is its one
// caller after NewFileIdentities.
func (f *FileIdentities) check() {
	st, err := statFile(f.path)
	if err != nil {
		// Forget the stat, so a recovery to the same file (a transient error clearing, or a
		// symlink restored to the same target) is read and re-arms the failure count.
		f.lastStat = fileStat{}
		f.fail(nil, err)
		return
	}
	if f.loaded && st == f.lastStat {
		return
	}
	raw, err := os.ReadFile(f.path)
	if err != nil {
		f.lastStat = fileStat{}
		f.fail(nil, err)
		return
	}
	f.lastStat = st
	if f.loaded && bytes.Equal(raw, f.lastBytes) {
		// Back to the map the gate runs with: a later failure is news again.
		f.lastFailure = ""
		return
	}
	if len(bytes.TrimSpace(raw)) == 0 {
		// ParseIdentityMap takes blank as no map; here it is more likely a truncated write or
		// an empty Secret key than an intent to revoke every worker. No workers is "{}".
		f.fail(raw, errEmptyIdentitiesFile)
		return
	}
	sum := sha256.Sum256(raw)
	generation := hex.EncodeToString(sum[:])
	workers, err := ParseIdentityMap(string(raw))
	if err != nil {
		// lastStat is kept, so an unchanged bad file is counted once, not every interval.
		f.fail(raw, err)
		return
	}
	// Pinned, a map other than the operator's loads only if it narrows the one the gate
	// runs with (every worker it names is already one, with the same profile and tier):
	// an unbind then takes effect on the reload rather than waiting for the roll that
	// brings the new pin, and an edited file can take workers away, which any edit could,
	// but never add one or change one's profile or tier.
	if f.pin != "" && generation != f.pin && !f.narrows(workers) {
		f.fail(raw, fmt.Errorf("the file's SHA-256 %s is not the %s the proxy was rendered with (%s), and it adds or changes a worker: it is not the map the operator wrote", generation, IdentitiesSHA256Env, f.pin))
		return
	}
	if workers == nil {
		workers = map[string]Identity{}
	}
	previous := f.live.Generation()
	changed := f.live.publish(workers, generation)
	f.callers.Store(slices.Sorted(maps.Keys(workers)))
	closed := 0
	if len(changed) > 0 {
		// changed is never written again, so the match may run after Close returns.
		closed = f.streams.Close(func(c *k8sapiproxy.CallerIdentity) bool {
			_, hit := changed[c.Username]
			return hit
		})
	}
	f.info.DeleteLabelValues(previous)
	f.info.WithLabelValues(generation).Set(1)
	f.lastBytes, f.loaded, f.lastFailure = raw, true, ""
	f.logger.Info(reloadedMessage, logKeyPath, f.path, logKeyGeneration, generation,
		logKeyWorkers, len(workers), logKeyRevoked, len(changed), logKeyClosed, closed)
}

// narrows reports whether every worker in workers is a worker of the map the gate runs
// with, under the same identity.
func (f *FileIdentities) narrows(workers map[string]Identity) bool {
	snap := f.live.cur.Load()
	for user, id := range workers {
		if was, ok := snap.workers[user]; !ok || was != id {
			return false
		}
	}
	return true
}

// fail logs and counts a failure unless it is the one last reported. A failure is keyed on
// the bytes read, when there are any, and the error, so two different bad files are two even
// when they fail alike, as in the broker.
func (f *FileIdentities) fail(raw []byte, err error) {
	key := fmt.Sprint(err)
	if raw != nil {
		sum := sha256.Sum256(raw)
		key = hex.EncodeToString(sum[:]) + " " + key
	}
	if key == f.lastFailure {
		return
	}
	f.lastFailure = key
	f.failures.Inc()
	f.logger.Warn(reloadFailedMessage, logKeyPath, f.path, logKeyGeneration, f.live.Generation(), "error", fmt.Sprint(err))
}
