# SeeSay TTS 音色统一方案（待用户确认）

> 状态：**方案定稿 · 真机内存门槛已通过 · 未动任何代码、未推送、未触发 CI、未装机**。
> 触发：用户 12-10 听完 suxin-light 本地合成音频后确认"比 espeak 有明显提升"，并提出音色一致性担忧——现有男声，suxin 是女声，若部分男声部分女声会违和。用户选择"先出统一方案"。
> 依据：`model-watch/2026-12-10-补充核查.md`、`2026-12-10-suxin本地实验.md`（静态核对 + 本地实测）、`2026-12-10-suxin真机内存测试.md`（真机实测）；SeeSay 现状代码审计（本文件 §1）。
> 前提：**真机内存门槛已于 2026-12-10 实测通过**（峰值 165.8–195.4MB，无 OOM），进程形态据实修正为"常驻"。最终集成版的组合内存 + 音质 A/B 由用户真机验收。

---

## 1. 现状审计（发音链路，一手代码）

SeeSay 当前有 **3 类发音来源**，共用一个 `speak(text, voice)` 入口：

| # | 类型 | 代码位置 | 发音方式 | 音色 |
|---|---|---|---|---|
| 1 | 动态句子（识别结果/报错/repeat） | `runtime/seesay_pipeline.py:192 speak()` → `seesay_speak.py` | espeak-ng `-v cmn/en -s 150`，中文用 SSML | 男声机械音（espeak 默认） |
| 2 | 中文句中的 Latin token（Ctrl+Y/F5） | `seesay_speak.py:50 to_ssml()` | `<voice xml:lang="en">` 同进程内切 espeak 英文 voice | espeak 英文男声 |
| 3 | 7 条固定提示语（ready/taking_photo/analyzing/not_sure/camera_failed/goodbye + click 音效） | `runtime/seesay_pipeline.py:81 PREREC_MAP`、`assets/audio/*.wav` | **预录 WAV 直接播放，不属于任何 TTS** | 录音时的音色（在当前打包里随 deb 分发） |

- `speak()` 逻辑（`seesay_pipeline.py:192-224`）：先查 `PREREC_MAP`，命中且 WAV 存在 → 异步播 WAV 直接 return；否则走 espeak 子进程。
- espeak 为准：`seesay_speak.py` 独立进程调用（GPL 隔离，README L77 明确"never linked"）。
- 打包：`cmake/cm0-package.cmake` 把 `runtime/` 装到 `/usr/share/seesay/runtime`、`assets/audio/` 装到 `/usr/share/seesay/audio`、payload（wheels/模型）由 CI 单独拉取；`postinst.in` 用 `--no-index` 从本地 wheels 离线装 Python 包。Debian 依赖含 `espeak-ng`（L106）。

## 2. suxin-light 关键事实（决定方案形态）

- **单音色**：`num_speakers=1`、`speaker_id_map={}`、`default_speaker_id=0` —— 女声，无男声可选、不可切换。
- **中英同模型**：中文 pypinyin、英文 espeak 仅做**音素化**，发声由同一个 suxin 模型（VITS 学生 + SuxinVoc）完成 → 跨语言音色天然统一。
- **本地实测**：8 项静态核对通过/更正，5 段音频全部合成成功（RMS 0.071–0.077、无噪无削波）；峰值 RSS 260.8MB（本机 x86）。
- **真机实测（2026-12-10，见 `2026-12-10-suxin真机内存测试.md`）**：单句峰值 RSS 165.8MB、常驻 12 句峰值 195.4MB，**全程无 OOM、无泄漏**；纯中文正常出声。**内存门槛通过**——真机 ORT 内存显著低于本地 Windows，原"OOM 风险偏高"担忧过于保守。加载 14–16s/次、首句 6s、后续 0.5–1.1s。
- **许可**：权重+推理代码 MIT；英文 G2P 依赖 espeak-ng（GPL）仍在，但保持独立进程/子进程调用，沿用现有 GPL 隔离先例。

## 3. 方案目标与原则

**目标**：采用 suxin 后，所有发声为同一个女声，杜绝男声/女声混杂。

**原则**：
1. 单一 TTS 引擎、单一音色；不保留 espeak 作为可选音色（仅保留其作为 suxin 英文前端的**音素化**用途，且不直接发声）。
2. 保留 espeak 作为**兜底**：suxin 加载失败/推理异常时，退回现有 espeak 男声路径，保证不哑巴（此时短暂音色不一致可接受，且需日志/状态记录）。
3. 不动官方规范：非 root、.desktop 由 APPLaunch 拉起、配置在 `$HOME/.config/`、离线 payload 不联网——全部沿用现状。
4. 采用前置条件不变：真机 A/B 内存门槛先过，本方案才启动开发。

## 4. 方案设计

### 4.1 架构改动

新增一个统一的 TTS 发声脚本 **`runtime/seesay_tts_speak.py`**，作为唯一"文本→音频→播放"入口，替代 `seesay_speak.py` 的发声职责：

```
speak(text, voice)  [pipeline 保持接口不变]
   │
   ├─ 1) 固定提示语命中 PREREC_MAP 且 WAV 存在 → 播 WAV（WAV 已用 suxin 女声重录）
   │
   └─ 2) 动态句子 → seesay_tts_speak.py（客户端）
                       ├─ 向常驻 seesay_tts_server 发文本（本地 socket/管道）
                       │    └─ server 常驻：加载 suxin 一次（int8 图，4线程，noise=0/pad_mode=group/use_lang_tags=false）
                       │       ├─ MixedFrontend 处理（中文 pypinyin / 英文 espeak 音素化，同模型发声）
                       │       └─ 返回 wav 数据
                       ├─ 输出 wav → aplay/paplay
                       └─ 异常/server 不可用 → pipeline 回退到旧 espeak 路径（兜底）
```

**关键设计点**：
- `voice` 参数（cmn/en）**不再决定音色**，只作为兼容占位；suxin 单音色统一处理中英。
- 去掉 SSML 分音色逻辑：suxin 自己在前端做中英分段，不需要 `<voice xml:lang="en">` 切换。
- **进程形态 → 常驻（真机实测后定稿，推翻原"每句独立进程"建议）**：真机加载 14–15s/次（复测 3 次，与缓存无关），"每句独立进程"意味着每句都要等 15s，**不可用**。改为**常驻 suxin 服务**（一个 `seesay_tts_server` 监听本地 socket/管道，加载一次后常驻），后续每句 0.5–1.1s。常驻稳态 rss 132MB、峰值 195MB，真机无 OOM；但会常占内存，须与 SeeSay 主程序共存验证（见 §5 遗留风险）。原方案"先按每句独立进程实现"作废。

### 4.2 固定提示语处理（✅ 用户已定：路线 A）

| 路线 | 做法 | 优点 | 代价 |
|---|---|---|---|
| **A. 保留英文提示语，用 suxin 重录（已采纳）** | 6 条英文原句用 suxin 合成 WAV，替换 `assets/audio/` | 文案不变、改动小、项目书 4.1 不用改 | 需 A/B 听英文自然度（时长已实测更短，无延迟代价） |
| B. 提示语改中文，用 suxin 重录（未采纳） | 文案改为中文 | 中文是 suxin 强项 | 需改文案 + 更新项目书；英文用户场景丧失 |

**决策依据（2026-12-10 本地实测，纠正原方案的"延迟"误判）**：
- 固定提示语是**离线预录 WAV**，播放时 `aplay` 即响、零合成延迟；suxin 的 1.4s 首包只发生在**离线生成 WAV 时**（打包阶段一次性），运行时不涉及。原方案"提示语变慢"的顾虑不成立。
- 6 条英文提示语用 suxin 合成的**音频时长全部比现有 espeak 版更短**（ready 3.71→2.76s、taking_photo 1.47→0.99s、analyzing 1.57→1.22s、not_sure 2.84→1.82s、camera_failed 2.89→1.87s、goodbye 0.98→0.55s，−0.35~−1.02s），交互节奏更快。
- 用户规则："如果不是误判会有延迟就用 B，否则用 A" → 实测证明是误判 → **采用 A**。
- 重录成品：`research/suxin-local-test/out/prompts/*.wav`（6 条，本地已生成，待真机门槛过后随包分发）。

### 4.3 需改动的文件清单（方案层面，暂不动）

| 文件 | 改动 | 说明 |
|---|---|---|
| `runtime/seesay_tts_speak.py`（新增） | 常驻 server（suxin 加载一次）+ 客户端发文本 + 播放 + 异常回退 | 核心新增，常驻形态 |
| `runtime/seesay_pipeline.py` | `speak()` 优先调新脚本，失败回退 espeak；可移除/保留 SSML 路径 | 接口不变 |
| `runtime/seesay_speak.py` | 保留作兜底，不改 | GPL 隔离兜底 |
| `assets/audio/*.wav`（6 条语音） | 用 suxin 重录英文原句（路线 A 已定；成品在 `research/suxin-local-test/out/prompts/`） | click.wav 是音效，不动 |
| `cmake/cm0-package.cmake` | payload 增加 suxin ONNX + onnx.json；若需 pypinyin/piper wheel 加入离线 wheels | 打包 |
| `cmake/templates/postinst.in` | 安装 suxin 模型到 `/usr/share/seesay/models/suxin/`；wheels 安装清单加 pypinyin/piper | 离线安装 |
| `config/seesay.conf` | 新增 `SEESAY_TTS=suxin\|espeak`、`SEESAY_TTS_MODEL` 开关 | 可回退配置 |
| `README.md` / `INTRO.md` | 更新 TTS 说明、许可（MIT 权重 + espeak GPL 仅前端） | 文档 |
| 项目书（INTRO 或 docs） | 按硬规则确认方案后更新，写入新 TTS 设计与音色统一约定 | 文档 |

### 4.4 依赖与打包（离线，遵循现状）

- 已确认可解析（本地实验 §2）：onnxruntime 1.23.2 cp313+aarch64（manylinux_2_28，glibc≥2.28，真机 2.41 满足）、piper-tts 1.9.0 aarch64。真机 Python 3.13.5 走这俩。
- suxin 模型文件：`zh_en-suxin-light.int8-excldec.onnx`（67.3MB）+ `.onnx.json`（5.98KB），从 HF 一手下载，随 payload 进 deb。
- espeak-ng 仍是 Debian 依赖（英文音素化需要），但**不直接发声**（除兜底）。

### 4.5 验证计划（分阶段，真机门槛优先）

1. **本地（已完成）**：音质、音素/ID 对齐、RSS、依赖可解析 — 见 `2026-12-10-suxin本地实验.md`。
2. **真机第一关（✅ 已完成 2026-12-10）**：单句中文 + 常驻 12 句，峰值 RSS 165.8/195.4MB，**无 OOM、无泄漏** → **内存门槛通过，方案继续**。见 `2026-12-10-suxin真机内存测试.md`。
3. **真机第二关（待集成后，用户验收）**：中文/英文/混读各一句听感 + 合成回识 CER + 首包延迟，与 espeak 严格 A/B；**并测"SeeSay 主程序 + 常驻 suxin"组合峰值内存**（本次仅测 suxin 单独进程，无主程序在跑，这是遗留风险）。
4. **音色统一验收**：动态句子 + 全部固定提示语逐条听，确认无男声残留、无音色跳变。
5. 全部通过且用户说"推送" → 才 commit + CI 编译 + 下载 + 装机。

## 5. 风险与未决项

| 风险 | 说明 | 处理 |
|---|---|---|
| ~~真机内存~~（已解除） | ~~本地 230MB vs 可用 120–170MB，OOM 风险高~~ → 真机实测峰值 165–195MB，无 OOM | 门槛通过；**遗留**：集成后测"主程序 + 常驻 suxin"组合峰值（用户验收时验） |
| **常驻内存常占** | 常驻 suxin 稳态 132MB、峰值 195MB，叠加 SeeSay 主程序/识别引擎后内存余量薄 | 集成版真机测组合内存；若 OOM 则退为按需启动+缓存复用（不用每句重载的纯独立进程） |
| **首包延迟** | suxin 官方中位 1.4s；真机加载 14–16s（常驻仅启动时一次） | 固定提示语走离线预录 WAV，运行时零合成延迟（见 §4.2）；动态句由常驻服务响应，首句 6s、后续 0.5–1.1s |
| **许可** | MIT 权重 + espeak GPL（仅前端/兜底） | 保持独立进程，README 申报写清 |
| **GPL 隔离** | 若常驻 suxin 进程内 import piper（GPL）需注意 | 当前前端在独立脚本内，非 link 到 App 主程序，沿用先例 |
| **回退** | suxin 失败回退 espeak 会短暂音色不一致 | 加配置开关 + 日志，优先保证可用 |

## 6. 用户决策记录（2026-12-10 已确认，方案定稿）

1. **提示语路线 → A**：保留英文原句、suxin 重录。理由：实测证明"延迟"是误判（预录 WAV 零合成延迟，且 suxin 版更短），按用户规则选 A。
2. **部署形态 → 常驻（真机实测后修正，原"每句独立"作废）**：真机加载 14–15s/次使独立进程不可用，改为常驻 suxin 服务（加载一次、后续 0.5–1.1s）。
3. **采用前置 → 认可**：真机内存不过则方案作废，不做无意义开发。
4. **流程**：方案已确认；下一步按硬规则**先更新项目书/文档**，再进入开发。真机 A/B 由用户在设备上执行，本方不推送、不触发 CI、不装真机。

---

*方案生成：2026-12-10 · 决策已确认 · 12-10 真机实测后修正进程形态为常驻、内存门槛通过 · 仍未动 SeeSay 代码、未推送、未触发 CI、未装机。*
