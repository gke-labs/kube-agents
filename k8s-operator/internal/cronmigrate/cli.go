package cronmigrate

import (
	"bytes"
	"context"
	"crypto/ecdh"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"syscall"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/util/retry"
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
// KeepOriginal stores a job's original Hermes record under key in the
// originals Secret name, made if missing: it reports false, with no error,
// for a record that would take the Secret's data past originalsBudget,
// ErrOriginalDiffers when key already holds other bytes, and
// ErrOriginalsNotOwned for a Secret the PlatformAgent doesn't own. A key
// holding the same bytes is kept.
//
// Existing reads the schedule a create found already there, so a name held
// by another object is told apart from this job's own record (#10783).
type Creator interface {
	Create(ctx context.Context, s *agentv1alpha1.AgentSchedule) error
	KeepOriginal(ctx context.Context, namespace, name, key string, record []byte) (bool, error)
	Existing(ctx context.Context, namespace, name string) (*agentv1alpha1.AgentSchedule, error)
}

// heldByReconciler is the reconciler's hold, which the apply guard checks
// each kept-only record against. A variable only so a test can show the
// guard refuses.
var heldByReconciler = controller.MigratedWaitsForAdoption

// targetID is a Hermes delivery target's id after its platform
// ("slack:C0123:T9", "google_chat:spaces/AAA"): a chat, DM or thread id.
var targetID = regexp.MustCompile(`\b([A-Za-z][A-Za-z0-9_-]*):([^\s,"\\]+)`)

// redactingWriter masks delivery target ids in what it writes, keeping the
// platform: the import's log lines are one write each.
type redactingWriter struct{ w io.Writer }

func (r redactingWriter) Write(p []byte) (int, error) {
	if _, err := r.w.Write(targetID.ReplaceAll(p, []byte("$1:<id>"))); err != nil {
		return 0, err
	}
	return len(p), nil
}

// invalidFields is an Invalid refusal as the fields it names, never the
// values the API server may echo.
func invalidFields(err error) string {
	var fields []string
	var status apierrors.APIStatus
	if errors.As(err, &status) && status.Status().Details != nil {
		for _, c := range status.Status().Details.Causes {
			if c.Field != "" && !slices.Contains(fields, c.Field) {
				fields = append(fields, c.Field)
			}
		}
	}
	if len(fields) == 0 {
		return "invalid"
	}
	return "invalid " + strings.Join(fields, ", ")
}

// keptNotHeld is why a kept-only record isn't written: the reconciler would
// not hold it, so it could run. Only a bug reaches it.
const keptNotHeld = "refused: the reconciler wouldn't hold this kept-only record, so it isn't written"

// ErrOriginalDiffers is a key already holding another record: a job changed
// since a run before kept it. The kept record is left as it is.
var ErrOriginalDiffers = errors.New("a different record is already kept under this name")

// ErrOriginalsNotOwned is a Secret of the originals name that the
// PlatformAgent doesn't own: someone else made it, so what it holds can't be
// trusted, and nothing is added to it.
var ErrOriginalsNotOwned = errors.New("the Secret of that name isn't the PlatformAgent's")

// originalsBudget is how much data an originals Secret takes: under the API
// server's 1 MiB per Secret, with room for its metadata.
const originalsBudget = 1<<20 - 128<<10

// Main is `manager cron-migrate`, the Job's half of the import: it reads
// every profile's cron/jobs.json and time zone under -profiles-dir (the
// agent's volume, mounted read-only) into a Snapshot and prints it to w
// sealed to -seal-to, the operator's public key for this run, bound to -run
// (Seal). The Job's output reaches the cluster's log store and a Snapshot
// carries job prompts and chat ids, so nothing is ever printed in plaintext.
// It has no API client, and takes nothing else from the operator. It exits 0
// when it printed the sealed line (a Snapshot whose directory couldn't be
// read included: that's the operator's to report), 1 when sealing or
// printing failed, 2 on bad flags, printing nothing but the sealed line.
func Main(_ context.Context, args []string, w io.Writer) int {
	fl := flag.NewFlagSet(Subcommand, flag.ContinueOnError)
	fl.SetOutput(io.Discard)
	dir := fl.String("profiles-dir", "", "the profiles directory, mounted read-only")
	sealTo := fl.String("seal-to", "", "the operator's X25519 public key for this run, base64")
	run := fl.String("run", "", "this run's binding (the Job's name and a random value the operator draws for the run)")
	if err := fl.Parse(args); err != nil || *dir == "" || *run == "" || fl.NArg() != 0 {
		return 2
	}
	key, err := ParseSealKey(*sealTo)
	if err != nil {
		return 2
	}
	var plain bytes.Buffer
	if err := WriteSnapshot(&plain, TakeSnapshot(*dir)); err != nil {
		return 1
	}
	line, err := Seal(plain.Bytes(), key, *run)
	if err != nil {
		return 1
	}
	if _, err := w.Write(line); err != nil {
		return 1
	}
	return 0
}

// CheckChatPlatforms refuses a Hermes delivery keyword (in any case, as
// Hermes reads them) or a channel id given as a chat platform: it would read
// real targets as the home channel and carry them without a note.
func CheckChatPlatforms(platforms []string) error {
	for _, p := range platforms {
		if lp := strings.ToLower(p); lp == deliverLocal || lp == deliverAll || lp == agentv1alpha1.AgentScheduleDeliveryChat || lp == deliverOrigin || lp == deliverBotChat || strings.Contains(p, ":") {
			return fmt.Errorf("chat platform %q is not a platform", p)
		}
	}
	return nil
}

// NewClientCreator is the Creator the operator applies with: c as the
// operator, and owner, the PlatformAgent being reconciled, on every
// originals Secret it makes. The owner is the caller's live object, never a
// value from configuration.
func NewClientCreator(c client.Client, owner metav1.OwnerReference) Creator {
	return clientCreator{c: c, owner: owner}
}

// resultMaxBytes bounds a Result's JSON for wherever the operator records it
// (a condition or an Event), at what a pod's termination message once held.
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
	// StoreOnly are the schedules created store-only, as profile/job id:
	// one that runs keeps its runs' reports and posts nothing until a later
	// release carries its target over, and a kept-only record never runs
	// (#10783); the operator names both for an admin.
	StoreOnly []string `json:"storeOnly,omitempty"`
	// Unlisted is how many profile directories the Job couldn't list: a
	// name that can't be a profile, or past its listing bound.
	Unlisted int `json:"unlisted,omitempty"`
	// StoreOnlyOmitted is how many names did not fit.
	StoreOnlyOmitted int `json:"storeOnlyOmitted,omitempty"`
	// OverBound is how many jobs (and unreadable files) past MaxKeptRecords
	// went into one record together, rather than each as a record of its own
	// (#10783). That record keeps whole entries up to OriginalMaxBytes; any
	// past that are named only by its sha256, which the run's notice says.
	OverBound int `json:"overBound,omitempty"`
}

// JSON is the Result within resultMaxBytes: names are dropped from the end
// of the longest list, and counted, until it fits.
func (r Result) JSON() []byte {
	for {
		b, _ := json.Marshal(r)
		lists := []struct {
			names   *[]string
			omitted *int
		}{{&r.DifferingBuiltins, &r.DifferingBuiltinsOmitted}, {&r.SuspendedNonUTC, &r.SuspendedNonUTCOmitted}, {&r.StoreOnly, &r.StoreOnlyOmitted}}
		longest := lists[0]
		for _, l := range lists[1:] {
			if len(*l.names) > len(*longest.names) {
				longest = l
			}
		}
		if len(b) <= resultMaxBytes || len(*longest.names) == 0 {
			return b
		}
		*longest.names = (*longest.names)[:len(*longest.names)-1]
		*longest.omitted++
	}
}

type clientCreator struct {
	c     client.Client
	owner metav1.OwnerReference
}

func (cc clientCreator) Create(ctx context.Context, s *agentv1alpha1.AgentSchedule) error {
	return cc.c.Create(ctx, s)
}

func (cc clientCreator) Existing(ctx context.Context, namespace, name string) (*agentv1alpha1.AgentSchedule, error) {
	var s agentv1alpha1.AgentSchedule
	if err := cc.c.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, &s); err != nil {
		return nil, err
	}
	return &s, nil
}

// KeepOriginal adds key to the Secret, or makes the Secret, owned by the
// PlatformAgent so it goes with it. An update that races another writer is
// read and tried again.
func (cc clientCreator) KeepOriginal(ctx context.Context, namespace, name, key string, record []byte) (bool, error) {
	kept := false
	err := retry.RetryOnConflict(retry.DefaultRetry, func() error {
		kept = false
		var sec corev1.Secret
		err := cc.c.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, &sec)
		if apierrors.IsNotFound(err) {
			if len(record) > originalsBudget {
				return nil
			}
			sec = corev1.Secret{
				ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace, OwnerReferences: []metav1.OwnerReference{cc.owner}},
				Type:       corev1.SecretTypeOpaque,
				Data:       map[string][]byte{key: record},
			}
			if err := cc.c.Create(ctx, &sec); err != nil {
				// Made by a racing run: read it again.
				if apierrors.IsAlreadyExists(err) {
					return apierrors.NewConflict(corev1.Resource("secrets"), name, err)
				}
				return err
			}
			kept = true
			return nil
		}
		if err != nil {
			return err
		}
		if !slices.ContainsFunc(sec.OwnerReferences, func(r metav1.OwnerReference) bool { return r.UID == cc.owner.UID }) {
			return ErrOriginalsNotOwned
		}
		if have, ok := sec.Data[key]; ok {
			if !bytes.Equal(have, record) {
				return ErrOriginalDiffers
			}
			kept = true
			return nil
		}
		size := len(record)
		for _, v := range sec.Data {
			size += len(v)
		}
		if size > originalsBudget {
			return nil
		}
		if sec.Data == nil {
			sec.Data = map[string][]byte{}
		}
		sec.Data[key] = record
		if err := cc.c.Update(ctx, &sec); err != nil {
			return err
		}
		kept = true
		return nil
	})
	return kept, err
}

// Apply is the operator's half of the import: it plans snap, the Job's
// Snapshot, against in, what the operator knows, and creates each schedule
// and keeps each record through cr. It refuses the whole import, writing
// nothing, when in names something that isn't a chat platform, or when the
// Job couldn't read the profiles directory (the one refusal, #10783 path 1,
// named with its fix).
func Apply(ctx context.Context, snap Snapshot, defaultTZ string, in Inputs, cr Creator, w io.Writer) (int, Result) {
	if err := CheckChatPlatforms(in.ChatPlatforms); err != nil {
		fmt.Fprintln(w, "cron-migrate:", err)
		return 1, Result{}
	}
	if snap.DirErr != "" {
		fmt.Fprintln(w, "cron-migrate: reading the profiles directory:", snap.DirErr)
		fmt.Fprintln(w, "cron-migrate: "+ProfilesDirFix)
		return 1, Result{}
	}
	files, timezones := snap.files(defaultTZ)
	code, res := apply(ctx, files, timezones, in, cr, w)
	if snap.Unlisted > 0 {
		// Directories the Job couldn't list (a name that can't be a
		// profile, or past the listing bound): counted, so none is lost
		// unseen.
		res.Unlisted = snap.Unlisted
		fmt.Fprintf(w, "cron-migrate: %d profile directories not listed: a name that can't be a profile, or past the %d listed\n", snap.Unlisted, snapshotListMax)
	}
	return code, res
}

// ImportSealed is what the operator runs over the Job's log: it opens the
// one sealed line with key, this run's private key, for run (Open), reads
// the Snapshot strictly under SnapshotCap (ReadSnapshot), and applies it. A
// line that doesn't open (an operator restarted since the run began holds
// another key, and runs the Job again), or a Snapshot past the cap or not
// valid, refuses the whole import before anything is written. The error
// names the rule and the byte count, never content.
func ImportSealed(ctx context.Context, log io.Reader, key *ecdh.PrivateKey, run, defaultTZ string, in Inputs, cr Creator, w io.Writer) (int, Result, error) {
	plain, err := Open(log, key, run)
	if err != nil {
		return 1, Result{}, err
	}
	snap, err := ReadSnapshot(bytes.NewReader(plain))
	if err != nil {
		return 1, Result{}, err
	}
	code, res := Apply(ctx, snap, defaultTZ, in, cr, w)
	return code, res, nil
}

// Run reads dir, plans and creates: Apply over a directory read in-process,
// for tests.
func Run(ctx context.Context, dir string, in Inputs, defaultTZ string, cr Creator, w io.Writer) (int, Result) {
	return Apply(ctx, TakeSnapshot(dir), defaultTZ, in, cr, w)
}

func apply(ctx context.Context, files []File, timezones map[string]string, in Inputs, cr Creator, w io.Writer) (int, Result) {
	// The operator's log reaches the cluster's log store, so delivery
	// targets in it (a channel, DM or thread id) are masked.
	w = redactingWriter{w}
	var res Result
	in.Timezones = timezones
	code := 0
	// The cap counts schedules that are there after the create: made now
	// or before. An object the API server refuses takes no place, so the
	// next job gets it.
	room := controller.MaxUserSchedules - in.LiveUserSchedules
	// Kept-only records take no place under the cap, but each is an object
	// made from the agent's own volume, so they have a bound of their own:
	// past it a job goes in the one record past the bound (overBound), and
	// the log says why (#10783).
	keptRoom := MaxKeptRecords
	// keep stores o's original record before its schedule is made, so a
	// schedule never names a record that isn't there, and names it only
	// once stored. False is a failure to store it: the schedule is not made,
	// so a run again does both.
	keep := func(o *Outcome, where string) bool {
		name := OriginalsSecretName(in.PlatformAgent, o.Profile)
		if o.Original.Record == nil {
			return true // over OriginalMaxBytes: its note says so
		}
		kept, err := cr.KeepOriginal(ctx, in.Namespace, name, o.Original.Key, o.Original.Record)
		switch {
		case errors.Is(err, ErrOriginalDiffers):
			o.Notes = append(o.Notes, "a different Hermes record, from a run before, is already kept under its name in Secret "+name+" and was left as it is, so this one is not kept")
		case errors.Is(err, ErrOriginalsNotOwned):
			o.Notes = append(o.Notes, "Secret "+name+" exists but isn't the PlatformAgent's, so its Hermes record is not kept there, only its sha256")
		case err != nil:
			code = 1
			res.Failed++
			fmt.Fprintf(w, "failed %s from %s: keeping its Hermes record in Secret %s: %v\n", o.Schedule.Name, where, name, err)
			return false
		case !kept:
			o.Notes = append(o.Notes, "its Hermes record didn't fit in Secret "+name+", so only its sha256 is kept")
		default:
			o.Schedule.Annotations[OriginalAnnotation] = name + "/" + o.Original.Key
		}
		return true
	}
	// overBound gathers what is past MaxKeptRecords, to keep in one record
	// after the loop.
	var overBound overBoundRecord
	// differing names a differing built-in in the result, on every branch,
	// so an edit is never lost unseen.
	differing := func(o Outcome) {
		if o.DifferingBuiltin {
			res.DifferingBuiltins = append(res.DifferingBuiltins, o.Profile+"/"+o.JobID)
		}
	}
	// makeKept makes kept-only record k (#10783), within the kept bound.
	var makeKept func(k Outcome, where string)
	makeKept = func(k Outcome, where string) {
		differing(k)
		if keptRoom <= 0 {
			overBound.add(k.Profile, k.raw)
			res.OverBound++
			fmt.Fprintf(w, "kept %s with the jobs past the bound: %q\n", where, KeptCapReason)
			return
		}
		// The guard: a record meant never to run is written only if the
		// reconciler this release ships holds it, so no release that writes
		// one lacks the hold (#9880 PR 2, after #10783). It runs before the
		// record is kept, so a refusal writes nothing.
		if heldByReconciler(k.Schedule) == "" {
			code = 1
			res.Failed++
			fmt.Fprintf(w, "failed %s from %s: %s\n", k.Schedule.Name, where, keptNotHeld)
			return
		}
		// Its record is kept under its name, so first make sure the name is
		// free: this job's own schedule from a run before is left as it is,
		// and another object's name sends the record to a name of its own.
		if have, gerr := cr.Existing(ctx, in.Namespace, k.Schedule.Name); gerr == nil {
			switch {
			case sameImport(have, k.Schedule):
				state := "runs"
				if c := keptOnlyCode(have); c != "" {
					state = "kept, never run, as " + c
					keptRoom--
				} else {
					room--
				}
				res.Existed++
				fmt.Fprintf(w, "exists %s from %s (left as it is: %s)\n", have.Name, where, state)
			case keptOnlyCode(k.Schedule) == string(ReasonNameTaken):
				res.Skipped++
				fmt.Fprintf(w, "skipped %s: %q\n", where, "its kept record's name "+k.Schedule.Name+" is held too")
			default:
				makeKept(k.takenElsewhere(), where)
			}
			return
		} else if !apierrors.IsNotFound(gerr) {
			code = 1
			res.Failed++
			fmt.Fprintf(w, "failed %s from %s: reading the schedule of its name: %v\n", k.Schedule.Name, where, gerr)
			return
		}
		if k.Original != nil && !keep(&k, where) {
			return
		}
		switch err := cr.Create(ctx, k.Schedule); {
		case err == nil:
			keptRoom--
			res.Created++
			res.StoreOnly = append(res.StoreOnly, k.Profile+"/"+k.JobID)
			fmt.Fprintf(w, "created %s from %s (kept, never run: see its notes)\n", k.Schedule.Name, where)
			for _, n := range k.Notes {
				fmt.Fprintf(w, "  note %s: %q\n", k.Schedule.Name, n)
			}
		case apierrors.IsAlreadyExists(err):
			keptRoom--
			res.Existed++
			fmt.Fprintf(w, "exists %s from %s (kept, never run; left as it is)\n", k.Schedule.Name, where)
		case apierrors.IsInvalid(err):
			res.Skipped++
			fmt.Fprintf(w, "skipped %s: %q\n", where, "the API server refused even its kept record: "+invalidFields(err))
		default:
			code = 1
			res.Failed++
			fmt.Fprintf(w, "failed %s from %s: %v\n", k.Schedule.Name, where, err)
		}
	}
	// foundExisting handles o, a job that would run, whose name have holds.
	// This job's own record from a run before is left as it is: a kept one
	// (over the cap then, say) stays kept, and the log says so. Anything else
	// holds the name for another reason, and the job is kept, never run,
	// under a name of its own (path 21).
	foundExisting := func(o Outcome, have *agentv1alpha1.AgentSchedule, where string) {
		switch {
		case !sameImport(have, o.Schedule):
			makeKept(o.takenElsewhere(), where)
		case keptOnlyCode(have) != "":
			differing(o)
			keptRoom--
			res.Existed++
			fmt.Fprintf(w, "exists %s from %s (kept, never run, as %s: re-create it as your own schedule to run it)\n", have.Name, where, keptOnlyCode(have))
		default:
			differing(o)
			room--
			res.Existed++
			fmt.Fprintf(w, "exists %s from %s (left as it is)\n", o.Schedule.Name, where)
		}
	}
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
			if o.Original != nil && keptRoom <= 0 {
				overBound.addFile(o.Profile, o.Original)
				res.OverBound++
				fmt.Fprintf(w, "  note %s: %q\n", where, "what was read of its jobs.json is kept with the jobs past the bound: "+KeptCapReason)
			} else if o.Original != nil {
				// A free-standing record: what was read of a file that isn't a
				// jobs file, kept with no schedule (#10783). It counts against
				// the kept bound once kept: each profile's Secret is an object too.
				name := OriginalsSecretName(in.PlatformAgent, o.Profile)
				switch kept, err := cr.KeepOriginal(ctx, in.Namespace, name, o.Original.Key, o.Original.Record); {
				case err != nil && !errors.Is(err, ErrOriginalDiffers) && !errors.Is(err, ErrOriginalsNotOwned):
					code = 1
					res.Failed++
					fmt.Fprintf(w, "failed %s: keeping its unreadable jobs.json in Secret %s: %v\n", where, name, err)
				case err != nil || !kept:
					fmt.Fprintf(w, "  note %s: %q\n", where, "what was read of its jobs.json is not kept in Secret "+name)
				default:
					keptRoom--
					for _, n := range o.Notes {
						fmt.Fprintf(w, "  note %s: %q\n", where, n)
					}
				}
			}
			continue
		}
		// A kept-only record never runs, so it takes no place under the cap
		// (the controller counts it out too: userScheduleAdmissible).
		if keptOnlyCode(o.Schedule) != "" {
			makeKept(o, where)
			continue
		}
		if room <= 0 {
			// Past the cap a job that would run is kept, never run, so it
			// isn't lost (#10783): a person re-creates it once there's room.
			if k, ok := o.kept(ReasonOverCap, CapReason); ok {
				makeKept(k, where)
			} else {
				res.Skipped++
				fmt.Fprintf(w, "skipped %s: %q\n", where, CapReason)
			}
			continue
		}
		if o.Original != nil {
			// Its record is kept under its schedule's name, so first make sure
			// the name isn't another object's: a record keyed to someone
			// else's schedule would be found by name later.
			if have, gerr := cr.Existing(ctx, in.Namespace, o.Schedule.Name); gerr == nil {
				foundExisting(o, have, where)
				continue
			} else if !apierrors.IsNotFound(gerr) {
				code = 1
				res.Failed++
				fmt.Fprintf(w, "failed %s from %s: reading the schedule of its name: %v\n", o.Schedule.Name, where, gerr)
				continue
			}
			if !keep(&o, where) {
				continue
			}
		}
		switch err := cr.Create(ctx, o.Schedule); {
		case err == nil:
			room--
			res.Created++
			if o.Schedule.Annotations[StoreOnlyAnnotation] != "" {
				res.StoreOnly = append(res.StoreOnly, o.Profile+"/"+o.JobID)
			}
			if o.Schedule.Spec.Suspend && o.Schedule.Annotations[TimezoneAnnotation] != "" {
				res.SuspendedNonUTC = append(res.SuspendedNonUTC, o.Profile+"/"+o.JobID)
			}
			state := "runs at its profile's unattended tier"
			switch {
			case o.Schedule.Spec.Suspend:
				state = "suspended: see its notes"
			case o.Schedule.Annotations[StoreOnlyAnnotation] != "":
				state = "runs store-only: see its notes"
			}
			fmt.Fprintf(w, "created %s from %s (%s)\n", o.Schedule.Name, where, state)
			for _, n := range o.Notes {
				fmt.Fprintf(w, "  note %s: %q\n", o.Schedule.Name, n)
			}
		case apierrors.IsAlreadyExists(err):
			have, gerr := cr.Existing(ctx, in.Namespace, o.Schedule.Name)
			if gerr != nil {
				code = 1
				res.Failed++
				fmt.Fprintf(w, "failed %s from %s: reading the schedule of its name: %v\n", o.Schedule.Name, where, gerr)
				continue
			}
			foundExisting(o, have, where)
		case apierrors.IsInvalid(err):
			// The API server refused the object itself: it would refuse it on
			// every run, so the job is kept instead, never run (#10783).
			if k, ok := o.kept(ReasonRefused, "the API server refused the schedule it would make: "+invalidFields(err)); ok {
				makeKept(k, where)
			} else {
				res.Skipped++
				fmt.Fprintf(w, "skipped %s: %q\n", where, "the API server refused it: "+invalidFields(err))
			}
		default:
			code = 1
			res.Failed++
			fmt.Fprintf(w, "failed %s from %s: %v\n", o.Schedule.Name, where, err)
		}
	}
	if overBound.count > 0 {
		data, sum, total, whole := overBound.bytes()
		name := OriginalsSecretName(in.PlatformAgent, overBound.first)
		key := overBoundKeyOf(sum)
		kept, err := cr.KeepOriginal(ctx, in.Namespace, name, key, data)
		switch {
		case err != nil && !errors.Is(err, ErrOriginalDiffers) && !errors.Is(err, ErrOriginalsNotOwned):
			code = 1
			res.Failed++
			fmt.Fprintf(w, "failed keeping %d jobs past the bound in Secret %s: %v\n", overBound.count, name, err)
		case err != nil || !kept:
			fmt.Fprintf(w, "cron-migrate: NOTICE: %d jobs past the bound of %d kept records could not be kept in Secret %s; their sha256 is %s\n", overBound.count, MaxKeptRecords, name, sum)
		case whole < overBound.count:
			fmt.Fprintf(w, "cron-migrate: NOTICE: %d jobs past the bound of %d kept records went into one record, but it was cut at %d bytes, so only %d of the %d are kept, in Secret %s under the key %s; the rest are named only by the whole record's sha256, %s (%d bytes)\n",
				overBound.count, MaxKeptRecords, OriginalMaxBytes, whole, overBound.count, name, key, sum, total)
		default:
			fmt.Fprintf(w, "cron-migrate: NOTICE: %d jobs past the bound of %d kept records are kept together in Secret %s under the key %s (%d bytes; its sha256 is %s)\n",
				overBound.count, MaxKeptRecords, name, key, total, sum)
		}
	}
	fmt.Fprintf(w, "cron-migrate: %d created, %d already there, %d skipped, %d failed, %d built-ins not migrated though they differ, %d created store-only, %d past the kept bound\n",
		res.Created, res.Existed, res.Skipped, res.Failed, len(res.DifferingBuiltins), len(res.StoreOnly), res.OverBound)
	return code, res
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

// keptOnlyCode is the store-only code of a kept-only record (one that never
// runs, controller.MigratedStoreOnlyRuns), or "" for any other schedule.
func keptOnlyCode(s *agentv1alpha1.AgentSchedule) string {
	code, ok := s.Annotations[StoreOnlyAnnotation]
	if !ok || controller.MigratedStoreOnlyRuns(code) {
		return ""
	}
	return code
}

// MaxKeptRecords bounds the kept-only records one run makes, across every
// profile: each is an AgentSchedule made from the agent's own volume, which
// the agent can write, so a jobs.json of many small entries must not make
// objects without limit. Four times the user-schedule cap: well past any
// real store, small beside the API server's object counts.
const MaxKeptRecords = 4 * controller.MaxUserSchedules

// KeptCapReason is why a job past MaxKeptRecords goes in the one record
// past the bound rather than a record of its own.
var KeptCapReason = fmt.Sprintf("the import keeps at most %d jobs it can't run, and this run has kept that many", MaxKeptRecords)

// ProfilesDirFix is what to do when the profiles directory can't be read.
const ProfilesDirFix = "the Hermes profiles directory could not be read, so no job was imported: check that the agent's volume is mounted at this path in the import's pod and that the import can read it"

// sameImport is whether have, found under want's name, is this import's
// record of the same job: migrated, with the same job id and profile. A
// run again finds its own; anything else holds the name for another reason.
func sameImport(have, want *agentv1alpha1.AgentSchedule) bool {
	return have.Labels[MigratedFromLabel] == MigratedFromHermesCron &&
		have.Annotations[JobIDAnnotation] == want.Annotations[JobIDAnnotation] &&
		have.Spec.ProfileRef.Name == want.Spec.ProfileRef.Name
}

// OverBoundKey is the stem of the key the jobs past MaxKeptRecords are kept
// under, together (overBoundKeyOf adds the record's hash), in the originals Secret of the first profile that had one: one
// record for the whole run, so a store of many small entries across many
// profiles still makes one object, not one per profile.
const OverBoundKey = "jobs-over-bound.json"

// overBoundRecord is the jobs (and unreadable files' bytes) past the bound,
// by profile, kept as one record: {"jobs": [{"profile", "job"}], "files":
// [{"profile", "bytes"}]}, its first OriginalMaxBytes kept and its whole
// sha256 noted.
type overBoundRecord struct {
	first string
	count int
	jobs  []overBoundJob
	files []overBoundFile
}

type overBoundJob struct {
	Profile string          `json:"profile"`
	Job     json.RawMessage `json:"job"`
}

// overBoundFile is an unreadable file's first OverBoundFileBytes, with its
// whole length and sha256: base64 in the JSON makes bytes a third larger,
// so a whole 64 KiB file record would never fit the record past the bound.
type overBoundFile struct {
	Profile string `json:"profile"`
	Bytes   []byte `json:"bytes"`
	Size    int    `json:"size"`
	SHA256  string `json:"sha256"`
}

// OverBoundFileBytes is how much of each unreadable file the record past the
// bound keeps: base64 makes it about 43 KiB, inside OriginalMaxBytes.
const OverBoundFileBytes = 32 << 10

func (r *overBoundRecord) add(profile string, job json.RawMessage) {
	r.note(profile)
	r.jobs = append(r.jobs, overBoundJob{Profile: profile, Job: job})
}

// addFile keeps an unreadable file's first OverBoundFileBytes, with the
// whole file's length and sha256 from fileOriginal: f.Record is already
// cut to OriginalMaxBytes, so neither can be taken from it.
func (r *overBoundRecord) addFile(profile string, f *Original) {
	r.note(profile)
	r.files = append(r.files, overBoundFile{Profile: profile, Bytes: f.Record[:min(len(f.Record), OverBoundFileBytes)], Size: f.FileSize, SHA256: f.FileSHA256})
}

func (r *overBoundRecord) note(profile string) {
	if r.count == 0 {
		r.first = profile
	}
	r.count++
}

// bytes is the record to keep, the whole record's sha256 and length, and
// how many entries the kept record holds. The kept record is valid JSON of
// whole entries, at most OriginalMaxBytes: when the cap cuts, the entries
// past it are named only by the whole record's sha256, and fewer than count
// are kept.
func (r *overBoundRecord) bytes() ([]byte, string, int, int) {
	type entry struct {
		section string
		json    []byte
	}
	var entries []entry
	for _, j := range r.jobs {
		b, _ := json.Marshal(j)
		entries = append(entries, entry{"jobs", b})
	}
	for _, f := range r.files {
		b, _ := json.Marshal(f)
		entries = append(entries, entry{"files", b})
	}
	render := func(es []entry) []byte {
		var b bytes.Buffer
		b.WriteByte('{')
		for _, sec := range []string{"jobs", "files"} {
			first := true
			for _, e := range es {
				if e.section != sec {
					continue
				}
				if first {
					if b.Len() > 1 {
						b.WriteByte(',')
					}
					b.WriteString(`"` + sec + `":[`)
					first = false
				} else {
					b.WriteByte(',')
				}
				b.Write(e.json)
			}
			if !first {
				b.WriteByte(']')
			}
		}
		b.WriteByte('}')
		return b.Bytes()
	}
	all := render(entries)
	sum := sha256.Sum256(all)
	// The most whole entries whose rendering fits: a binary search, so a
	// store of many small entries costs a few renderings, not one per entry.
	kept := sort.Search(len(entries)+1, func(n int) bool { return len(render(entries[:n])) > OriginalMaxBytes }) - 1
	return render(entries[:kept]), hex.EncodeToString(sum[:]), len(all), kept
}

// overBoundKeyOf is the key a record past the bound is kept under: one per
// distinct record, from its sha256, so a run again past the bound with
// other jobs keeps its own record rather than colliding with the last.
func overBoundKeyOf(sum string) string {
	return strings.TrimSuffix(OverBoundKey, ".json") + "-" + sum[:nameHashLen] + ".json"
}
