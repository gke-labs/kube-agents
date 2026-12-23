package gateway

import (
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/auditexport"
)

func TestFromEnvAuditExportDefaultsOff(t *testing.T) {
	setBaseEnv(t)

	cfg, err := FromEnv()
	if err != nil {
		t.Fatalf("FromEnv: %v", err)
	}
	if cfg.AuditExport {
		t.Fatal("AuditExport defaulted to true, want false")
	}
	if cfg.AuditDurable != auditexport.DefaultDurable {
		t.Fatalf("AuditDurable = %q, want %q", cfg.AuditDurable, auditexport.DefaultDurable)
	}
}

func TestFromEnvAuditExportOptInAndDurableValidation(t *testing.T) {
	cases := []struct {
		name        string
		exportEnv   string
		durableEnv  string
		wantEnabled bool
		wantDurable string
		wantErr     string
	}{
		{
			name:        "enabled with default durable",
			exportEnv:   "true",
			wantEnabled: true,
			wantDurable: auditexport.DefaultDurable,
		},
		{
			name:        "enabled with custom valid durable",
			exportEnv:   "true",
			durableEnv:  "audit-prod",
			wantEnabled: true,
			wantDurable: "audit-prod",
		},
		{
			name:       "invalid durable rejected",
			exportEnv:  "true",
			durableEnv: "audit.bad",
			wantErr:    EnvAuditDurable,
		},
		{
			name:       "relay durable collision rejected",
			exportEnv:  "true",
			durableEnv: relayDurable,
			wantErr:    relayDurable,
		},
		{
			name:       "bridge-platform durable collision rejected",
			exportEnv:  "true",
			durableEnv: bridgePlatformDurable,
			wantErr:    bridgePlatformDurable,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			setBaseEnv(t)
			t.Setenv(EnvAuditExport, tc.exportEnv)
			t.Setenv(EnvAuditDurable, tc.durableEnv)

			cfg, err := FromEnv()
			if tc.wantErr != "" {
				if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
					t.Fatalf("FromEnv err = %v, want substring %q", err, tc.wantErr)
				}
				return
			}
			if err != nil {
				t.Fatalf("FromEnv: %v", err)
			}
			if cfg.AuditExport != tc.wantEnabled || cfg.AuditDurable != tc.wantDurable {
				t.Fatalf("got (enabled=%v, durable=%q), want (%v, %q)", cfg.AuditExport, cfg.AuditDurable, tc.wantEnabled, tc.wantDurable)
			}
		})
	}
}
