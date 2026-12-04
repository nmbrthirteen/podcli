package main

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"podcli/internal/provision"
)

func TestIsMetaFlag(t *testing.T) {
	for _, tc := range []struct {
		args []string
		want bool
	}{
		{[]string{"--help"}, true},
		{[]string{"-h"}, true},
		{[]string{"--version"}, true},
		{[]string{"-v"}, true},
		{[]string{"process", "--help"}, true},
		{[]string{"process", "episode.mp4", "-h"}, true},
		{[]string{"process", "--version"}, true},
		{[]string{"process", "episode.mp4"}, false},
		{[]string{"process", "--json", "episode.mp4"}, false},
		{[]string{"process", "--", "--help"}, false},
		{[]string{}, false},
	} {
		if got := isMetaFlag(tc.args); got != tc.want {
			t.Errorf("isMetaFlag(%q) = %v, want %v", tc.args, got, tc.want)
		}
	}
}

func TestWantsRuntimeSkipsHelp(t *testing.T) {
	if !wantsRuntime([]string{"process", "episode.mp4"}) {
		t.Fatal("process should provision")
	}
	if !wantsRuntime([]string{"render", "clip.recipe.json"}) {
		t.Fatal("render should provision")
	}
	if !wantsRuntime([]string{"export", "clips", "--to", "all"}) {
		t.Fatal("export should provision")
	}
	if wantsRuntime([]string{"process", "--help"}) {
		t.Fatal("process --help must not provision")
	}
	if wantsRuntime([]string{"process", "episode.mp4", "-h"}) {
		t.Fatal("process ... -h must not provision")
	}
	if wantsRuntime([]string{"--help"}) {
		t.Fatal("top-level --help must not provision")
	}
	if wantsRuntime([]string{"config"}) {
		t.Fatal("config should not provision")
	}
	if !wantsRuntime(nil) {
		t.Fatal("bare podcli should provision")
	}
}

func TestHasFlag(t *testing.T) {
	if !hasFlag([]string{"process", "--version"}, "--version", "-v") {
		t.Fatal("expected --version")
	}
	if hasFlag([]string{"process", "--", "--version"}, "--version", "-v") {
		t.Fatal("-- after -- is a positional")
	}
}

func TestTranscribeModel(t *testing.T) {
	if got := transcribeModel([]string{"process", "episode.mp4"}); got != "small" {
		t.Fatalf("default model = %q, want small", got)
	}
	if got := transcribeModel([]string{"process", "episode.mp4", "--fast"}); got != "tiny" {
		t.Fatalf("fast model with unset language = %q, want tiny (multilingual, no language conditioning)", got)
	}
	if got := transcribeModel([]string{"process", "episode.mp4", "--fast", "--language", "en"}); got != "tiny.en" {
		t.Fatalf("fast english model = %q, want tiny.en", got)
	}
	if got := transcribeModel([]string{"process", "episode.mp4", "--fast", "--language", "ka"}); got != "tiny" {
		t.Fatalf("fast non-english model = %q, want tiny", got)
	}
	if got := transcribeModel([]string{"process", "episode.mp4", "--fast", "--language=ka"}); got != "tiny" {
		t.Fatalf("fast non-english model (= form) = %q, want tiny", got)
	}
}

func TestEnsureModelWithFallbackUsesBaseWhenSmallFails(t *testing.T) {
	home := t.TempDir()
	old, hadOld := os.LookupEnv("PODCLI_HOME")
	os.Setenv("PODCLI_HOME", home)
	t.Cleanup(func() {
		if hadOld {
			os.Setenv("PODCLI_HOME", old)
		} else {
			os.Unsetenv("PODCLI_HOME")
		}
	})
	basePath := provision.ModelPath("base")
	if err := os.MkdirAll(filepath.Dir(basePath), 0o755); err != nil {
		t.Fatalf("mkdir models dir: %v", err)
	}
	if err := os.WriteFile(basePath, []byte("base bytes"), 0o644); err != nil {
		t.Fatalf("seed base model: %v", err)
	}
	failing := func(string) (string, error) { return "", errors.New("offline") }

	got, err := ensureModelWithFallback("small", failing)
	if err != nil {
		t.Fatalf("expected a fallback to base, got error %v", err)
	}
	if got != basePath {
		t.Fatalf("fallback path = %q, want %q", got, basePath)
	}
	if _, err := ensureModelWithFallback("medium", failing); err == nil {
		t.Fatal("a non-default model must not fall back to base")
	}
}

func TestEnsureModelWithFallbackFailsWhenBaseIsMissing(t *testing.T) {
	home := t.TempDir()
	old, hadOld := os.LookupEnv("PODCLI_HOME")
	os.Setenv("PODCLI_HOME", home)
	t.Cleanup(func() {
		if hadOld {
			os.Setenv("PODCLI_HOME", old)
		} else {
			os.Unsetenv("PODCLI_HOME")
		}
	})
	failing := func(string) (string, error) { return "", errors.New("offline") }
	if _, err := ensureModelWithFallback("small", failing); err == nil {
		t.Fatal("expected the original error when base is not installed")
	}
}

func TestEnsureModelWithFallbackPassesThroughSuccess(t *testing.T) {
	ok := func(size string) (string, error) { return "/models/ggml-" + size + ".bin", nil }
	got, err := ensureModelWithFallback("small", ok)
	if err != nil || got != "/models/ggml-small.bin" {
		t.Fatalf("got %q, %v", got, err)
	}
}

func TestTranscribeEngineAssemblyAI(t *testing.T) {
	old, ok := os.LookupEnv("PODCLI_ENGINE")
	t.Cleanup(func() {
		if ok {
			os.Setenv("PODCLI_ENGINE", old)
		} else {
			os.Unsetenv("PODCLI_ENGINE")
		}
	})
	os.Unsetenv("PODCLI_ENGINE")
	if got := transcribeEngine([]string{"process", "episode.mp4", "--engine", "assemblyai"}); got != "assemblyai" {
		t.Fatalf("engine = %q, want assemblyai", got)
	}
}

func TestTranscribeEngineOmnilingual(t *testing.T) {
	old, ok := os.LookupEnv("PODCLI_ENGINE")
	t.Cleanup(func() {
		if ok {
			os.Setenv("PODCLI_ENGINE", old)
		} else {
			os.Unsetenv("PODCLI_ENGINE")
		}
	})
	os.Unsetenv("PODCLI_ENGINE")
	if got := transcribeEngine([]string{"process", "episode.mp4", "--engine", "omnilingual"}); got != "omnilingual" {
		t.Fatalf("engine = %q, want omnilingual", got)
	}
}

func TestSetupInterruptedAfterBackendOnly(t *testing.T) {
	home := t.TempDir()
	t.Setenv("PODCLI_HOME", home)
	t.Setenv("PODCLI_BACKEND", "")
	t.Setenv("PODCLI_PYTHON", "")
	chdirTemp(t)
	backendDir := filepath.Join(home, "runtime", "backend")
	if err := os.MkdirAll(backendDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(backendDir, "cli.py"), nil, 0o644); err != nil {
		t.Fatal(err)
	}

	if !setupInterrupted() {
		t.Fatal("a backend with no Python runtime and no completion stamp should count as interrupted")
	}
	if err := os.WriteFile(setupDoneStamp(), []byte("2.8.1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if setupInterrupted() {
		t.Fatal("a completed setup that skipped Python must not rerun on every command")
	}
}

func TestSetupNotInterruptedWithHermeticPython(t *testing.T) {
	home := t.TempDir()
	t.Setenv("PODCLI_HOME", home)
	t.Setenv("PODCLI_BACKEND", "")
	t.Setenv("PODCLI_PYTHON", "")
	chdirTemp(t)
	for _, f := range []string{filepath.Join("runtime", "backend", "cli.py"), filepath.Join("runtime", "python", "bin", "python3"), filepath.Join("runtime", "python", "python.exe")} {
		p := filepath.Join(home, f)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, nil, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if setupInterrupted() {
		t.Fatal("an install from before the stamp existed, with its Python runtime, must not rerun setup")
	}
}

// chdirTemp leaves any repo checkout, whose backend/ would otherwise win
// BackendRoot's working-directory search.
func chdirTemp(t *testing.T) {
	t.Helper()
	prev, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Chdir(t.TempDir()); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chdir(prev) })
}
