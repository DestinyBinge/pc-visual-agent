# PC Visual Agent（中文说明）

一个极小的 HTTP 桥，让 AI Agent（或任何你控制的程序）能**看见并操作
一台 Windows 桌面**：截图、鼠标、键盘、剪贴板粘贴、执行命令、传文件，
全部由一个令牌（token）鉴权，且只应运行在私有网络里。

English documentation: [README.md](README.md)。

## ⚠️ 安全须知（安装前必读）

**这本质上就是远程控制软件。拿到 token 就等于拿到这台机器的完全控制权**：
能执行任意命令、读写文件、看屏幕。

- 只在 localhost 或 Tailscale 等私有网络里运行，**绝不**做端口转发、
  绝不暴露到公网、绝不挂公开隧道。
- 默认只绑定 `127.0.0.1`；`--bind tailscale` 只绑定 Tailscale 地址；
  `--bind 0.0.0.0` 会打印醒目警告，一般不要用。
- 首次运行自动生成随机 token 并存入用户目录下的本地配置文件，
  只在本地控制台打印一次。把它当密码保管：不分享、不提交到仓库；
  怀疑泄露就删掉配置文件（或改环境变量）轮换。
- 只在你自己的机器上运行；关掉 Agent 窗口、按 Ctrl+C、或把鼠标猛甩到
  左上角（pyautogui FAILSAFE）都能立即停止。

## 快速开始（Windows 主机端）

需要 Python 3.10+：

```powershell
pip install -r requirements.txt
python agent\pc_visual_agent.py --bind tailscale
```

首次运行会生成 token 并打印一次，复制到控制端配置里。也可以预先用
环境变量指定：`PC_VISUAL_AGENT_TOKEN`。

## 快速开始（控制端）

客户端只用标准库，任何能跑 Python 的地方都能用：

```bash
export PC_VISUAL_AGENT_HOST=<PC 的 Tailscale 地址>
export PC_VISUAL_AGENT_TOKEN=<首次运行打印的 token>

python client/pc_client.py info
python client/pc_client.py screenshot --out screen.jpg --width 1280
python client/pc_client.py click 640 360
python client/pc_client.py paste "粘贴中文走剪贴板，最稳"
python client/pc_client.py exec "Get-Process | Select-Object -First 5"
```

坐标始终是**屏幕原始像素**；看的是缩小截图时，点击前要按比例放大回去。

## 操作纪律（实战经验）

1. **粘贴 / 回车 / 发送前先锁前台**：用 `/info` 的前台窗口标题或截图
   确认焦点窗口就是目标窗口，焦点变化或暂停后重新确认。
2. **动作后截图验证**：不要假设点击成功了；`/do` 可在一次请求里
   执行动作并回传截图。
3. **注意坐标缩放**：截图宽度与屏幕宽度的比例、Windows 显示缩放
   （125%/150%）、多显示器偏移，都是点击落偏的常见原因；要精确时
   用原图坐标裁剪（`cx,cy,cw,ch`）再定位。
4. **中文用粘贴不用打字**：逐键输入会和输入法打架，剪贴板粘贴可靠。
5. **有些 SPA 按钮不吃合成点击**：定位准确仍无反应时，改用 Windows
   UI Automation 按名称/控件类型调用元素。
6. **同一桌面只允许一个驾驶员**，避免互相把内容粘进对方窗口。

## 多机编排：一个 Agent 管多台电脑

一个控制端很少只管一台机器：强 GPU 台式机跑重活、轻薄笔记本跑
办公/浏览器、专机专用不许打扰——`fleet/fleet_client.py` 把它们当
舰队管：JSON 节点注册表（token 只存环境变量名、绝不存明文）、并行
健康检查、按角色路由、协作式单驾驶员锁，保证两个控制端不会同时
驱动同一台桌面。

```bash
cp fleet/nodes.example.json nodes.json   # 改名字/地址/角色
export PC_AGENT_TOKEN_NODE_A=<node-a 的 token>
# …每台一个环境变量…

python fleet/fleet_client.py --config nodes.json status
python fleet/fleet_client.py --config nodes.json route gpu
python fleet/fleet_client.py --config nodes.json lock node-a
python fleet/fleet_client.py --config nodes.json screenshot node-a
python fleet/fleet_client.py --config nodes.json unlock node-a
```

代码是小头。操作纪律——一台桌面一个驾驶员、粘贴/回车前锁前台、
剪贴板错峰、看门狗自恢复、备用通道、笔记本关屏坑、每台独立的
坐标缩放——写在 [docs/fleet-orchestration.zh-CN.md](docs/fleet-orchestration.zh-CN.md)
（[English](docs/fleet-orchestration.md)），含故障对照表。

## 许可证

[MIT](LICENSE)
