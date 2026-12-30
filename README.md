# 深渊剧场 · Dot Abyss Theater

面向《ドットアビスX（Dot Abyss）》的 Windows 离线剧情播放器、立绘预览工作台与资源分包工具。

- **零额外导出占用**：直接按需读取游戏本地 Unity Addressables 缓存，内存中实时解码 Live2D、立绘合成与 CRI HCA 音频。
- **双模式运行**：既可与本机已安装的游戏联动（支持唤醒游戏并后台静默并发下载缺失资源），也可导出 `.dabpack` 分包让未安装游戏的用户独立离线播放。

---

## 致谢（Acknowledgements）

本项目的诞生离不开以下优秀开源仓库与社区翻译贡献者的工作，特此首先致以诚挚感谢：

- **核心参考仓库**：[**Luo-Lio/dotabyss**](https://github.com/Luo-Lio/dotabyss)（参考提交 `421eb44cfa12900b14c7354faeef27be383b2b2d`）
  - 本项目 `Theater/tools/` 中的 Addressables catalog 解析、MasterData 读取、剧情索引归类、剧本命令解析、Unity UI `RectTransform` 布局求解与立绘合成提取逻辑均参考并基于该项目进行适配与扩展。
- **翻译仓库**：[**anosu/dotabyss-translation**](https://github.com/anosu/dotabyss-translation)
  - 为本项目与 AbyssMod 提供《ドットアビスX》中文剧情文本、角色名与静态界面翻译数据源。
- **游戏插件生态**：[**anosu/AbyssMod**](https://github.com/anosu/AbyssMod)
  - 提供 BepInEx 模组框架、配置规范（去动态马赛克、语音连贯不打断、Live2D 缩放）以及中文译文缓存/解密格式。
- **其他开源依赖**：感谢 [UnityPy](https://github.com/K0lb3/UnityPy)、[pywebview](https://github.com/r0x0r/pywebview)、[cridecoder](https://github.com/K0lb3/cridecoder)、[Pillow](https://python-pillow.org/)、[BepInEx](https://github.com/BepInEx/BepInEx) 及 Live2D Cubism 等开源项目与社区贡献者。

---

## 核心功能

### 1. 完整离线剧情演出
- **Live2D 实时渲染**：调用游戏原生 `Live2DCubismCore.dll` 还原 10 层 Unity Animator 状态机、动画曲线、URP 线性 HDR Bloom 光效、自动眨眼、语音驱动实时口型同步、马赛克着色器与动作同步音效。
- **全声道内存音频解码**：基于 `cridecoder` 按需解码 CRI Atom HCA 音频，完整支持对白语音（`vc`/`mcv`）、循环背景语音（`bgv`，说话时自动闪避）、背景音乐（`bgm`）与音效（`se`）。
- **原图无损 2D / 像素演出**：按角色原始合成尺寸无损加载普通立绘与像素立绘，还原游戏五档角色身高定位、剧本镜头缩放与纵向位移，并支持在「画面 → 立绘位置」中上下微调。
- **游戏同款阅读交互**：
  - 逐字打字机字幕（4 档速度可调，显字中第 1 次点击补全、第 2 次点击翻页）。
  - 独立「拖动」工具模式（左键拖拽、滚轮缩放、双击复位、右键/`Esc` 退出），彻底避免与点击对话冲突。
  - 支持连续播放自动衔接（始终从第 1 句开始）、中日切换、历史记录跳转、收藏、隐藏 UI、全屏与窗口 16:9 对齐。

### 2. 立绘预览工作台（Sprite Studio）
- 检索全部已缓存角色的标准立绘与像素立绘。
- 实时切换全表情、多姿势（`Pose01`~`Pose03`）、独立开关配件与前后景装饰图层（如眼镜、`BackContent`/`FrontContent`）。
- 支持透明格、纯暗底与全部游戏场景背景切换，鼠标自由拖拽缩放。

### 3. 下载中心与持久化队列（已安装游戏时）
- 按 **立绘 / 角色寝室 / 角色剧情 / 主线 / 活动与支线** 5 大分类统一管理已下载、待补全与未下载资源。
- 支持按角色/章节批量勾选、一键全选未下载/已下载、以及「一键补齐全部立绘」。
- 配合 BepInEx 桥接插件 `TheaterBridge.dll` 实现 4 路并发静默下载（自动跳过已缓存与无效 Key），支持通过 DMM 协议主动唤醒游戏、登录主页后自动开下；支持播放器与游戏目录分离存放（在「下载中心 → 游戏目录」中指定游戏位置）。

### 4. 资源分包打包与无游戏独立载入（`.dabpack`）
- 支持按「全部已缓存资源 / 当前分类已下载 / 已勾选内容」导出 `.dabpack` 资源包（自动解析剧本、Live2D、音频、立绘、背景、MasterData 与汉化依赖）。
- 支持 **智能分包**（不分包 / 200 MB / 500 MB / 1 GB / 2 GB / 自定义 MB），生成 `.part01.dabpack` ~ `.partN.dabpack`，支持 `Ctrl+A` 多选一次性批量导入与引用计数安全卸载。
- 兼容脱离游戏运行：支持独立 `Theater/config/AbyssMod.cfg` 与 `Theater/mods/` 自定义替换图目录。

---

## 目录结构

```text
dotabyss-theater/
├── README.md
├── requirements.txt
└── Theater/
    ├── main.pyw                  # PyWebView 桌面主入口与窗口控制
    ├── library.py                # 资源索引、剧情加载、AbyssMod 兼容、下载队列与状态管理
    ├── bundles.py                # Unity Addressables 与独立资源包双源读取
    ├── cubism.py                 # Live2D Cubism Core 绑定与 Unity Animator 状态机求值
    ├── soundbank.py              # CRI Atom ACB/AWB/HCA 音频按需解码
    ├── server.py                 # 本地静态/媒体/WebGL HTTP 服务
    ├── pack.py                   # .dabpack 分包依赖解析、导出、校验与导入管理
    ├── index.html                # Web UI 主页面
    ├── ui.js                     # 阅读器、立绘预览、下载中心与打包交互逻辑
    ├── theme.css / caption.css / preview.css
    ├── supplement.json           # 补充中文标题与简介映射
    ├── Launcher.cs               # Windows 启动器源码（深渊剧场.exe）
    ├── build_launcher.ps1        # 编译 深渊剧场.exe 脚本
    ├── 使用说明.md               # 玩家使用说明
    ├── config/
    │   └── AbyssMod.cfg.example  # 独立运行模式 AbyssMod 配置示例
    ├── bridge/
    │   ├── Bridge.cs             # 游戏内 BepInEx 桥接下载插件源码
    │   └── build.ps1             # 编译 TheaterBridge.dll 脚本
    └── tools/                    # 参考 Luo-Lio/dotabyss 适配的解析与构建模块
        ├── catalog.py
        ├── masterdata.py
        ├── story.py
        ├── scenario.py
        ├── uilayout.py
        ├── extract.py
        └── build_portable.py     # 绿色便携版 ZIP 构建脚本
```

---

## 从源码运行与构建

### 环境要求
- Windows 10 / 11 (x64)，已安装 Microsoft Edge WebView2 Runtime
- Python 3.12 (x64)

### 1. 安装依赖并直接运行

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 启动深渊剧场
python Theater/main.pyw
```

> 若未安装游戏本体，可先复制 `Theater/config/AbyssMod.cfg.example` 为 `Theater/config/AbyssMod.cfg`，启动后点击「导入资源包 (.dabpack)」即可离线运行。

### 2. 编译 Windows 启动器（`深渊剧场.exe`）

```powershell
.\Theater\build_launcher.ps1
```

将在仓库根目录生成 `深渊剧场.exe`。

### 3. 编译游戏内下载桥接插件（`TheaterBridge.dll`）

需要本机已安装 .NET SDK，以及装有 BepInEx 的游戏目录：

```powershell
.\Theater\bridge\build.ps1 -Game "D:\Games\dotabyss_x_cl"
```

编译后将生成的 `Theater\bridge\TheaterBridge.dll` 复制到游戏目录的 `BepInEx\plugins\` 中即可。

### 4. 构建无游戏绿色便携包（`.zip`）

如需打包免装 Python、免装游戏的绿色便携版，可先将依赖安装至 `Theater/deps` 与 `Theater/codecs`，然后执行：

```powershell
python Theater/tools/build_portable.py `
  --game-dir "D:\Games\dotabyss_x_cl" `
  --theater-src ".\Theater" `
  --dest ".\深渊剧场_绿色便携版.zip"
```

---

## 免责声明

- 本仓库仅包含离线播放与工具源码，**不包含任何游戏本体文件、美术/音频素材、Live2D 运行时 DLL 或缓存资源**。
- 游戏内的角色、剧情、图像、音乐与语音版权均归原著作权方所有；请仅用于个人学习与离线鉴赏，请勿用于商业用途。
