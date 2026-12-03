package storage

import (
	"strings"
	"testing"
)

func TestInstallerStorageRecommendsNewBudgetsAndPreservesExistingUpgrade(t *testing.T) {
	r := Resources{Architecture: "x86_64", CPU: 2, MemoryTotal: 4 * GiB,
		MemoryAvailable: 3 * GiB, Total: 39 * GiB, Available: 36 * GiB,
		DockerTotal: 39 * GiB, DockerAvailable: 36 * GiB, DockerShared: true, Fuse: true}
	request := Request{Resources: r, RequiresFuse: true}
	value, err := Decide("recommend", request)
	if err != nil {
		t.Fatal(err)
	}
	small := value.(Advice)
	if small.Preferred == nil || *small.Preferred != "balanced" || small.StreamFirst.Budget != 7 ||
		small.Balanced.Budget != 30 || small.StreamFirst.Reserve != 3 {
		t.Fatalf("39GiB recommendation: %#v", small)
	}

	for _, test := range []struct {
		free, balanced, stream uint64
		preferred              string
	}{
		{8, 2, 2, "stream_first"},
		{10, 4, 2, "balanced"},
		{15, 9, 2, "balanced"},
		{18, 12, 3, "balanced"},
	} {
		request.Resources.CPU, request.Resources.MemoryTotal, request.Resources.MemoryAvailable = 1, GiB, GiB/2
		request.Resources.Total, request.Resources.Available = 20*GiB, test.free*GiB
		request.Resources.DockerTotal, request.Resources.DockerAvailable = 20*GiB, test.free*GiB
		value, err := Decide("recommend", request)
		if err != nil {
			t.Fatal(err)
		}
		lowDisk := value.(Advice)
		if lowDisk.Preferred == nil || *lowDisk.Preferred != test.preferred ||
			lowDisk.Balanced.Budget != test.balanced || lowDisk.StreamFirst.Budget != test.stream ||
			lowDisk.Balanced.Reserve != 3 || lowDisk.Balanced.Required != float64(test.free) {
			t.Fatalf("%d GiB free recommendation: %#v", test.free, lowDisk)
		}
	}

	r.Total, r.Available = 200*GiB, 180*GiB
	request.Resources = r
	value, err = Decide("recommend", request)
	if err != nil {
		t.Fatal(err)
	}
	large := value.(Advice)
	if large.Preferred == nil || *large.Preferred != "balanced" || large.Balanced.Budget != 174 || large.Balanced.Reserve != 3 {
		t.Fatalf("200GiB recommendation: %#v", large)
	}

	r.Installed, r.Available, r.Downloads = true, 13*GiB, 7*GiB
	r.CPU, r.MemoryTotal, r.MemoryAvailable = 1, GiB, GiB/2
	request = Request{Resources: r, RequiresFuse: true, Budget: 8.5, Reserve: 8.5}
	value, err = Decide("assess", request)
	if err != nil || value != (Assessment{true, 13, "当前配置通过部署前容量校验"}) {
		t.Fatalf("existing occupied downloads or decimal budget changed: %#v, %v", value, err)
	}
	request.Resources.DockerShared = false
	request.Resources.DockerAvailable = 2 * GiB
	value, err = Decide("assess", request)
	if err != nil || value != (Assessment{false, 13, "Docker 数据文件系统至少需要 3GB 可用空间，当前只有 2.0GB"}) {
		t.Fatalf("separate Docker filesystem or upgrade margin changed: %#v, %v", value, err)
	}
}

func TestSmallDiskInstallStorage(t *testing.T) {
	request := Request{
		Resources: Resources{Architecture: "x86_64", CPU: 1, MemoryTotal: GiB,
			MemoryAvailable: GiB / 2, Total: 20 * GiB, Available: 8 * GiB,
			DockerTotal: 20 * GiB, DockerAvailable: 8 * GiB, DockerShared: true, Fuse: true},
		RequiresFuse: true, Budget: 2, Reserve: 3,
	}
	for _, test := range []struct {
		name                             string
		memory, available, download, bak uint64
		budget, reserve                  float64
		installed, safe                  bool
		wantRequired                     float64
	}{
		{"at minimums", 864 * 1024 * 1024, 8 * GiB, 0, 0, 2, 3, false, true, 8},
		{"fresh balanced at 10 GiB", GiB, 10 * GiB, 0, 0, 4, 3, false, true, 10},
		{"balanced upgrade includes remaining budget and backup", GiB, 8 * GiB, 0, GiB, 4, 3, true, true, 8},
		{"below memory minimum", 864*1024*1024 - 1024, 8 * GiB, 0, 0, 2, 3, false, false, 8},
		{"nominal 1 GiB VPS", 924 * 1024 * 1024, 13*GiB + GiB/2, 0, 0, 2, 3, false, true, 8},
		{"below disk minimum", GiB, 8*GiB - 1024*1024, 0, 0, 2, 3, false, false, 8},
		{"upgrade at 5 GiB", GiB, 5 * GiB, 0, 0, 2, 3, true, true, 5},
		{"upgrade decimal 2.0/3.0 at 5 GiB", GiB, 5 * GiB, 0, 0, 2.0, 3.0, true, true, 5},
		{"upgrade below 5 GiB", GiB, 5*GiB - 1024*1024, 0, 0, 2, 3, true, false, 5},
		{"upgrade with occupied downloads preserves 5 GiB floor", GiB, 5 * GiB, 2 * GiB, 0, 2, 3, true, true, 5},
		{"upgrade adds database snapshot backup need", GiB, 6 * GiB, 0, GiB, 2, 3, true, true, 6},
		{"upgrade fails without backup space", GiB, 5 * GiB, 0, GiB, 2, 3, true, false, 6},
		{"standard upgrade fails without backup space", GiB, 9 * GiB, 0, 2 * GiB, 3, 2, true, false, 10},
		{"standard upgrade passes with backup space", GiB, 10 * GiB, 0, 2 * GiB, 3, 2, true, true, 10},
	} {
		t.Run(test.name, func(t *testing.T) {
			request.Budget, request.Reserve = test.budget, test.reserve
			request.Resources.MemoryTotal = test.memory
			request.Resources.Available = test.available
			request.Resources.Downloads = test.download
			request.Resources.UpgradeBackupBytes = test.bak
			request.Resources.UpgradeDataNeedBytes = 0
			request.Resources.UpgradeDataAvailableBytes = 0
			request.Resources.UpgradeBackupFSNeedBytes = 0
			request.Resources.UpgradeBackupFSAvailableBytes = 0
			request.Resources.Installed = test.installed
			value, err := Decide("assess", request)
			if err != nil {
				t.Fatal(err)
			}
			got := value.(Assessment)
			if got.Safe != test.safe || got.Required != test.wantRequired {
				t.Fatalf("want %.0f GiB and safe=%v, got %#v", test.wantRequired, test.safe, got)
			}
		})
	}
	for _, test := range []struct {
		name                    string
		dataNeed, dataAvail     uint64
		backupNeed, backupAvail uint64
		safe                    bool
		wantReason              string
	}{
		{"separate data mount below snapshot need", 96 * 1024, 32 * 1024, 0, 0, false, "数据文件系统可用空间不足"},
		{"separate data mount satisfies snapshot need", 96 * 1024, 128 * 1024, 0, 0, true, ""},
		{"separate backup mount below backup need", 0, 0, 128 * 1024, 64 * 1024, false, "备份文件系统可用空间不足"},
	} {
		t.Run(test.name, func(t *testing.T) {
			r := request
			r.Budget, r.Reserve = 2, 3
			r.Resources.MemoryTotal = GiB
			r.Resources.Available = 10 * GiB
			r.Resources.Installed = true
			r.Resources.UpgradeBackupBytes = 0
			r.Resources.UpgradeDataNeedBytes = test.dataNeed
			r.Resources.UpgradeDataAvailableBytes = test.dataAvail
			r.Resources.UpgradeBackupFSNeedBytes = test.backupNeed
			r.Resources.UpgradeBackupFSAvailableBytes = test.backupAvail
			value, err := Decide("assess", r)
			if err != nil {
				t.Fatal(err)
			}
			got := value.(Assessment)
			if got.Safe != test.safe || (test.wantReason != "" && !strings.Contains(got.Reason, test.wantReason)) {
				t.Fatalf("want safe=%v reason~=%q, got %#v", test.safe, test.wantReason, got)
			}
		})
	}
	for _, cfg := range []struct {
		budget, reserve string
		want            bool
	}{
		{"2", "3", true},
		{"2.0", "3.0", true},
		{" 2.00 ", " 3.00 ", true},
		{"2e0", "3e0", true},
		{"2.0000000005", "2.9999999995", true},
		{"0", "3", false},
		{"2", "3.0000000015", false},
		{"2E0", "3E0", true},
		{"20e-1", "30e-1", true},
		{"+2.0", "+3.0", true},
		{".2e1", ".3e1", true},
		{"0x1p1", "3", false},
		{"2_0", "3", false},
		{"4", "3.0", true},
		{"bad", "3", false},
	} {
		got := IsSmallDiskConfig(map[string]string{
			"LOCAL_TEMP_BUDGET_GB": cfg.budget,
			"MIN_FREE_DISK_GB":     cfg.reserve,
		})
		if got != cfg.want {
			t.Fatalf("IsSmallDiskConfig(%q,%q)=%v, want %v", cfg.budget, cfg.reserve, got, cfg.want)
		}
	}
}
