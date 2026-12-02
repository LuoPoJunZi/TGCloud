package inspect

import (
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"strings"

	"github.com/LuoPoJunZi/TGCloud/hostcli/internal/storage"
)

func CheckInstallHost(directory, config string, progress io.Writer) error {
	if err := checkInstallLayoutPath(directory); err != nil {
		return err
	}
	if _, err := DockerPreflight(false); err != nil {
		return err
	}
	compose, err := os.Lstat(filepath.Join(directory, "docker-compose.yml"))
	installed := err == nil && compose.Mode().IsRegular()
	if !installed && !errors.Is(err, os.ErrNotExist) {
		return errors.New("无法核实安装目录中的 Compose 文件")
	}
	gateway, err := checkInstallContainers(directory, installed, RunDocker)
	if err != nil {
		return err
	}
	if err := checkInstallPort(gateway, RunDocker, func() (string, error) {
		return resourceCommand("ss", "-H", "-ltn", "( sport = :19798 )")
	}); err != nil {
		return err
	}
	output, err := RunDocker("info", "--format", "{{.DockerRootDir}}")
	dockerRoot := strings.TrimSuffix(string(output), "\n")
	if err != nil || !filepath.IsAbs(dockerRoot) || strings.ContainsAny(dockerRoot, "\r\n\x00") {
		return errors.New("无法核实 Docker 数据目录")
	}
	installDisk, err := filesystem(directory)
	if err != nil {
		return errors.New("无法复核安装文件系统可用空间")
	}
	dockerDisk, err := filesystem(dockerRoot)
	if err != nil {
		return errors.New("无法复核 Docker 数据文件系统可用空间")
	}
	var space upgradeBackupSpace
	if installed {
		space, err = probeUpgradeBackupSpace(directory, upgradeBackupDir, installDisk, upgradeConfigBackupBufferBytes)
		if err != nil {
			return err
		}
	}
	return checkInstallDiskWithSpace(installDisk, dockerDisk, installed, space, func() ([]byte, error) {
		return readInstallConfig(config)
	}, progress)
}

func checkInstallContainers(directory string, installed bool, docker DockerRunner) (*gatewayContainer, error) {
	bot, err := findGatewayContainer(directory, botName, docker)
	if err != nil || (bot != nil && !installed) {
		return nil, fmt.Errorf("目标容器名 %s 的归属无法核实，请检查已有部署", botName)
	}
	gateway, err := findGatewayContainer(directory, gatewayName, docker)
	if err != nil || (gateway != nil && !installed) ||
		(bot != nil && gateway != nil && bot.Container.Project != gateway.Container.Project) {
		return nil, fmt.Errorf("目标容器名 %s 的归属无法核实，请检查已有部署", gatewayName)
	}
	return gateway, nil
}

func checkInstallPort(gateway *gatewayContainer, docker DockerRunner, listeners func() (string, error)) error {
	published, err := checkGatewayPort(gateway, docker)
	if err != nil || published {
		return err
	}
	output, err := listeners()
	if err != nil {
		return errors.New("无法核实宿主固定端口 19798 的监听状态")
	}
	if output != "" {
		return errors.New("固定端口 19798 已被其他进程占用，请核对宿主监听")
	}
	return nil
}

func checkInstallDisk(install, docker diskResources, installed bool, readConfig func() ([]byte, error), progress io.Writer) error {
	return checkInstallDiskWithSpace(install, docker, installed, upgradeBackupSpace{}, readConfig, progress)
}

func checkInstallDiskWithSpace(install, docker diskResources, installed bool, space upgradeBackupSpace, readConfig func() ([]byte, error), progress io.Writer) error {
	shared := install.device == docker.device
	config, err := readConfig()
	if err != nil {
		return err
	}
	values, err := parseDeploymentConfig(config)
	if err != nil {
		return err
	}
	floor, label := minimumInstallFreeBytes, "8GB"
	budget, budgetOK := storage.ParseStorageGB(values["LOCAL_TEMP_BUDGET_GB"])
	reserve, reserveOK := storage.ParseStorageGB(values["MIN_FREE_DISK_GB"])
	switch {
	case !installed && budgetOK && reserveOK && reserve >= storage.SmallDiskReserveGiB:
		requiredGiB := max(float64(smallDiskInstallFreeBytes)/storage.GiB, budget+reserve)
		floor = uint64(math.Ceil(requiredGiB * storage.GiB))
		label = fmt.Sprintf("%g GiB", requiredGiB)
	case storage.IsSmallDiskStorage(budget, reserve):
		floor, label = smallDiskInstallFreeBytes, "5 GiB"
	}
	if insufficientInstallSpace(install.available, floor, space.installNeed) {
		if space.installNeed > 0 {
			return fmt.Errorf("安装 Docker 后安装文件系统可用空间不足 %s 及升级备份预留，停止部署", label)
		}
		return fmt.Errorf("安装 Docker 后安装文件系统可用空间不足 %s，停止部署", label)
	}
	if installed {
		if space.dataNeed > 0 && space.dataAvailable < space.dataNeed {
			return errors.New("数据文件系统可用空间不足，停止部署")
		}
		if space.backupNeed > 0 && space.backupAvailable < space.backupNeed {
			return errors.New("备份文件系统可用空间不足，停止部署")
		}
	}
	if shared {
		return nil
	}
	minimum, withoutGateway := uint64(6_000_000), uint64(4_000_000)
	if installed {
		minimum, withoutGateway = 3_000_000, 2_000_000
	}
	if value := values["DEPLOY_CLOUDDRIVE2"]; value != "" && value != "true" {
		minimum = withoutGateway
	}
	available := docker.available / 1024
	fmt.Fprintf(progress, "[TGCloud] Docker 数据目录位于另一文件系统，可用约 %dMB\n", available/1024)
	if available < minimum {
		return errors.New("Docker 数据文件系统空间不足，无法安全构建和启动容器")
	}
	return nil
}
