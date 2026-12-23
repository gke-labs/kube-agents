package gateway

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const (
	// retryTestLongPause is long enough that sleeping through it trips
	// retryTestHangGuard, proving cancellation or final-attempt exit did not
	// wait out the backoff.
	retryTestLongPause = time.Hour
	// retryTestHangGuard bounds test waits against a real hang, never a
	// normal scheduling delay (.agents/rules/test_flakes.md).
	retryTestHangGuard = 30 * time.Second
)

var errRetryTestTransient = errors.New("transient kv error")

func TestWithRetryCanceledDuringBackoff(t *testing.T) {
	t.Parallel()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	var calls atomic.Int32
	waiting := make(chan time.Duration, 1)
	done := make(chan error, 1)
	go func() {
		done <- withRetryWith(ctx, kvRetryAttempts, retryTestLongPause, func(ctx context.Context, d time.Duration) error {
			waiting <- d
			return retrySleep(ctx, d)
		}, func() error {
			calls.Add(1)
			return errRetryTestTransient
		})
	}()

	guard := time.NewTimer(retryTestHangGuard)
	defer guard.Stop()
	select {
	case d := <-waiting:
		if d != retryTestLongPause {
			t.Fatalf("first backoff = %v, want %v", d, retryTestLongPause)
		}
	case <-guard.C:
		t.Fatalf("timed out after %v waiting for retry backoff to start", retryTestHangGuard)
	}

	cancel()

	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("withRetryWith = %v, want context.Canceled", err)
		}
	case <-guard.C:
		t.Fatalf("withRetryWith did not wake within %v after ctx cancellation", retryTestHangGuard)
	}
	if got := calls.Load(); got != 1 {
		t.Fatalf("calls = %d, want 1", got)
	}
}

func TestWithRetryPreCanceledContext(t *testing.T) {
	t.Parallel()
	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	var calls atomic.Int32
	done := make(chan error, 1)
	go func() {
		done <- withRetry(ctx, kvRetryAttempts, func() error {
			calls.Add(1)
			return errRetryTestTransient
		})
	}()

	guard := time.NewTimer(retryTestHangGuard)
	defer guard.Stop()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("withRetry = %v, want context.Canceled", err)
		}
	case <-guard.C:
		t.Fatalf("withRetry did not return within %v on pre-canceled ctx", retryTestHangGuard)
	}
	if got := calls.Load(); got != 0 {
		t.Fatalf("calls = %d, want 0", got)
	}
}

func TestWithRetryCanceledDuringAttempt(t *testing.T) {
	t.Parallel()

	t.Run("preserves wrapped context error", func(t *testing.T) {
		t.Parallel()
		ctx, cancel := context.WithCancel(context.Background())
		var calls atomic.Int32
		done := make(chan error, 1)
		go func() {
			done <- withRetryWith(ctx, kvRetryAttempts, retryTestLongPause, retrySleep, func() error {
				calls.Add(1)
				cancel()
				return fmt.Errorf("kv put: %w", ctx.Err())
			})
		}()

		guard := time.NewTimer(retryTestHangGuard)
		defer guard.Stop()
		select {
		case err := <-done:
			if !errors.Is(err, context.Canceled) || !strings.Contains(err.Error(), "kv put") {
				t.Fatalf("withRetryWith = %v, want wrapped context.Canceled with kv put", err)
			}
		case <-guard.C:
			t.Fatalf("withRetryWith did not stop within %v after attempt canceled ctx", retryTestHangGuard)
		}
		if got := calls.Load(); got != 1 {
			t.Fatalf("calls = %d, want 1", got)
		}
	})

	t.Run("returns context error over unrelated failure", func(t *testing.T) {
		t.Parallel()
		ctx, cancel := context.WithCancel(context.Background())
		var calls atomic.Int32
		done := make(chan error, 1)
		go func() {
			done <- withRetryWith(ctx, kvRetryAttempts, retryTestLongPause, retrySleep, func() error {
				calls.Add(1)
				cancel()
				return errRetryTestTransient
			})
		}()

		guard := time.NewTimer(retryTestHangGuard)
		defer guard.Stop()
		select {
		case err := <-done:
			if !errors.Is(err, context.Canceled) {
				t.Fatalf("withRetryWith = %v, want context.Canceled", err)
			}
		case <-guard.C:
			t.Fatalf("withRetryWith did not stop within %v after attempt canceled ctx", retryTestHangGuard)
		}
		if got := calls.Load(); got != 1 {
			t.Fatalf("calls = %d, want 1", got)
		}
	})
}

func TestWithRetryNoSleepAfterFinalFailure(t *testing.T) {
	t.Parallel()

	t.Run("single attempt returns without sleeping", func(t *testing.T) {
		t.Parallel()
		var calls atomic.Int32
		done := make(chan error, 1)
		go func() {
			done <- withRetryWith(context.Background(), 1, retryTestLongPause, retrySleep, func() error {
				calls.Add(1)
				return errRetryTestTransient
			})
		}()

		guard := time.NewTimer(retryTestHangGuard)
		defer guard.Stop()
		select {
		case err := <-done:
			if !errors.Is(err, errRetryTestTransient) {
				t.Fatalf("withRetryWith = %v, want %v", err, errRetryTestTransient)
			}
		case <-guard.C:
			t.Fatalf("withRetryWith slept after final failed attempt (exceeded %v)", retryTestHangGuard)
		}
		if got := calls.Load(); got != 1 {
			t.Fatalf("calls = %d, want 1", got)
		}
	})

	t.Run("exhausted attempts sleep only between tries", func(t *testing.T) {
		t.Parallel()
		var sleeps []time.Duration
		calls := 0
		err := withRetryWith(context.Background(), kvRetryAttempts, kvRetryPause, func(_ context.Context, d time.Duration) error {
			sleeps = append(sleeps, d)
			return nil
		}, func() error {
			calls++
			return errRetryTestTransient
		})
		if !errors.Is(err, errRetryTestTransient) {
			t.Fatalf("withRetryWith = %v, want %v", err, errRetryTestTransient)
		}
		if calls != kvRetryAttempts {
			t.Fatalf("calls = %d, want %d", calls, kvRetryAttempts)
		}
		wantSleeps := []time.Duration{kvRetryPause, 2 * kvRetryPause}
		if !slices.Equal(sleeps, wantSleeps) {
			t.Fatalf("sleeps = %v, want %v", sleeps, wantSleeps)
		}
	})
}

func TestWithRetrySucceedsOnSubsequentAttempt(t *testing.T) {
	t.Parallel()

	t.Run("linear backoff then success", func(t *testing.T) {
		t.Parallel()
		var sleeps []time.Duration
		calls := 0
		err := withRetryWith(context.Background(), kvRetryAttempts, kvRetryPause, func(_ context.Context, d time.Duration) error {
			sleeps = append(sleeps, d)
			return nil
		}, func() error {
			calls++
			if calls < kvRetryAttempts {
				return errRetryTestTransient
			}
			return nil
		})
		if err != nil {
			t.Fatalf("withRetryWith = %v, want nil", err)
		}
		if calls != kvRetryAttempts {
			t.Fatalf("calls = %d, want %d", calls, kvRetryAttempts)
		}
		wantSleeps := []time.Duration{kvRetryPause, 2 * kvRetryPause}
		if !slices.Equal(sleeps, wantSleeps) {
			t.Fatalf("sleeps = %v, want %v", sleeps, wantSleeps)
		}
	})

	t.Run("default withRetry succeeds on second attempt", func(t *testing.T) {
		t.Parallel()
		calls := 0
		err := withRetry(context.Background(), kvRetryAttempts, func() error {
			calls++
			if calls == 1 {
				return errRetryTestTransient
			}
			return nil
		})
		if err != nil {
			t.Fatalf("withRetry = %v, want nil", err)
		}
		if calls != 2 {
			t.Fatalf("calls = %d, want 2", calls)
		}
	})
}

func TestWithRetryTerminalErrorsDoNotSleep(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name string
		err  error
	}{
		{name: "ErrFenced", err: fmt.Errorf("put: %w", ErrFenced)},
		{name: "ErrRecordChanged", err: fmt.Errorf("put: %w", ErrRecordChanged)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			var calls atomic.Int32
			done := make(chan error, 1)
			go func() {
				done <- withRetryWith(context.Background(), kvRetryAttempts, retryTestLongPause, retrySleep, func() error {
					calls.Add(1)
					return tc.err
				})
			}()

			guard := time.NewTimer(retryTestHangGuard)
			defer guard.Stop()
			select {
			case err := <-done:
				if !errors.Is(err, tc.err) {
					t.Fatalf("withRetryWith = %v, want %v", err, tc.err)
				}
			case <-guard.C:
				t.Fatalf("withRetryWith slept after %s (exceeded %v)", tc.name, retryTestHangGuard)
			}
			if got := calls.Load(); got != 1 {
				t.Fatalf("calls = %d, want 1", got)
			}
		})
	}
}
