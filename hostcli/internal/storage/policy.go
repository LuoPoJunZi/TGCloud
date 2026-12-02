package storage

import (
	"errors"
	"fmt"
	"math"
	"strconv"
	"strings"
)

const (
	GiB                 = 1024 * 1024 * 1024
	MinimumInstallMiB   = 864
	SmallDiskBudgetGiB  = 2
	SmallDiskReserveGiB = 3
	installHeadroomGiB  = 3
	storageTolerance    = 1e-9
)

// Resources is the existing resource observation, shared with the Python fallback.
type Resources struct {
	Architecture                  string `json:"architecture"`
	CPU                           int    `json:"cpu_cores"`
	MemoryTotal                   uint64 `json:"memory_total_bytes"`
	MemoryAvailable               uint64 `json:"memory_available_bytes"`
	Total                         uint64 `json:"storage_total_bytes"`
	Available                     uint64 `json:"storage_available_bytes"`
	Inodes                        uint64 `json:"inodes_total"`
	FreeInodes                    uint64 `json:"inodes_available"`
	Installed                     bool   `json:"install_present"`
	Downloads                     uint64 `json:"downloads_used_bytes"`
	DockerShared                  bool   `json:"docker_same_filesystem"`
	DockerAvailable               uint64 `json:"docker_storage_available_bytes"`
	DockerTotal                   uint64 `json:"docker_storage_total_bytes"`
	DockerInodes                  uint64 `json:"docker_inodes_total"`
	DockerFreeInodes              uint64 `json:"docker_inodes_available"`
	Fuse                          bool   `json:"fuse_available"`
	UpgradeBackupBytes            uint64 `json:"upgrade_backup_bytes,omitempty"`
	UpgradeDataNeedBytes          uint64 `json:"upgrade_data_need_bytes,omitempty"`
	UpgradeDataAvailableBytes     uint64 `json:"upgrade_data_available_bytes,omitempty"`
	UpgradeBackupFSNeedBytes      uint64 `json:"upgrade_backup_fs_need_bytes,omitempty"`
	UpgradeBackupFSAvailableBytes uint64 `json:"upgrade_backup_fs_available_bytes,omitempty"`
}

type Request struct {
	Resources    Resources `json:"resources"`
	RequiresFuse bool      `json:"requires_fuse"`
	Budget       float64   `json:"budget_gb"`
	Reserve      float64   `json:"reserve_gb"`
}

type Assessment struct {
	Safe     bool    `json:"safe"`
	Required float64 `json:"required_available_gb"`
	Reason   string  `json:"reason"`
}

type Plan struct {
	Key     string `json:"key"`
	Label   string `json:"label"`
	Budget  uint64 `json:"budget_gb"`
	Reserve uint64 `json:"reserve_gb"`
	Assessment
}

type Advice struct {
	Profile     string  `json:"performance_profile"`
	Preferred   *string `json:"preferred_key"`
	Balanced    Plan    `json:"balanced"`
	StreamFirst Plan    `json:"stream_first"`
}

func Decide(operation string, request Request) (any, error) {
	r := request.Resources
	if r.CPU < 1 || r.CPU > 4096 || r.MemoryTotal == 0 || r.MemoryAvailable > r.MemoryTotal ||
		r.Total == 0 || r.Available > r.Total || r.DockerTotal == 0 || r.DockerAvailable > r.DockerTotal {
		return nil, errors.New("VPS 资源探测结果不合理")
	}
	dockerHeadroom := 6.0
	if r.Installed {
		dockerHeadroom = 3
	}
	available, occupied := float64(r.Available)/GiB, float64(r.Downloads)/GiB
	blocker := storageBlocker(r, request.RequiresFuse, dockerHeadroom)
	switch operation {
	case "recommend":
		return recommendInstallStorage(r, available, occupied, blocker), nil
	case "assess":
		if !validStorageGB(request.Budget) || !validStorageGB(request.Reserve) {
			return nil, errors.New("请输入有限的正数 GB")
		}
		overhead := float64(installHeadroomGiB)
		minimumRequired := 8.0
		if r.Installed && IsSmallDiskStorage(request.Budget, request.Reserve) {
			overhead = 0
			minimumRequired = SmallDiskBudgetGiB + SmallDiskReserveGiB
		}
		required := max(minimumRequired, request.Reserve+overhead+max(0, request.Budget-occupied))
		if r.Installed {
			required += float64(r.UpgradeBackupBytes) / GiB
		}
		if blocker != "" {
			return Assessment{false, required, blocker}, nil
		}
		if r.Installed {
			if r.UpgradeDataNeedBytes > 0 && r.UpgradeDataAvailableBytes < r.UpgradeDataNeedBytes {
				return Assessment{false, required, "数据文件系统可用空间不足，无法安全创建升级前数据库快照"}, nil
			}
			if r.UpgradeBackupFSNeedBytes > 0 && r.UpgradeBackupFSAvailableBytes < r.UpgradeBackupFSNeedBytes {
				return Assessment{false, required, "备份文件系统可用空间不足，无法安全保存升级前数据库快照"}, nil
			}
		}
		if available+storageTolerance < required {
			return Assessment{false, required, fmt.Sprintf("当前配置至少需要 %.1fGB 可用空间，VPS 只有 %.1fGB", required, available)}, nil
		}
		return Assessment{true, required, "当前配置通过部署前容量校验"}, nil
	default:
		return nil, errors.New("未知的资源预算操作")
	}
}

func ParseStorageGB(raw string) (float64, bool) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" || strings.ContainsAny(trimmed, "xX_") {
		return 0, false
	}
	value, err := strconv.ParseFloat(trimmed, 64)
	if err != nil || math.IsNaN(value) || math.IsInf(value, 0) || !validStorageGB(value) {
		return 0, false
	}
	return value, true
}

func IsSmallDiskStorage(budget, reserve float64) bool {
	return validStorageGB(budget) &&
		math.Abs(reserve-SmallDiskReserveGiB) <= storageTolerance
}

func IsSmallDiskConfig(values map[string]string) bool {
	budget, okB := ParseStorageGB(values["LOCAL_TEMP_BUDGET_GB"])
	reserve, okR := ParseStorageGB(values["MIN_FREE_DISK_GB"])
	return okB && okR && IsSmallDiskStorage(budget, reserve)
}

func validStorageGB(value float64) bool {
	return value > 0 && value <= 100000
}

func storageBlocker(r Resources, requiresFuse bool, dockerHeadroom float64) string {
	switch r.Architecture {
	case "x86_64", "amd64", "aarch64", "arm64":
	default:
		return "当前 CPU 架构暂不支持：" + r.Architecture
	}
	if r.MemoryTotal < MinimumInstallMiB*1024*1024 {
		return fmt.Sprintf("VPS 总内存不足 %d MiB 安装门槛（当前 %d MiB）", MinimumInstallMiB, r.MemoryTotal/(1024*1024))
	}
	if requiresFuse && !r.Fuse {
		return "VPS 未提供 /dev/fuse，无法运行受管 CloudDrive2"
	}
	if lowInodes(r.Inodes, r.FreeInodes) {
		return "目标文件系统可用 inode 低于安全线"
	}
	if !r.DockerShared {
		available := float64(r.DockerAvailable) / GiB
		if available+storageTolerance < dockerHeadroom {
			return fmt.Sprintf("Docker 数据文件系统至少需要 %.0fGB 可用空间，当前只有 %.1fGB", dockerHeadroom, available)
		}
		if lowInodes(r.DockerInodes, r.DockerFreeInodes) {
			return "Docker 数据文件系统可用 inode 低于安全线"
		}
	}
	return ""
}

func lowInodes(total, available uint64) bool {
	return total != 0 && float64(available) < max(1000, math.Ceil(float64(total)*0.01))
}

func storagePerformance(r Resources) string {
	memory := float64(r.MemoryTotal) / GiB
	if float64(r.MemoryAvailable)/GiB < min(2, memory*0.25) {
		return "保守"
	}
	if r.CPU >= 4 && memory >= 7.5 {
		return "批量"
	}
	if r.CPU >= 2 && memory >= 3.5 {
		return "标准"
	}
	return "保守"
}

func recommendInstallStorage(r Resources, available, occupied float64, blocker string) Advice {
	total := float64(r.Total) / GiB
	pool := max(0, available-SmallDiskReserveGiB-installHeadroomGiB)
	makePlan := func(key, label string, rawBudget float64) Plan {
		budget := max(math.Ceil(occupied), math.Floor(rawBudget))
		required := SmallDiskReserveGiB + installHeadroomGiB + max(0, budget-occupied)
		plan := Plan{Key: key, Label: label, Budget: uint64(budget), Reserve: SmallDiskReserveGiB,
			Assessment: Assessment{Required: required}}
		switch {
		case blocker != "":
			plan.Reason = blocker
		case budget < 2:
			plan.Reason = "扣除磁盘保留线和安装余量后不足 2GB 本地任务预算"
		case available+storageTolerance < required:
			plan.Reason = fmt.Sprintf("至少需要 %.1fGB 可用空间", required)
		default:
			plan.Safe, plan.Reason = true, "满足任务预算、磁盘保留线和安装余量"
		}
		return plan
	}
	result := Advice{Profile: storagePerformance(r),
		StreamFirst: makePlan("stream_first", "流式优先", max(SmallDiskBudgetGiB, pool*.25)),
		Balanced:    makePlan("balanced", "均衡模式", pool),
	}
	preferStream := result.StreamFirst.Budget == result.Balanced.Budget ||
		(result.StreamFirst.Budget > SmallDiskBudgetGiB &&
			(result.Profile == "保守" || total < 50 || available < 40 || result.Balanced.Budget < 12))
	switch {
	case result.StreamFirst.Safe && preferStream:
		result.Preferred = &result.StreamFirst.Key
	case result.Balanced.Safe:
		result.Preferred = &result.Balanced.Key
	case result.StreamFirst.Safe:
		result.Preferred = &result.StreamFirst.Key
	}
	return result
}
