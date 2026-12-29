package uninstall

import (
	"bytes"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/LuoPoJunZi/TGCloud/hostcli/internal/hostutil"
	"github.com/LuoPoJunZi/TGCloud/hostcli/internal/inspect"
)

func TestBuildPlanAndRejectExternalWebDAVOrMounts(t *testing.T) {
	prevUID := hostutil.ManagedOwnerUID
	hostutil.ManagedOwnerUID = uint32(os.Geteuid())
	t.Cleanup(func() { hostutil.ManagedOwnerUID = prevUID })

	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	paths := Paths{
		InstallDir:     filepath.Join(root, "tgcloud"),
		BackupDir:      filepath.Join(root, "tgcloud-backups"),
		ProxyRoot:      filepath.Join(root, "tgcloud-proxy"),
		ProxyBackupDir: filepath.Join(root, "tgcloud-proxy-backups"),
		LANRoot:        filepath.Join(root, "tgcloud-lan"),
		WebDAVRoot:     filepath.Join(root, "tgcloud-webdav"),
		LockRoot:       filepath.Join(root, "tgcloud-cli-locks"),
		CLIRoot:        filepath.Join(root, "tgcloud-cli"),
		CLICommand:     filepath.Join(root, "tgcloud-bin"),
	}
	if err := os.MkdirAll(paths.InstallDir, 0700); err != nil {
		t.Fatal(err)
	}
	marker := `{"schema":1,"owner":"tgcloud.local-source","project":"tgcloud","mode":"shell","edition":"clouddrive2","state":"ready","version":"0.0.8"}`
	if err := os.WriteFile(filepath.Join(paths.InstallDir, "tgcloud-source.json"), []byte(marker), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(paths.BackupDir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(paths.BackupDir, "config-abcd1234.tar.gz"), []byte("bak"), 0600); err != nil {
		t.Fatal(err)
	}

	botID := strings.Repeat("a", 64)
	gwID := strings.Repeat("b", 64)
	netID := strings.Repeat("c", 64)

	bot := DockerContainer{
		ID: botID, Name: "/" + inspect.BotName, Running: true,
		Labels: map[string]string{
			composeLabel + "project":              "tgcloud",
			composeLabel + "service":              inspect.BotName,
			composeLabel + "project.working_dir":  paths.InstallDir,
			composeLabel + "project.config_files": filepath.Join(paths.InstallDir, "docker-compose.yml"),
		},
		Mounts: []DockerMount{
			{Type: "bind", Source: filepath.Join(paths.InstallDir, "data"), Destination: "/data"},
			{Type: "bind", Source: filepath.Join(paths.InstallDir, "downloads"), Destination: "/downloads"},
			{Type: "bind", Source: filepath.Join(paths.InstallDir, "logs"), Destination: "/logs"},
			{Type: "bind", Source: filepath.Join(paths.InstallDir, "config"), Destination: "/config"},
		},
	}
	gw := DockerContainer{
		ID: gwID, Name: "/" + inspect.GatewayName, Running: true,
		Labels: map[string]string{
			composeLabel + "project":              "tgcloud",
			composeLabel + "service":              "clouddrive2",
			composeLabel + "project.working_dir":  paths.InstallDir,
			composeLabel + "project.config_files": filepath.Join(paths.InstallDir, "docker-compose.yml"),
		},
		Mounts: []DockerMount{
			{Type: "bind", Source: filepath.Join(paths.InstallDir, "clouddrive/config"), Destination: "/Config"},
			{Type: "bind", Source: filepath.Join(paths.InstallDir, "clouddrive/mounts"), Destination: "/CloudNAS"},
		},
	}
	net := DockerNetwork{
		ID: netID, Name: dockerNetwork, Driver: "bridge",
		Labels: map[string]string{
			composeLabel + "project": "tgcloud",
			composeLabel + "network": dockerNetwork,
		},
		Containers: map[string]interface{}{botID: map[string]any{}, gwID: map[string]any{}},
	}
	docker := func(args ...string) ([]byte, error) {
		switch {
		case args[0] == "ps":
			return []byte(botID + "\n" + gwID + "\n"), nil
		case args[0] == "container" && args[1] == "inspect":
			a, _ := json.Marshal(bot)
			b, _ := json.Marshal(gw)
			return append(append(a, '\n'), b...), nil
		case args[0] == "network" && args[1] == "ls":
			return []byte(netID + "\n"), nil
		case args[0] == "network" && args[1] == "inspect":
			return json.Marshal(net)
		default:
			t.Fatalf("unexpected docker call: %v", args)
			return nil, nil
		}
	}
	noMounts := func() ([]string, error) { return []string{"/"}, nil }

	plan, err := BuildPlan(paths, Options{PurgeData: true, PurgeBackups: true}, docker, noMounts)
	if err != nil {
		t.Fatalf("BuildPlan failed: %v", err)
	}
	if !slices.Equal(plan.Summary.Containers, []string{inspect.GatewayName, inspect.BotName}) ||
		!slices.Equal(plan.Summary.Networks, []string{dockerNetwork}) ||
		!slices.Equal(plan.Summary.BackupDirs, []string{paths.BackupDir}) ||
		plan.Summary.PlanDigest == "" {
		t.Fatalf("unexpected plan summary: %+v", plan.Summary)
	}
	var preview bytes.Buffer
	WritePreview(plan, &preview)
	if !strings.Contains(preview.String(), "TGCloud 卸载计划") || !strings.Contains(preview.String(), paths.BackupDir) {
		t.Fatalf("unexpected preview: %q", preview.String())
	}

	// Active mountpoint under install dir must be rejected.
	fuseMounts := func() ([]string, error) {
		return []string{"/", filepath.Join(paths.InstallDir, "clouddrive/mounts/cloud")}, nil
	}
	if _, err := BuildPlan(paths, Options{PurgeData: true, PurgeBackups: true}, docker, fuseMounts); err == nil {
		t.Fatal("expected BuildPlan to reject active FUSE mountpoint under install dir")
	}

	// Keep-data still changes the proxy route files, so those mounts also block preflight.
	if err := os.MkdirAll(filepath.Join(paths.ProxyRoot, "state"), 0700); err != nil {
		t.Fatal(err)
	}
	routeState := filepath.Join(paths.ProxyRoot, "state", "domains.json")
	if err := os.WriteFile(routeState, []byte("{\"version\":1,\"project\":\"tgcloud\",\"domains\":{\"clouddrive2\":{\"domain\":\"a.example.com\"}}}"), 0600); err != nil {
		t.Fatal(err)
	}
	mountedRoute := func() ([]string, error) { return []string{"/", routeState}, nil }
	if _, err := BuildPlan(paths, Options{}, docker, mountedRoute); err == nil || !strings.Contains(err.Error(), "挂载点") {
		t.Fatalf("expected keep-data preflight to reject mounted route state, got: %v", err)
	}

	// External WebDAV config must block uninstall.
	if err := os.MkdirAll(filepath.Join(paths.WebDAVRoot, "clouddrive2"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(paths.WebDAVRoot, "clouddrive2/config.json"), []byte("{}"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := BuildPlan(paths, Options{PurgeData: true, PurgeBackups: true}, docker, noMounts); err == nil || !strings.Contains(err.Error(), "外部 WebDAV") {
		t.Fatalf("expected external webdav block, got: %v", err)
	}
}

func TestUninstallArgsAndKeepDataRouteCleanup(t *testing.T) {
	if _, _, err := parseUninstallArgs("run", []string{"--yes"}); err == nil || !strings.Contains(err.Error(), "--keep-data") {
		t.Fatalf("expected explicit mode error for run --yes, got: %v", err)
	}
	if _, _, err := parseUninstallArgs("run", []string{"--yes", "--keep-data", "--purge-all"}); err == nil {
		t.Fatal("expected conflicting mode flags to fail")
	}
	if opts, _, err := parseUninstallArgs("check", nil); err != nil || !opts.PurgeData || !opts.PurgeBackups {
		t.Fatalf("expected check without mode flag to preserve default preview, got %+v err=%v", opts, err)
	}

	prevUID := hostutil.ManagedOwnerUID
	hostutil.ManagedOwnerUID = uint32(os.Geteuid())
	t.Cleanup(func() { hostutil.ManagedOwnerUID = prevUID })

	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	regularFile := filepath.Join(root, "not-a-dir")
	if err := os.WriteFile(regularFile, []byte("x"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := checkedPath(regularFile); err == nil {
		t.Fatal("expected checkedPath to reject a regular file target")
	}

	proxyRoot := filepath.Join(root, "tgcloud-proxy")
	for _, sub := range []string{"state", "nginx/conf.d", "certbot/status"} {
		if err := os.MkdirAll(filepath.Join(proxyRoot, sub), 0700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(proxyRoot, "state/domains.json"), []byte(`{"version":1,"project":"tgcloud","domains":{"clouddrive2":{"domain":"a.example.com"}}}`), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(proxyRoot, "nginx/conf.d/20-clouddrive2.conf"), []byte("server {}"), 0644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(proxyRoot, "docker-compose.yml"), []byte("services: {}\n"), 0644); err != nil {
		t.Fatal(err)
	}
	files, err := keepDataRouteFiles(proxyRoot)
	if err != nil {
		t.Fatal(err)
	}
	statePath := filepath.Join(proxyRoot, "state", "domains.json")
	initialState, err := os.ReadFile(statePath)
	if err != nil {
		t.Fatal(err)
	}
	routePath := filepath.Join(proxyRoot, "nginx", "conf.d", "20-clouddrive2.conf")
	injected := errors.New("domain state publication failed")
	failState := func(from, to string) error {
		if to == statePath {
			return injected
		}
		return os.Rename(from, to)
	}
	if err := clearProxyRoutesOnKeepData(files, failState); !errors.Is(err, injected) {
		t.Fatalf("expected state publication failure, got %v", err)
	}
	if body, err := os.ReadFile(statePath); err != nil || !bytes.Equal(body, initialState) {
		t.Fatalf("original state was not restored: %v", err)
	}
	if body, err := os.ReadFile(routePath); err != nil || string(body) != "server {}" {
		t.Fatalf("original route was not restored: %v", err)
	}
	if _, err := os.Lstat(filepath.Join(proxyRoot, "nginx", "conf.d", "00-default.conf")); !os.IsNotExist(err) {
		t.Fatalf("new default config survived rollback: %v", err)
	}
	if err := clearProxyRoutesOnKeepData(files, os.Rename); err != nil {
		t.Fatalf("clearProxyRoutesOnKeepData failed: %v", err)
	}
	state, present, err := readProxyState(proxyRoot)
	if err != nil || !present || len(state.Domains) != 0 {
		t.Fatalf("expected empty proxy domains after keep-data cleanup, got %+v present=%v err=%v", state, present, err)
	}
	if _, err := os.Lstat(filepath.Join(proxyRoot, "nginx/conf.d/20-clouddrive2.conf")); !os.IsNotExist(err) {
		t.Fatalf("expected route conf removed, err=%v", err)
	}
	composeTarget := filepath.Join(proxyRoot, "docker-compose.yml")
	if err := safeDeleteTree(composeTarget, []string{composeTarget}, func() ([]string, error) { return []string{"/"}, nil }); err != nil {
		t.Fatalf("safeDeleteTree failed on regular file target: %v", err)
	}
}

func TestVerifyCoreIdentityAllowsOnlyReadOnlyMonitorMounts(t *testing.T) {
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	installDir := filepath.Join(root, "tgcloud")
	for _, rel := range []string{"clouddrive/config/temp", "clouddrive/config/log"} {
		if err := os.MkdirAll(filepath.Join(installDir, filepath.FromSlash(rel)), 0700); err != nil {
			t.Fatal(err)
		}
	}
	ro := false
	rw := true
	baseMounts := []DockerMount{
		{Type: "bind", Source: filepath.Join(installDir, "data"), Destination: "/data"},
		{Type: "bind", Source: filepath.Join(installDir, "downloads"), Destination: "/downloads"},
		{Type: "bind", Source: filepath.Join(installDir, "logs"), Destination: "/logs"},
		{Type: "bind", Source: filepath.Join(installDir, "config"), Destination: "/config"},
	}
	bot := DockerContainer{
		ID: strings.Repeat("a", 64), Name: "/" + inspect.BotName, Running: true,
		Labels: map[string]string{
			composeLabel + "project":              "tgcloud",
			composeLabel + "service":              inspect.BotName,
			composeLabel + "project.working_dir":  installDir,
			composeLabel + "project.config_files": filepath.Join(installDir, "docker-compose.yml"),
		},
		Mounts: append(append([]DockerMount{}, baseMounts...),
			DockerMount{Type: "bind", Source: filepath.Join(installDir, "clouddrive/config/temp"), Destination: "/gateway-temp", RW: &ro},
			DockerMount{Type: "bind", Source: filepath.Join(installDir, "clouddrive/config/log"), Destination: "/gateway-log", RW: &ro},
		),
	}
	if _, err := verifyCoreIdentity(installDir, inspect.BotName, bot); err != nil {
		t.Fatalf("expected RO monitor mounts to be accepted, got: %v", err)
	}
	bot.Mounts[len(bot.Mounts)-1].RW = &rw
	if _, err := verifyCoreIdentity(installDir, inspect.BotName, bot); err == nil || !strings.Contains(err.Error(), "只读") {
		t.Fatalf("expected RW monitor mount to be rejected, got: %v", err)
	}
	bot.Mounts[len(bot.Mounts)-1].RW = nil
	if _, err := verifyCoreIdentity(installDir, inspect.BotName, bot); err == nil || !strings.Contains(err.Error(), "只读") {
		t.Fatalf("expected unspecified RW monitor mount to be rejected, got: %v", err)
	}
}
