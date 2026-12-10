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
| 完整有效帧 io_state=0x0010000F（正常放电） | B0 高，C2 低；建立关机签名上下文 |
| 完整有效帧 io_state=0x0010000A | B0 高，C2 低；签名中断 |
| 完整有效帧 io_state=0x00100005 且前见 0x0010000F（F→5 签名成立） | B0 保持，C2 低；armed 开始计时 |
| armed 有效期内连续 N_fast 个完整有效帧 io_state=0x00100000（默认 3） | B0 低，C2 低 |
| 无签名时连续 N_slow 个完整有效帧 io_state=0x00100000（默认 8） | B0 低，C2 低 |
| 其他有效 io_state（包括0x00000000） | B0 保持，签名中断，计数清零，C2 低 |
| 无效/坏帧（校验失败） | 输出不变；计数清零，签名保留 |
| socket EOF、连接失败或接收错误 | 高；签名与计数全部清零 |
| 没有数据、等待超时、仅收到部分帧 | 保持，不用超时判断断开 |
| 正常停止服务 | 保持最后电平 |

## 关断判定状态机（两档阈值）

真实长按关机的 io_state 时序是 `0x0010000F → 0x00100005 → 0x00100000×约3帧`，
其中 0x00100000 窗口很短（电池随后停止广播），因此用两档阈值分别处理：

- **快档（armed）**：先见 `0x0010000F`、再见 `0x00100005`（F→5 签名）后，
  连续 `N_fast` 帧 `0x00100000`（默认 3）即拉低 B0；
- **慢档（无签名）**：`0x00100000` 单独出现时，连续 `N_slow` 帧（默认 8）才拉低，
  保留防误关断保护。

armed 撤销条件：任何其他有效帧（含回到 F/A，即用户取消关机）、armed 超时、
socket 断开或重连。坏帧只清计数、保留签名。armed 有效期为内置常量
**10 秒**（自读到 0x00100005 起算；帧率约 1 帧/秒，真实序列约 4 帧内完成，
超时后回退慢档）。

## 关断帧数动态调整

两档阈值都可运行时调整（范围 1-60），优先级：
命令行 `--off-frames N` / `--off-frames-confirmed N` > 环境变量
`BMS_GPIO_OFF_FRAMES` / `BMS_GPIO_OFF_FRAMES_CONFIRMED` > 内置默认（8 / 3）。

```bash
# 方式一：改环境变量配置文件（systemd 服务读取），改完重启服务
sudo sed -i 's/^BMS_GPIO_OFF_FRAMES=.*/BMS_GPIO_OFF_FRAMES=10/' /etc/default/robopi-bms-gpio
sudo sed -i 's/^BMS_GPIO_OFF_FRAMES_CONFIRMED=.*/BMS_GPIO_OFF_FRAMES_CONFIRMED=3/' /etc/default/robopi-bms-gpio
sudo systemctl restart robopi-bms-gpio

# 方式二：手动运行时指定
sudo ${ROBOOS_PREFIX:-/opt/roboparty}/bin/robopi-bms-gpio --off-frames 10 --off-frames-confirmed 3

# 启动日志会打印实际生效值与来源
journalctl -u robopi-bms-gpio -n 5 --no-pager
# off_frames_required=10 (from environment ...)
# off_frames_confirmed=3 (from environment ...)
# armed_timeout=10s

# 运行日志的关断判定会标注当前档位：off_frames=2/3/armed 或 off_frames=5/8
```

两个值设成一样即可完全禁用快路径（回到纯计数行为）。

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
升级/首次启动会将 B0 设高、C2 设低；B0 仅在凑满关断条件后拉低
（两档阈值见上文状态机一节；签名判定规则"宁可慢关断也不误关"）。
请在允许切换电源控制信号时操作。

目标镜像可能使用 ext4 commit=600。手动部署后必须执行 sudo sync 并等待返回，
再进行断电测试；包安装脚本也会在切换 GPIO 服务前执行 sync。
建议先用 sudo reboot 验证自启动，而不是直接拔电池。

## PL330 DMA 常开

`99-rp1-pl330-always-on.rules` 把 RK3588 的 PL330 DMA 控制器
（`fea10000.dma-controller`）固定为 `power/control=on`。该控制器自动休眠时
BMS 与 CAN 会出现停顿，RP1 下线测试 SOP 因此要求关闭其自动休眠。

包安装脚本会对已存在的控制器直接写入 `on`，udev 规则负责后续重新绑定。
检查：

```bash
paste -d ' ' /sys/bus/amba/devices/fea10000.dma-controller/power/{control,runtime_status}
# 期望 on active
```
