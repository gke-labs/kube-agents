package cronmigrate

import (
	"context"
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
	live := fl.Int("live-user-schedules", -1, "user schedules the install already has with a creator stamped (not migrated ones awaiting adoption, so a run again counts the same)")
	tz := fl.String("default-timezone", "", "the agent's HERMES_TIMEZONE, if set")
	if err := fl.Parse(args); err != nil {
		return 2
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
	in := Inputs{Namespace: *ns, Profiles: splitList(*profiles), LiveUserSchedules: *live}
	return Run(ctx, *dir, in, *tz, clientCreator{c}, w)
}

type clientCreator struct{ c client.Client }

func (cc clientCreator) Create(ctx context.Context, s *agentv1alpha1.AgentSchedule) error {
	return cc.c.Create(ctx, s)
}

// Run reads dir, plans and creates. It is Main without flags or a cluster.
func Run(ctx context.Context, dir string, in Inputs, defaultTZ string, cr Creator, w io.Writer) int {
	files, timezones, err := ReadProfiles(dir, defaultTZ)
	if err != nil {
		fmt.Fprintln(w, "cron-migrate: reading", dir+":", err)
		return 1
	}
	in.Timezones = timezones
	code := 0
	created, existed, skipped := 0, 0, 0
	for _, o := range Plan(files, in) {
		// The profile and job id are the agent's to write: quoted, so a
		// newline in one cannot forge a line of this log.
		where := strconv.Quote(o.Profile)
		if o.JobID != "" {
			where += "/" + strconv.Quote(o.JobID)
		}
		if o.Schedule == nil {
			skipped++
			fmt.Fprintf(w, "skipped %s: %q\n", where, o.Skipped)
			continue
		}
		switch err := cr.Create(ctx, o.Schedule); {
		case err == nil:
			created++
			fmt.Fprintf(w, "created %s from %s (suspended, needs adoption)\n", o.Schedule.Name, where)
		case apierrors.IsAlreadyExists(err):
			existed++
			fmt.Fprintf(w, "exists %s from %s (left as it is)\n", o.Schedule.Name, where)
			continue
		case apierrors.IsInvalid(err):
			// The API server refused the object itself: it would refuse it on
			// every run, so it is a skip, not a failure to run again for.
			skipped++
			fmt.Fprintf(w, "skipped %s: %q\n", where, "the API server refused it: "+err.Error())
			continue
		default:
			code = 1
			fmt.Fprintf(w, "failed %s from %s: %v\n", o.Schedule.Name, where, err)
			continue
		}
		for _, n := range o.Notes {
			fmt.Fprintf(w, "  note %s: %q\n", o.Schedule.Name, n)
		}
	}
	fmt.Fprintf(w, "cron-migrate: %d created, %d already there, %d skipped\n", created, existed, skipped)
	return code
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
