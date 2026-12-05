package tokenreview

import (
	"strings"
	"sync/atomic"

	"k8s.io/apimachinery/pkg/util/sets"
)

// CallerSet answers whether a username is admitted for one audience. Its answer may change
// between calls: an authenticator asks on every request, so a set its owner replaces takes
// effect on the next request without a restart. Implementations must be safe for concurrent
// use.
type CallerSet interface {
	Has(username string) bool
}

// CallerList is a CallerSet its owner replaces whole. The zero value admits no one.
type CallerList struct {
	callers atomic.Pointer[sets.Set[string]]
}

// NewCallerList returns a CallerList holding callers.
func NewCallerList(callers ...string) *CallerList {
	l := &CallerList{}
	l.Store(callers)
	return l
}

// Store replaces the list with callers, trimmed, blanks left out. Requests already past
// their check are not affected, including long-running ones (a watch, an exec stream)
// that keep running until they end; every check after Store returns sees the new list.
func (l *CallerList) Store(callers []string) {
	set := sets.New[string]()
	for _, c := range callers {
		if c = strings.TrimSpace(c); c != "" {
			set.Insert(c)
		}
	}
	l.callers.Store(&set)
}

// Has reports whether username is on the list.
func (l *CallerList) Has(username string) bool {
	set := l.callers.Load()
	return set != nil && set.Has(username)
}

// List returns the callers, sorted.
func (l *CallerList) List() []string {
	set := l.callers.Load()
	if set == nil {
		return nil
	}
	return sets.List(*set)
}
