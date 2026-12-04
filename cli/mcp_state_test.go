package main

import (
	"os"
	"path/filepath"
	"runtime"
	"testing"
	"time"
)

func fakeAgentCLI(t *testing.T, script string) string {
	t.Helper()
	if runtime.GOOS == "windows" {
		t.Skip("fake agent CLIs are shell scripts")
	}
	path := filepath.Join(t.TempDir(), "agent")
	if err := os.WriteFile(path, []byte("#!/bin/sh\n"+script+"\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestMCPGetState(t *testing.T) {
	previous := mcpProbeTimeout
	mcpProbeTimeout = 3 * time.Second
	t.Cleanup(func() { mcpProbeTimeout = previous })
	self := "/opt/podcli/bin/podcli"

	for _, tc := range []struct {
		name   string
		script string
		want   mcpState
	}{
		{"registered to this binary", "echo 'Command: " + self + "'", mcpRegistered},
		{"registered elsewhere", "echo 'Command: /old/podcli'", mcpMissing},
		{"not registered", "echo 'No MCP server named podcli'; exit 1", mcpMissing},
		{"never answers", "sleep 10", mcpUnknown},
		{"child holds the pipe open", "echo 'Command: " + self + "'; sleep 10 &", mcpUnknown},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := mcpGetState(fakeAgentCLI(t, tc.script), self); got != tc.want {
				t.Fatalf("mcpGetState() = %v, want %v", got, tc.want)
			}
		})
	}
}
