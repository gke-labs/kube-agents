package lib

import (
	"fmt"
	"hash/fnv"
	"strconv"
	"strings"

	"github.com/nats-io/nats.go"
)

// The dispatcher's per-profile grants, split across connections (#5381).
//
// One connection holding every profile's grants can't be minted past about
// 1,000 profiles: the callout's reply carrying the user JWT is one NATS
// message, capped at 1 MiB. So the dispatcher opens a control connection for
// its fixed grants, plus DispatcherBuckets connections. Each one names its
// bucket in the CONNECT password (DispatcherBucketCredential), beside the
// pod's bus token. The callout derives that connection's grants from the
// profiles that hash to the bucket (DispatcherBucket), using
// DispatcherGrants. The token decides who connects. The bucket only picks
// which slice of that principal's grants this connection holds, so it is not
// a credential.

// DispatcherBuckets is K, the number of bucket connections. The dispatcher
// and the callout must agree on it, and the bucket credential spells it
// ("7/32"), so a pair built with different values refuses the connection
// instead of granting the wrong slice. Changing it moves almost every
// profile to another bucket.
const DispatcherBuckets = 32

// DispatcherBucket is the bucket a profile's grants ride on: fnv32a(name)
// mod DispatcherBuckets.
//
// Known limit: the hash is unkeyed, so whoever names AgentProfiles can pick
// names that all land in one bucket. At about 1.1 KB of grants per profile
// tier, a bucket's user JWT passes the callout's 1 MiB reply at roughly 450
// two-tier profiles. Past that the mint fails closed, and every profile in
// that bucket stops dispatching. Creating AgentProfiles is already an admin's
// act. An even spread of 2,500 profiles puts about 80 in each bucket.
func DispatcherBucket(profile string) int {
	h := fnv.New32a()
	_, _ = h.Write([]byte(profile))
	return int(h.Sum32() % DispatcherBuckets)
}

// DispatcherBucketCredential is what a bucket connection sends as its CONNECT
// password: "<bucket>/<DispatcherBuckets>".
func DispatcherBucketCredential(bucket int) string {
	return strconv.Itoa(bucket) + "/" + strconv.Itoa(DispatcherBuckets)
}

// ParseDispatcherBucketCredential reads a bucket connection's password. It
// accepts only the canonical spelling DispatcherBucketCredential writes, with
// this build's K and a bucket in [0, K). Anything else is an error, so a
// stray password is refused rather than read as some bucket.
//
// The error names the part that was wrong and never the password: a refused
// one is whatever the client put in CONNECT's password field, a credential
// sent on the wrong entry included, and the callout logs this error as the
// refusal's reason (CodeQL go/clear-text-logging, alert #134).
func ParseDispatcherBucketCredential(s string) (int, error) {
	b, k, ok := strings.Cut(s, "/")
	if !ok {
		return 0, fmt.Errorf("a dispatcher bucket is <bucket>/<buckets>")
	}
	if k != strconv.Itoa(DispatcherBuckets) {
		return 0, fmt.Errorf("the dispatcher asks for a bucket count other than %d, which this callout splits its grants into", DispatcherBuckets)
	}
	n, err := strconv.Atoi(b)
	if err != nil || n < 0 || n >= DispatcherBuckets || strconv.Itoa(n) != b {
		return 0, fmt.Errorf("the dispatcher bucket is not a plain integer in 0..%d", DispatcherBuckets-1)
	}
	return n, nil
}

// DispatcherGrantProfile is one profile the dispatcher holds grants for: an
// admitted profile with the tiers its durables serve, or a draining one,
// which has no durables left.
type DispatcherGrantProfile struct {
	Name     string
	Tiers    []string
	Draining bool
}

// DispatcherSubjects is a set of NATS permission subjects.
type DispatcherSubjects struct {
	Publish   []string
	Subscribe []string
}

// dispatcherSubmitKinds are the kinds the operator makes a durable for, per
// tier, in this order.
var dispatcherSubmitKinds = []string{SubmitKindTop, SubmitKindChild}

// DispatcherSubmitKinds returns a copy of dispatcherSubmitKinds, for a
// caller that labels by kind (the dispatcher's task counter).
func DispatcherSubmitKinds() []string {
	return append([]string(nil), dispatcherSubmitKinds...)
}

// DispatcherGrants lists the per-profile subjects the dispatcher needs for
// profiles, in the order given. For each admitted profile, each tier:
//   - every durable (top and child): INFO, MSG.NEXT and ACK on PROFILE_SUBMITS.
//
// For every profile, draining or not:
//   - publish on a2a.tasks.<profile>.*.supervisor and its six-token form
//     a2a.tasks.p.<profile>.*.supervisor (failing a task it can't run; which
//     one it writes is DispatchConfig.ProfileSupervisorForm, #5301). Both
//     through the upgrade window; the five-token one goes when readers drop
//     it;
//   - publish on the stop stream's direct get for a2a.stop.<profile>.*
//     (catching up after a restart);
//   - subscribe on a2a.stop.<profile>.*.
//
// Every subject spells the profile's name: no wildcard sits where a profile
// name goes. NATS can't express a prefix, and a whole-token wildcard over the
// profile position in a2a.tasks would reach the sessions' supervisor subjects
// too. These are the subjects the operator's dispatcherIdentity spelled
// before #5381, and lib is now their one spelling.
func DispatcherGrants(profiles []DispatcherGrantProfile) DispatcherSubjects {
	var out DispatcherSubjects
	for _, p := range profiles {
		if !p.Draining {
			for _, tier := range p.Tiers {
				for _, kind := range dispatcherSubmitKinds {
					d := ProfileDurableName(p.Name, tier, kind)
					out.Publish = append(out.Publish,
						"$JS.API.CONSUMER.INFO."+ProfileSubmitStream+"."+d,
						"$JS.API.CONSUMER.MSG.NEXT."+ProfileSubmitStream+"."+d,
						"$JS.ACK."+ProfileSubmitStream+"."+d+".>",
					)
				}
			}
		}
	}
	for _, p := range profiles {
		out.Publish = append(out.Publish,
			"a2a.tasks."+p.Name+".*."+TaskClassSupervisor,
			ProfileSupervisorSubject(p.Name, "*"),
			"$JS.API.DIRECT.GET."+DispatchStopStream+"."+DispatchStopPrefix+p.Name+".*",
		)
		out.Subscribe = append(out.Subscribe, DispatchStopPrefix+p.Name+".*")
	}
	return out
}

// ProfilesInBucket is the profiles whose grants ride on bucket, in the order
// given.
func ProfilesInBucket(profiles []DispatcherGrantProfile, bucket int) []DispatcherGrantProfile {
	var out []DispatcherGrantProfile
	for _, p := range profiles {
		if DispatcherBucket(p.Name) == bucket {
			out = append(out, p)
		}
	}
	return out
}

// DispatcherBucketUser is the NATS user a dispatcher bucket connection is
// issued: the dispatcher's user, then -b<bucket>. The callout spells the same
// name (dispatcherBucketUser), and the inbox follows it.
func DispatcherBucketUser(user string, bucket int) string {
	return user + "-b" + strconv.Itoa(bucket)
}

// DispatcherBucketNATSOptions authenticates one dispatcher bucket connection:
// the pod's bus token (re-read on every reconnect, as KSATokenNATSOptions
// does), the bucket credential as the CONNECT password, and the bucket user's
// inbox. The callout grants that connection the per-profile subjects of the
// profiles in the bucket (#5381).
func DispatcherBucketNATSOptions(path, user string, bucket int) ([]nats.Option, error) {
	if bucket < 0 || bucket >= DispatcherBuckets {
		return nil, fmt.Errorf("dispatcher bucket %d is not one of 0..%d", bucket, DispatcherBuckets-1)
	}
	opts, err := KSATokenNATSOptions(path, DispatcherBucketUser(user, bucket))
	if err != nil {
		return nil, err
	}
	return append(opts, nats.UserInfo("", DispatcherBucketCredential(bucket))), nil
}
