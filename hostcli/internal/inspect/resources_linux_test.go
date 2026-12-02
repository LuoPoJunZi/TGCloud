package inspect

import (
	"bytes"
	"strings"
	"testing"
)

func TestInstallResourceLimitsPreserveShellThresholds(t *testing.T) {
	for _, test := range []struct {
		name, failure      string
		memoryKiB, freeKiB uint64
	}{
		{"one CPU at both minimums", "", 864 * 1024, 8_000_000},
		{"below minimum memory", "内存不足 864 MiB", 864*1024 - 1, 8_000_000},
		{"nominal 1 GiB VPS", "", 924 * 1024, 8_000_000},
		{"below minimum free disk", "可用空间不足", 1024 * 1024, 7_999_999},
	} {
		t.Run(test.name, func(t *testing.T) {
			var output bytes.Buffer
			disk := diskResources{total: 44_999_999 * 1024, available: test.freeKiB * 1024}
			err := checkInstallResourceLimits(1, test.memoryKiB, disk, &output)
			if test.failure == "" {
				if err != nil || !strings.Contains(output.String(), "低于推荐的 50GB") {
					t.Fatalf("small disk should warn at the available-space minimum: %v, %s", err, output.String())
				}
			} else if err == nil || !strings.Contains(err.Error(), test.failure) {
				t.Fatalf("want %q, got %v", test.failure, err)
			}
		})
	}
	for _, test := range []struct {
		name, failure string
		smallDisk     bool
		available     uint64
		space         upgradeBackupSpace
	}{
		{"small disk upgrade at 5 GiB", "", true, 5 * 1024 * 1024 * 1024, upgradeBackupSpace{}},
		{"small disk upgrade below 5 GiB", "不足 5 GiB", true, 5*1024*1024*1024 - 1, upgradeBackupSpace{}},
		{"small disk upgrade reserves backup need", "升级备份", true, 5 * 1024 * 1024 * 1024, upgradeBackupSpace{installNeed: 512 * 1024 * 1024}},
		{"small disk upgrade passes with backup need", "", true, 5*1024*1024*1024 + 512*1024*1024, upgradeBackupSpace{installNeed: 512 * 1024 * 1024}},
		{"separate data mount below snapshot need", "数据文件系统可用空间不足", true, 10 * 1024 * 1024 * 1024, upgradeBackupSpace{dataNeed: 96 * 1024, dataAvailable: 32 * 1024}},
		{"standard upgrade same mount below backup need", "8GB 及升级备份", false, minimumInstallFreeBytes, upgradeBackupSpace{installNeed: 512 * 1024 * 1024}},
		{"standard upgrade separate data mount below snapshot need", "数据文件系统可用空间不足", false, 10 * 1024 * 1024 * 1024, upgradeBackupSpace{dataNeed: 96 * 1024, dataAvailable: 32 * 1024}},
		{"separate backup filesystem below need", "备份文件系统可用空间不足", true, 6 * 1024 * 1024 * 1024, upgradeBackupSpace{installNeed: 256 * 1024 * 1024, backupNeed: 320 * 1024 * 1024, backupAvailable: 128 * 1024 * 1024}},
	} {
		t.Run(test.name, func(t *testing.T) {
			var output bytes.Buffer
			disk := diskResources{total: 20 * 1024 * 1024 * 1024, available: test.available}
			err := checkInstallResourceLimitsWithSpace(1, 1024*1024, disk, test.smallDisk, test.space, &output)
			if (test.failure == "" && err != nil) || (test.failure != "" && (err == nil || !strings.Contains(err.Error(), test.failure))) {
				t.Fatalf("want %q, got %v", test.failure, err)
			}
		})
	}
	const db = uint64(96 * 1024)
	installFS := diskResources{device: 1, available: 10 * 1024 * 1024 * 1024}
	dataFS := diskResources{device: 2, available: 32 * 1024}
	backupFS := diskResources{device: 3, available: 200 * 1024 * 1024}
	if got := computeUpgradeBackupSpace(db, upgradeConfigBackupBufferBytes, installFS, dataFS, installFS); got.dataNeed != db || got.dataAvailable != 32*1024 || got.installNeed != db+upgradeConfigBackupBufferBytes || got.backupNeed != 0 {
		t.Fatalf("separate data mount attribution mismatch: %+v", got)
	}
	if got := computeUpgradeBackupSpace(db, upgradeConfigBackupBufferBytes, installFS, dataFS, dataFS); got.installNeed != 0 || got.dataNeed != 2*db+upgradeConfigBackupBufferBytes || got.backupNeed != 0 {
		t.Fatalf("shared data+backup mount attribution mismatch: %+v", got)
	}
	if got := computeUpgradeBackupSpace(db, upgradeConfigBackupBufferBytes, installFS, dataFS, backupFS); got.installNeed != 0 || got.dataNeed != db || got.backupNeed != db+upgradeConfigBackupBufferBytes {
		t.Fatalf("three-mount attribution mismatch: %+v", got)
	}
}

func TestBackupSpaceCountsOnlySQLiteAfterConfigArchive(t *testing.T) {
	const db = uint64(96 * 1024)
	install := diskResources{device: 1}
	backup := diskResources{device: 2, available: db}
	before := computeUpgradeBackupSpace(db, upgradeConfigBackupBufferBytes, install, install, backup)
	after := computeUpgradeBackupSpace(db, 0, install, install, backup)
	if checkUpgradeBackupMounts(before, true) == nil || checkUpgradeBackupMounts(after, true) != nil {
		t.Fatalf("exact SQLite copy space should pass only after the archive: before=%+v after=%+v", before, after)
	}
	backup.available--
	after = computeUpgradeBackupSpace(db, 0, install, install, backup)
	if err := checkUpgradeBackupMounts(after, true); err == nil || !strings.Contains(err.Error(), "尚未停止原 Bot") {
		t.Fatalf("insufficient backup disk should block before stopping the Bot: %v", err)
	}
}

func TestMemoryProbeUsesAvailableEvenWhenItIsZero(t *testing.T) {
	const base = "MemTotal: 4096 kB\nMemFree: 1024 kB\nSwapTotal: 512 kB\n"
	for _, scenario := range []struct {
		stats     string
		available uint64
	}{
		{base + "MemAvailable: 0 kB\n", 0},
		{base, 1024},
	} {
		info, err := parseMemory(scenario.stats)
		if err != nil || info != (resourceMemory{4096, scenario.available, 512}) {
			t.Fatalf("memory=%+v, error=%v", info, err)
		}
	}
}
