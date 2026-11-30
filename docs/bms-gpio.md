# BMS 双电池 GPIO 服务

1.6.21 起，robopi-bms-gpio.service 开机启动，并替代、禁用
robopi-hw-test.service 和 robopi-sig-key.service。
不再使用 SIG 短按/长按控制这两个输出。

只读 /tmp/bms.sock，不访问串口、不发送 BMS 控制指令。
GPIO1_B0 和 GPIO0_C2 使用现有设备树的 gpio-leds 接口：
/sys/class/leds/dual_battery_b0/brightness 和 dual_battery_c2/brightness。
两个控制文件依次写入，不承诺硬件同时翻转。

| 事件 | 两个输出 |
| --- | --- |
| 服务启动 | B0 高，C2 低 |
| 完整有效帧 io_state=0x0010000A 或 0x0010000F | B0 高，C2 低 |
| 连续 N 个完整有效帧 io_state=0x00100000（N 见下文，默认 8） | B0 低，C2 低 |
| 其他有效 io_state（包括0x00000000） | B0 保持，C2 低 |
| 无效/坏帧（校验失败） | 输出不变，但清零关断计数 |
| socket EOF、连接失败或接收错误 | 高 |
| 没有数据、等待超时、仅收到部分帧 | 保持，不用超时判断断开 |
| 正常停止服务 | 保持最后电平 |

power_on 仅记录日志。连接恢复本身不改变输出，收到完整有效数据后按表处理。
仅改变 B0 的状态策略，SIG GPIO1_D5 的方向/复用不变，不增加 D0 或 D5 输出。
电池拔出但 BMS daemon 仍保持 socket 连接时，输出不会自动变高；
本服务只能检测 socket 通信断开，不能证明物理电池已拔出。
BMS 服务重启或异常退出也可能使输出变高。

要求已安装包含 io_state/power_on 的 packed 126 字节 BatteryStatus 版本。
旧版 121 字节协议不兼容；即使 BMS 包版本号同为1.4.3也不能混用。
启动前检查安装的头文件字段布局，不匹配则报错且不写 GPIO。
头文件与运行的 daemon 必须来自同一构建。协议本身无帧头/版本号。

检查：
```bash
systemctl status robopi-bms-gpio --no-pager
journalctl -u robopi-bms-gpio -n 30 --no-pager
cat /sys/class/leds/dual_battery_b0/brightness
cat /sys/class/leds/dual_battery_c2/brightness
```

GPIO LED 节点必须为 active-high，trigger 为 none。不要同时运行其他
写这些节点的脚本或硬件测试。真实电平需用万用表/示波器确认。
升级/首次启动会将 B0 设高、C2 设低；B0 仅在连续收到 N 个明确关机值 0x00100000
的有效帧后拉低（N 默认 8）。中间任何其他有效帧、无效/坏帧或 socket 断开都会重置计数
（宁可晚关断也不误关）。
请在允许切换电源控制信号时操作。

## 关断帧数动态调整

B0 关断所需的连续帧数 N 可运行时调整（默认 8，范围 1-60），优先级：
命令行 `--off-frames N` > 环境变量 `BMS_GPIO_OFF_FRAMES` > 内置默认 8。

```bash
# 方式一：改环境变量配置文件（systemd 服务读取），改完重启服务
sudo sed -i 's/^BMS_GPIO_OFF_FRAMES=.*/BMS_GPIO_OFF_FRAMES=8/' /etc/default/robopi-bms-gpio
sudo systemctl restart robopi-bms-gpio

# 方式二：手动运行时指定
sudo ${ROBOOS_PREFIX:-/opt/roboparty}/bin/robopi-bms-gpio --off-frames 8

# 启动日志会打印实际生效值与来源
journalctl -u robopi-bms-gpio -n 5 --no-pager   # off_frames_required=8 (from environment ...)
```

N 越大，误关断风险越低，但对大电池掉线的反应越慢；帧率约为每秒数帧，
N=8 时大约需要 2 秒左右完成关断判定。

目标镜像可能使用 ext4 commit=600。手动部署后必须执行 sudo sync 并等待返回，
再进行断电测试；包安装脚本也会在切换 GPIO 服务前执行 sync。
建议先用 sudo reboot 验证自启动，而不是直接拔电池。
