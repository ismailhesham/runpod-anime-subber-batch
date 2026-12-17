import json
import os
import random
import re
import subprocess
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pysubs2

BASE_DIR = Path(__file__).resolve().parent
STYLE_JSON_PATH = BASE_DIR / "translator_style_celestial.json"
GLOSSARY_DIR = Path(os.environ.get("RUNPOD_GLOSSARY_ROOT", "/workspace/glossaries"))


def _glossary_dir() -> Path:
    """Resolve the glossary root: env override -> pod path -> repo-bundled folder."""
    env_root = os.environ.get("RUNPOD_GLOSSARY_ROOT", "").strip()
    if env_root:
        return Path(env_root)
    pod = Path("/workspace/glossaries")
    try:
        pod.mkdir(parents=True, exist_ok=True)
        return pod
    except OSError:
        return BASE_DIR / "glossaries"


def _repo_glossary_template() -> Dict:
    """Bundled starter glossary (repo: glossaries/glossary.example.json), or empty."""
    tmpl = BASE_DIR / "glossaries" / "glossary.example.json"
    try:
        if tmpl.is_file():
            data = json.loads(tmpl.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}
TEXT_SUB_CODECS = {"ass", "ssa", "subrip", "srt", "webvtt", "mov_text"}

INSTALLED_SAFE_FONTS = {
    "Bahij Nassim",
    "Bahij Mitra",
    "BKR Shahd Extra Bold",
    "AFSANEH_v2 KHWF",
    "Hayah",
    "Loving Stay",
    "Sovba Regular",
}

FONT_FALLBACK_MAP = {
    "AlHurraTxtreg": "Bahij Nassim",
    "SC_REHAN": "Hayah",
    "Bahij SultanNahia": "AFSANEH_v2 KHWF",
    "Berylium": "Sovba Regular",
    "Arabetics Harfi Regular": "Hayah",
    "Arphic PReisho Medium JIS": "Sovba Regular",
    "HSN Shahd Regular": "BKR Shahd Extra Bold",
    "HSN Shahd": "BKR Shahd Extra Bold",
    "khalaad Noora": "Hayah",
    "Catull": "Sovba Regular",
    "FF Dusha Arabic": "Bahij Nassim",
    "bader_al yadawi": "Bahij Mitra",
    "Hacen Tehran": "Bahij Mitra",
    "Arial": "Bahij Mitra",
    "Bahij Tanseek Pro": "Hayah",
}

# Family name inside the user-supplied font file when it differs from the name the
# translator's ASS styles request (fc-match needs the real family, e.g. "HSN Shahd"
# lives in the file as "HSN Shahd Regular").
REAL_FAMILY_ALIAS = {
    "HSN Shahd": "HSN Shahd Regular",
    "FF Dusha": "FF Dusha Arabic",
}

STYLE_PROFILE_VERSION = 7

DEFAULT_CELESTIAL_PROFILE = {
    "profile_version": STYLE_PROFILE_VERSION,
    "translator_profile": "celestial_dragons",
    "linguistic_rules": [
        "فصحى أدبية مكثفة، جمل قصيرة رشيقة (وسيط ~21 حرف، الحد الأقصى العملي 55 حرفاً بدون تكديس سطرين \\N)",
        "! و ، و ... تُكتب في بداية النص المنطقي لملفات ASS بدون RLE؛ بينما ؟ تبقى في آخر السطر؛ والتعجب مع الاستفهام: !...؟",
        "الجملة المقسومة على حدثين متتاليين (بالمقارنة مع context_before و context_after): اربط صياغتها نحوياً لتُقرأ بسلاسة عند التتابع، وتنتهي الأولى أو تبدأ الثانية بـ ...",
        "الكلام المقطوع فجأة: آخر حرف بالتطويل متبوعاً بـ ... في البداية مثل (...أنا لن أسـ)",
        "التلعثم: الحرف الأول + تطويل وشرطة + الكلمة كاملة مثل (مـ-مهلًا) أو (نحـ-نحتاج)",
        "الألقاب اليابانية تُحفظ بشرطة ملتصقة بالاسم: -سان، -ساما، -تشان، -كن، -دونو، -سينباي، -سينسي، والنداء بـ يا",
        "الألقاب والكنى الساخرة والمركبة (Portmanteaus مثل Baka-Asta ← غبيستا): صُغْها بلفظ عربي مدموج خفيف الظل يحمل نفس الإيقاع لا بترجمة حرفية مفككة",
        "التشكيل انتقائي وظيفي: تنوين النصب (حقًا، مهلًا، حتمًا) وتشكيل الضمائر للتفريق (أنتَ/أنتِ، لكَ/لكِ) وحافظ على تذكير وتأنيث المتكلم والمخاطب حسب السياق",
        "الشتائم والتعبيرات الانفعالية بأسلوب المترجم: أيها الوغد، أيها الوضيع، أيها الأحمق، تبًا، سحقًا",
        "تجنب الحشو المترجم حرفياً مثل (كما تعلم، في الواقع، هل أنت جاد) واستبدله بتعبيرات أنمي فصيحة موجزة ومشحونة عاطفياً",
        "حرف چ لصوت j الياباني، وحرف ڤ لصوت v في الأسماء والمصطلحات",
        "مصطلحات العالم الخيالي الخاصة تُكتب بنطقها مع ال التعريف، والمفاهيم الوصفية ذات المعنى تُترجم فصيحاً",
    ],
    "avoid_literal_idioms": {
        "Leave it to me": "دع الأمر لي / اعتمد عليّ (لا: اتركه لي)",
        "What's the big deal?": "ما الخطب في ذلك؟ / علامَ كل هذه الجلبة؟",
        "Don't get the wrong idea": "لا تسئ الفهم / لا يذهب ظنك بعيدًا",
        "You've got to be kidding me": "لا بد أنك تمزح / أمزاح هذا؟",
        "I see": "هكذا إذن / فهمت (حسب الموقف، لا: أنا أرى)",
        "Just in case": "تحسبًا لأي طارئ / من باب الاحتياط",
        "Pull yourself together": "تمالك نفسك / استجمع رباطة جأشك",
        "Make up your mind": "احسم أمرك / قرّر ما تريد",
        "Hold on / Wait a sec": "مهلًا / تريّث لحظة",
        "It can't be helped": "لا حيلة لنا / لا مفر من ذلك",
        "Nothing I can do": "ليس بيدي حيلة",
        "Long time no see": "طال غيابك / مضى زمن طويل",
        "Knock it off / Cut it out": "كفى هراءً / أوقف هذا فورًا",
        "No way!": "مستحيل! / لا يُعقل! (لا: لا طريق)",
        "Piece of cake": "أمر هيّن / أسهل من شربة ماء",
        "I'm counting on you": "أعوّل عليك / أملي معقود عليك",
        "What on earth...?": "ما الذي...؟ / ماذا دهاك...؟",
        "Take care of him/them": "تولَّ أمره / اقضِ عليه (في القتال) أو اعتنِ به (في السياق الهادئ)",
        "That reminds me": "على ذكر هذا / بالمناسبة",
        "Easier said than done": "القول أسهل من الفعل",
        "Look who's talking": "انظر من يتكلم / رمتني بدائها",
        "Give me a break": "أرحني من هذا الهراء / دعني وشأني",
    },
    "never_copy_errors": {
        "لم يبقى": "لم يبقَ",
        "لا يبقى ": "لا يبقَ ",
        "وحدكي": "وحدكِ",
        "أكان موجود ": "أكان موجودًا ",
        "أن يمضي كلًا": "أن يمضي كلٌّ",
        "اللذين ": "الذين ",
    },
    "few_shot_examples": [
        "!ما لنا غير هذا الآن",
        "!ستعرض نفسك للخطر",
        "،وبعد تكرار هذا عدة مرات",
        "،لن أشرح لكِ أسباب امتناعنا عن ذلك",
        "...المعذرة، تم الإيقاع بي في غفلةٍ مني",
        "...أنا لن أسـ",
        "تحسن التفكير بين الحين والآخر...",
        "هل أنتم بصحة جيدة؟",
        "أولم أخبركِ؟",
        "!من فعل هذا؟",
        "!أتثني على عدوك أثناء سير المعركة؟",
        "ألم تستمع أيها الأحمق؟",
        "!أيها الوغد",
        "لربما نودع أحدنا الآخر",
        "الموت أو الحياة بعد قتالكِ سيان",
        "أليس كذلك يا {NAME}-كن؟",
        "!انظر يا {NAME}-سان",
        "مـ-مهلًا",
    ],
    "responsive_geometry": {
        "bottom_collision_y_pct": 60.0,
        "presets": {
            "black_clover_style": {
                "layout_res_ratio": [0.333333, 0.333333],
                "blur_edge_h_ratio": 0.001852,
                "collision_mode": "style_top",
                "main_style_name": "Main",
                "top_style_name": "Top",
                "event_margin_v_overrides_h_pct": {"OP-Ara": 9.2593, "ED-Ara": 10.1852},
                "styles": {
                    "Main": {"font": "Bahij Nassim", "fs_h": 9.2593, "out_h": 0.2315, "shd_h": 0.0926, "mv_h": 4.3519, "ml_w": 1.5625, "mr_w": 1.5625, "sx": 90, "sy": 100, "an": 2, "bold": -1, "pri": "&H00FFFFFF", "out_c": "&H00000000", "back_c": "&H7F000000"},
                    "Top": {"font": "Bahij Nassim", "fs_h": 9.2593, "out_h": 0.2315, "shd_h": 0.0926, "mv_h": 4.3519, "ml_w": 1.5625, "mr_w": 1.5625, "sx": 90, "sy": 100, "an": 8, "bold": -1, "pri": "&H00FFFFFF", "out_c": "&H00000000", "back_c": "&H7F000000"},
                    "Narrator": {"font": "Bahij Nassim", "fs_h": 9.2593, "out_h": 0.2315, "shd_h": 0.0926, "mv_h": 5.5556, "ml_w": 1.5625, "mr_w": 1.5625, "sx": 90, "sy": 100, "an": 2, "bold": -1, "pri": "&H00FFFFFF", "out_c": "&H00112F4A", "back_c": "&H7F000000"},
                    "Narrator - Top": {"font": "Bahij Nassim", "fs_h": 9.2593, "out_h": 0.2315, "shd_h": 0.0926, "mv_h": 2.7778, "ml_w": 1.5625, "mr_w": 1.5625, "sx": 90, "sy": 100, "an": 8, "bold": -1, "pri": "&H00FFFFFF", "out_c": "&H00112F4A", "back_c": "&H7F000000"},
                    "Note": {"font": "Bahij Mitra", "fs_h": 6.9444, "out_h": 0.2778, "shd_h": 0.0, "mv_h": 1.8519, "ml_w": 0.7812, "mr_w": 0.7812, "sx": 100, "sy": 100, "an": 8, "bold": 0, "pri": "&H00FFFFFF", "out_c": "&H00000000", "back_c": "&H00000000"},
                    "Signs": {"font": "Bahij Mitra", "fs_h": 6.9444, "out_h": 0.1852, "shd_h": 0.0, "mv_h": 0.0, "ml_w": 0.0, "mr_w": 0.0, "sx": 100, "sy": 100, "an": 5, "bold": 0, "pri": "&H00FFFFFF", "out_c": "&H00000000", "back_c": "&H00000000"},
                    "Rights": {"font": "Bahij Tanseek Pro", "fs_h": 6.4815, "out_h": 0.3704, "shd_h": 0.0, "mv_h": 1.8519, "ml_w": 1.0417, "mr_w": 1.0417, "sx": 100, "sy": 100, "an": 9, "bold": -1, "pri": "&H00FFF8F7", "out_c": "&H00260ABC", "back_c": "&H00322F2A"},
                    "OP-Ara": {"font": "Hayah", "fs_h": 10.1852, "out_h": 0.1852, "shd_h": 0.0, "mv_h": 1.8519, "ml_w": 0.0, "mr_w": 0.0, "sx": 100, "sy": 100, "an": 2, "bold": 0, "pri": "&H00FFFFFF", "out_c": "&H00000000", "back_c": "&H00FFFFFF"},
                    "OP-Rom": {"font": "Sovba Regular", "fs_h": 7.4074, "out_h": 0.1852, "shd_h": 0.0, "mv_h": 2.7778, "ml_w": 0.0, "mr_w": 0.0, "sx": 100, "sy": 100, "an": 8, "bold": 0, "pri": "&H00FFFFFF", "out_c": "&H00000000", "back_c": "&H00FFFFFF"},
                    "ED-Ara": {"font": "Hayah", "fs_h": 10.1852, "out_h": 0.2778, "shd_h": 0.0, "mv_h": 3.2407, "ml_w": 0.0, "mr_w": 0.0, "sx": 100, "sy": 100, "an": 2, "bold": 0, "pri": "&H00E2F4F3", "out_c": "&H00000000", "back_c": "&H00000000"},
                    "ED-Rom": {"font": "Sovba Regular", "fs_h": 7.4074, "out_h": 0.2778, "shd_h": 0.0, "mv_h": 2.7778, "ml_w": 0.0, "mr_w": 0.0, "sx": 100, "sy": 100, "an": 8, "bold": -1, "pri": "&H00E2F4F3", "out_c": "&H00000000", "back_c": "&H00000000"},
                },
            },
            "bleach_style": {
                "layout_res_ratio": None,
                "blur_edge_h_ratio": 0.0,
                "collision_mode": "inline_an8",
                "main_style_name": "Main",
                "top_style_name": "Top",
                "event_margin_v_overrides_h_pct": {},
                "styles": {
                    "Main": {"font": "Bahij Nassim", "fs_h": 9.7222, "out_h": 0.2778, "shd_h": 0.0185, "mv_h": 3.2407, "ml_w": 1.0417, "mr_w": 1.0417, "sx": 95, "sy": 100, "an": 2, "bold": -1, "pri": "&H00FFFFFF", "out_c": "&H0F000000", "back_c": "&H00000000"},
                    "Top": {"font": "Bahij Nassim", "fs_h": 9.7222, "out_h": 0.2778, "shd_h": 0.0185, "mv_h": 3.2407, "ml_w": 1.0417, "mr_w": 1.0417, "sx": 95, "sy": 100, "an": 8, "bold": -1, "pri": "&H00FFFFFF", "out_c": "&H0F000000", "back_c": "&H00000000"},
                    "Main (Blue)": {"font": "Bahij Nassim", "fs_h": 9.7222, "out_h": 0.2778, "shd_h": 0.0185, "mv_h": 3.2407, "ml_w": 1.0417, "mr_w": 1.0417, "sx": 95, "sy": 100, "an": 2, "bold": -1, "pri": "&H00FFFFFF", "out_c": "&H0F7F2F14", "back_c": "&H007F2F14"},
                    "Narrator": {"font": "AlHurraTxtreg", "fs_h": 10.1852, "out_h": 0.2346, "shd_h": 0.1481, "mv_h": 2.7778, "ml_w": 10.3125, "mr_w": 10.3125, "sx": 95, "sy": 100, "an": 2, "bold": -1, "pri": "&H00E7FCFF", "out_c": "&H001A3F5A", "back_c": "&H641A3F5A"},
                    "Narrator - Top": {"font": "AlHurraTxtreg", "fs_h": 10.1852, "out_h": 0.2346, "shd_h": 0.1481, "mv_h": 2.7778, "ml_w": 10.3125, "mr_w": 10.3125, "sx": 95, "sy": 100, "an": 8, "bold": -1, "pri": "&H00E7FCFF", "out_c": "&H001A3F5A", "back_c": "&H641A3F5A"},
                    "Note": {"font": "Bahij Nassim", "fs_h": 6.9444, "out_h": 0.3704, "shd_h": 0.0, "mv_h": 1.8519, "ml_w": 0.0, "mr_w": 0.0, "sx": 100, "sy": 100, "an": 8, "bold": 0, "pri": "&H00FFFFFF", "out_c": "&H58494949", "back_c": "&H64101010"},
                    "Signs": {"font": "Arial", "fs_h": 4.6296, "out_h": 0.0, "shd_h": 0.0, "mv_h": 0.0, "ml_w": 0.0, "mr_w": 0.0, "sx": 100, "sy": 100, "an": 5, "bold": -1, "pri": "&H00FFFFFF", "out_c": "&H00000000", "back_c": "&H00000000"},
                    "Attack": {"font": "Bahij SultanNahia", "fs_h": 12.037, "out_h": 0.2469, "shd_h": 0.0247, "mv_h": 1.3889, "ml_w": 0.6771, "mr_w": 0.6771, "sx": 100, "sy": 100, "an": 2, "bold": -1, "pri": "&H00FFFFFF", "out_c": "&H32000000", "back_c": "&HB4F2FFFD"},
                    "Rights": {"font": "Bahij Tanseek Pro", "fs_h": 6.4815, "out_h": 0.3704, "shd_h": 0.0, "mv_h": 1.8519, "ml_w": 1.0417, "mr_w": 1.0417, "sx": 100, "sy": 100, "an": 9, "bold": -1, "pri": "&H00FFF8F7", "out_c": "&H00260ABC", "back_c": "&H00322F2A"},
                    "OP-Ara": {"font": "SC_REHAN", "fs_h": 8.3333, "out_h": 0.2037, "shd_h": 0.0, "mv_h": 1.8519, "ml_w": 0.0, "mr_w": 0.0, "sx": 100, "sy": 100, "an": 2, "bold": -1, "pri": "&H00FFFFFF", "out_c": "&H00000000", "back_c": "&H7F404040"},
                    "OP-Rom": {"font": "Berylium", "fs_h": 8.3333, "out_h": 0.2037, "shd_h": 0.0, "mv_h": 0.9259, "ml_w": 1.5625, "mr_w": 1.5625, "sx": 100, "sy": 100, "an": 8, "bold": -1, "pri": "&H00FFFFFF", "out_c": "&H00000000", "back_c": "&H7F404040"},
                    "ED-Ara": {"font": "Arabetics Harfi Regular", "fs_h": 8.7963, "out_h": 0.2037, "shd_h": 0.0, "mv_h": 1.8519, "ml_w": 0.0, "mr_w": 0.0, "sx": 100, "sy": 100, "an": 2, "bold": -1, "pri": "&H00FFFFFF", "out_c": "&H00000000", "back_c": "&H7F404040"},
                    "ED-Rom": {"font": "Arphic PReisho Medium JIS", "fs_h": 7.4074, "out_h": 0.2037, "shd_h": 0.0, "mv_h": 0.9259, "ml_w": 1.5625, "mr_w": 1.5625, "sx": 100, "sy": 100, "an": 8, "bold": 0, "pri": "&H00FFFFFF", "out_c": "&H00000000", "back_c": "&H7F404040"},
                },
            },
        },
    },
}


@dataclass
class SubEntry:
    index: int
    start_ms: int
    end_ms: int
    target_style: str
    actor: str
    plain_text: str
    preserved_tags: str
    keep_untranslated: bool = False
    src_playres_x: int = 1920
    src_playres_y: int = 1080


def ensure_style_profile() -> Dict:
    """Load translator_style_celestial.json or write default Celestial profile if missing."""
    if STYLE_JSON_PATH.is_file():
        try:
            loaded = json.loads(STYLE_JSON_PATH.read_text(encoding="utf-8"))
            if (
                "responsive_geometry" in loaded
                and "presets" in loaded.get("responsive_geometry", {})
                and int(loaded.get("profile_version", 0)) >= STYLE_PROFILE_VERSION
            ):
                return loaded
        except Exception:
            pass
    try:
        STYLE_JSON_PATH.write_text(
            json.dumps(DEFAULT_CELESTIAL_PROFILE, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass
    return DEFAULT_CELESTIAL_PROFILE


def _norm_font_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _user_added_font_file(font_name: str) -> bool:
    """True if the user dropped a matching .ttf/.otf into fonts/ (e.g. SC_REHAN.ttf)."""
    wanted = _norm_font_key(font_name)
    if not wanted:
        return False
    try:
        for p in (BASE_DIR / "fonts").glob("*"):
            if p.suffix.lower() not in (".ttf", ".otf"):
                continue
            stem = _norm_font_key(p.stem)
            if stem == wanted or stem.startswith(wanted) or wanted.startswith(stem):
                return True
    except OSError:
        pass
    return False


def _safe_font(font_name: str) -> str:
    """Use the translator's exact font when installed; otherwise fall back gracefully.

    If the user later adds the real font file (e.g. SC_REHAN.ttf) to fonts/, it is
    picked up automatically on the next run — no code change needed.
    """
    if not font_name:
        return "Bahij Nassim"
    if font_name in INSTALLED_SAFE_FONTS:
        return font_name
    if font_name in REAL_FAMILY_ALIAS and _user_added_font_file(REAL_FAMILY_ALIAS[font_name]):
        return REAL_FAMILY_ALIAS[font_name]
    if _user_added_font_file(font_name):
        return font_name
    return FONT_FALLBACK_MAP.get(font_name, "Bahij Nassim")


def _build_celestial_system_prompt(
    series_name: str = "",
    glossary: Optional[Dict] = None,
    episode_brief: Optional[Dict] = None,
) -> str:
    prof = ensure_style_profile()
    rules_txt = "\n".join(f"- {r}" for r in prof.get("linguistic_rules", []))
    idioms = prof.get("avoid_literal_idioms") or {}
    idioms_txt = ""
    if isinstance(idioms, dict) and idioms:
        idioms_txt = "\n\n### تجنب الترجمة الحرفية لهذه التعبيرات الشائعة:\n" + "\n".join(
            f"- {k} ← {v}" for k, v in list(idioms.items())[:24]
        )
    examples = prof.get("few_shot_examples", [])
    ex_lines = []
    for item in examples[:24]:
        ex_lines.append(f"  • {item['ar'] if isinstance(item, dict) else item}")
    examples_txt = "\n".join(ex_lines)

    glossary_block = ""
    if glossary and any(glossary.get(k) for k in ("names", "transliterate", "translate")):
        glossary_block = (
            "\n\n### المعتَمَد الإلزامي لقاموس هذا الأنمي (التزم به حرفياً، واحترم جنس الشخصية m=مذكر / f=مؤنث في الضمائر والأفعال):\n"
            + json.dumps(
                {
                    "series": series_name or glossary.get("series", ""),
                    "character_names": glossary.get("names", {}),
                    "transliterate_terms": glossary.get("transliterate", {}),
                    "translate_terms": glossary.get("translate", {}),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    elif series_name.strip():
        glossary_block = f"\n\n### سياق العمل: هذا الحوار من أنمي «{series_name.strip()}». وحّد كتابة أسماء الشخصيات والتقنيات بدقة."

    brief_block = ""
    if isinstance(episode_brief, dict) and any(episode_brief.get(k) for k in ("summary", "speakers", "nicknames_and_terms")):
        brief_block = (
            "\n\n### ملخص وسياق هذه الحلقة تحديداً (التزم بجنس الشخصيات ونبرة الحوار والألقاب المبتكرة):\n"
            + json.dumps(episode_brief, ensure_ascii=False, indent=2)
        )

    return f"""أنت مترجم أنمي عربي محترف تحاكي البصمة اللغوية والأسلوبية لفريق Celestial-Dragons بدقة 95%+.
مهمتك ترجمة عناصر "items" في الحمولة المرسلة (من الإنجليزية أو اليابانية المفرّغة صوتياً) إلى العربية الفصحى الأدبية المكثفة الحية — ترجمة معنى ومشاعر ونبرة لا ترجمة حرفية جافة.

### القواعد الصارمة لأسلوب المترجم:
{rules_txt}
- إذا وُجد حقل "context_before" أو "context_after" فهما لقراءة السياق وضبط التذكير والتأنيث والربط النحوي للسطور المقسومة فقط — لا تُعد ترجمتهما ولا تُدرج معرّفاتهما في الناتج.
- لوحّت الشخصية بلقب ساخر مدموج أو نكتة لفظية، انقل روح السخرية بدمج أو صياغة عربية طبيعية موجزة (مثل Baka-Asta ← غبيستا)، ووزّع نبرة الكلام حسب المتحدث (متغطرس/حماسي/ساخر/وقور).
- ممنوع تماماً استخدام كسر السطر (\\N) داخل جمل الحوار العادي؛ اجعل الصياغة مكثفة ورشيقة في سطر واحد متماسك.
- للستايل "Narrator" أو "Narrator - Top": استخدم سرداً أدبياً فخيماً.
- للستايل "OP-Ara" أو "ED-Ara": استخدم صياغة شاعرية غنائية موزونة.
- للستايل "Signs": اجعل الترجمة موجزة جداً كعنوان لافتة أو اسم مكان أو تقنية دون حشو.
- تجنب الأخطاء النحوية الشائعة (مثل: اكتب «لم يبقَ» وليس «لم يبقى»، «وحدكِ» وليس «وحدكي»).{idioms_txt}

### نماذج مرجعية حية من أسلوب المترجم في الصياغة وعلامات الترقيم:
{examples_txt}{glossary_block}{brief_block}

### صيغة الإخراج الإلزامية:
أرجع كائن JSON صالحاً فقط (بدون أي شرح أو علامات markdown) يحتوي على كل مفتاح "id" موجود في "items" وقيمته الترجمة العربية النهائية كاملة دون إسقاط أو دمج أي سطر."""


def probe_embedded_subtitles(video_path: str, english_required: bool = False) -> Optional[Tuple[int, str]]:
    """Find the best embedded text dialogue subtitle stream in an MKV/MP4.
    When `english_required=True`, rejects RAW / signs-only / non-English tracks."""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "s",
        "-show_entries", "stream=index,codec_name:stream_tags=language,title",
        "-of", "json",
        video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        return None

    streams = json.loads(res.stdout or "{}").get("streams", [])
    candidates = []
    for pos, st in enumerate(streams):
        codec = (st.get("codec_name") or "").lower()
        if codec not in TEXT_SUB_CODECS:
            continue
        tags = st.get("tags") or {}
        lang = (tags.get("language") or "").lower()
        title = (tags.get("title") or "").lower()
        is_signs_only = ("sign" in title or "song" in title) and "full" not in title and "dialogue" not in title and "eng" not in title
        if english_required:
            if is_signs_only:
                continue
            if lang and lang not in ("eng", "en", "english", "und", "unk"):
                continue
        score = (12 if lang in ("eng", "en", "english") else 4) + (6 if codec in ("ass", "ssa") else 0)
        if is_signs_only:
            score -= 8
        candidates.append((score, pos, codec))

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1], candidates[0][2]


def extract_embedded_subtitle(video_path: str, sub_pos: int, codec: str, out_dir: str) -> str:
    ext = ".ass" if codec in ("ass", "ssa") else ".srt"
    out_path = os.path.join(out_dir, f"extracted_source{ext}")
    res = subprocess.run(
        ["ffmpeg", "-y", "-i", video_path, "-map", f"0:s:{sub_pos}", out_path],
        capture_output=True, text=True,
    )
    if res.returncode != 0 or not os.path.isfile(out_path):
        raise RuntimeError(f"Failed to extract subtitle: {res.stderr[-300:]}")
    return out_path


def _extract_16k_mono_pcm(video_path: str, wav_path: str) -> np.ndarray:
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-i", video_path,
        "-vn", "-ac", "1", "-ar", "16000", "-acodec", "pcm_s16le",
        wav_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not os.path.isfile(wav_path):
        raise RuntimeError(f"FFmpeg audio extraction failed: {res.stderr[-300:]}")

    with wave.open(wav_path, "rb") as wf:
        raw_bytes = wf.readframes(wf.getnframes())
    try:
        os.remove(wav_path)
    except OSError:
        pass
    return np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32) / 32768.0


def _split_whisper_words_cleanly(seg, max_chars: int = 48) -> List[Tuple[int, int, str]]:
    """Use word_timestamps to avoid long multi-line stacked events without \\N."""
    words = getattr(seg, "words", None) or []
    txt_full = (seg.text or "").strip()
    if not txt_full:
        return []
    if not words or len(txt_full) <= max_chars:
        return [(int(seg.start * 1000), int(seg.end * 1000), txt_full)]

    chunks: List[Tuple[int, int, str]] = []
    cur_words: List[str] = []
    cur_start: Optional[float] = None
    cur_end: float = seg.start

    for w in words:
        w_txt = (w.word or "")
        if cur_start is None:
            cur_start = float(w.start)
        candidate = "".join(cur_words) + w_txt
        if cur_words and len(candidate.strip()) > max_chars:
            part_txt = "".join(cur_words).strip()
            if part_txt:
                chunks.append((int(cur_start * 1000), int(cur_end * 1000), f"{part_txt}..."))
            cur_words = [w_txt]
            cur_start = float(w.start)
            cur_end = float(w.end)
        else:
            cur_words.append(w_txt)
            cur_end = float(w.end)

    if cur_words and cur_start is not None:
        tail_txt = "".join(cur_words).strip()
        if tail_txt:
            prefix = "..." if chunks else ""
            chunks.append((int(cur_start * 1000), int(cur_end * 1000), f"{prefix}{tail_txt}"))

    return chunks or [(int(seg.start * 1000), int(seg.end * 1000), txt_full)]


def transcribe_with_whisper(
    video_path: str,
    out_srt_path: str,
    model_size: str = "large-v3",
    log_cb: Optional[Callable[[str], None]] = None,
    initial_prompt: str = "",
) -> str:
    from faster_whisper import WhisperModel

    device, compute_type = "cuda", "float16"
    try:
        import torch
        if not torch.cuda.is_available():
            device, compute_type = "cpu", "int8"
    except Exception:
        pass

    os.makedirs(os.path.dirname(os.path.abspath(out_srt_path)), exist_ok=True)
    tmp_wav = os.path.join(os.path.dirname(os.path.abspath(out_srt_path)), "_whisper_16k.wav")

    if log_cb:
        log_cb("[whisper_prog] 2.0% | استخراج الصوت النقي عبر FFmpeg (16kHz)...")
    audio_array = _extract_16k_mono_pcm(video_path, tmp_wav)
    total_dur = max(0.1, float(len(audio_array)) / 16000.0)

    if log_cb:
        log_cb(f"Loading faster-whisper ({model_size}) on {device} (word_timestamps=True)...")
        log_cb(f"[whisper_prog] 5.0% | تحميل موديل Whisper ({model_size}) على {device}...")

    whisper_cache = os.environ.get("WHISPER_CACHE_DIR", "/workspace/models/whisper")
    os.makedirs(whisper_cache, exist_ok=True)
    model = WhisperModel(model_size, device=device, compute_type=compute_type, download_root=whisper_cache)
    t_kwargs: Dict = {
        "beam_size": 5,
        "vad_filter": True,
        "word_timestamps": True,
        "condition_on_previous_text": False,
    }
    if (initial_prompt or "").strip():
        t_kwargs["initial_prompt"] = initial_prompt.strip()[:450]
    segments, info = model.transcribe(audio_array, **t_kwargs)
    if log_cb:
        log_cb(f"Detected audio language: {info.language} ({info.language_probability:.2f})")

    subs = pysubs2.SSAFile()
    last_emit = 0.0
    for seg in segments:
        for st_ms, en_ms, part_text in _split_whisper_words_cleanly(seg):
            if en_ms <= st_ms:
                en_ms = st_ms + 700
            subs.append(pysubs2.SSAEvent(start=st_ms, end=en_ms, text=part_text, style="Main"))
        now_t = time.monotonic()
        if log_cb and (now_t - last_emit >= 0.5):
            last_emit = now_t
            pct = min(99.5, (float(seg.end) / total_dur) * 100.0)
            cm, cs = divmod(int(seg.end), 60)
            tm, ts = divmod(int(total_dur), 60)
            log_cb(f"[whisper_prog] {pct:.1f}% | {cm:02d}:{cs:02d} / {tm:02d}:{ts:02d}")

    if log_cb:
        log_cb("[whisper_prog] 100.0% | اكتمل التفريغ الصوتي وتقسيم الجمل 100%")
    subs.save(out_srt_path)
    return out_srt_path


def _classify_style(orig_style: str, orig_actor: str, raw_text: str) -> Tuple[str, bool]:
    s, a = (orig_style or "").lower(), (orig_actor or "").lower()
    if re.search(r"\brom|kara", s):
        return ("ED-Rom" if re.search(r"\bed\b|ending", s) else "OP-Rom"), True
    if re.search(r"\bop\b|opening", s):
        return "OP-Ara", False
    if re.search(r"\bed\b|ending", s):
        return "ED-Ara", False
    if "narrat" in s or "narrat" in a:
        return ("Narrator - Top" if ("top" in s or "\\an8" in raw_text) else "Narrator"), False
    if "note" in s or "tl" in a:
        return "Note", False
    if "attack" in s or "technique" in s or "spell" in s:
        return "Attack", False
    if any(k in s for k in ("sign", "title", "caption", "screen", "board")) or "sign" in a or "\\pos(" in raw_text or "\\move(" in raw_text:
        return "Signs", False
    if "right" in s or "credit" in s:
        return "Rights", False
    if "blue" in s:
        return "Main (Blue)", False
    if "top" in s or "overlap" in s or "\\an8" in raw_text:
        return "Top", False
    return "Main", False


def _extract_layout_tags(raw_text: str) -> str:
    tags = []
    for block in re.findall(r"\{([^}]*)\}", raw_text):
        for m in re.finditer(
            r"\\(?:pos|move|fad|fade|org)\([^)]*\)|\\(?:an\d|frz-?[\d.]+|blur[\d.]+|bord[\d.]+|fs[\d.]+|c&H[0-9A-Fa-f]+&|3c&H[0-9A-Fa-f]+&)",
            block,
        ):
            tags.append(m.group(0))
    return "".join(tags)


def parse_source_subtitles(sub_path: str) -> List[SubEntry]:
    subs = pysubs2.load(sub_path, encoding="utf-8")
    src_px = int(float(subs.info.get("PlayResX", 1920) or 1920))
    src_py = int(float(subs.info.get("PlayResY", 1080) or 1080))
    entries: List[SubEntry] = []

    for ev in subs:
        if ev.is_comment:
            continue
        raw = ev.text.strip()
        if not raw or re.search(r"\\p[1-9]", raw):
            continue
        target_style, keep_untranslated = _classify_style(ev.style, ev.name, raw)
        plain = re.sub(r"\{[^}]*\}", "", raw).replace("\\N", " ").replace("\\n", " ").strip()
        plain = re.sub(r"\s{2,}", " ", plain)
        if not plain:
            continue
        entries.append(
            SubEntry(
                index=len(entries),
                start_ms=ev.start,
                end_ms=ev.end,
                target_style=target_style,
                actor=ev.name or "",
                plain_text=plain,
                preserved_tags=_extract_layout_tags(raw) if target_style == "Signs" else "",
                keep_untranslated=keep_untranslated,
                src_playres_x=src_px,
                src_playres_y=src_py,
            )
        )
    return entries


def shift_subtitle_entries(entries: List[SubEntry], offset_ms: int) -> None:
    """Shift start_ms and end_ms in-place cleanly, clamping to >= 0."""
    delta = int(offset_ms or 0)
    if not delta:
        return
    for ev in entries:
        ev.start_ms = max(0, int(ev.start_ms) + delta)
        ev.end_ms = max(ev.start_ms + 200, int(ev.end_ms) + delta)


def auto_align_subtitle_entries(
    target_entries: List[SubEntry],
    ref_sub_path: str,
    log_cb: Optional[Callable[[str], None]] = None,
) -> int:
    """Detect and fix constant timing offset (e.g. Mirai WEB vs BD release) against MKV's native subtitle track."""
    if not ref_sub_path or not os.path.isfile(ref_sub_path):
        return 0
    try:
        ref_all = parse_source_subtitles(ref_sub_path)
    except Exception:
        return 0

    def _dlg_only(items: List[SubEntry]) -> List[SubEntry]:
        return [
            e for e in items
            if not getattr(e, "keep_untranslated", False)
            and getattr(e, "target_style", "") != "Signs"
            and (int(e.end_ms) - int(e.start_ms)) >= 450
            and int(e.start_ms) >= 12000
        ][:320]

    tgt_dlg = _dlg_only(target_entries)
    ref_dlg = _dlg_only(ref_all)
    if len(tgt_dlg) < 15 or len(ref_dlg) < 15:
        return 0

    # Quantize pairwise start-time differences within +-25s when line durations are roughly similar
    bin_hits: Dict[int, List[Tuple[int, int]]] = {}
    for ti, t_ev in enumerate(tgt_dlg):
        t_dur = int(t_ev.end_ms) - int(t_ev.start_ms)
        for r_ev in ref_dlg:
            d_ms = int(r_ev.start_ms) - int(t_ev.start_ms)
            if d_ms < -25000 or d_ms > 25000:
                continue
            r_dur = int(r_ev.end_ms) - int(r_ev.start_ms)
            if abs(r_dur - t_dur) > 1800:
                continue
            bk = int(round(d_ms / 200.0) * 200)
            bin_hits.setdefault(bk, []).append((ti, d_ms))

    if not bin_hits:
        return 0

    best_bin = max(
        bin_hits.keys(),
        key=lambda b: len({ti for k in (b - 200, b, b + 200) for ti, _ in bin_hits.get(k, ())}),
    )
    peak_pairs = [pair for k in (best_bin - 400, best_bin - 200, best_bin, best_bin + 200, best_bin + 400) for pair in bin_hits.get(k, ())]
    zero_pairs = [pair for k in (-400, -200, 0, 200, 400) for pair in bin_hits.get(k, ())]
    peak_unique = len({ti for ti, _ in peak_pairs})
    zero_unique = len({ti for ti, _ in zero_pairs})

    if not peak_pairs:
        return 0
    vals = sorted(d for _, d in peak_pairs)
    shift_ms = int(vals[len(vals) // 2])

    min_agree = max(15, int(len(tgt_dlg) * 0.25))
    if abs(shift_ms) < 350 or peak_unique < min_agree or peak_unique < int(zero_unique * 1.5):
        return 0

    shift_subtitle_entries(target_entries, shift_ms)
    if log_cb:
        log_cb(
            f"⏱️ ضبط تلقائي للتوقيت: تم تحريك الترجمة {shift_ms / 1000.0:+.2f} ثانية "
            f"لتطابق توقيت الفيديو ({peak_unique}/{len(tgt_dlg)} سطر متطابق)."
        )
    return shift_ms


def auto_align_subtitle_to_audio(
    target_entries: List[SubEntry],
    video_path: str,
    work_dir: str,
    log_cb: Optional[Callable[[str], None]] = None,
) -> int:
    """Align external subtitles directly against RAW video audio via ffsubsync (only when video has no embedded English sub)."""
    import shutil
    import sys

    if not target_entries or not video_path or not os.path.isfile(video_path):
        return 0

    dlg = [
        e for e in target_entries
        if not getattr(e, "keep_untranslated", False)
        and getattr(e, "target_style", "") != "Signs"
        and (int(e.end_ms) - int(e.start_ms)) >= 450
        and int(e.start_ms) >= 12000
        and str(getattr(e, "plain_text", "") or "").strip()
    ]
    if len(dlg) < 8:
        return 0

    os.makedirs(work_dir, exist_ok=True)
    in_srt = os.path.join(work_dir, "ffsubsync_in.srt")
    out_srt = os.path.join(work_dir, "ffsubsync_out.srt")

    ssa_in = pysubs2.SSAFile()
    for ev in dlg:
        ssa_in.events.append(
            pysubs2.SSAEvent(start=int(ev.start_ms), end=int(ev.end_ms), text=str(ev.plain_text))
        )
    ssa_in.save(in_srt, format_="srt")

    exe = shutil.which("ffsubsync") or shutil.which("ffs")
    base_cmd = [exe] if exe else [sys.executable, "-m", "ffsubsync"]
    cmd = base_cmd + [video_path, "-i", in_srt, "-o", out_srt, "--max-offset-seconds", "60"]

    if log_cb:
        log_cb("🔊 فيديو RAW بدون ترجمة داخلية: جاري مطابقة توقيت الترجمة مع الصوت تلقائياً (ffsubsync)...")

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except Exception as exc:
        if log_cb:
            log_cb(f"⚠️ تعذر تشغيل ffsubsync لضبط صوت الـ RAW ({exc}) — سيُستخدم التوقيت الحالي.")
        return 0

    if res.returncode != 0 or not os.path.isfile(out_srt):
        if log_cb:
            err_tail = (res.stderr or res.stdout or "").strip().splitlines()
            detail = err_tail[-1] if err_tail else f"code {res.returncode}"
            log_cb(f"⚠️ تعذر ضبط توقيت الـ RAW عبر ffsubsync ({detail}) — يمكنك استخدام الإزاحة اليدوية لو احتجت.")
        return 0

    try:
        ssa_out = pysubs2.load(out_srt)
    except Exception:
        return 0

    if len(ssa_out.events) != len(ssa_in.events) or not ssa_out.events:
        return 0

    old_starts = np.array([int(ev.start) for ev in ssa_in.events], dtype=np.float64)
    new_starts = np.array([int(ev.start) for ev in ssa_out.events], dtype=np.float64)
    deltas = new_starts - old_starts
    median_ms = int(round(float(np.median(deltas))))
    drift_ms = float(abs(deltas[-1] - deltas[0])) if len(deltas) >= 2 else 0.0

    if abs(median_ms) > 65000:
        if log_cb:
            log_cb(f"⚠️ تم تجاهل إزاحة غير منطقية من ffsubsync ({median_ms / 1000.0:+.2f} ثانية).")
        return 0

    # Split-half check: handles mid-episode commercial breaks / Eyecatch shifts between 1st & 2nd halves
    if len(deltas) >= 16 and (int(old_starts[-1]) - int(old_starts[0])) >= 600000:
        mid_ms = max(600000, int(0.5 * (int(old_starts[0]) + int(old_starts[-1]))))
        mask1 = old_starts < mid_ms
        mask2 = old_starts >= mid_ms
        if int(np.sum(mask1)) >= 6 and int(np.sum(mask2)) >= 6:
            d1 = int(round(float(np.median(deltas[mask1]))))
            d2 = int(round(float(np.median(deltas[mask2]))))
            if abs(d2 - d1) >= 800 and abs(d1) <= 65000 and abs(d2) <= 65000:
                for ev in target_entries:
                    delta = d1 if int(ev.start_ms) < mid_ms else d2
                    ev.start_ms = max(0, int(ev.start_ms) + delta)
                    ev.end_ms = max(ev.start_ms + 200, int(ev.end_ms) + delta)
                if log_cb:
                    log_cb(
                        f"⏱️ ضبط ذكي على جزئين (تجاوز الفاصل الإعلاني): "
                        f"النصف الأول {d1 / 1000.0:+.2f} ث، النصف الثاني {d2 / 1000.0:+.2f} ث."
                    )
                return int(round(0.5 * (d1 + d2)))

    # Constant offset vs framerate drift handling (preserves all ASS styles, Signs, and multi-line formatting)
    if drift_ms <= 450.0:
        if abs(median_ms) < 250:
            if log_cb:
                log_cb("✓ التوقيت متطابق بالفعل مع صوت الـ RAW (لا يحتاج تعديل).")
            return 0
        shift_subtitle_entries(target_entries, median_ms)
        if log_cb:
            log_cb(f"⏱️ ضبط تلقائي لصوت الـ RAW: تم تحريك الترجمة {median_ms / 1000.0:+.2f} ثانية.")
        return median_ms

    slope, intercept = np.polyfit(old_starts, new_starts, 1)
    if 0.90 <= float(slope) <= 1.10:
        for ev in target_entries:
            ns = max(0, int(round(float(slope) * int(ev.start_ms) + float(intercept))))
            ne = max(ns + 200, int(round(float(slope) * int(ev.end_ms) + float(intercept))))
            ev.start_ms = ns
            ev.end_ms = ne
        if log_cb:
            log_cb(f"⏱️ ضبط تلقائي لصوت الـ RAW (مع معالجة فرق السرعة): إزاحة متوسطة {median_ms / 1000.0:+.2f} ثانية.")
        return median_ms

    shift_subtitle_entries(target_entries, median_ms)
    if log_cb:
        log_cb(f"⏱️ ضبط تلقائي لصوت الـ RAW: تم تحريك الترجمة {median_ms / 1000.0:+.2f} ثانية.")
    return median_ms


def _resolve_deepseek_fallback_key(fallback_api_key: str = "") -> str:
    k = (fallback_api_key or "").strip()
    if k:
        return k
    env_k = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if env_k:
        return env_k
    sec_path = os.environ.get("RUNPOD_SECRETS_FILE", "/workspace/subber_secrets.json")
    try:
        if os.path.isfile(sec_path):
            data = json.loads(Path(sec_path).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return str(data.get("DEEPSEEK_API_KEY") or "").strip()
    except Exception:
        pass
    return ""


def _call_llm_json(
    system_prompt: str,
    user_payload: str,
    provider: str,
    api_key: str,
    model_name: str,
    base_url: str,
    log_cb: Optional[Callable[[str], None]] = None,
    fallback_api_key: str = "",
    max_retries: int = 5,
    temperature: float = 0.35,
) -> Dict:
    """Unified LLM JSON caller with multi-key rotation and Gemini -> DeepSeek automatic fallback."""
    prov = (provider or "deepseek").lower()
    key = api_key.strip()
    ds_fallback = _resolve_deepseek_fallback_key(fallback_api_key)

    if ("gemini" in prov or prov == "auto") and not key and ds_fallback:
        if log_cb:
            log_cb("🔄 لا يوجد مفتاح Gemini — التبديل التلقائي إلى DeepSeek API...")
        prov = "deepseek"
        key = ds_fallback
        model_name = "deepseek-flash"
        base_url = "https://api.deepseek.com"
    elif not key and "local" not in prov:
        raise ValueError("يرجى إدخال مفتاح API Key في خانة الإعدادات أولاً.")

    key_pool = [k for k in re.split(r"[\s,;]+", key) if k] if key else [""]

    if "gemini" in prov:
        m_in = model_name.strip()
        candidates = []
        if m_in and "deepseek" not in m_in.lower():
            candidates.append(m_in)
        for gm in ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"):
            if gm not in candidates:
                candidates.append(gm)
    elif "deepseek" in prov or "deepseek" in (base_url or "").lower() or "deepseek" in (model_name or "").lower():
        primary = model_name.strip() or "deepseek-flash"
        candidates = []
        for m in (primary, "deepseek-chat"):
            if m and m not in candidates:
                candidates.append(m)
        if not base_url.strip():
            base_url = "https://api.deepseek.com"
    else:
        candidates = [model_name.strip() or "deepseek-flash"]

    last_err: Optional[Exception] = None
    attempts = max(1, int(max_retries))
    eff_temp = max(0.0, min(1.0, float(temperature)))
    for m_idx, cand_model in enumerate(candidates):
        for k_idx, cur_key in enumerate(key_pool):
            for attempt in range(attempts):
                try:
                    if "gemini" in prov:
                        from google import genai
                        from google.genai import types
                        client = genai.Client(api_key=cur_key)
                        resp = client.models.generate_content(
                            model=cand_model,
                            contents=user_payload,
                            config=types.GenerateContentConfig(
                                system_instruction=system_prompt,
                                temperature=eff_temp,
                                response_mime_type="application/json",
                            ),
                        )
                        raw_out = resp.text or "{}"
                    else:
                        from openai import OpenAI
                        client = OpenAI(api_key=cur_key or "local-key", base_url=base_url.strip() or None, timeout=180.0, max_retries=0)
                        kwargs = {
                            "model": cand_model,
                            "temperature": eff_temp,
                            "messages": [
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": user_payload},
                            ],
                        }
                        if "deepseek" in (base_url or "").lower() or "openai" in (base_url or "").lower():
                            kwargs["response_format"] = {"type": "json_object"}
                        resp = client.chat.completions.create(**kwargs)
                        raw_out = resp.choices[0].message.content or "{}"

                    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_out.strip())
                    s, e = cleaned.find("{"), cleaned.rfind("}")
                    if s != -1 and e != -1:
                        cleaned = cleaned[s : e + 1]
                    return json.loads(cleaned)
                except Exception as exc:
                    last_err = exc
                    err_low = str(exc).lower()
                    if any(tok in err_low for tok in ("api_key_invalid", "invalid api key", "permission_denied", "401", "403", "404", "429", "quota", "resource_exhausted")):
                        if log_cb:
                            log_cb(f"⚠️ تعذر استخدام {cand_model} (مفتاح #{k_idx + 1}): {exc} — تجربة التالي.")
                        break
                    if attempt + 1 < attempts:
                        wait_s = min(30.0, 2.0 * (2 ** attempt)) + random.uniform(0.0, 1.5)
                        if log_cb:
                            log_cb(f"⚠️ محاولة {attempt + 1}/{attempts} فشلت مع {cand_model} — إعادة المحاولة بعد {wait_s:.0f} ثانية...")
                        time.sleep(wait_s)
        if m_idx + 1 < len(candidates) and log_cb:
            log_cb(f"⚠️ تعذر الاستجابة من {cand_model} — جاري التحويل التلقائي للبديل {candidates[m_idx + 1]}...")

    if "gemini" in prov and ds_fallback:
        if log_cb:
            log_cb("🔄 فشلت جميع نماذج Gemini — التحويل التلقائي إلى DeepSeek API...")
        return _call_llm_json(
            system_prompt=system_prompt,
            user_payload=user_payload,
            provider="deepseek",
            api_key=ds_fallback,
            model_name="deepseek-flash",
            base_url="https://api.deepseek.com",
            log_cb=log_cb,
            fallback_api_key="",
            max_retries=attempts,
            temperature=eff_temp,
        )

    raise RuntimeError(f"فشل الاتصال بجميع النماذج ({candidates}): {last_err}")


def _glossary_slug(series_name: str) -> str:
    slug = re.sub(r"[^\w\-]+", "_", (series_name or "general_anime").strip().lower()).strip("_")
    return slug or "general_anime"


def save_series_glossary(series_name: str, glossary_data: Dict, glossary_root: Optional[Path] = None) -> str:
    root = glossary_root or _glossary_dir()
    root.mkdir(parents=True, exist_ok=True)
    slug = _glossary_slug(series_name)
    path = root / f"{slug}.json"
    path.write_text(json.dumps(glossary_data, ensure_ascii=False, indent=2), encoding="utf-8")
    if glossary_root is None:
        try:
            import vault_cli
            vault_cli.push_glossary(slug, glossary_data)
        except Exception:
            pass
    return str(path)


def whisper_prompt_from_glossary(series_name: str = "", glossary: Optional[Dict] = None) -> str:
    parts: List[str] = []
    if series_name.strip():
        parts.append(series_name.strip())
    if isinstance(glossary, dict):
        for k in list((glossary.get("names") or {}).keys())[:25]:
            ks = str(k).strip()
            if ks:
                parts.append(ks)
    return ", ".join(parts)


def learn_glossary_from_translation(
    series_name: str,
    entries: List["SubEntry"],
    translations: Dict[int, str],
    glossary: Optional[Dict],
    provider: str,
    api_key: str,
    model_name: str,
    base_url: str,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Dict:
    """After an episode is translated, persist the actual name/term choices back into the
    per-series glossary file and the in-memory dict, so later episodes stay consistent.
    Existing entries always win; only new keys are added. Never breaks the pipeline."""
    merged = glossary if isinstance(glossary, dict) else {}
    if not translations or not (api_key.strip() or "local" in (provider or "").lower()):
        return merged
    pairs = [
        {"en": e.plain_text, "ar": translations[e.index]}
        for e in entries
        if e.index in translations and not e.keep_untranslated
    ][:120]
    if not pairs:
        return merged

    sys_p = f"""أنت محرّر قواميس ترجمة أنمي بأسلوب فريق Celestial-Dragons (چ لصوت j و ڤ لصوت v).
من أزواج (النص الأصلي ↔ الترجمة العربية النهائية) للأنمي «{series_name or 'غير محدد'}» استخرج فقط الأعلام والتقنيات والرتب والمفاهيم الخاصة كما تُرجمت فعلياً، وأرجع JSON فقط بهذا الهيكل:
{{
  "names": {{"SourceName": {{"ar": "الاسم بالعربية", "gender": "m أو f أو u"}}}},
  "transliterate": {{"SpecialTerm": "المصطلح بنطقه مع ال"}},
  "translate": {{"WorldConcept": "الترجمة الفصيحة"}}
}}
تجاهل الكلمات العادية والعبارات العامة، واقتصر على ما ظهر فعلاً في الأزواج."""

    try:
        extracted = _call_llm_json(
            sys_p,
            json.dumps(pairs, ensure_ascii=False),
            provider=provider,
            api_key=api_key,
            model_name=model_name,
            base_url=base_url,
            log_cb=log_cb,
        )
        merged.setdefault("series", series_name.strip() or "أنمي عام")
        merged.setdefault("keep_honorifics", True)
        added = 0
        for section in ("names", "transliterate", "translate"):
            merged.setdefault(section, {})
            new_items = extracted.get(section) or {}
            if isinstance(new_items, dict):
                for k, v in new_items.items():
                    k_s = str(k).strip()
                    if not k_s or k_s in merged[section]:
                        continue
                    if isinstance(v, dict) and str(v.get("ar", "")).strip():
                        merged[section][k_s] = {"ar": str(v["ar"]).strip(), "gender": str(v.get("gender", "u")).strip() or "u"}
                        added += 1
                    elif str(v).strip():
                        merged[section][k_s] = str(v).strip()
                        added += 1
        if added:
            save_series_glossary(series_name, merged)
            if log_cb:
                log_cb(f"📚 القاموس اتعلم تلقائياً: +{added} مصطلح جديد محفوظ للحلقات الجاية.")
    except Exception as exc:
        if log_cb:
            log_cb(f"⚠️ تم تخطي التعلم التلقائي للقاموس: {exc}")
    return merged


def load_or_extract_series_glossary(
    series_name: str,
    entries: List[SubEntry],
    is_raw_whisper: bool,
    provider: str,
    api_key: str,
    model_name: str,
    base_url: str,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Dict:
    """Load saved per-series glossary or extract new terms from ASS/SRT or Whisper JP audio."""
    g_dir = _glossary_dir()
    g_dir.mkdir(parents=True, exist_ok=True)
    g_path = g_dir / f"{_glossary_slug(series_name)}.json"
    existing: Dict = {
        "series": series_name.strip() or "أنمي عام",
        "names": {},
        "transliterate": {},
        "translate": {},
        "keep_honorifics": True,
    }
    if not g_path.is_file() and series_name.strip():
        try:
            import vault_cli
            remote_g = vault_cli.pull_glossary(_glossary_slug(series_name))
            if isinstance(remote_g, dict) and any(remote_g.get(s) for s in ("names", "transliterate", "translate")):
                g_path.write_text(json.dumps(remote_g, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    if g_path.is_file():
        try:
            existing.update(json.loads(g_path.read_text(encoding="utf-8")))
        except Exception:
            pass
    else:
        template = _repo_glossary_template()
        for section in ("names", "transliterate", "translate"):
            t_items = template.get(section) or {}
            if isinstance(t_items, dict):
                existing[section].update({str(k): v for k, v in t_items.items() if v})

    if g_path.is_file() and any(existing.get(s) for s in ("names", "transliterate", "translate")):
        if log_cb:
            n_terms = sum(len(existing.get(s) or {}) for s in ("names", "transliterate", "translate"))
            log_cb(
                f"📚 قاموس «{existing['series']}» محمّل من الحفظ ({n_terms} مصطلح) — "
                "مفيش استخراج من الأول، والتعلم التلقائي بيضيف الجديد بعد كل حلقة."
            )
        return existing

    sample_lines = [e.plain_text for e in entries if not e.keep_untranslated][:160]
    if not sample_lines:
        return existing

    src_desc = (
        "تفريغ صوتي ياباني خام من Whisper (انتبه لتصحيح الأسماء المسموعة صوتياً والألقاب مثل さん/様/くん/ちゃん/殿)"
        if is_raw_whisper
        else "ملف ترجمة نصي"
    )
    sys_p = f"""أنت خبير أنمي ومحرّر قواميس ترجمة احترافية بأسلوب فريق Celestial-Dragons (استخدم چ لصوت j و ڤ لصوت v).
استخرج من عينة النص ({src_desc}) للأنمي «{series_name or 'غير محدد'}» أهم أسماء الشخصيات والمصطلحات الخاصة، وأرجع JSON فقط بهذا الهيكل:
{{
  "names": {{"SourceName": {{"ar": "الاسم بالعربية", "gender": "m أو f أو u"}}}},
  "transliterate": {{"SpecialTerm": "المصطلح بنطقه مع ال مثل البانكاي"}},
  "translate": {{"WorldConcept": "الترجمة الفصيحة مثل مجتمع الأرواح"}}
}}
لا تكرر كلمات عادية، واقتصر على الأعلام والتقنيات والرتب والمفاهيم الخاصة بالعمل."""

    try:
        if log_cb:
            log_cb(f"📚 استخراج وتحديث قاموس الأنمي ({existing['series']})...")
        extracted = _call_llm_json(
            sys_p,
            json.dumps(sample_lines, ensure_ascii=False),
            provider=provider,
            api_key=api_key,
            model_name=model_name,
            base_url=base_url,
            log_cb=log_cb,
        )
        for section in ("names", "transliterate", "translate"):
            new_items = extracted.get(section) or {}
            if isinstance(new_items, dict):
                for k, v in new_items.items():
                    k_s = str(k).strip()
                    if not k_s or k_s in existing[section]:
                        continue
                    if isinstance(v, dict) and str(v.get("ar", "")).strip():
                        existing[section][k_s] = {"ar": str(v["ar"]).strip(), "gender": str(v.get("gender", "u")).strip() or "u"}
                    elif str(v).strip():
                        existing[section][k_s] = str(v).strip()
        save_series_glossary(series_name, existing)
    except Exception as exc:
        if log_cb:
            log_cb(f"⚠️ تم تخطي تحديث القاموس التلقائي: {exc}")

    return existing


_MAX_LINE_CHARS = 38  # عرف الفانسب: ~40 حرفاً عربياً للسطر المرئي الواحد (خط Bahij Nassim عريض)


def _split_long_arabic_line(t: str, max_len: int = _MAX_LINE_CHARS) -> List[str]:
    """Balanced 2-3 visual-line wrap for long Arabic dialogue (\\N inserted by the caller).
    Breaks at word boundaries, preferring punctuation edges and balanced halves."""
    t = t.strip()
    if len(t) <= max_len or " " not in t:
        return [t]
    words = t.split(" ")

    def _cost(a: str, b: str) -> float:
        over = max(0, len(a) - (max_len + 4)) + max(0, len(b) - (max_len + 4))
        balance = abs(len(a) - len(b))
        punct_bonus = 6.0 if re.search(r"(?:\.{2,}|[،؟?!.:؛…-])$", a) else 0.0
        orphan = 100.0 if len(a.strip(".!،؟ ")) < 3 or len(b.strip(".!،؟ ")) < 3 else 0.0
        return balance + over * 20.0 + orphan - punct_bonus

    best_i, best_c = 1, None
    for i in range(1, len(words)):
        c = _cost(" ".join(words[:i]), " ".join(words[i:]))
        if best_c is None or c < best_c:
            best_c, best_i = c, i
    first = " ".join(words[:best_i])
    rest = " ".join(words[best_i:])
    segs = [first]
    # سطر ثالث فقط عند طول مبالغ فيه (أكثر من سطرين كاملين تقريباً)
    if len(rest) > max_len + 4:
        segs.extend(_split_long_arabic_line(rest, max_len))
    else:
        segs.append(rest)
    return segs


def _fix_segment_punctuation(seg: str, lead_hint: Optional[bool], trail_hint: Optional[bool],
                             src_shout: bool = False, soften: bool = True) -> str:
    """Celestial punctuation for ONE visual line: trailing !/، to the logical start, ؟ stays at
    the end, and edge-ellipsis placement. Verified libass behavior (line treated as LTR-base):
      "...نص" بدون علامات  ← النقاط تظهر يساراً (نهاية السطر)   [أسلوب Celestial للكلام المبتور]
      "نص..." بدون علامات  ← النقاط تظهر يميناً (بداية السطر)
      RLM + "...نص"        ← يميناً   |   "نص..." + RLM ← يساراً
    نقاط البداية (تكملة من سطر سابق) تُثبَّت يميناً بـ RLM، ونقاط النهاية تُكتب "..." في
    البداية المنطقية بدون علامات فتظهر يساراً. موضع النقاط في المصدر الإنجليزي هو الفيصل؛
    lead_hint/trail_hint: هل يبدأ/ينتهي المصدر بـ '...' — None تعني لا معلومات."""
    t = seg.strip()
    if not t:
        return t
    t = t.replace("?", "؟")
    t = re.sub(r"([؟!])\.+$", r"\1", t)  # "؟." / "!." الزائدة → "؟" / "!"
    if soften:
        # حذف "!" بعد التعجبات اللفظية الخالصة في بداية المقطع (أوه/آه) — طلبه بالاسم
        t = re.sub(r"^(\s*(?:أوه+|اوه+|آ+ه+|أ+ه+))!(?=\s|$)", r"\1", t)
    if re.search(r"(?:!\s*؟|؟\s*!)$", t):
        t = re.sub(r"(?:!\s*؟|؟\s*!)$", "؟", t).strip()
        if not t.startswith("!"):
            t = f"!{t}"
    else:
        m_bang = re.search(r"!+$", t)
        if m_bang and not t.startswith("!"):
            run = m_bang.group(0)
            core_b = t[: m_bang.start()].rstrip()
            if soften and len(run) == 1 and not src_shout:
                t = f"{core_b}."  # تعجب خبري → نقطة (تُنقل للبداية المنطقية في قاعدة النقطة بالأسفل)
            else:
                t = f"{run}{core_b}"  # صياح حقيقي (!! أو مصدر ALL-CAPS) يحتفظ بالعلامة
        elif t.endswith("،") and not t.startswith("،"):
            t = f"،{t.rstrip('، ').strip()}"

    # نقطة/فاصلة نهاية السطر: علامات ضعيفة في سطر LTR-Base فتظهر يميناً (بداية الجملة) —
    # تُنقل للبداية المنطقية فتظهر يساراً في نهايتها الصحيحة (مثبت برندر libass على سطره بالظبط)
    if re.search(r"(?<!\.)\.$", t) and not t.startswith("."):
        t = "." + t[:-1].rstrip()
    elif t.endswith(",") and not t.startswith("،"):
        t = f"،{t.rstrip(', ').strip()}"

    RLM = "\u200f"
    t = re.sub(r"^\s*\.{2,}\s*", "...", t)
    t = re.sub(r"\s*\.{2,}\s*$", "...", t)
    has_lead = t.startswith("...")
    has_trail = t.endswith("...")
    if not (has_lead or has_trail):
        return t
    core = t[3:] if has_lead else t
    if has_trail and core.endswith("..."):
        core = core[:-3]
    core = core.strip()
    if not core:
        return t
    lead_sem = has_lead if lead_hint is None else lead_hint
    trail_sem = has_trail if trail_hint is None else trail_hint
    if lead_sem and trail_sem:
        return f"{RLM}...{core}...{RLM}"
    if lead_sem:
        return f"{RLM}...{core}"
    if trail_sem:
        return f"...{core}"
    # لا معلومات حاسمة: ثبّت كل طرف في موضعه المرئي المقصود
    pre = f"{RLM}..." if has_lead else ""
    post = f"...{RLM}" if has_trail else ""
    return f"{pre}{core}{post}"


def _enforce_celestial_punctuation(
    text: str, style_name: str, source_text: str = "", wrap: bool = True, as_segments: bool = False,
    soften: bool = True, preserve_words: bool = False, keep_existing_edges: bool = False,
):
    """Deterministic post-processor enforcing Celestial-Dragons non-RLE libass punctuation & grammar.
    wrap=True يلف الأسطر الطويلة إلى سطرين مرئيين؛ as_segments=True يرجع قائمة المقاطع بدل نص واحد
    (لوضع التقسيم التتابعي الذي يحوّل المقاطع إلى أحداث Dialogue متتالية زمنياً)."""
    prof = ensure_style_profile()
    raw_in = (text or "").strip()
    if keep_existing_edges:
        t_clean = raw_in.replace("\n", "\\N")
        if not re.search(r"[\u0600-\u06FF]", t_clean) or style_name == "Signs":
            return [t_clean] if as_segments else t_clean
        flat = re.sub(r"\s{2,}", " ", t_clean.replace("\\N", " ")).strip()
        if wrap and "\\N" not in t_clean and len(flat) > _MAX_LINE_CHARS + 4:
            segs_k = _split_long_arabic_line(flat)
            return segs_k if as_segments else "\\N".join(segs_k)
        return [t_clean] if as_segments else t_clean

    t = re.sub(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", raw_in).strip()
    if style_name in ("Main", "Top", "Narrator", "Narrator - Top"):
        t = t.replace("\\N", " ").replace("\n", " ")
    else:
        t = t.replace("\n", "\\N")
    t = re.sub(r"\s{2,}", " ", t).strip()
    t = t.replace("…", "...")

    if not preserve_words:
        for wrong, right in (prof.get("never_copy_errors") or {}).items():
            t = t.replace(wrong, right)

    if not re.search(r"[\u0600-\u06FF]", t) or style_name == "Signs":
        return [t] if as_segments else t

    # لفّ السطر الطويل أولاً ثم طبّق قواعد التنقيط على كل سطر مرئي على حدة،
    # حتى لا تهاجر علامة (! أو ، أو ...) المنقولة للبداية المنطقية إلى سطر مرئي غير سطرها.
    src = (source_text or "").replace("…", "...")
    src_lead = bool(re.match(r"^\s*(?:\.\s*){2,}", src))
    src_trail = bool(re.search(r"(?:\.\s*){2,}\s*[\"'»)\]]*$", src))

    segs = _split_long_arabic_line(t) if wrap else [t]
    if len(segs) > 1 and src_trail and not src_lead:
        m = re.match(r"^\s*\.{2,}\s*", segs[0])
        if m:
            # نقاط النهاية المكتوبة بالأسلوب الكنسي في بداية السطر المنطقي تنتقل بعد اللفّ
            # إلى السطر المرئي الأخير حيث موضعها الصحيح
            segs[0] = segs[0][m.end():]
            segs[-1] = segs[-1].rstrip() + "..."

    # دليل الصياح من المصدر: تعجب مكرر أو كلمة ALL-CAPS (أو علامة تعجب في المصدر الإنجليزي)
    src_shout = bool(re.search(r"!{2,}\s*$", src)) or bool(
        re.search(r"(?:^|\s)[A-Z]{3,}(?=[!?.,\s]|$)", src)
    ) or (
        bool(re.search(r"[A-Za-z]", src)) and bool(re.search(r"!\s*[\"'»)\]]*$", src))
    ) or (
        not src and bool(re.search(r"(?:تبًا|سحقًا|اللعنة|حتمًا|محالة|توقف|إياك|النجدة|مستحيل|حاضر|هيا|احذر)", t))
    )
    any_hints = src_lead or src_trail
    eff_soften = False if keep_existing_edges else soften
    out: List[str] = []
    last_i = len(segs) - 1
    for i, seg in enumerate(segs):
        lead_hint: Optional[bool] = (src_lead if i == 0 else False) if any_hints else None
        trail_hint: Optional[bool] = (src_trail if i == last_i else False) if any_hints else None
        out.append(_fix_segment_punctuation(
            seg, lead_hint, trail_hint, src_shout=(src_shout and i == last_i), soften=eff_soften
        ))
    return out if as_segments else "\\N".join(out)


def _extract_episode_brief(
    entries: List[SubEntry],
    series_name: str,
    glossary: Optional[Dict],
    provider: str,
    api_key: str,
    model_name: str,
    base_url: str,
    fallback_api_key: str = "",
    log_cb: Optional[Callable[[str], None]] = None,
) -> Dict:
    """Quick episode pre-analysis pass so all parallel batches agree on context, speaker genders, tone & nicknames."""
    sample_lines = [
        f"[{e.index}] {e.actor + ': ' if e.actor else ''}{e.plain_text}"
        for e in entries[:320]
        if e.plain_text.strip()
    ]
    if len(sample_lines) < 8:
        return {}
    sys_p = f"""أنت محرّر ومخرج حوار أنمي عربي محترف. اقرأ سكريبت الحلقة التالي لأنمي «{series_name or 'غير محدد'}» واستخرج ملخصاً مضغوطاً للترجمة حتى تخرج كل الدفعات متماسكة وبروح بشرية لا حرفية.
أرجع JSON فقط بهذا الهيكل المختصر:
{{
  "summary": "ملخص من 2-3 جمل عربية لأحداث الحلقة والنبرة السائدة",
  "speakers": {{"اسم_الشخصية": "m/f + نبرة الحديث بإيجاز"}},
  "nicknames_and_terms": {{"SourceNicknameOrIdiom": "الصياغة العربية الإبداعية المعتمدة (مثل Baka-Asta -> غبيستا)"}}
}}"""
    try:
        res = _call_llm_json(
            system_prompt=sys_p,
            user_payload="\n".join(sample_lines),
            provider=provider,
            api_key=api_key,
            model_name=model_name,
            base_url=base_url,
            log_cb=log_cb,
            fallback_api_key=fallback_api_key,
            max_retries=2,
            temperature=0.2,
        )
        if isinstance(res, dict):
            if log_cb and res.get("summary"):
                log_cb(f"🧠 تم تحليل سياق الحلقة والشخصيات قبل الترجمة: {str(res.get('summary'))[:110]}...")
            return res
    except Exception:
        pass
    return {}


def _polish_translated_batches(
    entries: List[SubEntry],
    translations: Dict[int, str],
    series_name: str,
    glossary: Optional[Dict],
    episode_brief: Optional[Dict],
    provider: str,
    api_key: str,
    model_name: str,
    base_url: str,
    fallback_api_key: str = "",
    log_cb: Optional[Callable[[str], None]] = None,
) -> Dict[int, str]:
    """Editorial review pass: catches literal machine phrasing, gender mismatches, and broken split sentences."""
    paired = [
        {"id": str(e.index), "style": e.target_style, "en": e.plain_text, "ar": translations[e.index]}
        for e in entries
        if e.index in translations and not e.keep_untranslated
    ]
    if len(paired) < 6:
        return translations

    sys_p = _build_celestial_system_prompt(series_name=series_name, glossary=glossary, episode_brief=episode_brief)
    qa_inst = (
        sys_p
        + "\n\n### وضع المراجعة والتحرير النهائي (QA Polish):\n"
        + "أمامك أزواج (en ← ar) لترجمة أولية. لا تُعد كتابة الجمل الممتازة! "
        + "أرجع في الـ JSON **فقط** المفاتيح التي تحتاج تحريراً لتحسين: (1) ترجمة حرفية ركيكة أو أسلوب ذكاء اصطناعي، "
        + "(2) خطأ تذكير/تأنيث الضمائر، (3) جملة مقسومة على سطرين لم يُربط سياقها، (4) اسم/لقب ساخر يُمكن تعريبه بأسلوب أرشق، "
        + "(5) كلمات إنجليزية متبقية أو أخطاء نحوية. إذا كان كل شيء ممتازاً أرجع {}."
    )
    chunk_sz = 65
    improved = 0
    for i in range(0, len(paired), chunk_sz):
        sub = paired[i : i + chunk_sz]
        try:
            fixes = _call_llm_json(
                system_prompt=qa_inst,
                user_payload=json.dumps({"review_items": sub}, ensure_ascii=False),
                provider=provider,
                api_key=api_key,
                model_name=model_name,
                base_url=base_url,
                log_cb=log_cb,
                fallback_api_key=fallback_api_key,
                max_retries=2,
                temperature=0.2,
            )
            if isinstance(fixes, dict):
                for fk, fv in fixes.items():
                    try:
                        fid = int(fk)
                        val_s = str(fv).strip()
                        if fid in translations and val_s and re.search(r"[\u0600-\u06FF]", val_s):
                            translations[fid] = val_s
                            improved += 1
                    except ValueError:
                        continue
        except Exception:
            continue
    if log_cb and improved > 0:
        log_cb(f"✨ المراجع الأدبي الذكي نقّح وحسّن {improved} سطر لرفع السلاسة ومنع الترجمة الحرفية.")
    return translations


def translate_entries(
    entries: List[SubEntry],
    provider: str = "deepseek",
    api_key: str = "",
    model_name: str = "deepseek-flash",
    base_url: str = "https://api.deepseek.com",
    series_name: str = "",
    glossary: Optional[Dict] = None,
    checkpoint_path: Optional[str] = None,
    batch_size: int = 35,
    log_cb: Optional[Callable[[str], None]] = None,
    fallback_api_key: str = "",
    polish: bool = True,
) -> Dict[int, str]:
    to_translate = [e for e in entries if not e.keep_untranslated]
    if not to_translate:
        return {}

    translations: Dict[int, str] = {}
    if checkpoint_path and os.path.isfile(checkpoint_path):
        try:
            saved_cp = json.loads(Path(checkpoint_path).read_text(encoding="utf-8"))
            translations = {int(k): str(v) for k, v in saved_cp.items()}
            if translations and log_cb:
                log_cb(f"♻️ استكمال تلقائي من نقطة الحفظ ({len(translations)} سطر مترجم مسبقاً)...")
        except Exception:
            translations = {}

    remaining = [e for e in to_translate if e.index not in translations]
    if not remaining:
        return translations

    episode_brief = _extract_episode_brief(
        entries=to_translate,
        series_name=series_name,
        glossary=glossary,
        provider=provider,
        api_key=api_key,
        model_name=model_name,
        base_url=base_url,
        fallback_api_key=fallback_api_key,
        log_cb=log_cb,
    )
    sys_prompt = _build_celestial_system_prompt(series_name=series_name, glossary=glossary, episode_brief=episode_brief)
    total_batches = (len(remaining) + batch_size - 1) // batch_size

    def _save_ckpt() -> None:
        if checkpoint_path:
            try:
                Path(checkpoint_path).write_text(
                    json.dumps({str(k): v for k, v in translations.items()}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except OSError:
                pass

    def _needs_repair(src_e: SubEntry, val: str) -> bool:
        s = (val or "").strip()
        if not s:
            return True
        if not re.search(r"[\u0600-\u06FF]", s) and len(re.findall(r"[A-Za-z]{2,}", src_e.plain_text)) >= 2:
            if len(re.findall(r"[A-Za-z]{2,}", s)) >= 2:
                return True
        return False

    entry_pos_map = {e.index: idx for idx, e in enumerate(to_translate)}

    def _do_batch(b_idx: int) -> Dict[int, str]:
        chunk = remaining[b_idx * batch_size : (b_idx + 1) * batch_size]
        ctx_before: List[Dict[str, str]] = []
        ctx_after: List[Dict[str, str]] = []
        first_pos = entry_pos_map.get(chunk[0].index, 0) if chunk else 0
        last_pos = entry_pos_map.get(chunk[-1].index, first_pos) if chunk else first_pos
        if first_pos > 0:
            for ce in to_translate[max(0, first_pos - 6) : first_pos]:
                ctx_before.append({"id": str(ce.index), "actor": ce.actor, "text": ce.plain_text})
        if last_pos + 1 < len(to_translate):
            for ae in to_translate[last_pos + 1 : min(len(to_translate), last_pos + 5)]:
                ctx_after.append({"id": str(ae.index), "actor": ae.actor, "text": ae.plain_text})

        payload = json.dumps(
            {
                "context_before": ctx_before,
                "items": [{"id": str(e.index), "style": e.target_style, "actor": e.actor, "text": e.plain_text} for e in chunk],
                "context_after": ctx_after,
            },
            ensure_ascii=False,
        )
        parsed = _call_llm_json(
            system_prompt=sys_prompt,
            user_payload=payload,
            provider=provider,
            api_key=api_key,
            model_name=model_name,
            base_url=base_url,
            log_cb=log_cb,
            fallback_api_key=fallback_api_key,
            temperature=0.35,
        )
        out: Dict[int, str] = {}
        for k, v in parsed.items():
            try:
                out[int(k)] = str(v)
            except ValueError:
                continue

        missing_items = [e for e in chunk if e.index not in out or _needs_repair(e, out.get(e.index, ""))]
        if missing_items and len(missing_items) < len(chunk):
            if log_cb:
                log_cb(f"🩹 إصلاح تلقائي لـ {len(missing_items)} سطر ناقص/غير مترجم في الدفعة {b_idx + 1}...")
            repair_payload = json.dumps(
                {
                    "context_before": ctx_before[-3:],
                    "items": [{"id": str(e.index), "style": e.target_style, "actor": e.actor, "text": e.plain_text} for e in missing_items],
                    "context_after": ctx_after[:2],
                },
                ensure_ascii=False,
            )
            try:
                rep = _call_llm_json(
                    system_prompt=sys_prompt,
                    user_payload=repair_payload,
                    provider=provider,
                    api_key=api_key,
                    model_name=model_name,
                    base_url=base_url,
                    log_cb=log_cb,
                    fallback_api_key=fallback_api_key,
                    temperature=0.3,
                )
                for rk, rv in rep.items():
                    try:
                        ri = int(rk)
                        if str(rv).strip():
                            out[ri] = str(rv)
                    except ValueError:
                        continue
            except Exception:
                pass
        return out

    workers = min(3, total_batches)
    if workers > 1:
        if log_cb:
            log_cb(f"⚡ ترجمة متوازية: {workers} دفعات معاً في نفس الوقت ({total_batches} دفعة إجمالاً)")
        from concurrent.futures import ThreadPoolExecutor, as_completed

        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_do_batch, b_idx) for b_idx in range(total_batches)]
            for fut in as_completed(futures):
                translations.update(fut.result())
                done += 1
                _save_ckpt()
                if log_cb:
                    log_cb(f"Translated batch {done}/{total_batches}")
    else:
        for b_idx in range(total_batches):
            translations.update(_do_batch(b_idx))
            _save_ckpt()
            if log_cb:
                log_cb(f"Translated batch {b_idx + 1}/{total_batches}")

    if polish and len(translations) >= 8:
        translations = _polish_translated_batches(
            entries=to_translate,
            translations=translations,
            series_name=series_name,
            glossary=glossary,
            episode_brief=episode_brief,
            provider=provider,
            api_key=api_key,
            model_name=model_name,
            base_url=base_url,
            fallback_api_key=fallback_api_key,
            log_cb=log_cb,
        )
        _save_ckpt()

    return translations


DISCLAIMER_BANNER_AR = (
    "تنويه: ما قد يرد في الحلقة من ألفاظ أو مشاهد شركية مجرد خيال،"
    "\\Nونبرأ إلى الله منها ولا نعتقد بها."
)


def _resolve_site_brand() -> Tuple[str, str]:
    """Return (domain_label, arabic_name) for the burned-in site watermark tag."""
    domain = (os.environ.get("SITE_BRAND_DOMAIN") or "").strip()
    ar_name = (os.environ.get("SITE_BRAND_AR") or "").strip()
    wp_url = (os.environ.get("WP_SITE_URL") or "").strip()

    if not (domain and ar_name):
        sec_path = Path(os.environ.get("RUNPOD_SECRETS_FILE", "/workspace/subber_secrets.json"))
        for cand in (sec_path, BASE_DIR / "subber_secrets.json"):
            if cand.is_file():
                try:
                    data = json.loads(cand.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        domain = domain or str(data.get("SITE_BRAND_DOMAIN") or "").strip()
                        ar_name = ar_name or str(data.get("SITE_BRAND_AR") or "").strip()
                        wp_url = wp_url or str(data.get("WP_SITE_URL") or "").strip()
                        break
                except Exception:
                    pass

    if not domain and wp_url:
        try:
            from urllib.parse import urlparse
            host = (urlparse(wp_url).hostname or "").strip().lower()
            if host.startswith("www."):
                host = host[4:]
            if host and not host.endswith(".local") and host != "localhost" and not re.match(r"^\d+(?:\.\d+){3}$", host):
                domain = host[:1].upper() + host[1:] if host.islower() else host
        except Exception:
            pass

    return (domain or "Animerzaa.com"), (ar_name or "أنيميرزا")


def _interval_overlaps(start_ms: int, end_ms: int, intervals: List[Tuple[int, int]], pad_ms: int = 350) -> bool:
    for s, e in intervals:
        if min(end_ms + pad_ms, e) > max(start_ms - pad_ms, s):
            return True
    return False


def _compute_site_tag_windows_ms(
    entries: List[SubEntry],
    avoid_start_ms: int,
    avoid_end_ms: int,
    duration_ms: int = 7000,
) -> List[Tuple[int, int, int]]:
    """Pick up to 2 non-colliding (start_ms, end_ms, an_align) windows for the site promo tag."""
    bottom_styles = ("Main", "Main (Blue)", "Narrator")
    top_styles = ("Top", "Narrator - Top", "OP-Ara", "OP-Rom")

    bottom_busy: List[Tuple[int, int]] = []
    top_busy: List[Tuple[int, int]] = [(avoid_start_ms, avoid_end_ms)]
    max_end_ms = avoid_end_ms

    for ev in (entries or []):
        st = int(getattr(ev, "start_ms", 0) or 0)
        en = int(getattr(ev, "end_ms", 0) or 0)
        max_end_ms = max(max_end_ms, en)
        style = str(getattr(ev, "target_style", "") or "")
        if style in bottom_styles:
            bottom_busy.append((st, en))
        elif style in top_styles:
            top_busy.append((st, en))
        elif style == "Signs":
            yp = _extract_sign_y_pct(ev)
            if yp is not None and yp >= 60.0:
                bottom_busy.append((st, en))
            else:
                top_busy.append((st, en))

    windows: List[Tuple[int, int, int]] = []

    # Window 1: Early/opening region right after disclaimer, avoiding bottom subtitles first
    early_lo = max(1500, avoid_end_ms + 1200)
    early_hi = min(210000, max(early_lo + duration_ms, max_end_ms))
    found_early = False
    for t in range(early_lo, max(early_lo + 1, early_hi - duration_ms + 1), 1000):
        if _interval_overlaps(t, t + duration_ms, [(avoid_start_ms, avoid_end_ms)]):
            continue
        if not _interval_overlaps(t, t + duration_ms, bottom_busy):
            windows.append((t, t + duration_ms, 2))
            found_early = True
            break
    if not found_early:
        for t in range(early_lo, max(early_lo + 1, early_hi - duration_ms + 1), 1000):
            if not _interval_overlaps(t, t + duration_ms, top_busy):
                windows.append((t, t + duration_ms, 8))
                found_early = True
                break
    if not found_early:
        t0 = max(1500, avoid_end_ms + 1200)
        windows.append((t0, t0 + duration_ms, 8))

    # Window 2: Late/outro region for normal-length episodes (> 4 min)
    if max_end_ms >= 240000:
        late_lo = max(early_hi + 30000, max_end_ms - 110000)
        late_hi = max_end_ms + 1000
        for t in range(late_lo, max(late_lo + 1, late_hi - duration_ms + 1), 1000):
            if not _interval_overlaps(t, t + duration_ms, bottom_busy):
                windows.append((t, t + duration_ms, 2))
                break

    return windows


def _compute_disclaimer_window_ms(entries: List[SubEntry], duration_ms: int = 6500) -> Tuple[int, int]:
    """Start at 0:00:00 when episode starts immediately; wait until after OP/intro if episode opens with one."""
    dlg_styles = ("Main", "Main (Blue)", "Top", "Narrator", "Narrator - Top")
    op_styles = ("OP-Ara", "OP-Rom")

    first_dlg_ms: Optional[int] = None
    early_ops: List[SubEntry] = []
    for ev in (entries or []):
        st = int(getattr(ev, "start_ms", 0) or 0)
        style = str(getattr(ev, "target_style", "") or "")
        if style in dlg_styles and first_dlg_ms is None:
            first_dlg_ms = st
        if style in op_styles and st <= 45000:
            early_ops.append(ev)

    # Case 1: Tagged OP/Opening at the very beginning before any main dialogue
    if early_ops:
        first_op_ms = min(int(e.start_ms) for e in early_ops)
        if first_dlg_ms is None or first_op_ms <= first_dlg_ms + 3000:
            op_block_end = max(int(e.end_ms) for e in early_ops)
            # Extend across contiguous OP lines within the opening 3 minutes
            for ev in (entries or []):
                if str(getattr(ev, "target_style", "")) in op_styles and int(ev.start_ms) <= 185000 and int(ev.start_ms) <= op_block_end + 15000:
                    op_block_end = max(op_block_end, int(ev.end_ms))
            post_dlg = next(
                (int(ev.start_ms) for ev in (entries or []) if str(getattr(ev, "target_style", "")) in dlg_styles and int(ev.start_ms) >= op_block_end - 1000),
                None,
            )
            start_ms = post_dlg if (post_dlg is not None and post_dlg <= op_block_end + 15000) else (op_block_end + 500)
            return start_ms, start_ms + duration_ms

    # Case 2: Un-tagged silent OP (typical ~65s-150s intro with zero dialogue before first speech)
    if first_dlg_ms is not None and 65000 <= first_dlg_ms <= 150000:
        return first_dlg_ms, first_dlg_ms + duration_ms

    # Case 3: Episode starts right away (cold open or immediate dialogue) -> second 0
    return 0, duration_ms


def _ms_to_ass_time(ms: int) -> str:
    ms = max(0, int(ms))
    return f"{ms // 3600000}:{(ms // 60000) % 60:02d}:{(ms // 1000) % 60:02d}.{(ms // 10) % 100:02d}"


def _remap_ass_tags_to_resolution(tags: str, src_w: int, src_h: int, dst_w: int, dst_h: int) -> str:
    if not tags:
        return ""
    sx = dst_w / max(1, src_w)
    sy = dst_h / max(1, src_h)

    def _scale_pair(m: re.Match) -> str:
        cmd = m.group(1)
        nums = [float(x.strip()) for x in m.group(2).split(",")]
        if cmd in ("pos", "org") and len(nums) >= 2:
            return f"\\{cmd}({nums[0] * sx:.1f},{nums[1] * sy:.1f})"
        if cmd == "move" and len(nums) >= 4:
            rest = "," + ",".join(str(int(x)) for x in nums[4:]) if len(nums) > 4 else ""
            return f"\\move({nums[0] * sx:.1f},{nums[1] * sy:.1f},{nums[2] * sx:.1f},{nums[3] * sy:.1f}{rest})"
        return m.group(0)

    remapped = re.sub(r"\\(pos|org|move)\(([^)]+)\)", _scale_pair, tags)
    remapped = re.sub(
        r"\\fs([\d.]+)",
        lambda m: f"\\fs{max(12.0, float(m.group(1)) * sy):.1f}",
        remapped,
    )
    remapped = re.sub(
        r"\\bord([\d.]+)",
        lambda m: f"\\bord{max(0.5, float(m.group(1)) * sy):.2f}",
        remapped,
    )
    return remapped


def _extract_sign_y_pct(entry: SubEntry) -> Optional[float]:
    m = re.search(r"\\pos\(([\d.]+),([\d.]+)\)", entry.preserved_tags or "")
    if m:
        return (float(m.group(2)) / max(1, entry.src_playres_y)) * 100.0
    if "\\an2" in (entry.preserved_tags or ""):
        return 85.0
    return None


def _build_responsive_header(target_w: int, target_h: int, preset_cfg: Dict) -> str:
    layout_ratio = preset_cfg.get("layout_res_ratio")
    layout_lines = ""
    if layout_ratio and len(layout_ratio) == 2:
        lx = max(1, round(target_w * float(layout_ratio[0])))
        ly = max(1, round(target_h * float(layout_ratio[1])))
        layout_lines = f"LayoutResX: {lx}\nLayoutResY: {ly}\n"

    lines = [
        "[Script Info]",
        "; Responsive Celestial-Dragons Style Profile (%W / %H Scaled)",
        "ScriptType: v4.00+",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        f"PlayResX: {target_w}",
        f"PlayResY: {target_h}",
        f"{layout_lines}YCbCr Matrix: TV.709".rstrip("\n"),
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
    ]

    for st_name, s in preset_cfg["styles"].items():
        font = _safe_font(s["font"])
        fs = round(target_h * float(s["fs_h"]) / 100.0, 1)
        out_px = round(target_h * float(s["out_h"]) / 100.0, 2)
        shd_px = round(target_h * float(s["shd_h"]) / 100.0, 2)
        mv = round(target_h * float(s["mv_h"]) / 100.0)
        ml = round(target_w * float(s["ml_w"]) / 100.0)
        mr = round(target_w * float(s["mr_w"]) / 100.0)
        lines.append(
            f"Style: {st_name},{font},{fs},{s['pri']},&H0000FFFF,{s['out_c']},{s['back_c']},"
            f"{s['bold']},0,0,0,{s['sx']},{s['sy']},0,0,1,{out_px},{shd_px},{s['an']},{ml},{mr},{mv},1"
        )

    lines.extend(
        [
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
    )
    return "\n".join(lines)


def _is_celestial_formatted_batch(entries: List[SubEntry], translations: Dict[int, str]) -> bool:
    """Detect whether an imported Arabic subtitle file already uses Celestial logical-start punctuation."""
    cel_hits = 0
    std_hits = 0
    for ev in entries:
        if ev.keep_untranslated or ev.target_style not in ("Main", "Top", "Narrator", "Narrator - Top"):
            continue
        raw = str(translations.get(ev.index, ev.plain_text) or "").strip()
        if not re.search(r"[\u0600-\u06FF]", raw):
            continue
        has_cel_lead = bool(re.match(r"^(?:[\.!،]|\.\.\.)\s*[\u0600-\u06FF]", raw))
        has_std_tail = bool(re.search(r"[\u0600-\u06FF]\s*(?:[\.!،]|\.\.\.)$", raw))
        if has_cel_lead and not has_std_tail:
            cel_hits += 1
        elif has_std_tail and not has_cel_lead:
            std_hits += 1
    return cel_hits >= 3 and cel_hits > std_hits


def _match_source_text_by_time(entry: SubEntry, src_entries: List[SubEntry]) -> str:
    """Find the source English subtitle line with maximum timestamp overlap (breaking ties by style & index)."""
    best_score: Optional[Tuple[int, int, int]] = None
    best_ov = 0
    best_txt = ""
    st, en = int(entry.start_ms), int(entry.end_ms)
    for se in src_entries:
        ov = min(en, int(se.end_ms)) - max(st, int(se.start_ms))
        if ov < 150:
            continue
        style_match = 1 if se.target_style == entry.target_style else 0
        idx_dist = -abs(int(se.index) - int(entry.index))
        score = (ov, style_match, idx_dist)
        if best_score is None or score > best_score:
            best_score = score
            best_ov = ov
            best_txt = str(getattr(se, "plain_text", "") or "")
    return best_txt if best_ov >= 150 else ""


def write_responsive_ass(
    entries: List[SubEntry],
    translations: Dict[int, str],
    out_ass_path: str,
    target_w: int = 1920,
    target_h: int = 1080,
    style_preset: str = "bleach_style",
    credits: Optional[Dict[str, str]] = None,
    wrap_mode: str = "sequential",
    soften_exclaim: bool = True,
    preserve_wording: bool = False,
    source_ref_path: Optional[str] = None,
    include_disclaimer: bool = True,
    include_site_tag: bool = True,
) -> str:
    prof = ensure_style_profile()
    geom = prof["responsive_geometry"]
    preset_key = style_preset if style_preset in geom["presets"] else "bleach_style"
    preset_cfg = geom["presets"][preset_key]
    be_val = max(1, round(target_h * float(preset_cfg.get("blur_edge_h_ratio", 0.001852))))
    bottom_zone_pct = float(geom.get("bottom_collision_y_pct", 60.0))
    mv_overrides = preset_cfg.get("event_margin_v_overrides_h_pct") or {}
    keep_existing_edges = bool(preserve_wording and _is_celestial_formatted_batch(entries, translations))
    src_ref_entries: List[SubEntry] = []
    if source_ref_path and not keep_existing_edges and os.path.isfile(source_ref_path):
        try:
            src_ref_entries = parse_source_subtitles(source_ref_path)
        except Exception:
            src_ref_entries = []

    bottom_sign_intervals: List[Tuple[int, int]] = []
    for ev in entries:
        if ev.target_style == "Signs":
            yp = _extract_sign_y_pct(ev)
            if yp is not None and yp >= bottom_zone_pct:
                bottom_sign_intervals.append((ev.start_ms, ev.end_ms))

    lines = [_build_responsive_header(target_w, target_h, preset_cfg)]
    active_bottom_dialogue_end = -1

    for entry in entries:
        raw_final = entry.plain_text if entry.keep_untranslated else translations.get(entry.index, entry.plain_text)
        eff_src_text = _match_source_text_by_time(entry, src_ref_entries) if src_ref_entries else ("" if preserve_wording else entry.plain_text)
        eff_soften = False if keep_existing_edges else soften_exclaim
        # التقسيم التتابعي (أسلوب Celestial): السطر الطويل يصبح حدثين متتاليين زمنياً؛
        # في الوضع اليدوي الخارجي نطبق اللفّ وتنقيط libass وضبط التعجب بدون تغيير أي كلمة.
        seq_segs: Optional[List[str]] = None
        if (
            wrap_mode == "sequential"
            and not entry.keep_untranslated
            and entry.target_style in ("Main", "Top", "Main (Blue)", "Narrator", "Narrator - Top")
            and (entry.end_ms - entry.start_ms) >= 1700
        ):
            _cand = _enforce_celestial_punctuation(
                raw_final, entry.target_style, source_text=eff_src_text, as_segments=True,
                soften=eff_soften,
                preserve_words=preserve_wording, keep_existing_edges=keep_existing_edges,
            )
            if len(_cand) >= 2:
                seq_segs = _cand
        if seq_segs is None:
            final_text = _enforce_celestial_punctuation(
                raw_final, entry.target_style, source_text=eff_src_text,
                wrap=(wrap_mode == "stacked"),
                soften=eff_soften,
                preserve_words=preserve_wording, keep_existing_edges=keep_existing_edges,
            )
        else:
            final_text = ""

        eff_style = entry.target_style
        inline_an8 = ""

        if eff_style in ("Main", "Narrator"):
            hits_bottom_sign = any(
                min(entry.end_ms, s_en) - max(entry.start_ms, s_st) >= 200
                for s_st, s_en in bottom_sign_intervals
            )
            hits_other_speaker = (active_bottom_dialogue_end - entry.start_ms) >= 280

            if hits_bottom_sign or hits_other_speaker:
                if preset_cfg.get("collision_mode") == "inline_an8":
                    inline_an8 = "\\an8"
                else:
                    eff_style = "Narrator - Top" if eff_style == "Narrator" else "Top"
            else:
                active_bottom_dialogue_end = max(active_bottom_dialogue_end, entry.end_ms)

        ev_mv = 0
        if eff_style in mv_overrides:
            ev_mv = round(target_h * float(mv_overrides[eff_style]) / 100.0)

        if eff_style in ("Main", "Top", "Narrator", "Narrator - Top", "Note"):
            formatted = f"{{{inline_an8}\\be{be_val}}}{final_text}"
        elif eff_style in ("OP-Ara", "OP-Rom"):
            formatted = f"{{\\fad(150,150)\\be{be_val}}}{final_text}"
        elif eff_style in ("ED-Ara", "ED-Rom"):
            formatted = f"{{\\fad(100,100)\\be{be_val}}}{final_text}"
        elif eff_style == "Signs":
            scaled_tags = _remap_ass_tags_to_resolution(
                entry.preserved_tags, entry.src_playres_x, entry.src_playres_y, target_w, target_h
            )
            blur_px = max(1.0, round(target_h * 0.0018, 1))
            # اللافتات في الستايل الجديد بخط Arial (بدون إطار)؛ AFSANEH لعناوين الحلقات فقط
            if "title" in entry.actor.lower() or "episode" in entry.actor.lower():
                f_tag = f"\\fnAFSANEH_v2 KHWF\\blur{blur_px}"
            else:
                f_tag = f"\\fn{_safe_font('Arial')}\\blur{blur_px}"
            formatted = f"{{{f_tag}{scaled_tags}}}{final_text}"
        else:
            formatted = final_text

        layer = 2 if eff_style in ("Main", "Top", "Narrator", "Narrator - Top") else 0
        if seq_segs is not None:
            seg_prefix = f"{{{inline_an8}\\be{be_val}}}"
            dur_ms = entry.end_ms - entry.start_ms
            total_chars = sum(max(1, len(s)) for s in seq_segs)
            bounds = [entry.start_ms]
            acc = 0
            for s in seq_segs[:-1]:
                acc += max(1, len(s))
                bounds.append(entry.start_ms + round(dur_ms * acc / total_chars))
            bounds.append(entry.end_ms)
            min_cue = 700
            for k in range(1, len(bounds) - 1):
                lo = entry.start_ms + min_cue * k
                hi = entry.end_ms - min_cue * (len(seq_segs) - k)
                bounds[k] = max(lo, min(hi, bounds[k]))
            for k, seg_text in enumerate(seq_segs):
                if bounds[k + 1] - bounds[k] < 350:
                    continue
                lines.append(
                    f"Dialogue: {layer},{_ms_to_ass_time(bounds[k])},{_ms_to_ass_time(bounds[k + 1])},"
                    f"{eff_style},{entry.actor},0,0,{ev_mv},,{seg_prefix}{seg_text}"
                )
        else:
            lines.append(
                f"Dialogue: {layer},{_ms_to_ass_time(entry.start_ms)},{_ms_to_ass_time(entry.end_ms)},"
                f"{eff_style},{entry.actor},0,0,{ev_mv},,{formatted}"
            )

    if credits:
        slots = [
            ("translator", "ترجمة", "0:00:05.00", "0:00:09.00", 24.22, 74.63),
            ("typesetter", "محاكاة", "0:00:09.20", "0:00:13.00", 57.29, 36.30),
            ("encoder", "دمج ورفع", "0:00:13.20", "0:00:17.50", 24.38, 56.11),
        ]
        fs_en = round(target_h * (55.0 / 1080.0), 1)
        fs_ar = round(target_h * (80.0 / 1080.0), 1)
        bord_cr = round(max(0.4, target_h * (0.5 / 1080.0)), 2)
        for key, ar_label, st, en, xp, yp in slots:
            val = (credits.get(key) or "").strip()
            if val:
                px = round(target_w * xp / 100.0, 1)
                py = round(target_h * yp / 100.0, 1)
                txt = (
                    f"{{\\fad(250,250)\\fnLoving Stay\\b1\\fs{fs_en}\\c&HFFFFFF&\\bord{bord_cr}\\be{be_val}\\3c&H000000&"
                    f"\\pos({px},{py})}}{val}{{\\fnHayah\\fs{fs_ar}\\b0}} :{ar_label}"
                )
                lines.append(f"Dialogue: 3,{st},{en},Rights,,0,0,0,,{txt}")

    disc_start_ms, disc_end_ms = (0, 0)
    if include_disclaimer:
        disc_start_ms, disc_end_ms = _compute_disclaimer_window_ms(entries, duration_ms=6500)
        fs_disc = round(target_h * (34.0 / 1080.0), 1)
        bord_disc = round(max(1.5, target_h * (2.6 / 1080.0)), 2)
        px_disc = round(target_w / 2.0, 1)
        py_disc = round(target_h * 0.042, 1)
        disc_font = _safe_font("Bahij Nassim")
        disc_txt = (
            f"{{\\an8\\pos({px_disc},{py_disc})\\fad(300,350)\\fn{disc_font}\\fs{fs_disc}\\b1"
            f"\\c&H00FFFFFF&\\3c&H18000000&\\4c&H60000000&\\bord{bord_disc}\\shad1\\be{be_val}}}"
            f"{DISCLAIMER_BANNER_AR}"
        )
        lines.append(f"Dialogue: 4,{_ms_to_ass_time(disc_start_ms)},{_ms_to_ass_time(disc_end_ms)},Rights,,0,0,0,,{disc_txt}")

    if include_site_tag:
        domain_lbl, ar_brand = _resolve_site_brand()
        tag_windows = _compute_site_tag_windows_ms(entries, disc_start_ms, disc_end_ms, duration_ms=7000)
        fs_tag_l1 = round(target_h * (54.0 / 1080.0), 1)
        fs_tag_l2 = round(target_h * (58.0 / 1080.0), 1)
        bord_tag = round(max(2.2, target_h * (3.8 / 1080.0)), 2)
        tag_font = _safe_font("Bahij Nassim")
        px_tag = round(target_w / 2.0, 1)
        line1 = "# لمُشاهدة المزيد من الأنمي المترجم .. يرجى زيارتنا على موقعنا #"
        line2 = f"\u200f| {domain_lbl} - {ar_brand} |"
        for t_st, t_en, t_an in tag_windows:
            py_tag = round(target_h * (0.048 if t_an == 8 else 0.945), 1)
            tag_txt = (
                f"{{\\an{t_an}\\pos({px_tag},{py_tag})\\fad(300,350)\\fn{tag_font}\\fs{fs_tag_l1}\\b1"
                f"\\c&H00FF962E&\\3c&H00000000&\\4c&H90000000&\\bord{bord_tag}\\shad1.5\\be{be_val}}}"
                f"{line1}\\N"
                f"{{\\fs{fs_tag_l2}\\c&H00FFFFFF&}}{line2}"
            )
            lines.append(f"Dialogue: 4,{_ms_to_ass_time(t_st)},{_ms_to_ass_time(t_en)},Rights,,0,0,0,,{tag_txt}")

    os.makedirs(os.path.dirname(os.path.abspath(out_ass_path)), exist_ok=True)
    with open(out_ass_path, "w", encoding="utf-8-sig") as f:
        f.write("\n".join(lines) + "\n")
    return out_ass_path
