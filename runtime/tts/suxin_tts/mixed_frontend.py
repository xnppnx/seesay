"""piper-onnx 中英混合模型音素化前端

适用模型: `phoneme_type: mixed` 的 piper 模型 (如 zh_en-suxin-light)
标准 piper-tts 只支持 espeak/text/pinyin 三种音素类型, 无法加载 mixed 模型,
因此这里实现自定义前端。该实现来自 ARM Cortex-A55 端侧设备上的推理路径：
中文 pypinyin + 英文 espeak-ng，PAD 仅在音节/词末插入。

音素表约定 (由模型自带 onnx.json 反推 + hospital_ids.json 对齐):
- ID 0-72  : 与 piper 中文 pinyin 模型完全一致 (Ø 零声母 / 声母 / 韵母 / 声调 1-5 / 标点)
- ID 73-172: 英文 IPA (espeak-ng 音素集, 含重音 ˈ ˌ 与长音 ː)
- ID 232-235: 语言标签 <zh> </zh> <en> </en>（表里有，默认不写入 ID 序列）
- BOS 后不插 PAD；PAD 只在音节/词末尾（声调、中英文标点、空格）之后
             —— 与 hospital_ids.json 一致；逐音素插 PAD 时 CER 0.18-0.80

文本格式:
- 显式标签: "您好<en>hello</en>，请稍等" (标签内文本按对应语言音素化)
- 无标签时自动检测: 汉字 → 中文段, 英文字母/数字 → 英文段
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

_RE_HAN = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_RE_HAN_RUN = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]+")
_RE_TAG = re.compile(r"<(/?(?:zh|en))>")

# 中文标点 → 模型音素表中的符号
_ZH_PUNCT_MAP = {
    "。": "。", ".": "。",
    "？": "？", "?": "？",
    "！": "！", "!": "！",
    "、": "，", "，": "，", ",": "，",
    "：": "，", ":": "，", "；": "，", ";": "，",
    "—": "，", "…": "，",
}
_ZH_SKIP = set("\"'“”‘’()（）《》【】[]{}<>·")

# 医院场景多音字（pypinyin 默认读音与本模型 hospital_ids 不一致）
_ZH_LEXICON = {
    "血": ("x", "ie", "3"),
}

# 音节/词末尾：这些符号之后插 PAD。英文标点必须包含，否则
# "word, next" 会少 PAD，和 hospital_ids.json / 离线 wav 对不齐。
_GROUP_END = {
    "1", "2", "3", "4", "5",
    "。", "？", "！", "，", " ",
    ",", ".", "?", "!", ";", ":",
}

# piper 中文模型的 ü → v 归一化 (与 piper phonemize_chinese._normalize_g2pw_syllable 一致)
_FINAL_ALIAS = {
    "ü": "v", "üe": "ve", "üan": "van", "ün": "vn",
    "ve": "ve", "van": "van", "vn": "vn",
    "ue": "ue",          # 月/决 等 y/j/q/x + ue 音节
    "v": "v",
}

# 中文拼音声母 / 韵母表 (与模型音素表一致)
_ZH_INITIALS = set("b p m f d t n l g k h j q x zh ch sh r z c s y w".split())
_ZH_FINALS = set(
    "a o e ai ei ao ou an en ang eng ong i ia ie iao iu ian in iang ing iong "
    "u ua uo uai ui uan un uang ueng v ve van vn er ue".split()
)

def _default_espeak_data() -> str:
    """Locate espeak-ng-data shipped with piper-tts, then fall back to env/system."""
    try:
        import piper
        bundled = Path(piper.__file__).resolve().parent / "espeak-ng-data"
        if bundled.is_dir():
            return str(bundled)
    except Exception:
        pass
    env = os.environ.get("ESPEAK_DATA_PATH", "")
    if env and os.path.isdir(env):
        return env
    for candidate in (
        "/usr/share/espeak-ng-data",
        "/usr/lib/x86_64-linux-gnu/espeak-ng-data",
        "/usr/lib/aarch64-linux-gnu/espeak-ng-data",
    ):
        if os.path.isdir(candidate):
            return candidate
    return env or "/usr/share/espeak-ng-data"

# ---------------------------------------------------------------------------
# zh 语境数字 → 汉字读法
# 模型训练文本（新闻语料/hospital_ids）数字均为汉字；LLM 输出的是阿拉伯数字，
# 直接走 espeak 会变成 "3号窗口" → "three 号" 的英文口音。
# ---------------------------------------------------------------------------
_DIGIT_HAN = "零一二三四五六七八九"
_ZH_TAIL_PUNCT = "。？！，；：、"
_NUM_EN_RE = re.compile(
    r"^(\d{1,2}:\d{2}|\d+(?:\.\d+)?)([" + re.escape(_ZH_TAIL_PUNCT) + r"])?$"
)


def _int_to_han(digits: str) -> Optional[str]:
    """≤4 位整数的位值读法（105→一百零五，10→十，2026→二千零二十六）。"""
    if not digits.isdigit() or not 1 <= len(digits) <= 4:
        return None
    if int(digits) == 0:
        return "零"
    units = ["", "十", "百", "千"]
    out = ""
    zero_pending = False
    for idx, ch in enumerate(digits):
        pos = len(digits) - 1 - idx
        v = int(ch)
        if v == 0:
            zero_pending = True
            continue
        if zero_pending and out:
            out += "零"
        zero_pending = False
        if pos == 1 and v == 1 and not out:
            out += "十"  # 10~19 不读"一十"
        else:
            out += _DIGIT_HAN[v] + units[pos]
    return out or "零"


def _number_to_zh(text: str) -> Optional[str]:
    """纯数字/时间 en 片段 → 汉字（可带一个中文标点尾缀）。不可转换返回 None。"""
    m = _NUM_EN_RE.match(text)
    if not m:
        return None
    body, tail = m.group(1), m.group(2) or ""
    if ":" in body:
        hh, mm = body.split(":")
        h = _int_to_han(hh) or hh
        if mm == "00":
            return f"{h}点" + tail
        if len(mm) == 2 and mm[0] == "0":
            mm_h = "零" + _DIGIT_HAN[int(mm[1])]
        else:
            mm_h = _int_to_han(mm) or mm
        return f"{h}点{mm_h}分" + tail
    ip, _, fp = body.partition(".")
    han = _int_to_han(ip)
    if han is None:
        return None
    if fp:
        han += "点" + "".join(_DIGIT_HAN[int(d)] for d in fp)
    return han + tail


class MixedFrontend:
    """zh_en mixed 模型前端: 文本 → 音素 → phoneme ids"""

    def __init__(self, model_dir, model_name: str, pad_mode: str = "group",
                 espeak_data_dir: Optional[str] = None,
                 use_lang_tags: bool = False):
        model_dir = Path(model_dir)
        cfg_path = model_dir / f"{model_name}.onnx.json"
        if not cfg_path.is_file():
            raise FileNotFoundError(f"模型配置不存在: {cfg_path}")
        self.model_dir = model_dir

        with cfg_path.open(encoding="utf-8") as f:
            self.config = json.load(f)

        self.phoneme_id_map: Dict[str, List[int]] = self.config["phoneme_id_map"]
        self.sample_rate: int = self.config["audio"]["sample_rate"]
        infer = self.config.get("inference", {})
        self.noise_scale = infer.get("noise_scale", 0.667)
        self.length_scale = infer.get("length_scale", 1.0)
        self.noise_w = infer.get("noise_w", 0.8)
        # pad_mode: group=仅在音节/词末尾(声调/标点/空格)后加 PAD (本模型正确约定)
        #            each =每个音素后都加 PAD (piper espeak 约定, 本模型下合成失真)
        self.pad_mode = pad_mode
        # 训练/导出用的 hospital_ids.json 不含 <zh>/<en> token；插入 232-235
        # 会改变时长预测，实时听感会差过离线 wav。显式文本标签仍用于分段。
        self.use_lang_tags = use_lang_tags

        self._pad = self.phoneme_id_map["_"][0]
        self._bos = self.phoneme_id_map["^"][0]
        self._eos = self.phoneme_id_map["$"][0]

        # espeak 数据目录: 参数 > 模型目录 > 环境变量 > piper 自带
        if espeak_data_dir and os.path.isdir(espeak_data_dir):
            self.espeak_data_dir = espeak_data_dir
        elif os.path.isdir(model_dir / "espeak-ng-data"):
            self.espeak_data_dir = str(model_dir / "espeak-ng-data")
        else:
            self.espeak_data_dir = _default_espeak_data()

        self._espeak = None
        self._missing: set = set()

    # -- 英文音素化 --------------------------------------------------------
    @property
    def espeak(self):
        if self._espeak is None:
            from piper.phonemize_espeak import EspeakPhonemizer

            self._espeak = EspeakPhonemizer(self.espeak_data_dir)
        return self._espeak

    def _en_phonemes(self, text: str) -> List[str]:
        out: List[str] = []
        for sentence in self.espeak.phonemize("en-us", text):
            out.extend(sentence)
        # 词间空格与标点都要保留 (模型表中 " " 与逗号同 id=72)
        return [p for p in out if p.strip() or p == " "]

    # -- 中文音素化 --------------------------------------------------------
    def _zh_phonemes(self, text: str) -> List[str]:
        from pypinyin import Style, pinyin

        out: List[str] = []
        pos = 0
        for m in _RE_HAN_RUN.finditer(text):
            # 汉字串之前的非汉字字符
            for ch in text[pos:m.start()]:
                sym = self._zh_other(ch)
                if sym:
                    out.append(sym)
            han = m.group(0)
            inits = pinyin(han, style=Style.INITIALS, strict=False)
            finals = pinyin(han, style=Style.FINALS_TONE3, strict=False)
            items: List[Tuple[str, List[str]]] = []
            for ch, ini_list, fin_list in zip(han, inits, finals):
                items.append((ch, self._zh_syllable(ch, ini_list[0], fin_list[0])))
            self._tone_sandhi(items)
            for _, syms in items:
                out.extend(syms)
            pos = m.end()
        for ch in text[pos:]:
            sym = self._zh_other(ch)
            if sym:
                out.append(sym)
        return out

    def _zh_other(self, ch: str) -> Optional[str]:
        """非汉字的处理: 标点 → 模型标点音素; 空格 → 短停顿; 其它 → 丢弃"""
        if ch in _ZH_PUNCT_MAP:
            return _ZH_PUNCT_MAP[ch]
        if ch.isspace():
            return " "
        if ch in _ZH_SKIP:
            return None
        return None

    def _zh_syllable(self, ch: str, ini: str, fin_tone: str) -> List[str]:
        """单字 → [声母, 韵母, 声调] (无声母用 Ø; 轻声标 5)"""
        if ch in _ZH_LEXICON:
            return list(_ZH_LEXICON[ch])
        tone = ""
        fin = fin_tone
        if fin and fin[-1].isdigit():
            tone, fin = fin[-1], fin[:-1]
        if not fin:
            return []
        fin = _FINAL_ALIAS.get(fin, fin)
        if fin not in _ZH_FINALS and fin not in ("n", "ng"):
            return []
        syms: List[str] = []
        syms.append(ini if (ini and ini in _ZH_INITIALS) else "Ø")
        syms.append(fin)
        syms.append(tone if tone else "5")
        return syms

    @staticmethod
    def _tone_sandhi(items: List[Tuple[str, List[str]]]) -> None:
        """一/不变调。pypinyin 常给字面阴平，hospital_ids / g2pW 走语流变调。"""
        n = len(items)
        for i, (ch, syms) in enumerate(items):
            if len(syms) < 3:
                continue
            nxt_tone = None
            if i + 1 < n and len(items[i + 1][1]) >= 3:
                nxt_tone = items[i + 1][1][2]
            if ch == "一" and nxt_tone:
                if nxt_tone == "4":
                    syms[2] = "2"
                elif nxt_tone in {"1", "2", "3"}:
                    syms[2] = "4"
            elif ch == "不" and nxt_tone == "4":
                syms[2] = "2"

    # -- 分段 --------------------------------------------------------------
    @staticmethod
    def segment(text: str) -> List[Tuple[str, str]]:
        """按语言分段: 支持显式 <zh>/<en> 标签, 否则自动检测"""
        if "<zh>" in text or "<en>" in text:
            segs: List[Tuple[str, str]] = []
            lang = "zh"
            pos = 0
            for m in _RE_TAG.finditer(text):
                chunk = text[pos:m.start()]
                if chunk.strip():
                    segs.append((lang, chunk))
                tag = m.group(1)
                # 闭合标签后回到默认中文
                lang = "zh" if tag.startswith("/") else tag
                pos = m.end()
            if text[pos:].strip():
                segs.append((lang, text[pos:]))
            return [(lg, s) for lg, s in segs if s.strip()]

        segs: List[Tuple[str, str]] = []
        cur_lang = "zh"
        cur: List[str] = []
        for ch in text:
            if _RE_HAN.match(ch):
                lang = "zh"
            elif ch.isascii() and (ch.isalpha() or ch.isdigit()):
                lang = "en"
            else:
                lang = cur_lang
            if lang != cur_lang and cur:
                segs.append((cur_lang, "".join(cur)))
                cur = []
            cur_lang = lang
            cur.append(ch)
        if cur:
            segs.append((cur_lang, "".join(cur)))

        merged: List[Tuple[str, str]] = []
        for lang, s in segs:
            if merged and merged[-1][0] == lang:
                merged[-1] = (lang, merged[-1][1] + s)
            else:
                merged.append((lang, s))
        return merged

    # -- 音素 / ID ---------------------------------------------------------
    def _localize_numbers(self, segs: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
        """zh 语境里的数字/时间片断转汉字读法后并回 zh 段。

        仅处理"整段是数字/时间"且左右紧邻 zh 段的情形（如 "请到|3|号窗口"）；
        纯英文句（"his 30s"）、带字母的单位（"150mmHg"）保持英文音素。
        """
        if not segs:
            return segs
        conv = list(segs)
        for i, (lang, seg) in enumerate(conv):
            if lang != "en":
                continue
            zh_before = i > 0 and conv[i - 1][0] == "zh"
            zh_after = i + 1 < len(conv) and conv[i + 1][0] == "zh"
            if not (zh_before or zh_after):
                continue
            # 四位年份 + "年" → 逐位读（2026年 → 二零二六年）
            if (
                zh_after
                and len(seg) == 4
                and seg.isdigit()
                and conv[i + 1][1].startswith("年")
            ):
                conv[i] = ("zh", "".join(_DIGIT_HAN[int(d)] for d in seg))
                continue
            han = _number_to_zh(seg)
            if han:
                conv[i] = ("zh", han)
        merged: List[Tuple[str, str]] = []
        for lang, seg in conv:
            if merged and merged[-1][0] == lang:
                merged[-1] = (lang, merged[-1][1] + seg)
            else:
                merged.append((lang, seg))
        return merged

    def phonemize(self, text: str) -> List[str]:
        """文本 → 音素符号序列。默认不写入 <zh>/<en> token，对齐 hospital_ids。"""
        # 全角百分号/摄氏度统一成可分段形式（espeak 认 %，摄氏度是纯汉字）
        text = text.replace("％", "%").replace("℃", "摄氏度")
        seq: List[str] = []
        for lang, seg in self._localize_numbers(self.segment(text)):
            if lang == "zh":
                phs = self._zh_phonemes(seg)
                tags = ("<zh>", "</zh>")
            else:
                phs = self._en_phonemes(seg)
                tags = ("<en>", "</en>")
            if not phs:
                continue
            if self.use_lang_tags:
                seq.append(tags[0])
                seq.extend(phs)
                seq.append(tags[1])
            else:
                seq.extend(phs)
        return seq

    @staticmethod
    def _is_group_end(sym: str) -> bool:
        return sym in _GROUP_END

    def to_ids(self, phonemes: Sequence[str]) -> List[int]:
        """音素 → phoneme ids。本模型导出约定是 BOS + 音素 + EOS，BOS 后不插 PAD。"""
        ids: List[int] = [self._bos]
        for sym in phonemes:
            if sym not in self.phoneme_id_map:
                self._missing.add(sym)
                continue
            ids.extend(self.phoneme_id_map[sym])
            if self.pad_mode == "each" or self._is_group_end(sym):
                ids.append(self._pad)
        ids.append(self._eos)
        return ids

    def prepare(self, text: str) -> Tuple[List[int], List[str]]:
        """文本 → (phoneme ids, 音素序列)"""
        phs = self.phonemize(text)
        return self.to_ids(phs), phs

    @property
    def missing_phonemes(self) -> List[str]:
        """音素化过程中出现但不在模型音素表里的符号 (便于排查)"""
        return sorted(self._missing)
