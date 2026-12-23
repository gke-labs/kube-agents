// Command kube-proxy is the kube-agents build of k8s-api-proxy: the same server, with the
// kube-agents/<version> outbound User-Agent suffix, the task credential gate as its Authorize
// hook when the environment configures one, the gate's workers as the callers admitted for the
// profile audience, and a limit on what each of those workers may have open at once.
package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"log/slog"
	"os"
	"strconv"
	"strings"

	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/k8sapiproxy"
	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/proxyserver"
	"github.com/gke-labs/kube-agents/k8s-api-proxy/pkg/tokenreview"
	"github.com/gke-labs/kube-agents/kube-proxy/taskgate"
)

const (
	// versionFlag is the server's flag that prints the build and exits.
	versionFlag = "version"
	// flagTerminator ends flag parsing: nothing after it is a flag.
	flagTerminator = "--"
	// flagPrefix starts a flag, once or twice.
	flagPrefix = "-"
	// flagValueSeparator joins a flag to a value given in the same argument.
	flagValueSeparator = "="

	// tierStreamsClosedMessage is logged when a tier file reload closes the
	// open streams of workers whose tier's permissions changed.
	tierStreamsClosedMessage = "closed the open streams of workers whose tier's permissions changed"
	// gateUnconfiguredMessage is logged when the identity file is set without the profile
	// audience: the proxy serves, and admits no worker.
	gateUnconfiguredMessage = "the task credential gate is unconfigured: the profile identity map file is set without the profile audience, so no profile worker is admitted until both are set"

	// workersNotAdmittedFormat is the startup error of a gate whose workers the server
	// cannot admit for the profile audience. Its arguments are the profile audience's
	// variable, the identity map's, and the server's own error.
	workersNotAdmittedFormat = "kube-proxy: the task credential gate is on, and the server cannot admit the workers %[2]s names for the audience in %[1]s: %[3]w. " +
		"Set %[1]s to an audience that is neither --audience nor CREDENTIAL_PROXY_SESSION_AUDIENCE, " +
		"keep every ServiceAccount %[2]s names out of --allowed-callers and CREDENTIAL_PROXY_SESSION_CALLERS, " +
		"and keep token-review in --auth-mode; or unset %[2]s to turn the gate off"

	// userAgentProductPrefix and defaultBuildVersion format the outbound User-Agent suffix
	// appended to forwarded Kubernetes API requests and sent on proxy-originated API calls.
	userAgentProductPrefix = "kube-agents/"
	defaultBuildVersion    = "dev"
	maxBuildVersionBytes   = 64
)

// helpFlags are the names the flag package answers with the usage text.
var helpFlags = []string{"h", "help"}

// errGateUnconfigured is why refuseAll refuses: the gate's configuration did not load.
var errGateUnconfigured = errors.New("kube-proxy: the task credential gate's configuration is malformed, so every request is refused")

// version is the commit the kube-proxy image was built from, stamped by
// deploy/kube-proxy/Dockerfile with -ldflags "-X main.version=..." from KUBE_AGENTS_VERSION,
// which every image build passes as it does for the platform-agent image. A build without
// the stamp leaves it empty, which proxyserver reports as a development build.
var version string

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	opts, run, err := options(os.Args[1:], os.Getenv, logger)
	if err != nil {
		log.Fatal(err)
	}
	go run(context.Background())
	if err := proxyserver.Run(context.Background(), os.Args[1:], opts); err != nil {
		log.Fatal(startupError(err, opts))
	}
}

// startupError is the error the binary exits on for err, the server's. The server names
// Options.AudienceCallers when it refuses the gate's workers, a field no operator set, so
// that error is wrapped to name the two variables the audience and its callers came from
// and what to change. Any other error is the server's own.
func startupError(err error, opts proxyserver.Options) error {
	var refused *proxyserver.AudienceCallersError
	if !errors.As(err, &refused) {
		return err
	}
	switch {
	case len(opts.ReloadableAudienceCallers) > 0:
		return fmt.Errorf(workersNotAdmittedFormat, taskgate.ProfileAudienceEnv, taskgate.IdentitiesFileEnv, err)
	case len(opts.AudienceCallers) > 0:
		return fmt.Errorf(workersNotAdmittedFormat, taskgate.ProfileAudienceEnv, taskgate.IdentitiesEnv, err)
	default:
		return err
	}
}

// options are what this binary adds to the stock server: its version, its outbound
// User-Agent suffix (kube-agents/<version>), the task credential gate the environment asks
// for, and the credential's header among the ones never forwarded, gate or no gate. With the gate on, the server also accepts the profile
// audience, from exactly the ServiceAccounts the gate's identity map names: a worker the
// proxy admits for that audience is always one the gate checks, and each of them is held to
// the gate's worker limits, which no other caller gets. With the gate off it accepts no
// audience and limits no caller the stock server does not.
//
// A malformed gate configuration is an error, except when args ask only for the version or
// the usage text: those answer whatever the environment holds. The server then gets a hook
// that refuses every request, no profile audience and no worker limits, so if args were misread and it serves
// after all, it serves nothing rather than serving ungated.
func options(args []string, getenv func(string) string, logger *slog.Logger) (proxyserver.Options, func(context.Context), error) {
	opts := proxyserver.Options{
		Version:            version,
		UserAgentSuffix:    userAgentSuffix(version),
		ExtraCallerHeaders: taskgate.CallerHeaders(),
	}
	noReload := func(context.Context) {}
	if path := strings.TrimSpace(getenv(taskgate.IdentitiesFileEnv)); path != "" {
		return fileOptions(opts, path, args, getenv, logger)
	}
	cfg, err := taskgate.LoadConfig(getenv)
	if err != nil {
		if !asksForVersionOrHelp(args) {
			return proxyserver.Options{}, nil, err
		}
		opts.Authorize = refuseAll
		return opts, noReload, nil
	}
	if cfg != nil {
		streams := k8sapiproxy.NewStreams()
		reload := withTierPermissions(cfg, streams, getenv, logger)
		if cfg.TierPermissions != nil {
			// Tracked only for the tier reloader to close; without a tier file the
			// server runs as it did.
			opts.Streams = streams
		}
		opts.Authorize = taskgate.FromConfig(*cfg, logger)
		opts.AudienceCallers = map[string][]string{cfg.ProfileAudience: cfg.WorkerUsernames()}
		opts.CallerLimits = cfg.CallerLimits()
		return opts, reload, nil
	}
	return opts, noReload, nil
}

// withTierPermissions sets cfg's tier table from TierPermissionsFileEnv's file, when it
// is set, and returns the func that re-reads it until its context ends. A reload that
// changes a tier's entry closes the open streams of that tier's workers, so a watch or a
// log follow opened under the old rules doesn't outlive them: the worker's kubectl opens it
// again and meets the new ones.
func withTierPermissions(cfg *taskgate.Config, streams *k8sapiproxy.Streams, getenv func(string) string, logger *slog.Logger) func(context.Context) {
	path := strings.TrimSpace(getenv(taskgate.TierPermissionsFileEnv))
	if path == "" {
		return func(context.Context) {}
	}
	tiers := taskgate.NewFileTierPermissions(path, 0, logger)
	cfg.TierPermissions = tiers.Live()
	gate := *cfg
	tiers.OnChange(func(changed map[string]struct{}, all bool) {
		closed := streams.Close(func(c *k8sapiproxy.CallerIdentity) bool {
			tier, worker := gate.TierOf(c.Username)
			if !worker {
				return false
			}
			_, hit := changed[tier]
			return all || hit
		})
		if closed > 0 {
			logger.Info(tierStreamsClosedMessage, "closed", closed, "all_tiers", all, "tiers", len(changed))
		}
	})
	return tiers.Run
}

// fileOptions are options for a gate whose identity map is IdentitiesFileEnv's file at
// path: the profile audience's callers are the file's workers as last loaded, re-read while
// the server runs, a reload that takes a worker's admission away closes its open streams,
// and the map's generation is a metric. IdentitiesEnv is not read. The returned func
// re-reads the file until its context ends.
func fileOptions(opts proxyserver.Options, path string, args []string, getenv func(string) string, logger *slog.Logger) (proxyserver.Options, func(context.Context), error) {
	noReload := func(context.Context) {}
	files := &taskgate.FileIdentities{}
	cfg, err := taskgate.LoadFileConfig(getenv, nil)
	if errors.Is(err, taskgate.ErrNoProfileAudience) {
		// Not a reason to stop: that would take every agent's kubectl down over a render slip.
		// No worker can authenticate without the audience, every other caller is served as
		// without the gate, and the generation says unconfigured, so nothing waiting for this
		// replica to load a map ever sees it loaded.
		logger.Error(gateUnconfiguredMessage, "error", err.Error())
		opts.Collectors = taskgate.UnconfiguredCollectors()
		return opts, noReload, nil
	}
	if err == nil {
		files = taskgate.NewPinnedFileIdentities(path, getenv(taskgate.IdentitiesSHA256Env), taskgate.DefaultIdentitiesCheckInterval, logger)
		cfg.Live = files.Live()
	}
	if err != nil {
		if !asksForVersionOrHelp(args) {
			return proxyserver.Options{}, nil, err
		}
		opts.Authorize = refuseAll
		return opts, noReload, nil
	}
	reloadTiers := withTierPermissions(cfg, files.Streams(), getenv, logger)
	opts.Authorize = taskgate.FromConfig(*cfg, logger)
	opts.ReloadableAudienceCallers = map[string]tokenreview.CallerSet{cfg.ProfileAudience: files.Callers()}
	opts.CallerLimits = cfg.CallerLimits()
	opts.Streams = files.Streams()
	opts.Collectors = files.Collectors()
	return opts, func(ctx context.Context) {
		go reloadTiers(ctx)
		files.Run(ctx)
	}, nil
}

// asksForVersionOrHelp reports whether args hold the version flag, set true, or a help
// flag, before the flag terminator. It does not know which flags take a value, so a value
// spelled like one of these flags counts too; options makes that harmless.
func asksForVersionOrHelp(args []string) bool {
	for _, arg := range args {
		if arg == flagTerminator {
			return false
		}
		name, ok := strings.CutPrefix(arg, flagPrefix)
		if !ok {
			continue
		}
		name = strings.TrimPrefix(name, flagPrefix)
		name, value, hasValue := strings.Cut(name, flagValueSeparator)
		for _, help := range helpFlags {
			if name == help {
				return true
			}
		}
		if name != versionFlag {
			continue
		}
		if !hasValue {
			return true
		}
		if set, err := strconv.ParseBool(value); err == nil && set {
			return true
		}
	}
	return false
}

// refuseAll is the Authorize hook of a binary whose gate configuration did not load.
func refuseAll(k8sapiproxy.AuthorizeAttributes) error {
	return errGateUnconfigured
}

// userAgentSuffix returns the product/version token kube-proxy stamps on outbound requests.
// An empty or non-token build version falls back to defaultBuildVersion so a local build
// with a free-form version stamp cannot fail startup validation.
func userAgentSuffix(buildVersion string) string {
	v := strings.TrimSpace(buildVersion)
	if !isValidVersionToken(v) {
		v = defaultBuildVersion
	}
	return userAgentProductPrefix + v
}

func isValidVersionToken(v string) bool {
	if v == "" || len(v) > maxBuildVersionBytes {
		return false
	}
	for i := 0; i < len(v); i++ {
		c := v[i]
		switch {
		case c >= 'a' && c <= 'z', c >= 'A' && c <= 'Z', c >= '0' && c <= '9', c == '.', c == '-', c == '_':
		default:
			return false
		}
	}
	return true
}
