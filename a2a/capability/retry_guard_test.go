package capability

import (
	"context"
	"errors"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// A read retried after a connection drop goes through the same header check
// as a first read: an entry a minter did not write is refused on the retry.
func TestARetriedReadIsCheckedLikeAFirstRead(t *testing.T) {
	srv, err := natsserver.NewServer(&natsserver.Options{
		Host: "127.0.0.1", Port: -1, JetStream: true, StoreDir: t.TempDir(), NoLog: true, NoSigs: true,
	})
	if err != nil {
		t.Fatalf("new server: %v", err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats server not ready")
	}
	t.Cleanup(func() {
		srv.Shutdown()
		srv.WaitForShutdown()
	})
	directNC, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatalf("direct connect: %v", err)
	}
	t.Cleanup(directNC.Close)
	directJS, err := jetstream.New(directNC)
	if err != nil {
		t.Fatalf("direct jetstream: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	if _, err := directJS.CreateKeyValue(ctx, jetstream.KeyValueConfig{Bucket: Bucket, History: 1}); err != nil {
		t.Fatalf("create cap bucket: %v", err)
	}
	msg := nats.NewMsg(Subject("unminted"))
	msg.Data = []byte(`{"tier":"developer-team"}`)
	msg.Header.Set("X-Not-A-Minter", "1")
	ack, err := directJS.PublishMsg(ctx, msg)
	if err != nil {
		t.Fatalf("publish: %v", err)
	}

	proxyURL, dropped := dropOnceProxy(t, srv.ClientURL(), []byte(".GET."+Stream))
	storeNC, err := nats.Connect(proxyURL, nats.ReconnectWait(50*time.Millisecond), nats.ReconnectJitter(0, 0), nats.MaxReconnects(-1))
	if err != nil {
		t.Fatalf("store connect: %v", err)
	}
	t.Cleanup(storeNC.Close)
	storeJS, err := jetstream.New(storeNC)
	if err != nil {
		t.Fatalf("store jetstream: %v", err)
	}
	store, err := NewStore(ctx, storeJS)
	if err != nil {
		t.Fatalf("NewStore: %v", err)
	}
	if _, err := store.GetRevision(ctx, "unminted", ack.Sequence); !errors.Is(err, ErrNotMinted) {
		t.Fatalf("a retried read of an entry a minter did not write returned %v, want ErrNotMinted", err)
	}
	if dropped.Load() != 1 {
		t.Fatalf("the proxy dropped %d gets, want 1, so the read was not retried", dropped.Load())
	}
}
