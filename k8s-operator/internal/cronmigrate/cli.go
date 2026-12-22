package cronmigrate

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"sort"
	"strconv"
	"strings"
	"syscall"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/controller"
)

// The operator binary's subcommand, and the files it reads under the
// profiles directory.
const (
	Subcommand     = "cron-migrate"
	jobsFile       = "cron/jobs.json"
	configFile     = "config.yaml"
	fileMaxBytes   = 1 << 20
	configMaxBytes = 64 << 10
)

// Creator creates a schedule; AlreadyExists is a schedule a run before made.
type Creator interface {
	Create(ctx context.Context, s *agentv1alpha1.AgentSchedule) error
}

// Main is `manager cron-migrate`: it reads every profile's cron/jobs.json
// under -profiles-dir, plans the import against the operator's inputs, and
// creates each schedule. It writes one line per job to w and exits 0 when
// every create succeeded or already existed, 1 when one failed (so the
// operator runs it again: a create is never repeated), 2 on bad flags.
func Main(ctx context.Context, args []string, w io.Writer) int {
	fl := flag.NewFlagSet(Subcommand, flag.ContinueOnError)
	fl.SetOutput(w)
	dir := fl.String("profiles-dir", "", "the profiles directory, mounted read-only")
	ns := fl.String("namespace", "", "the namespace to create schedules in")
	profiles := fl.String("profiles", "", "comma-separated AgentProfiles a user schedule may name")
	live := fl.Int("live-user-schedules", -1, "user schedules the install already has with a creator stamped (not migrated ones: this run counts each it creates or finds there, so a run again counts the same)")
	tz := fl.String("default-timezone", "", "the agent's HERMES_TIMEZONE, if set")
	platforms := fl.String("chat-platforms", "", "comma-separated chat platforms the install connects and the gateway routes, in Hermes's names (slack, google_chat); with exactly one (a repeat counts twice), a job delivering to all, or to it by name from an origin elsewhere, maps to chat; the operator passes these, never the agent volume")
	resultFile := fl.String("result-file", "", "where to write the run's Result as JSON (the pod's termination message, say)")
	if err := fl.Parse(args); err != nil {
		return 2
	}
	for _, p := range splitList(*platforms) {
		// A Hermes delivery keyword (in any case, as Hermes reads them) or
		// a channel id given as a platform would read real targets as the
		// home channel and carry them without a note.
		if lp := strings.ToLower(p); lp == deliverLocal || lp == deliverAll || lp == agentv1alpha1.AgentScheduleDeliveryChat || lp == deliverOrigin || lp == deliverBotChat || strings.Contains(p, ":") {
			fmt.Fprintf(w, "cron-migrate: -chat-platforms names %q, which is not a platform\n", p)
			return 2
		}
	}
	if *dir == "" || *ns == "" || *live < 0 {
		fmt.Fprintln(w, "cron-migrate: -profiles-dir, -namespace and -live-user-schedules are required")
		return 2
	}
	scheme := runtime.NewScheme()
	_ = clientgoscheme.AddToScheme(scheme)
	_ = agentv1alpha1.AddToScheme(scheme)
	cfg, err := ctrl.GetConfig()
	if err != nil {
		fmt.Fprintln(w, "cron-migrate: no cluster config:", err)
		return 1
	}
	c, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		fmt.Fprintln(w, "cron-migrate: client:", err)
		return 1
	}
	in := Inputs{Namespace: *ns, Profiles: splitList(*profiles), LiveUserSchedules: *live, ChatPlatforms: splitList(*platforms)}
	code, res := Run(ctx, *dir, in, *tz, clientCreator{c}, w)
	if *resultFile != "" {
		if err := os.WriteFile(*resultFile, res.JSON(), 0o600); err != nil {
			fmt.Fprintln(w, "cron-migrate: writing the result:", err)
		}
	}
	return code
}

// resultMaxBytes keeps a Result inside a pod's termination message (4096
// bytes), where the operator reads it.
const resultMaxBytes = 4000

// Result is a run's counts, for the operator to put on the PlatformAgent:
// how many schedules were created, already there, skipped or failed, and
// which built-ins were not migrated though their content differs from this
// release's template (an edit the person may want to make again).
type Result struct {
	Created           int      `json:"created"`
	Existed           int      `json:"existed"`
	Skipped           int      `json:"skipped"`
	Failed            int      `json:"failed"`
	DifferingBuiltins []string `json:"differingBuiltins,omitempty"`
	// DifferingBuiltinsOmitted is how many names did not fit.
	DifferingBuiltinsOmitted int `json:"differingBuiltinsOmitted,omitempty"`
	// SuspendedNonUTC are the schedules created suspended because their
	// Hermes time zone isn't UTC, as profile/job id: each waits for a person
	// to adopt it (until the import sets spec.timeZone, #10035), so the operator
	// names them where an admin looks for what still holds Hermes cron.
	SuspendedNonUTC []string `json:"suspendedNonUTC,omitempty"`
	// SuspendedNonUTCOmitted is how many names did not fit.
	SuspendedNonUTCOmitted int `json:"suspendedNonUTCOmitted,omitempty"`
}

// JSON is the Result within resultMaxBytes: names are dropped from the end
// of the longer list, and counted, until it fits.
func (r Result) JSON() []byte {
	for {
		b, _ := json.Marshal(r)
		switch {
		case len(b) <= resultMaxBytes || len(r.DifferingBuiltins)+len(r.SuspendedNonUTC) == 0:
			return b
		case len(r.SuspendedNonUTC) > len(r.DifferingBuiltins):
			r.SuspendedNonUTC = r.SuspendedNonUTC[:len(r.SuspendedNonUTC)-1]
			r.SuspendedNonUTCOmitted++
		default:
			r.DifferingBuiltins = r.DifferingBuiltins[:len(r.DifferingBuiltins)-1]
			r.DifferingBuiltinsOmitted++
		}
	}
}

type clientCreator struct{ c client.Client }

func (cc clientCreator) Create(ctx context.Context, s *agentv1alpha1.AgentSchedule) error {
	return cc.c.Create(ctx, s)
}

// Run reads dir, plans and creates. It is Main without flags or a cluster.
func Run(ctx context.Context, dir string, in Inputs, defaultTZ string, cr Creator, w io.Writer) (int, Result) {
	var res Result
	files, timezones, err := ReadProfiles(dir, defaultTZ)
	if err != nil {
		fmt.Fprintln(w, "cron-migrate: reading", dir+":", err)
		return 1, res
	}
	in.Timezones = timezones
	code := 0
	// The cap counts schedules that are there after the create: made now
	// or before. An object the API server refuses takes no place, so the
	// next job gets it.
	room := controller.MaxUserSchedules - in.LiveUserSchedules
	for _, o := range Plan(files, in) {
		// The profile and job id are the agent's to write: quoted, so a
		// newline in one cannot forge a line of this log.
		where := strconv.Quote(o.Profile)
		if o.JobID != "" {
			where += "/" + strconv.Quote(o.JobID)
		}
		if o.Schedule == nil {
			res.Skipped++
			if o.DifferingBuiltin {
				res.DifferingBuiltins = append(res.DifferingBuiltins, o.Profile+"/"+o.JobID)
			}
			fmt.Fprintf(w, "skipped %s: %q\n", where, o.Skipped)
			continue
		}
		if room <= 0 {
			res.Skipped++
			fmt.Fprintf(w, "skipped %s: %q\n", where, CapReason)
			continue
		}
		switch err := cr.Create(ctx, o.Schedule); {
		case err == nil:
			room--
			res.Created++
			if o.Schedule.Spec.Suspend && o.Schedule.Annotations[TimezoneAnnotation] != "" {
				res.SuspendedNonUTC = append(res.SuspendedNonUTC, o.Profile+"/"+o.JobID)
			}
			state := "runs at its profile's unattended tier"
			if o.Schedule.Spec.Suspend {
				state = "suspended: see its notes"
			}
			fmt.Fprintf(w, "created %s from %s (%s)\n", o.Schedule.Name, where, state)
		case apierrors.IsAlreadyExists(err):
			room--
			res.Existed++
			fmt.Fprintf(w, "exists %s from %s (left as it is)\n", o.Schedule.Name, where)
			continue
		case apierrors.IsInvalid(err):
			// The API server refused the object itself: it would refuse it on
			// every run, so it is a skip, not a failure to run again for.
			res.Skipped++
			fmt.Fprintf(w, "skipped %s: %q\n", where, "the API server refused it: "+err.Error())
			continue
		default:
			code = 1
			res.Failed++
			fmt.Fprintf(w, "failed %s from %s: %v\n", o.Schedule.Name, where, err)
			continue
		}
		for _, n := range o.Notes {
			fmt.Fprintf(w, "  note %s: %q\n", o.Schedule.Name, n)
		}
	}
	fmt.Fprintf(w, "cron-migrate: %d created, %d already there, %d skipped, %d failed, %d built-ins not migrated though they differ\n",
		res.Created, res.Existed, res.Skipped, res.Failed, len(res.DifferingBuiltins))
	return code, res
}

// ReadProfiles reads each profile's cron/jobs.json and time zone under dir.
// dir is the agent's volume, which the agent can write, so every read goes
// through an os.Root: a symlink that leaves the directory (to the Job's own
// token, say) is refused, and only a regular file of bounded size is read.
// A profile whose file is missing has no jobs; one that cannot be read is a
// File with no data, which Plan reports as unreadable.
func ReadProfiles(dir, defaultTZ string) ([]File, map[string]string, error) {
	root, err := os.OpenRoot(dir)
	if err != nil {
		return nil, nil, err
	}
	defer root.Close()
	entries, err := fs.ReadDir(root.FS(), ".")
	if err != nil {
		return nil, nil, err
	}
	var files []File
	timezones := map[string]string{}
	for _, e := range entries {
		if !e.IsDir() {
			continue
		}
		profile := e.Name()
		data, err := readBounded(root, path.Join(profile, jobsFile), fileMaxBytes)
		if errors.Is(err, fs.ErrNotExist) {
			continue
		}
		if err != nil {
			files = append(files, File{Profile: profile, Err: err})
			continue
		}
		files = append(files, File{Profile: profile, Data: data})
		if tz := profileTimezone(root, profile); tz != "" {
			timezones[profile] = tz
		} else if defaultTZ != "" {
			timezones[profile] = defaultTZ
		}
	}
	sort.Slice(files, func(i, j int) bool { return files[i].Profile < files[j].Profile })
	return files, timezones, nil
}

// readBounded reads name under root if it is a regular file (after any
// in-root symlink) no larger than max. It opens without blocking, so a FIFO
// cannot hold the Job, and checks the file it opened, not the name, so the
// agent cannot swap one in between a check and the read.
func readBounded(root *os.Root, name string, max int64) ([]byte, error) {
	f, err := root.OpenFile(name, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, fmt.Errorf("%s is not a regular file", name)
	}
	if info.Size() > max {
		return nil, fmt.Errorf("%s is over %d bytes", name, max)
	}
	// The file may have grown since the Stat: the read is bounded too.
	data, err := io.ReadAll(io.LimitReader(f, max+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > max {
		return nil, fmt.Errorf("%s is over %d bytes", name, max)
	}
	return data, nil
}

// profileTimezone is the profile's config.yaml `timezone`, or "". It is
// recorded on the schedule for the person adopting it, never applied.
func profileTimezone(root *os.Root, profile string) string {
	data, err := readBounded(root, path.Join(profile, configFile), configMaxBytes)
	if err != nil {
		return ""
	}
	var cfg struct {
		Timezone string `json:"timezone"`
	}
	if yaml.Unmarshal(data, &cfg) != nil {
		return ""
	}
	return strings.TrimSpace(cfg.Timezone)
}

func splitList(s string) []string {
	var out []string
	for _, p := range strings.Split(s, ",") {
		if p = strings.TrimSpace(p); p != "" {
			out = append(out, p)
		}
	}
	return out
}
