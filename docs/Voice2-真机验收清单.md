# SeeSay Voice-2 真机验收清单（suxin 女声统一）

> 生成：2026-12-10 · 背景：本地开发已完成（TTS 常驻服务 + 6 条 WAV + 打包配置），未推送、未触发 CI、未装机。
> 真机前置实测已过：`model-watch/2026-12-10-suxin真机内存测试.md`（suxin 单独峰值 165–195MB，无 OOM）。
> 本清单是**集成包装机后的最终验收**步骤，由用户在真机执行。

## 0. 装机前提（我这边不推送，需你确认包已就绪）

本轮代码改动**尚未推送、未触发 CI、未生成新 deb**。你验收前需要：
1. 确认这些改动已 commit 并推送、CI 编出新 deb（你说"推送"我才做）；
2. 新 deb 按项目既有流程装机（payload 会把 suxin 模型 + pypinyin/piper wheel 装上）；
3. 装机后先跑 §1 确认 TTS 服务能起。

## 1. 冒烟测试：TTS 服务能否加载

```bash
# 设备端，确认模型与依赖到位
ls -la /usr/share/seesay/models/suxin/          # 应有 int8-excldec.onnx + .json
python3 -c "import pypinyin, onnxruntime, piper; print('deps OK')"

# 手动起一次 server（前台，观察日志），确认加载成功
SEESAY_DATA_DIR=/root/.local/share/seesay \
python3 /usr/share/seesay/runtime/seesay_tts_speak.py --server
# 期望日志: "[tts-server] loaded in ~15s" + "listening on .../tts.sock"
# Ctrl+C 停止
```
**判据**：能看到 `loaded` 和 `listening` 即通过；报 import/load 错则不通过。

## 2. 内存关卡（最关键 —— 组合峰值，本次本地测不了）

上一轮只测了 suxin 单独进程，**没测"主程序 + 常驻 suxin"叠加**。这是遗留风险，必须验：

```bash
# 用一个终端跑内存采样（应用正常完整跑一轮拍照→识别→朗读）
# 采样脚本（写到 /data/local/tmp/）：
cat > /data/local/tmp/mem_watch.sh << 'EOF'
#!/bin/bash
LOG=/data/local/tmp/mem_seesay.log
: > $LOG
for i in $(seq 1 120); do
  echo "$(date +%T) $(free -m | awk '/Mem:/{print "avail="$7" used="$3}')" >> $LOG
  sleep 0.5
done
EOF
chmod +x /data/local/tmp/mem_watch.sh
/data/local/tmp/mem_watch.sh & WATCH_PID=$!

# 此时按 SPACE 走完整流程 2-3 次（拍照、识别、朗读都要触发）
# 完成后：
wait $WATCH_PID
echo "=== 内存最低可用 ==="
sort -t= -k2 -n /data/local/tmp/mem_seesay.log | head -5
```
**判据**：
- `avail` 最低点 > 0 且没有 OOM/kill → 通过；
- 若 avail 降到 0 或触发 OOM、应用闪退 → **不通过，回退方案**：把 `/etc/seesay.conf` 的 `tts_engine=espeak`，音质回退但保证可用。

## 3. 音色统一验收（听感）

触发一次完整流程 + 固定提示语，逐条听：
- **固定提示语**：SeeSay ready / Taking photo / Analyzing / not sure / camera failed / Goodbye（6 条，应全为女声）
- **动态句子**：识别结果朗读（如"我看到：一只猫"）——应为同一个女声，无男声混入
- **click.wav**：按键音效，不算语音，忽略

**判据**：所有语音同一个女声、无音色跳变、无男声残留 → 通过。

## 4. 中英混读与数字（ Voice-2 强项，重点验）

对着含英文/数字的场景拍照，或直接用 `--say` 测：
```bash
python3 /usr/share/seesay/runtime/seesay_pipeline.py --say "请到3号窗口办理2026年的业务"
# 期望: "三号""二零二六" 中文读法，不吞字、不出英文口音
```
**判据**：数字转汉字读、中英切换不吞字不怪停顿 → 通过。

## 5. 回退开关验证

```bash
# 改配置为 espeak
sed -i 's/tts_engine=suxin/tts_engine=espeak/' /etc/seesay.conf
python3 /usr/share/seesay/runtime/seesay_pipeline.py --say "测试回退"
# 期望: 男声 espeak，不报错（证明回退通道可用）
sed -i 's/tts_engine=espeak/tts_engine=suxin/' /etc/seesay.conf  # 改回
```
**判据**：切到 espeak 能正常发声 → 回退通道 OK。

## 6. 延迟体验（定性）

- 首次启动后第一句动态朗读：可能卡 ~15s（server 冷加载）。已做预热（拍照时后台启动），正常流程下应与 OCR 并行、无感。
- 若预热失败导致首句明显卡顿，记录现象反馈，不阻塞功能验收。

---

## 验收结论模板（你填）

| 项 | 通过? | 备注 |
|---|---|---|
| 1 冒烟 | ☐ | |
| 2 组合内存 | ☐ | avail最低=__MB |
| 3 音色统一 | ☐ | |
| 4 混读数字 | ☐ | |
| 5 回退开关 | ☐ | |
| 6 延迟 | ☐ | |

任一项不通过 → 记录现象反馈给我，统一修复；不通过时可用 §2 的 espeak 回退保证可用。
