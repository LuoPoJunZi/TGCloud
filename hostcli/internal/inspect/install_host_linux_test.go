package inspect

import (
	"io"
	"strings"
	"testing"
)

func TestInstallPortRejectsDockerRangeAndHostListener(t *testing.T) {
	gateway := &gatewayContainer{Container: Container{State: "running"}}
	for _, test := range []struct {
		name, ports, listeners, want string
	}{
		{"owned gateway", "tgcloud-clouddrive2|127.0.0.1:19798->19798/tcp", "owned listener", ""},
		{"additional Docker range", "tgcloud-clouddrive2|127.0.0.1:19798->19798/tcp\nother|[::]:19797-19799->80-82/tcp", "", "其他容器"},
		{"foreign host process", "other|19798/tcp", "LISTEN 0 128 127.0.0.1:19798", "其他进程"},
	} {
		t.Run(test.name, func(t *testing.T) {
			docker := func(...string) ([]byte, error) { return []byte(test.ports), nil }
			err := checkInstallPort(gateway, docker, func() (string, error) { return test.listeners, nil })
			if (test.want == "" && err != nil) || (test.want != "" && (err == nil || !strings.Contains(err.Error(), test.want))) {
				t.Fatalf("want %q, got %v", test.want, err)
			}
		})
	}
}

func TestInstallDiskRecheckUsesActualDeviceAndInstallMode(t *testing.T) {
	const balancedConfig = "LOCAL_TEMP_BUDGET_GB=4\nMIN_FREE_DISK_GB=3\n"
	const smallDiskConfig = "LOCAL_TEMP_BUDGET_GB=2\nMIN_FREE_DISK_GB=3\n"
	const decimalSmallDiskConfig = "LOCAL_TEMP_BUDGET_GB=2.0\nMIN_FREE_DISK_GB=3.0\n"
	const scientificSmallDiskConfig = "LOCAL_TEMP_BUDGET_GB=2e0\nMIN_FREE_DISK_GB=3e0\n"
	for _, test := range []struct {
		name, config, want      string
		installFree, dockerFree uint64
		separate, installed     bool
		space                   upgradeBackupSpace
	}{
		{"balanced after dependency install", balancedConfig, "", 7 * 1024 * 1024, 7 * 1024 * 1024, false, false, upgradeBackupSpace{}},
		{"balanced below reserved and temporary space", balancedConfig, "不足 7 GiB", 7*1024*1024 - 1, 7*1024*1024 - 1, false, false, upgradeBackupSpace{}},
		{"shared filesystem", "", "", 8_000_000, 8_000_000, false, false, upgradeBackupSpace{}},
		{"small disk after dependency install", smallDiskConfig, "", 5 * 1024 * 1024, 5 * 1024 * 1024, false, false, upgradeBackupSpace{}},
		{"decimal small disk after dependency install", decimalSmallDiskConfig, "", 5 * 1024 * 1024, 5 * 1024 * 1024, false, false, upgradeBackupSpace{}},
		{"scientific small disk after dependency install", scientificSmallDiskConfig, "", 5 * 1024 * 1024, 5 * 1024 * 1024, false, false, upgradeBackupSpace{}},
		{"small disk below reserved and temporary space", smallDiskConfig, "不足 5 GiB", 5*1024*1024 - 1, 5*1024*1024 - 1, false, false, upgradeBackupSpace{}},
		{"small disk upgrade preserves 5 GiB floor", smallDiskConfig, "", 5 * 1024 * 1024, 5 * 1024 * 1024, false, true, upgradeBackupSpace{}},
		{"decimal small disk upgrade preserves 5 GiB floor", decimalSmallDiskConfig, "", 5 * 1024 * 1024, 5 * 1024 * 1024, false, true, upgradeBackupSpace{}},
		{"scientific small disk upgrade preserves 5 GiB floor", scientificSmallDiskConfig, "", 5 * 1024 * 1024, 5 * 1024 * 1024, false, true, upgradeBackupSpace{}},
		{"small disk upgrade below 5 GiB", smallDiskConfig, "不足 5 GiB", 5*1024*1024 - 1, 5*1024*1024 - 1, false, true, upgradeBackupSpace{}},
		{"small disk upgrade reserves backup need", smallDiskConfig, "升级备份", 5 * 1024 * 1024, 5 * 1024 * 1024, false, true, upgradeBackupSpace{installNeed: 128 * 1024 * 1024}},
		{"small disk upgrade passes with backup need", smallDiskConfig, "", 5*1024*1024 + 128*1024, 5*1024*1024 + 128*1024, false, true, upgradeBackupSpace{installNeed: 128 * 1024 * 1024}},
		{"separate data mount below snapshot need", smallDiskConfig, "数据文件系统", 10 * 1024 * 1024, 10 * 1024 * 1024, false, true, upgradeBackupSpace{dataNeed: 96 * 1024, dataAvailable: 32 * 1024}},
		{"separate backup mount below backup need", smallDiskConfig, "备份文件系统", 10 * 1024 * 1024, 10 * 1024 * 1024, false, true, upgradeBackupSpace{backupNeed: 96 * 1024, backupAvailable: 32 * 1024}},
		{"standard upgrade keeps 8 GB floor", "LOCAL_TEMP_BUDGET_GB=8\nMIN_FREE_DISK_GB=8\n", "不足 8GB", 5 * 1024 * 1024, 5 * 1024 * 1024, false, true, upgradeBackupSpace{}},
		{"standard upgrade reserves same disk backup space", "", "8GB 及升级备份", 8_000_000, 8_000_000, false, true, upgradeBackupSpace{installNeed: 1024 * 1024}},
		{"install disk low on upgrade", "", "安装文件系统可用空间不足", 7_999_999, 8_000_000, true, true, upgradeBackupSpace{}},
		{"Docker disk low on new install", "", "Docker 数据文件系统空间不足", 8_000_000, 5_999_999, true, false, upgradeBackupSpace{}},
		{"same Docker disk supports upgrade", "", "", 8_000_000, 5_999_999, true, true, upgradeBackupSpace{}},
		{"upgrade without gateway", "DEPLOY_CLOUDDRIVE2=false\r\n", "", 8_000_000, 2_000_000, true, true, upgradeBackupSpace{}},
	} {
		t.Run(test.name, func(t *testing.T) {
			install := diskResources{device: 1, available: test.installFree * 1024}
			docker := diskResources{device: 1, available: test.dockerFree * 1024}
			if test.separate {
				docker.device = 2
			}
			err := checkInstallDiskWithSpace(install, docker, test.installed, test.space, func() ([]byte, error) {
				return []byte(test.config), nil
			}, io.Discard)
			if (test.want == "" && err != nil) || (test.want != "" && (err == nil || !strings.Contains(err.Error(), test.want))) {
				t.Fatalf("want %q, got %v", test.want, err)
			}
		})
	}
}
