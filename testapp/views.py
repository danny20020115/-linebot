# ------------------------
# Django / LINE / OpenAI 依賴
# ------------------------
from typing import Optional
from django.conf import settings
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.views.decorators.csrf import csrf_exempt

from linebot import LineBotApi, WebhookParser
from linebot.exceptions import InvalidSignatureError, LineBotApiError
from linebot.models import (
    MessageEvent, PostbackEvent, TextMessage, ImageMessage, TextSendMessage,
    QuickReply, QuickReplyButton, URIAction, PostbackAction
)

from openai import OpenAI
import json, re, random, urllib.parse
from datetime import timezone, timedelta
from collections import defaultdict, deque
from pathlib import Path
from django.core.exceptions import ImproperlyConfigured

# =========================================================
# 0. 啟動即強制檢查必填環境變數（缺任何一個就直接 ImproperlyConfigured）
# =========================================================
def _require_setting(name: str) -> str:
    val = getattr(settings, name, None)
    if not val:
        raise ImproperlyConfigured(f"{name} is required but not set. Put it in env or settings.py")
    return val

LINE_CHANNEL_ACCESS_TOKEN = _require_setting("LINE_CHANNEL_ACCESS_TOKEN")
LINE_CHANNEL_SECRET       = _require_setting("LINE_CHANNEL_SECRET")
OPENAI_API_KEY            = _require_setting("OPENAI_API_KEY")
OPENAI_MODEL              = _require_setting("OPENAI_MODEL")

# =========================================================
# 一、基本常數（可依院方實際資訊調整）
# =========================================================
HOSPITAL_WEBSITE_URL = "https://www.landseedhospital.com.tw/"        # 官網
HOSPITAL_ONLINE_REG_URL = "https://www.landseedhospital.com.tw/tw/appointment"  # 線上掛號

# ✅ 健康檢查 / 健檢報告查詢網址
HEALTH_CHECK_URL = "https://www.landseedhospital.com.tw/tw/guide/manage/%E5%81%A5%E6%AA%A2%E5%A0%B1%E5%91%8A%E6%9F%A5%E8%A9%A2"

# 急診用聯絡資訊（Demo 時也會顯示於紅旗警示 Quick Reply）
HOSPITAL_NAME = "聯新國際醫院"
HOSPITAL_ADDRESS = "324桃園市平鎮區廣泰路77號"
HOSPITAL_CONTACT_PHONE_DISPLAY = "03 494 1234"   # 顯示文字
HOSPITAL_CONTACT_PHONE_TEL = "034941234"         # 撥號用（必須純數字，for tel:）

# 題庫/醫師名單來源檔案（可改到 settings 參數；這裡提供預設路徑）
SYMPTOM_BANK_PATH = Path(getattr(settings, "SYMPTOM_BANK_PATH",
                                 r"C:\Users\danny\linebotest\symptom_bank_v2.json"))
DOCTORS_XLSX_PATH = Path(getattr(settings, "DOCTORS_XLSX_PATH",
                                 r"C:\Users\danny\linebotest\doctors_detail_fixed.xlsx"))

# 衛教文章總表 & 醫師資訊入口（掛號頁）
KNOWLEDGE_URL = "https://www.landseedhospital.com.tw/tw/knowledge/knowledge_list"
DOCTOR_INFO_URL = "https://www.landseedhospital.com.tw/tw/outpatient"

# =========================================================
# 二、外部服務初始化（LINE 與 OpenAI）— 使用已驗證的常數，不做防呆
# =========================================================
line_bot_api = LineBotApi(LINE_CHANNEL_ACCESS_TOKEN)  # 回覆訊息用
parser       = WebhookParser(LINE_CHANNEL_SECRET)     # 驗證簽章與解析事件
client       = OpenAI(api_key=OPENAI_API_KEY)         # ChatGPT API 客戶端

def get_openai_client():
    # 已在啟動時檢查過，這裡一定有 client
    return client

# 固定時區：台北
TZ = timezone(timedelta(hours=8))  # Asia/Taipei

# =========================================================
# 三、通用小工具（安全回覆 / Quick Reply / Google Maps）
# =========================================================
def safe_reply(reply_token, message):
    try:
        line_bot_api.reply_message(reply_token, message)
    except LineBotApiError as e:
        print("[Error] reply_message 失敗：", e)

def safe_reply_multi(reply_token, messages):
    try:
        line_bot_api.reply_message(reply_token, messages)
    except LineBotApiError as e:
        print("[Error] reply_message(多則) 失敗：", e)

def make_qr(*buttons):
    return QuickReply(items=[QuickReplyButton(action=b) for b in buttons])

def gmaps_url(addr: str) -> str:
    return "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(addr, safe="")

def reply_advice_then_appt(reply_token: str, advice_text: str, dept: str = "", show_doctors: bool = True, user_text: str = ""):
    """先給可執行建議，再附掛號與必要連結；dept 可留空"""
    lines = []
    if advice_text:
        lines.append(advice_text.strip())

    if dept:
        lines.append(f"建議先看【{dept}】")

    if should_offer_reg_link("generic"):  # 不吃個資；只是節流
        lines.append(f"掛號：{HOSPITAL_ONLINE_REG_URL}")

    msg = "\n".join(lines)

    # Quick Reply
    qr = make_qr(
        URIAction(label="線上掛號", uri=HOSPITAL_ONLINE_REG_URL),
        URIAction(label="門診/醫師查詢", uri=DOCTOR_INFO_URL),
        URIAction(label="院址導航", uri=gmaps_url(HOSPITAL_ADDRESS)),
        URIAction(label="撥打總機", uri=f"tel:{HOSPITAL_CONTACT_PHONE_TEL}"),
    )
    safe_reply(reply_token, TextSendMessage(text=msg, quick_reply=qr))

    # 可選：附上 1~3 位可能合適的醫師（若有科別且 Excel 存在）
    if dept and show_doctors:
        sugg = doctor_suggestions_by_keyword(dept, user_text, maxn=3)
        if sugg:
            safe_reply(reply_token, TextSendMessage(text="可能合適的醫師：\n" + "\n".join(sugg)))


# ========= 簡單節流：避免重複洗掛號連結 =========
_LAST_LINK_TS = {}  # {uid: datetime}
from datetime import datetime

def should_offer_reg_link(uid: str, minutes=60) -> bool:
    now = datetime.now(TZ)
    ts = _LAST_LINK_TS.get(uid)
    if not ts or (now - ts).total_seconds() > minutes * 60:
        _LAST_LINK_TS[uid] = now
        return True
    return False

# =========================================================
# 四、短期對話記憶 + 狀態機（不存個資到永久）
# =========================================================
USER_MEMORY = defaultdict(lambda: deque(maxlen=10))  # 每位用戶最多記 10 則
def add_mem(uid, role, content):
    USER_MEMORY[uid].append({"role": role, "content": content})
def ctx(uid):
    return list(USER_MEMORY[uid])[-6:]

# 用戶狀態（流程用）
_USER_STATE = {}
def set_state(uid, **kwargs):
    cur = _USER_STATE.get(uid, {})
    cur.update(kwargs)
    _USER_STATE[uid] = cur
def get_state(uid):
    return _USER_STATE.get(uid, {})
def clear_state(uid):
    if uid in _USER_STATE:
        del _USER_STATE[uid]

# =========================================================
# 五、GPT 回覆（主任版：更短、更直接）
# =========================================================
# 純招呼/寒暄偵測（避免直接給家醫建議）
GREET_RE = re.compile(r"^(嗨|嗨嗨|哈囉|哈啰|你好|您好|安安|hey|hi|hello|yo)[！!～~。.\s]*$", re.I)

STYLE_SYSTEM = (
    "你是台灣使用者的就醫導引助理。"
    "語氣自然、口語化，像跟長輩講話。"
    "回答時不要用粗體，也不要用『**名稱**:』這種格式。"
    "輸出要短而直接、具體可執行，避免官腔和過度客套。"
    "原則：1) 不診斷不開藥；2) 先給一句同理；3) 立刻給下一步（做什麼、何時）；"
    "4) 句數不限，但要清楚；"
    "5) 可以自然使用像『一般來說、可能、建議您可以』這類口語；"
    "6) 優先給可操作的選項（如：先看哪一科、何時該就醫）。"
    "7) 只要提到任何醫院『科別名稱』，一律寫成【科別名稱】的格式，"
    "   例如：【耳鼻喉科】、【家庭醫學科】、【牙科】、【心臟內科】等。"

    "若要使用小標題，請遵守以下規則："
    "1) 小標題前一定要加上簡單 emoji，例如 👉。"
    "2) 小標題後面加冒號。"
    "3) 小標題下面直接接內容，不用空行。"
    "4) 小標題可使用：『現在可以先做的事』『什麼時候需要就醫』『需要特別注意的地方』。"

    "如判斷內容較多、較複雜時，優先加入小標題幫助閱讀。"
)

BAN_PHRASES = [
    "**",          # 移除粗體符號
    "```",         # 移除程式區塊符號
    "## ", "### ", # 移除 markdown 標題井字
    "（以下內容僅供參考，實際情況請諮詢醫師）",
    "以下是幾點建議：",
    "以下是一些建議：",
    "以下整理給您參考：",
]



# None = 不限句數；想要限制就改成整數，如 5
MAX_SENTENCES = None

def post_edit(s: str, max_sentences: Optional[int] = MAX_SENTENCES) -> str:
    import re
    if not s:
        return s

    # 刪除禁詞 / 醜格式
    for p in BAN_PHRASES:
        s = s.replace(p, "")

    # 壓空白
    s = re.sub(r"[ \t]+", " ", s).strip()

    # 自動幫科別名稱加上【】
    dept_list = [
        "家庭醫學科", "耳鼻喉科", "牙科", "心臟內科", "胸腔內科",
        "腸胃肝膽科", "新陳代謝科", "神經內科", "小兒科",
        "皮膚科", "泌尿科", "婦產科", "眼科", "骨科", "復健科",
        "口腔顎面外科", "急診醫學部"
    ]
    try:
        if "_get_dept_set" in globals():
            dept_list.extend(list(_get_dept_set()))
    except Exception:
        pass
    dept_list = sorted(set(dept_list), key=len, reverse=True)
    if dept_list:
        pat = re.compile(r"(?<!【)(" + "|".join(map(re.escape, dept_list)) + r")(?!】)")
        s = pat.sub(r"【\1】", s)

    # === 後面保留你原本的句子切割與換行 ===
    parts = re.split(r"([。！？])", s)
    ...


    # === 句子切出來（只依句號、問號、驚嘆號）===
    parts = re.split(r"([。！？])", s)
    merged = []
    buf = ""
    for p in parts:
        if p in "。！？":
            buf += p
            merged.append(buf.strip())
            buf = ""
        else:
            buf += p
    if buf.strip():
        merged.append(buf.strip())

    # 限制句數
    if max_sentences:
        merged = merged[:max_sentences]

    # === 逗號不換行，只在句子太長時「盡量」找句號類標點換行 ===
    out_lines = []
    for sentence in merged:
        if len(sentence) > 30:
            chunks = []
            buf2 = ""
            for c in sentence:
                buf2 += c
                # 不看逗號，只在句號、驚嘆號時考慮斷行
                if len(buf2) >= 30 and c in "。！？":
                    chunks.append(buf2.strip())
                    buf2 = ""
            if buf2:
                chunks.append(buf2.strip())
            out_lines.extend(chunks)
        else:
            out_lines.append(sentence)

    return "\n".join(out_lines)


def gpt_short(user_text, context_msgs=None):
    cli = get_openai_client()  # 一定存在
    messages = [{"role":"system","content":STYLE_SYSTEM}]
    if context_msgs: messages += context_msgs
    messages.append({"role":"user","content":user_text})
    try:
        r = cli.chat.completions.create(
            model=OPENAI_MODEL,
            messages=messages,
            max_tokens=400,
            temperature=0.6,                    #穩定VS.創意0~1
            presence_penalty=0.3,
            frequency_penalty=0.2,
        )
        return post_edit((r.choices[0].message.content or "").strip())
    except Exception as e:
        return f"抱歉，暫時無法回覆：{e}"
import base64

def gpt_vision_on_line_image(message_id: str, prompt_text: str = "") -> str:
    """
    1. 用 message_id 從 LINE 把圖片檔抓下來
    2. 轉成 base64 data URL
    3. 丟給 OpenAI（支援視覺的模型，例如 gpt-4o / gpt-4o-mini）
    4. 回傳 GPT 的文字建議
    """
    try:
        # 1) 從 LINE 拿圖片二進位內容
        content = line_bot_api.get_message_content(message_id)
        img_bytes = b""
        for chunk in content.iter_content():
            img_bytes += chunk

        # 2) 轉成 data URL（不用另外開網頁空間）
        b64 = base64.b64encode(img_bytes).decode("utf-8")
        data_url = f"data:image/jpeg;base64,{b64}"

        # 3) 組 prompt（你可以改成更醫療感一點）
        user_prompt = (
            "這是一張使用者上傳的健康檢查/健康分數圖或檢查結果截圖。"
            "請先用 1～2 句話說明這張圖裡的主要數據重點，"
            "再用 2～3 句話給生活化、可執行的建議（飲食、運動、作息等），"
            "用口語、溫柔一點，像在跟一般民眾解釋，不要用專業術語堆砌。"
        )
        if prompt_text:
            user_prompt += "\n\n補充說明（使用者同步打的文字）：\n" + prompt_text

        cli = get_openai_client()

        resp = cli.chat.completions.create(
            model=OPENAI_MODEL,  # 記得 OPENAI_MODEL 要是有視覺能力的（例如 gpt-4o）
            messages=[
                {
                    "role": "system",
                    "content": (
                        "你是聯新國際醫院的健康說明小幫手，幫忙看健康檢查圖片。"
                        "語氣自然、口語、溫柔，不要診斷疾病、不給藥物建議，"
                        "專注在『解釋結果 + 生活建議』。"
                    ),
                },
                {
                    # content 改成「文字 + 圖片」的 list
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                },
            ],
            max_tokens=500,
            temperature=0.5,
        )

        raw = (resp.choices[0].message.content or "").strip()
        # 你也可以再丟進 post_edit 做同樣格式整理
        return post_edit(raw)

    except Exception as e:
        print("[Error] gpt_vision_on_line_image:", e)
        return "抱歉，圖片目前讀取有問題，建議可以先用文字大概描述你的狀況給我。"


# =========================================================
# 六、症狀題庫（v2）載入與部門打分（輕量分診）
# =========================================================
_symptom_bank = None
def load_symptom_bank():
    global _symptom_bank
    if _symptom_bank is not None: return _symptom_bank
    data = {}
    if SYMPTOM_BANK_PATH.exists():
        try:
            data = json.loads(SYMPTOM_BANK_PATH.read_text(encoding="utf-8"))
        except Exception as e:
            print("[Warn] 題庫 JSON 解析失敗：", e); data = {}
    data.setdefault("schema_version", "2.0")
    data.setdefault("departments", {})
    data.setdefault("body_regions", {})
    data.setdefault("symptom_to_departments_overrides", {})
    data.setdefault("red_flags", [])
    for dept, info in list(data["departments"].items()):
        kws = set(info.get("keywords", [])); syns = set(info.get("synonyms", []))
        info["keywords"] = sorted(kws); info["synonyms"] = sorted(syns)
    _symptom_bank = data
    return data

def score_by_bank(user_text: str, topn=3):
    bank = load_symptom_bank()
    text = user_text.lower(); dept_scores = {}
    for dept, info in bank["departments"].items():
        hits = 0
        for kw in info.get("keywords", []) + info.get("synonyms", []):
            if kw and kw.lower() in text: hits += 1
        if hits: dept_scores[dept] = dept_scores.get(dept, 0) + hits
    for region, rinfo in bank["body_regions"].items():
        for kw in rinfo.get("keywords", []):
            if kw and kw.lower() in text:
                for d in rinfo.get("route", []):
                    dept_scores[d] = dept_scores.get(d, 0) + 1
    for pat, depts in bank["symptom_to_departments_overrides"].items():
        if re.search(pat, user_text):
            for d in depts: dept_scores[d] = dept_scores.get(d, 0) + 5
    ranks = sorted(dept_scores.items(), key=lambda x: (-x[1], x[0]))
    return [d for d, s in ranks[:topn]]

# =========================================================
# 七、紅旗（急症）規則：偵測到就走急診流程（順序：愈特定愈前面）
# =========================================================
_RED_FLAG_RULES = [
    # 1) 心血管急症
    {"pattern": re.compile(r"(胸(口)?(劇|很)?痛|胸悶)(.*(冒冷汗|冷汗|大汗|放射|痛到(背|肩|下巴|左臂)))|心絞痛", re.I),
     "message": "可能為心血管急症（例如心肌缺血/梗塞），請立即就近急診或撥 119。",
     "force_depts": ["心臟內科", "急診醫學部"]},

    # 2) 呼吸衰竭/嚴重呼吸困難
    {"pattern": re.compile(r"(嚴重呼吸困難|喘不過氣|說話困難|嘴唇發紫|吸不到氣)", re.I),
     "message": "出現呼吸急症警訊，請立刻就近急診或撥 119。",
     "force_depts": ["胸腔內科", "急診醫學部"]},

    # 3) 腦中風警訊
    {"pattern": re.compile(r"(單側無力|嘴角歪|口齒不清|突然視線模糊|突然劇烈頭痛|走路不穩)", re.I),
     "message": "可能是腦中風警訊，請立即就近急診或撥 119（請把發作時間告知醫護）。",
     "force_depts": ["神經內科", "急診醫學部"]},

    # 4) 意識不清 / 意識改變（你要的重點）
    {"pattern": re.compile(r"(意識(不清|改變)|昏迷|叫不醒|反應遲鈍|定向力不佳|突然困惑|嗜睡加劇)", re.I),
     "message": "出現意識不清/意識改變，屬於急症，請立刻就近急診或撥 119。",
     "force_depts": ["急診醫學部"]},

    # 5) 嚴重過敏反應（氣道風險）
    {"pattern": re.compile(r"(全身起疹.*(喘|呼吸|胸悶)|喉嚨腫|舌頭腫|過敏.*(呼吸困難|喘))", re.I),
     "message": "疑似嚴重過敏反應，可能進展快速，請立刻就近急診或撥 119。",
     "force_depts": ["急診醫學部"]},

    # 6) 消化道出血
    {"pattern": re.compile(r"(黑便|解出黑色便|嘔血|吐血|大量便血)", re.I),
     "message": "疑似消化道出血，請盡速就醫或急診處置。",
     "force_depts": ["腸胃肝膽科", "急診醫學部"]},

    # 7) 嚴重外傷/失血/休克
    {"pattern": re.compile(r"(大量出血|失血|骨折外露|意識不清|休克)", re.I),
     "message": "可能為嚴重外傷或休克，請立即撥 119 或就近急診。",
     "force_depts": ["急診醫學部"]},

    # 8) 牙科延伸：臉頰腫合併氣道/吞嚥問題（蜂窩組織炎或深頸部感染風險）
    {"pattern": re.compile(r"(臉(頰|部)腫).*(吞嚥困難|呼吸困難|張不開口|牙關緊閉|口水流不停|聲音含糊)", re.I),
     "message": "臉部腫脹合併呼吸/吞嚥受影響，可能影響氣道，請立刻就近急診。",
     "force_depts": ["急診醫學部"]},

    # 9) 懷孕相關大量出血/劇痛
    {"pattern": re.compile(r"(懷孕|妊娠).*(大量出血|陰道出血|劇痛)", re.I),
     "message": "懷孕期間出現大量出血或劇痛，請立刻就近急診或產科急門診。",
     "force_depts": ["婦產科", "急診醫學部"]},

    # 10) 中毒/藥物過量/一氧化碳
    {"pattern": re.compile(r"(藥物過量|吞.*(大量)?藥|誤食(毒|化學)|農藥|清潔劑|漂白水|一氧化碳)", re.I),
      "message": "疑似中毒或藥物過量，請立刻就近急診或撥 119，並攜帶可能的藥品/化學品。",
      "force_depts": ["急診醫學部"]},
]


def red_flag_eval(user_text: str):
    for rule in _RED_FLAG_RULES:
        if rule["pattern"].search(user_text or ""):
            return rule["message"], rule.get("force_depts", [])
    bank = load_symptom_bank()
    for item in bank.get("red_flags", []):
        pat = item.get("pattern"); msg = item.get("message")
        if pat and msg and re.search(pat, user_text):
            return msg, []
    return "", []

def emergency_guidance_text():
    return (
        f"▶ 目前以安全為優先：\n"
        f"• 請儘速就近急診，若不便自行前往，直接撥 119。\n"
        f"• 盡量不要自己開車，可請家人或同事協助。\n"
        f"• 準備健保卡、常用藥與藥袋，並記下症狀開始的時間。\n"
        f"\n{HOSPITAL_NAME}：{HOSPITAL_ADDRESS}\n急診/總機：{HOSPITAL_CONTACT_PHONE_DISPLAY}"
    )

# =========================================================
# 八、規則補強 + 症狀詞庫（供「抓比重 / 主訴」）
# =========================================================
DEPT_RULES = {
    "腸胃肝膽科": r"(胃|腹|消化|脹氣|腹瀉|拉肚子|便秘|逆流)",
    "胸腔內科":   r"(咳|喉|痰|胸悶|喘|呼吸)",
    "新陳代謝科": r"(肥胖|減重|代謝|甲狀腺|血糖|膽固醇|三酸甘油脂)",
}
COLD_LIKE_RE  = re.compile(r"(發燒|發熱|流鼻(水|涕)|鼻塞|喉(嚨)?痛|咳嗽|感冒|流感)", re.I)
GI_LIKE_RE    = re.compile(r"(腹瀉|拉肚子|水便|肚子痛|腹痛|嘔吐|噁心|反胃|脹氣)", re.I)
NEURO_STRONG_RE = re.compile(r"(單側無力|麻木|癲癇|抽搐|口齒不清|走路不穩|突然視力模糊|突發劇烈頭痛|意識改變|昏厥)", re.I)

SYMPTOM_TOKENS = [
    "頭痛","頭疼","發燒","發熱","流鼻水","流鼻涕","鼻塞","喉嚨痛","咳嗽",
    "胸悶","胸痛","心悸","呼吸困難","喘",
    "腹痛","肚子痛","腹瀉","拉肚子","水便","便秘","噁心","嘔吐","反胃","脹氣",
    "腰痛","背痛","肩頸痠痛","肩頸緊繃","暈眩","疲倦","倦怠","食慾不振","畏寒","出汗","皮疹","紅腫","癢",
    "腿腫","腳腫","下肢腫脹","下肢腫","下肢腫痛","屁股痛","臀部痛",
]
SYMPTOM_TOKENS += [
    # 胸痛/呼吸
    "胸痛","胸悶","心悸","咳血","喘","呼吸急促","呼吸喘不過氣",
    # 眩暈/昏厥
    "眩暈","頭暈","昏厥","暈倒","黑朦",
    # 泌尿
    "頻尿","解尿灼熱","排尿痛","血尿","腰側痛","小便刺痛",
    # 皮膚
    "皮疹","紅斑","起疹子","皮膚癢","蜂窩性組織炎",
    # 眼睛
    "眼痛","眼睛痛","畏光","怕光","異物感","眼紅","視力模糊","視物霧",
    # 牙科
    "牙痛","牙齦腫","臉頰腫",
    # 婦產
    "下腹痛","陰道出血","不正常出血","懷孕","早孕","妊娠",
    # 腰背/神經根
    "坐骨神經痛","下背痛","背痛加劇",
    # 高血壓急升
    "血壓很高","高血壓頭痛",
    # 創傷
    "扭傷","骨折","外傷","跌倒",
    "胃痛","手痛","腳痛","肩痛","背痛","腰痛","膝蓋痛","手腕痛","手肘痛","手指痛",
    "大腿痛","小腿痛","腳踝痛","腳跟痛","腳趾痛","臀部痛","屁股痛",
    "灼熱","刺痛","抽痛","悶痛","鈍痛","緊繃","僵硬","無力","麻","麻木","腫","腫脹","紅腫","發炎"

]

# 症狀→類別（主訴用）
SYMPTOM_CANON = {
    "頭痛":"headache","頭疼":"headache",
    "鼻塞":"ent","流鼻水":"ent","流鼻涕":"ent","喉嚨痛":"ent","咳嗽":"resp",
    "腹痛":"gi","肚子痛":"gi","腹瀉":"gi","拉肚子":"gi","水便":"gi","嘔吐":"gi","反胃":"gi","脹氣":"gi",
    "肩頸痠痛":"msk","肩頸緊繃":"msk","腰痛":"msk","背痛":"msk",
    "腿腫":"leg_swelling","腳腫":"leg_swelling","下肢腫脹":"leg_swelling","下肢腫":"leg_swelling","下肢腫痛":"leg_swelling",
}
CANON_DISPLAY = {
    "headache":"頭痛","ent":"鼻/喉/鼻竇不適","resp":"呼吸道症狀",
    "gi":"胃腹不適","msk":"肌骨酸痛","leg_swelling":"下肢腫脹"
}
SYMPTOM_CANON.update({
    # 胸痛/呼吸
    "胸痛":"chest_pain","胸悶":"chest_pain","心悸":"chest_pain",
    "咳血":"hemoptysis","喘":"dyspnea","呼吸急促":"dyspnea","呼吸喘不過氣":"dyspnea",
    # 眩暈/昏厥
    "眩暈":"dizziness","頭暈":"dizziness","昏厥":"syncope","暈倒":"syncope","黑朦":"syncope",
    # 泌尿
    "頻尿":"urinary","解尿灼熱":"urinary","排尿痛":"urinary","血尿":"urinary","腰側痛":"urinary","小便刺痛":"urinary",
    # 皮膚
    "皮疹":"derm","紅斑":"derm","起疹子":"derm","皮膚癢":"derm","蜂窩性組織炎":"derm",
    # 眼睛
    "眼痛":"eye","眼睛痛":"eye","畏光":"eye","怕光":"eye","異物感":"eye","眼紅":"eye","視力模糊":"eye","視物霧":"eye",
    # 牙科
    "牙痛":"dental","牙齦腫":"dental","臉頰腫":"dental",
    # 婦產
    "下腹痛":"gyn","陰道出血":"gyn","不正常出血":"gyn","懷孕":"gyn","早孕":"gyn","妊娠":"gyn",
    # 腰背/神經根
    "坐骨神經痛":"radicular_back","下背痛":"radicular_back","背痛加劇":"radicular_back",
    # 高血壓急升
    "血壓很高":"htn_urgency","高血壓頭痛":"htn_urgency",
    # 創傷
    "扭傷":"trauma","骨折":"trauma","外傷":"trauma","跌倒":"trauma",
    "胃痛": "gi",
    "手痛": "msk", "腳痛": "msk", "肩痛": "msk", "腰痛": "msk",
    "膝蓋痛": "msk", "手腕痛": "msk", "手肘痛": "msk", "手指痛": "msk",
    "大腿痛": "msk", "小腿痛": "msk", "腳踝痛": "msk", "腳跟痛": "msk", "腳趾痛": "msk",
    "臀部痛": "msk", "屁股痛": "msk",
    
})

CANON_DISPLAY.update({
    "chest_pain":"胸痛/胸悶/心悸",
    "dyspnea":"呼吸困難",
    "hemoptysis":"咳血",
    "dizziness":"眩暈",
    "syncope":"昏厥",
    "urinary":"泌尿道不適",
    "derm":"皮膚疹/感染",
    "eye":"眼睛不適",
    "dental":"牙齒/臉頰腫痛",
    "gyn":"婦產相關不適",
    "radicular_back":"腰背/坐骨神經痛",
    "htn_urgency":"血壓急升不適",
    "trauma":"創傷/扭傷/疑似骨折",
})
# 可選：把同義寫一起，避免重複計數
def _normalize_symptom(word: str) -> str:
    if word in ("拉肚子","水便"): return "腹瀉"
    if word == "頭疼": return "頭痛"
    if word == "流鼻涕": return "流鼻水"
    if word == "肚子痛": return "腹痛"
    if word in ("臀部痛",): return "屁股痛"
    return word


def count_symptoms(user_text: str) -> int:
    text = user_text or ""
    seen = set()
    for w in set(SYMPTOM_TOKENS):   # ← 用 set() 去重
        if w and (w in text):
            seen.add(_normalize_symptom(w))
    try:
        bank = load_symptom_bank()
        for info in bank.get("departments", {}).values():
            for w in info.get("keywords", []) + info.get("synonyms", []):
                if w and (w in text):
                    seen.add(_normalize_symptom(w))
    except Exception:
        pass
    return len(seen)

def detect_symptom_categories(user_text: str):
    """回傳(有提到的類別list, 類別→顯示名)"""
    text = user_text or ""
    cats = []

    # 特別處理：喉嚨 + 癢 / 卡卡 / 異物感 → ENT
    throat_foreign = re.search(
        r"喉嚨.*(癢|卡卡|異物感)|(癢|卡卡|異物感).{0,4}喉嚨", text
    )
    if throat_foreign and "ent" not in cats:
        cats.append("ent")

    for token in SYMPTOM_TOKENS:
        if token not in text:
            continue

        norm = _normalize_symptom(token)

        # 「異物感」要看是眼睛還是喉嚨
        if norm == "異物感":
            # 有提到眼 / 眼睛 → 視為眼睛不適
            if re.search(r"眼(睛)?", text) and "eye" not in cats:
                cats.append("eye")
            # 有提到喉嚨 → 已經在上面加過 ENT，就不要再加 eye 了
            elif "喉嚨" in text:
                # ent 已經加過就略過
                pass
            # 其他情況暫時忽略，不強制分類
            continue

        cat = SYMPTOM_CANON.get(norm)
        if cat and cat not in cats:
            cats.append(cat)

    return cats, CANON_DISPLAY


# ========= 意圖分類：判斷要不要進分診 =========
DURATION_RE = re.compile(r"(小時|小時內|天|週|禮拜|月|年|持續|開始|第[一二三四五六七八九十]天|(\d+)\s*(小時|天|週|月|年))")
FEVER_RE    = re.compile(r"(體溫|發燒|燒到|(\d{2}\.\d)度|(\d{2})度)")
ASK_APPT_RE = re.compile(r"(掛號|預約|想看|看診|門診|哪科|哪一科|哪個科|建議看)")

EDU_KEYWORDS = re.compile(
    r"(衛教|健康(知識|教育|文章|科普)|飲食|運動|睡眠|預防|疫苗|量表|BMI|拉伸|復健伸展|壓力管理|心理衛生|三高|血壓|血糖|膽固醇)",
    re.I
)

def classify_intent(text: str) -> str:
    """smalltalk / education / triage / other"""
    t = (text or "").strip()
    if not t:
        return "smalltalk"
    # 純招呼
    if GREET_RE.match(t):
        return "smalltalk"
    # 有明顯衛教關鍵字而非症狀描述 → education
    if EDU_KEYWORDS.search(t) and count_symptoms(t) == 0 and not DURATION_RE.search(t):
        return "education"
    # 問掛號、哪科、或有時間/體溫等臨床描述 → triage
    if ASK_APPT_RE.search(t) or DURATION_RE.search(t) or FEVER_RE.search(t) or count_symptoms(t) > 0:
        return "triage"
    return "other"


# ===== 多部位疼痛/痠痛/癢 偵測 =====
BODY_PART_ALIASES = {
    # 頭頸
    "頭": "頭頸", "頭部": "頭頸", "額頭": "頭頸", "眼": "頭頸", "眼睛": "頭頸",
    "耳": "頭頸", "鼻": "頭頸", "口": "頭頸", "喉嚨": "頭頸", "咽喉": "頭頸",
    "頸": "頭頸", "脖子": "頭頸",
    # 胸背
    "胸": "胸背", "胸口": "胸背", "胸部": "胸背", "背": "胸背", "背部": "胸背", "腋下": "胸背",
    # 腹骨盆
    "腹": "腹骨盆", "腹部": "腹骨盆", "肚": "腹骨盆", "肚子": "腹骨盆",
    "腰": "腹骨盆", "骨盆": "腹骨盆", "胯": "腹骨盆", "屁股": "腹骨盆", "臀": "腹骨盆", "會陰": "腹骨盆",
    # 上肢
    "肩": "上肢", "肩膀": "上肢", "手": "上肢", "手臂": "上肢", "手腕": "上肢",
    "手肘": "上肢", "手指": "上肢", "拇指": "上肢", "手掌": "上肢",
    # 下肢
    "腿": "下肢", "大腿": "下肢", "小腿": "下肢", "膝": "下肢", "膝蓋": "下肢",
    "腳": "下肢", "腳踝": "下肢", "腳跟": "下肢", "腳底": "下肢", "腳趾": "下肢",
    # 泛稱
    "關節": "全身", "全身": "全身", "四肢": "全身", "肌肉": "全身"
}

# 症狀詞（只要與部位同句出現就視為「那個部位不適」）
DISCOMFORT_WORDS = [
    "痛","疼","痠","痠痛","抽痛","刺痛","悶痛","鈍痛","緊繃","僵硬",
    "扭傷","拉傷","無力","麻","麻木","腫","腫脹","紅腫","發炎",
    "癢","發癢","搔癢","灼熱"
]

# ===== 使用者明確表達「我要看哪一科/要掛號」才啟動院內科別優先 =====
EXPLICIT_DEPT_WANT = re.compile(r"(想(看|掛)|要(看|掛)|我要(看|掛)|預約).{0,6}(科|醫|門診)", re.I)
def want_specific_dept(text: str) -> bool:
    return bool(EXPLICIT_DEPT_WANT.search(text or ""))

# 使用者問「要掛什麼科？」；這種先給建議與說明，再附掛號

ASK_WHICH_DEPT = re.compile(r"(掛|看|應該?看).{0,3}(什麼|哪(一)?個?)\s*科", re.I)



# 預先組合 Regex（部位在前 or 症狀在前都抓）
_re = re
_BODY = "|".join(sorted(map(_re.escape, BODY_PART_ALIASES.keys()), key=len, reverse=True))
_SYMP = "|".join(sorted(map(_re.escape, DISCOMFORT_WORDS), key=len, reverse=True))
PAT_BODY_SYMP = _re.compile(fr"({_BODY}).{{0,6}}({_SYMP})")
PAT_SYMP_BODY = _re.compile(fr"({_SYMP}).{{0,6}}({_BODY})")

def count_body_regions(text: str) -> int:
    """回傳命中的『部位群組』數（去重後）"""
    if not text: return 0
    regions = set()
    for m in PAT_BODY_SYMP.finditer(text):
        part = m.group(1)
        regions.add(BODY_PART_ALIASES.get(part, part))
    for m in PAT_SYMP_BODY.finditer(text):
        part = m.group(2)
        regions.add(BODY_PART_ALIASES.get(part, part))
    # 少數「單字部位＋單字症狀」被其他詞隔開，用保守距離 6 字；可視需要調整
    return len(regions)


# =========================================================
# 九、基本分科輔助
# =========================================================
def rule_guess_depts(user_text):
    out = []
    for dept, pat in DEPT_RULES.items():
        if re.search(pat, user_text) and dept not in out:
            out.append(dept)
        if len(out) == 2: break
    if not out: out.append("家庭醫學科")
    return out

def gpt_guess_dept(user_text: str) -> str:
    cli = get_openai_client()
    prompt = (
        "根據這段描述，回覆最適合就診的科別名稱（例如：腸胃肝膽科、胸腔內科、心臟內科、骨科、家庭醫學科、耳鼻喉科、小兒科等）。"
        "只回科別四到六個字，不要其他字；無法判斷就回家庭醫學科。\n\n"
        f"{user_text}"
    )
    try:
        r = cli.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {"role":"system","content":"你是醫療分診助理，只輸出一個科別名稱。"},
                {"role":"user","content":prompt}
            ],
            max_tokens=16, temperature=0.0,
        )
        return (r.choices[0].message.content or "家庭醫學科").strip()
    except Exception:
        return "家庭醫學科"

def _restrict_by_context(user_text: str, cands: list) -> list:
    if not cands: return cands
    if COLD_LIKE_RE.search(user_text) and not NEURO_STRONG_RE.search(user_text):
        allowed = {"家庭醫學科","胸腔內科","耳鼻喉科","小兒科","腸胃肝膽科"}
        cands = [d for d in cands if d in allowed] or ["家庭醫學科"]
    if GI_LIKE_RE.search(user_text) and not NEURO_STRONG_RE.search(user_text):
        if "腸胃肝膽科" not in cands:
            cands = ["腸胃肝膽科"] + [d for d in cands if d != "腸胃肝膽科"]
        if "家庭醫學科" not in cands:
            cands.append("家庭醫學科")
    return cands

def final_dept_candidates(user_text: str, force_depts=None):
    if force_depts:
        merged = []
        for d in force_depts:
            if d not in merged: merged.append(d)
            if len(merged) == 2: break
        return merged
    try:
        if count_symptoms(user_text) >= 3:
            return ["家庭醫學科"]
    except Exception:
        pass
    bank_top  = score_by_bank(user_text, topn=3)
    rules_top = rule_guess_depts(user_text)
    gpt_top   = [gpt_guess_dept(user_text)]
    merged = []
    for d in bank_top + rules_top + gpt_top:
        if d and d not in merged: merged.append(d)
        if len(merged) == 2: break
    if not merged: merged = ["家庭醫學科"]
    merged = _restrict_by_context(user_text, merged)
    if not merged: merged = ["家庭醫學科"]
    return merged[:2]

# =========================================================
# 十、（Excel）醫師名單（延遲載入 + 快取）— 保留，但本文不使用選單
# =========================================================
_doctors_cache = None
_cols = {}
def ensure_doctors_loaded():
    global _doctors_cache, _cols
    if _doctors_cache is not None: return True
    if not DOCTORS_XLSX_PATH.exists(): return False
    import pandas as pd
    df = pd.read_excel(DOCTORS_XLSX_PATH).fillna("")
    _cols = {
        "dept":  "科別" if "科別" in df.columns else None,
        "doctor":"醫師姓名" if "醫師姓名" in df.columns else None,
        "major": "主治項目" if "主治項目" in df.columns else None,
        "sched": "門診時段" if "門診時段" in df.columns else None,
        "url":   "醫師頁網址" if "醫師頁網址" in df.columns else None,
    }
    _doctors_cache = df
    return True

def search_doctors(preferred_depts, topk_total=4, per_dept=2, offset=0):
    if not ensure_doctors_loaded(): return []
    import pandas as pd
    df = _doctors_cache
    col_dept = _cols["dept"]; col_doc = _cols["doctor"]
    col_major = _cols["major"]; col_sched = _cols["sched"]; col_url = _cols["url"]

    sub = df
    if col_dept and preferred_depts:
        mask = False
        for d in preferred_depts:
            mask = mask | df[col_dept].astype(str).str.contains(d, case=False, na=False)
        if hasattr(mask, "any"): sub = df[mask]
    if sub.empty: sub = df

    if "家庭醫學科" in preferred_depts:
        non_fm = sub[~sub[col_dept].astype(str).str.contains("家庭醫學科", case=False, na=False)]
        if not non_fm.empty: sub = non_fm

    if preferred_depts:
        ordered_depts = [d for d in preferred_depts if d != "家庭醫學科"]
        if "家庭醫學科" in preferred_depts: ordered_depts.append("家庭醫學科")
    else:
        ordered_depts = sorted(sub[col_dept].astype(str).unique().tolist())
        if "家庭醫學科" in ordered_depts:
            ordered_depts = [d for d in ordered_depts if d != "家庭醫學科"] + ["家庭醫學科"]

    buckets = []
    for d in ordered_depts:
        b = sub[sub[col_dept].astype(str).str.contains(d, case=False, na=False)].copy()
        if not b.empty:
            try: b = b.sample(frac=1, random_state=random.randint(1, 999999))
            except Exception: pass
            buckets.append((d, b.reset_index(drop=True)))

    rows, ptrs = [], [0]*len(buckets)
    while len(rows) < (offset + topk_total) and any(ptrs[i] < min(per_dept, len(buckets[i][1])) for i in range(len(buckets))):
        for i, (dept_name, bdf) in enumerate(buckets):
            if ptrs[i] < min(per_dept, len(bdf)):
                rows.append(bdf.iloc[ptrs[i]].to_dict()); ptrs[i] += 1
                if len(rows) >= (offset + topk_total): break

    if len(rows) < (offset + topk_total):
        for i, (dept_name, bdf) in enumerate(buckets):
            while ptrs[i] < len(bdf) and len(rows) < (offset + topk_total):
                rows.append(bdf.iloc[ptrs[i]].to_dict()); ptrs[i] += 1

    rows = rows[offset: offset + topk_total]
    out = []
    for r in rows:
        out.append(
            f"- {r.get(col_doc, '')}（{r.get(col_dept, '')}）\n"
            f"  主治：{r.get(col_major, '')}\n"
            f"  門診：{r.get(col_sched, '')}\n"
            f"  介紹：{r.get(col_url, '')}"
        )
    return out
# =========================================================
# 十-1、院內科別快取（動態：以 Excel 為主）+ 由文字抽取「使用者想看的科」
#      1) 直接命中科名（支援同義詞/別稱）
#      2) 由症狀/需求關鍵詞 → 儘量對應到院內任一科
#      3) 若都對不到，回空字串，後續走原本 triage 或 GPT 短回覆
# =========================================================
_DEPT_SET = None

# 常見別稱 → 正式科名（你可依院方慣用語再加）
_DEPT_SYNONYMS = {
    "牙醫": "牙科",
    "牙醫科": "牙科",
    "口腔外科": "口腔顎面外科",
    "耳鼻喉": "耳鼻喉科",
    "心臟科": "心臟內科",
    "胸腔科": "胸腔內科",
    "腸胃科": "腸胃肝膽科",
    "新陳代謝": "新陳代謝科",
    "復健": "復健科",
    "骨頭科": "骨科",
    "皮膚": "皮膚科",
    "泌尿": "泌尿科",
    "婦產": "婦產科",
    "眼科": "眼科",
    "神內": "神經內科",
    "家醫": "家庭醫學科",
}

def _get_dept_set() -> set:
    """從 doctors_detail_fixed.xlsx 讀出所有院內「科別」唯一集合"""
    global _DEPT_SET
    if _DEPT_SET is not None:
        return _DEPT_SET
    if not ensure_doctors_loaded():
        _DEPT_SET = set()
        return _DEPT_SET
    col_dept = _cols.get("dept")
    if not col_dept:
        _DEPT_SET = set()
        return _DEPT_SET
    _DEPT_SET = set(
        _doctors_cache[col_dept].astype(str).str.strip().replace("nan", "").unique().tolist()
    )
    return _DEPT_SET

def dept_exists_in_hospital(name: str) -> bool:
    n = (name or "").strip()
    if not n:
        return False
    return n in _get_dept_set()

def _alias_to_official(name: str) -> str:
    """把別稱/縮寫對齊成 Excel 內實際存在的科名；若不存在就回原字串"""
    if not name:
        return ""
    n = _DEPT_SYNONYMS.get(name, name)
    # 直接命中
    if dept_exists_in_hospital(n):
        return n
    # 嘗試用「包含」去對齊（例如：'心臟' 命中 '心臟內科'）
    for d in sorted(_get_dept_set(), key=len, reverse=True):
        if d and (n in d or d in n):
            return d
    return n

# ---- 需求/症狀 → 科別：兩層來源 ----
# A. 輕量的萬用關鍵詞表（覆蓋高頻情境；全院通用）
_NEED2DEPT = [
    (re.compile(r"(蛀牙|牙痛|牙齦|補牙|智齒|拔牙|牙周|洗牙|牙結石|植牙|矯正)"), ["牙科", "口腔顎面外科"]),
    (re.compile(r"(扭傷|骨折|關節|韌帶|手腕痛|膝蓋痛|腳踝痛|五十肩|落枕|肌腱炎)"), ["骨科", "復健科"]),
    (re.compile(r"(耳鳴|耳悶|耳痛|中耳|鼻塞|流鼻水|鼻竇|喉嚨痛|扁桃腺)"), ["耳鼻喉科"]),
    (re.compile(r"(咳嗽|咳|痰|胸悶|喘|呼吸困難|咳血|氣喘)"), ["胸腔內科", "家庭醫學科"]),
    (re.compile(r"(胃|腹|肚子痛|腹瀉|拉肚子|嘔吐|反胃|脹氣|便秘|消化不良|逆流)"), ["腸胃肝膽科", "家庭醫學科"]),
    (re.compile(r"(胸痛|心悸|心臟痛|心絞痛)"), ["心臟內科"]),
    (re.compile(r"(頭痛|偏頭痛|眩暈|頭暈|昏厥|麻木|單側無力|癲癇)"), ["神經內科"]),
    (re.compile(r"(血糖|糖尿病|膽固醇|三酸甘油脂|甲狀腺|肥胖|減重|代謝)"), ["新陳代謝科"]),
    (re.compile(r"(皮疹|紅斑|過敏|蜂窩性組織炎|濕疹|痘|癢)"), ["皮膚科"]),
    (re.compile(r"(頻尿|排尿痛|解尿灼熱|血尿|腰側痛|攝護腺)"), ["泌尿科"]),
    (re.compile(r"(陰道出血|不正常出血|妊娠|懷孕|下腹痛|經痛|多囊|更年期)"), ["婦產科"]),
    (re.compile(r"(視力模糊|眼紅|眼痛|畏光|異物感|乾眼)"), ["眼科"]),
    (re.compile(r"(牙齒|臉頰腫|智齒手術|下顎)"), ["口腔顎面外科"]),
    (re.compile(r"(發燒|感冒|上呼吸道|喉嚨|鼻|咳嗽).*小孩"), ["小兒科"]),
    (re.compile(r"(高血壓|血壓很高)"), ["家庭醫學科", "新陳代謝科"]),
]

# B. 從「症狀題庫 bank」自動擴充：若題庫的某科 keywords 命中，就對應該科
def _need2dept_from_bank(user_text: str) -> list:
    out = []
    try:
        bank = load_symptom_bank()
        for dept, info in bank.get("departments", {}).items():
            kws = (info.get("keywords", []) or []) + (info.get("synonyms", []) or [])
            for kw in kws:
                if kw and kw in user_text:
                    out.append(dept)
                    break
    except Exception:
        pass
    # 只保留實際院內有的科（避免導向不存在科別）
    out = [d for d in out if dept_exists_in_hospital(_alias_to_official(d))]
    # 去重
    seen, uniq = set(), []
    for d in out:
        dd = _alias_to_official(d)
        if dd not in seen:
            seen.add(dd); uniq.append(dd)
    return uniq

def extract_requested_dept(user_text: str) -> str:
    """
    從使用者文字找『明確的科別』；若沒直接寫科名，就用需求關鍵詞或題庫自動對應。
    回傳院內「正式科名」；都找不到回空字串。
    """
    t = (user_text or "").strip()
    if not t:
        return ""

    # 0) 同義詞/別稱 → 對齊成正式科名（只要句子含有就視為要求該科）
    for alias, official in sorted(_DEPT_SYNONYMS.items(), key=lambda x: len(x[0]), reverse=True):
        if alias in t:
            off = _alias_to_official(official)
            return off if dept_exists_in_hospital(off) else official

    # 1) 直接命中 Excel 科名
    for dep in sorted(_get_dept_set(), key=len, reverse=True):
        if dep and dep in t:
            return dep

    # 2) 由萬用關鍵詞表對應
    for patt, candidates in _NEED2DEPT:
        if patt.search(t):
            for c in candidates:
                off = _alias_to_official(c)
                if dept_exists_in_hospital(off):
                    return off
            # 候選都不在院內，保留第一候選字串給 callback 用於「院外建議」
            return candidates[0]

    # 3) 題庫自動擴充（若命中且院內存在）
    from_bank = _need2dept_from_bank(t)
    if from_bank:
        return from_bank[0]

    return ""

def doctor_suggestions_by_keyword(dept: str, user_text: str, maxn: int = 3) -> list:
    """
    依科別 + 使用者文字，在『主治項目』欄位找關鍵詞相符的醫師，回傳條列字串清單。
    """
    if not ensure_doctors_loaded():
        return []
    col_dept = _cols.get("dept"); col_doc = _cols.get("doctor")
    col_major = _cols.get("major"); col_sched = _cols.get("sched"); col_url = _cols.get("url")
    if not (col_dept and col_doc):
        return []

    df = _doctors_cache
    sub = df[df[col_dept].astype(str).str.contains(dept, case=False, na=False)].copy()
    if sub.empty:
        return []

    # 從使用者句子抓些可能的需求詞
    kw = []
    if "牙" in user_text:
        kw += ["蛀牙", "補牙", "拔牙", "智齒", "牙周", "植牙", "洗牙", "齒列矯正", "假牙"]
    kw += [w for w in re.split(r"[，,。.\s/]+", user_text) if len(w) >= 2]

    if col_major and kw:
        mask = False
        for w in kw[:10]:
            mask = mask | sub[col_major].astype(str).str.contains(w, na=False)
        sub = sub[mask] if hasattr(mask, "any") and mask is not False else sub

    out = []
    for _, r in sub.head(maxn).iterrows():
        line = f"- {r.get(col_doc,'')}（{r.get(col_dept,'')}）"
        if col_major and r.get(col_major):
            line += f"\n  主治：{r.get(col_major)}"
        if col_sched and r.get(col_sched):
            line += f"\n  門診：{r.get(col_sched)}"
        if col_url and r.get(col_url):
            line += f"\n  介紹：{r.get(col_url)}"
        out.append(line)
    return out

# =========================================================
# 十一、連結意圖（官網/掛號/衛教）
# =========================================================
LINK_INTENTS = {
    "hospital_info": re.compile(
        r"(找(醫院|院區)|醫院在(哪|哪里)|位置|地址|電話|總機|地圖|導(航|引)|怎麼去|如何前往|交通|停車|院址|門口|館別|分院)",
        re.I),
    "doctor_info": re.compile(
        r"(醫師門診資訊|門診資訊|門診(查詢|時間|表|時刻表)|找(醫師|醫生)|醫(師|生)(資訊|介紹|名單)|看診時間|科別(查詢|列表)|看(哪|那)科|掛(哪|那)科|醫師表|醫表)",
        re.I),
    "knowledge": re.compile(
        r"(衛教(資訊|文章|單張|懶人包)?|健康(知識|文章|科普|資訊)|保健(知識|文章))",
        re.I),
}
def detect_link_intent(text: str) -> str:
    if not text: return ""
    for k, pat in LINK_INTENTS.items():
        if pat.search(text): return k
    return ""
# === 醫美 / 整形 需求偵測 ===
AESTHETIC_RE = re.compile(
    r"(醫美|醫學美容|整形|微整|微整形|拉皮|抽脂|隆鼻|隆乳|玻尿酸|肉毒)",
    re.I
)
def get_aesthetic_dept() -> str:
    """
    從院內科別列表找「有沒有醫美/整形相關科別」，
    例如：整形外科、美容醫學中心、美容醫學科…等。
    找到就回科別名稱，找不到回空字串。
    """
    names = _get_dept_set()
    for d in names:
        if any(k in d for k in ("整形", "美容", "醫美")):
            return d
    return ""
def handle_aesthetic_inquiry(reply_token: str, uid: str, user_text: str):
    """
    處理使用者詢問『醫美 / 整形』相關問題：
    優先導向聯新院內是否有整形外科或美容醫學相關科別。
    """
    # 先看聯新院內是否有醫美/整形相關科別
    dept = get_aesthetic_dept()

    if dept:
        # 院內有醫美相關科別 → 直接導到聯新
        advice = (
            "了解，你最近在考慮整形或醫美，這是需要好好評估的決定。"
            "建議先預約門診，讓專科醫師面對面了解你的需求和身體狀況，"
            "說明療程方式、恢復時間和可能風險，再一起決定要不要做。"
        )
        reply_advice_then_appt(
            reply_token=reply_token,
            advice_text=advice,
            dept=dept,
            show_doctors=True,
            user_text=user_text,
        )
    else:
        # 院內科別列表裡沒有明列醫美科
        text = (
            "了解，你最近在考慮整形或醫美。"
            "目前在聯新的門診科別列表裡，沒有看到明列的醫美/整形相關科別。"
            "建議可以先撥打聯新總機，確認院內是否有合作的醫美門診，"
            "或就近尋找有合格專科醫師的醫療院所，面對面諮詢風險與費用後再決定。"
            f"\n\n聯新國際醫院總機：{HOSPITAL_CONTACT_PHONE_DISPLAY}"
        )
        safe_reply(reply_token, TextSendMessage(text=text))

# === 使用者問「健康檢查 / 健檢」時，用 GPT + 健檢報告查詢網址一起回 ===
HEALTH_CHECK_RE = re.compile(
    r"(健康檢(查|測)?|健檢|健康檢報告|健檢報告|健康報告)",
    re.I
)
# === 使用者問「健康檢查 / 健檢」時，只給健檢說明 + 報告查詢網址，不建議任何科別 ===
def reply_health_check_with_gpt(reply_token: str, uid: str, user_text: str):
    """
    健康檢查相關問題：
    1) 不走分科、不推薦看哪一科
    2) 統一給簡單說明 + 健檢報告查詢連結 + 導航/總機按鈕
    """

    text = (
        "了解你想做健康檢查，這樣可以更了解自己的身體狀況。\n\n"
        "👉 現在可以先做的事：\n"
        "可以先上聯新的健檢/健檢報告查詢頁面，看看有哪些檢查項目，"
        "或打電話到總機請服務人員協助安排適合你的健檢方案。\n\n"
        "👉 小提醒：\n"
        "健康檢查主要是『預防與追蹤』用的，如果你現在已經有明顯不舒服的症狀，"
        "例如持續胸痛、呼吸困難、高燒不退、嚴重腹痛等，請另外再把症狀打給我，"
        "我會用分診模式幫你看要怎麼安排就醫，而不是只靠健檢。\n\n"
        "如果是想查詢健康檢查報告或了解健檢相關資訊，可以用這個連結：\n"
        f"{HEALTH_CHECK_URL}"
    )

    qr = make_qr(
        URIAction(label="健檢報告查詢", uri=HEALTH_CHECK_URL),
        URIAction(label="院址導航", uri=gmaps_url(HOSPITAL_ADDRESS)),
        URIAction(label="撥打總機", uri=f"tel:{HOSPITAL_CONTACT_PHONE_TEL}"),
    )

    safe_reply(reply_token, TextSendMessage(text=text, quick_reply=qr))


def reply_hospital_links(reply_token: str):
    msg = (
        f"{HOSPITAL_NAME}資訊：\n"
        f"• 官網：{HOSPITAL_WEBSITE_URL}\n"
        f"• 掛號：{HOSPITAL_ONLINE_REG_URL}\n"
        f"• 地圖/導航：{gmaps_url(HOSPITAL_ADDRESS)}\n"
        f"• 電話：{HOSPITAL_CONTACT_PHONE_DISPLAY}"
    )
    safe_reply(reply_token, TextSendMessage(text=msg))
    
def reply_doctor_links(reply_token: str):
    msg = ("醫師與門診查詢入口：\n"
           f"{DOCTOR_INFO_URL}\n\n"
           "進去後可選科別/醫師查看門診時段與介紹。")
    safe_reply(reply_token, TextSendMessage(text=msg))
def reply_knowledge_links(reply_token: str):
    msg = "想了解衛教/健康知識，這裡有整理好的文章：\n" + KNOWLEDGE_URL
    safe_reply(reply_token, TextSendMessage(text=msg))

# ==== 直接掛號意圖（只給聯新連結，不問醫院、不用 GPT）====
APPT_REQUEST_RE = re.compile(r"(我要|直接)?\s*(線上)?\s*(掛號|預約(看診)?|看診預約|預約掛號)", re.I)

def reply_direct_appt(reply_token: str):
    """只要使用者說要掛號，就直接給聯新掛號入口與常用快捷，不讓 GPT 指定其他醫院"""
    text = (
        "好的，這裡是【聯新國際醫院】線上掛號入口：\n"
        f"{HOSPITAL_ONLINE_REG_URL}\n\n"
        "進去後可依『科別 / 醫師 / 日期』選擇時段。"
    )
    qr = make_qr(
        URIAction(label="線上掛號", uri=HOSPITAL_ONLINE_REG_URL),
        URIAction(label="門診/醫師查詢", uri=DOCTOR_INFO_URL),
        URIAction(label="院址導航", uri=gmaps_url(HOSPITAL_ADDRESS)),
        URIAction(label="撥打總機", uri=f"tel:{HOSPITAL_CONTACT_PHONE_TEL}"),
    )
    safe_reply(reply_token, TextSendMessage(text=text, quick_reply=qr))


# =========================================================
# 十二、頭痛二次詢問（純文字版）
# =========================================================
def parse_headache_onset(user_ans: str):
    ans = user_ans or ""
    score = {}
    if re.search(r"(突發|雷擊|1 ?分鐘內|立刻最痛)", ans):
        score["急診醫學部"] = 100
    if re.search(r"(幾小時|漸漸|逐漸|慢慢)", ans):
        score["神經內科"] = score.get("神經內科", 0) + 3
    if re.search(r"(反覆|超過 ?(一|1)個月|三|3個月|慢性)", ans):
        score["神經內科"] = score.get("神經內科", 0) + 2
    return score

def parse_headache_assoc(user_ans: str):
    ans = user_ans or ""
    score = {}
    if re.search(r"(發燒|高燒|頸部?僵硬|光怕|怕光|噁心|嘔吐)", ans):
        score["神經內科"] = score.get("神經內科", 0) + 3
    if re.search(r"(鼻塞|黃綠鼻涕|前額痛|臉頰痛|臉頰悶|鼻竇|壓著痛)", ans):
        score["耳鼻喉科"] = score.get("耳鼻喉科", 0) + 4
    if re.search(r"(耳痛|耳悶|飛行後|潛水後)", ans):
        score["耳鼻喉科"] = score.get("耳鼻喉科", 0) + 3
    if re.search(r"(外傷|撞到|跌倒|車禍)", ans):
        score["急診醫學部"] = 100
    if re.search(r"(肩頸|緊繃|壓力|久坐)", ans):
        score["復健科"] = score.get("復健科", 0) + 2
    return score

def triage_start_headache_text(reply_token, uid, original_text: str = ""):
    # 把第一次使用者描述一起存起來，之後給 GPT 用
    set_state(
        uid,
        flow="headache",
        expected="onset",
        scores={},
        original_text=(original_text or "")
    )
    safe_reply(
        reply_token,
        TextSendMessage(
            text=(
                "頭痛怎麼開始的？你症狀發生的樣子是哪一種："
                "『突發、1 分鐘內到最痛』、"
                "『幾小時內漸漸變重』，或"
                "『反覆超過 3 個月』?"
            )
        ),
    )


def triage_continue_headache_text(reply_token, uid, user_ans):
    st = get_state(uid)
    scores = st.get("scores", {})
    exp = st.get("expected")

    if exp == "onset":
        for d, w in parse_headache_onset(user_ans).items():
            scores[d] = scores.get(d, 0) + w
        set_state(uid, scores=scores, expected="assoc")
        safe_reply(
            reply_token,
            TextSendMessage(
                text=(
                    "還有一起出現的狀況嗎？比方說"
                    "『發燒/頸部僵硬』、"
                    "『噁心嘔吐/怕光』、"
                    "『鼻塞黃綠鼻涕、前額或臉頰悶痛』、"
                    "『耳痛或飛行後加劇』、"
                    "『近期外傷』、或『肩頸緊繃』。"
                    "直接輸入你符合的描述。"
                )
            ),
        )
        return

    if exp == "assoc":
        for d, w in parse_headache_assoc(user_ans).items():
            scores[d] = scores.get(d, 0) + w

        # 1) 如果分數指向急診 → 直接走急診流程，比較安全
        if scores.get("急診醫學部", 0) >= 100:
            clear_state(uid)
            safe_reply(reply_token, TextSendMessage(text=emergency_guidance_text()))
            return

        # 2) 一般情況 → 選一個最適科別
        if scores:
            best = sorted(scores.items(), key=lambda x: (-x[1], x[0]))[0][0]
        else:
            best = "家庭醫學科"

        # 從 state 把第一次描述拿出來，跟這次回答組在一起給 GPT
        st = get_state(uid) or {}
        original = (st.get("original_text") or "").strip()
        user_ans_clean = (user_ans or "").strip()

        if original and user_ans_clean:
            full_text = f"{original}。補充：{user_ans_clean}"
        elif original:
            full_text = original
        else:
            full_text = user_ans_clean or "我現在頭痛而且不舒服"

        clear_state(uid)

        # 丟給 GPT，讓它針對「現在的整體症狀（含噁心想吐）」給建議
        add_mem(uid, "user", full_text)
        advice = gpt_short(full_text, context_msgs=ctx(uid))
        add_mem(uid, "assistant", advice)

        # 用統一的掛號回覆函式：前面是 GPT 建議，後面自動附上科別 + 掛號連結 + 醫師
        reply_advice_then_appt(
            reply_token=reply_token,
            advice_text=advice,
            dept=best,
            show_doctors=True,
            user_text=full_text,
        )
        return

# =========================================================
# X、共用：症狀嚴重度二次詢問 flow
# =========================================================
def parse_severity_level(user_ans: str) -> str:
    """把使用者描述大致分成 mild / moderate / severe"""
    ans = user_ans or ""
    if re.search(r"(很痛|痛到|受不了|哭出來|沒辦法(睡|工作|走路)|嚴重|超痛|劇烈|冷汗|喘不過氣)", ans):
        return "severe"
    if re.search(r"(有點|有一點|微微|稍微|還可以忍|還撐得住)", ans):
        return "mild"
    # 其他就視為中等
    return "moderate"


def triage_start_severity_flow(reply_token, uid, dept: str, original_text: str = ""):
    """
    已經抓到主訴 & 初步科別後，啟動嚴重度詢問。
    dept：目前推測的科別（例如 腸胃肝膽科、耳鼻喉科）
    """
    set_state(
        uid,
        flow="severity",
        expected="level",
        dept=dept,
        original_text=(original_text or "")
    )
    safe_reply(
        reply_token,
        TextSendMessage(
            text=(
                "了解，那你覺得這個不舒服的程度大概是？\n"
                "可以回：『輕微，還撐得住』、"
                "『中等，有影響日常』、"
                "或『很嚴重，痛到受不了 / 冒冷汗 / 走不太動』。\n"
                "也可以自己用一句話形容。"
            )
        ),
    )


def triage_continue_severity_flow(reply_token, uid, user_ans: str):
    """接住第二句「嚴重度」回答，決定最後要掛哪科"""
    st = get_state(uid)
    dept = st.get("dept", "家庭醫學科")
    original_text = st.get("original_text", "")
    level = parse_severity_level(user_ans)

    # 使用者完整描述（第一句 + 嚴重度補充）
    if original_text:
        full_text = f"{original_text}。補充：當事人覺得嚴重度是「{user_ans}」。"
    else:
        full_text = user_ans or "現在身體不舒服"

    # 嚴重度決定最後科別：
    # - 輕微：一律先家庭醫學科
    # - 中等/嚴重：用原本推的專科（腸胃肝膽科、耳鼻喉科…）
    if level == "mild":
        final_dept = "家庭醫學科"
    else:
        final_dept = dept or "家庭醫學科"

    clear_state(uid)

    # 丟給 GPT 產生同理 + 建議文字
    add_mem(uid, "user", full_text)
    advice = gpt_short(full_text, context_msgs=ctx(uid))
    add_mem(uid, "assistant", advice)

    # 再用既有的掛號函式幫你把科別 + 掛號連結帶出去
    reply_advice_then_appt(
        reply_token=reply_token,
        advice_text=advice,
        dept=final_dept,
        show_doctors=True,
        user_text=full_text,
    )


# =========================================================
# 十三、多症狀→主訴挑選（純文字，不給按鈕）
# =========================================================
def ask_primary_symptom(reply_token, uid, cats, display_map, original_text=""):
    names = [display_map.get(c, c) for c in cats]
    # 多存 original_text，等等選完主訴時拿來丟給 GPT
    set_state(uid, flow="choose_primary", expected="choose", cats=cats, original_text=original_text)
    msg = (
        f"你剛提到：{ '、'.join(names) }。"
        "現在哪個最困擾、最想先處理？直接回那一個；"
        "如果都很嚴重，回『都很嚴重』，我先安排家醫。"
    )
    safe_reply(reply_token, TextSendMessage(text=msg))

def handle_chosen_primary(reply_token, uid, user_ans):
    st = get_state(uid)
    cats = st.get("cats", [])
    original_text = st.get("original_text", "")
    ans = (user_ans or "").strip()

    # 使用者說「都很嚴重」→ 直接安排家庭醫學科，不再多問
    if re.search(r"(都.*嚴重|一樣嚴重|都很不舒服)", ans):
        clear_state(uid)

        full_text = original_text or ans or "目前身體多個部位都很不舒服，而且覺得都很嚴重"
        add_mem(uid, "user", full_text)
        advice = gpt_short(full_text, context_msgs=ctx(uid))
        add_mem(uid, "assistant", advice)

        reply_advice_then_appt(
            reply_token=reply_token,
            advice_text=advice,
            dept="家庭醫學科",     # 直接家醫
            show_doctors=False,    # 多部位就先不要推薦特定醫師也可以
            user_text=full_text,
        )
        return


    # 嘗試把文字對應回先前的類別
    chosen = None
    for c in cats:
        name = CANON_DISPLAY.get(c, c)
        if (name in ans) or (c in ans) or \
           (c == "headache" and re.search(r"頭痛|頭疼", ans)) or \
           (c == "gi" and re.search(r"腹|胃|拉肚子|腹瀉|嘔吐|反胃|脹氣", ans)) or \
           (c == "ent" and re.search(r"鼻|喉|鼻竇|鼻塞", ans)) or \
           (c == "resp" and re.search(r"咳嗽|喘|呼吸", ans)) or \
           (c == "msk" and re.search(r"肩|頸|背|腰|痠痛|緊繃", ans)) or \
           (c == "leg_swelling" and re.search(r"腿|腳|下肢.*腫", ans)):
            chosen = c
            break

    clear_state(uid)

    # 對不到 → 直接家醫 + GPT
    if not chosen:
        full_text = original_text or ans
        add_mem(uid, "user", full_text)
        advice = gpt_short(full_text, context_msgs=ctx(uid))
        add_mem(uid, "assistant", advice)

        reply_advice_then_appt(
            reply_token=reply_token,
            advice_text=advice,
            dept="家庭醫學科",
            show_doctors=False,
            user_text=full_text,
        )
        return

    # 頭痛一律走你原本的「頭痛專用二次詢問」
    if chosen == "headache":
        triage_start_headache_text(reply_token, uid, original_text=original_text)
        return

    # 類別 → 初步科別（跟你原本的 mapping 一樣）
    if chosen == "ent":
        dept = "耳鼻喉科"
    elif chosen == "resp":
        dept = "胸腔內科"
    elif chosen == "gi":
        dept = "腸胃肝膽科"
    elif chosen == "msk":
        dept = "復健科"
    elif chosen == "leg_swelling":
        dept = "心臟內科"
    elif chosen == "chest_pain":
        dept = "心臟內科"
    elif chosen == "dyspnea":
        dept = "胸腔內科"
    elif chosen == "hemoptysis":
        dept = "胸腔內科"
    elif chosen == "dizziness":
        dept = "神經內科"
    elif chosen == "syncope":
        dept = "神經內科"
    elif chosen == "urinary":
        dept = "泌尿科"
    elif chosen == "derm":
        dept = "皮膚科"
    elif chosen == "eye":
        dept = "眼科"
    elif chosen == "dental":
        dept = "口腔顎面外科"
    elif chosen == "gyn":
        dept = "婦產科"
    elif chosen == "radicular_back":
        dept = "復健科"
    elif chosen == "htn_urgency":
        dept = "家庭醫學科"
    elif chosen == "trauma":
        dept = "骨科"
    else:
        dept = final_dept_candidates(original_text or ans)[0]

    # ✅ 重點：選完主訴後，不要直接回覆，改成啟動「嚴重度二次詢問」
    triage_start_severity_flow(
        reply_token=reply_token,
        uid=uid,
        dept=dept,
        original_text=original_text or ans,
    )

# =========================================================
# 13-1 主訴選完之後，再問一次嚴重程度
# =========================================================
def ask_severity_for_primary(reply_token, uid, dept, original_text=""):
    """
    使用者已經選完主要不舒服的部位/症狀，
    這裡再問一次「大概多嚴重」，之後一起交給 GPT 評估。
    """
    set_state(
        uid,
        flow="primary_severity",
        expected="severity",
        dept=dept,
        original_text=original_text or ""
    )
    safe_reply(
        reply_token,
        TextSendMessage(
            text=(
                "了解，那你覺得這個不舒服的程度大概是？\n"
                "可以回：「輕微，還撐得住」、「中等，有影響日常」，\n"
                "或「很嚴重，痛到受不了 / 冒冷汗 / 走不太動」。\n"
                "也可以自己用一句話形容。"
            )
        ),
    )


def handle_primary_severity(reply_token, uid, user_ans):
    """
    使用者回覆「輕微 / 中等 / 很嚴重」之後，
    根據嚴重程度 + 原始描述，一起丟給 GPT，
    然後給出最後建議 + 科別 + 掛號連結。
    """
    st = get_state(uid)
    dept = st.get("dept", "家庭醫學科")
    original_text = st.get("original_text", "")
    severity_text = (user_ans or "").strip() or "未特別說明嚴重程度"

    # 簡單分級：輕症 / 中等 / 重症
    level = "不明"
    if re.search(r"(輕微|還撐得住|小問題|還可以)", severity_text):
        level = "輕症"
    elif re.search(r"(中等|有影響|很不舒服)", severity_text):
        level = "中等"
    elif re.search(r"(很嚴重|受不了|痛到|冒冷汗|走不太動|喘不過氣)", severity_text):
        level = "重症"

    clear_state(uid)

    # 組合要丟給 GPT 的文字
    base = original_text or "目前身體有不舒服"
    full_text = f"{base}。當事人主觀覺得嚴重程度：{severity_text}（系統歸類：{level}）。"

    add_mem(uid, "user", full_text)

    # 請 GPT 依照輕/中/重，給出分級 + 就醫建議
    prompt_msgs = ctx(uid)
    advice = gpt_short(
        full_text + "\n\n請根據上述症狀與嚴重程度，說明目前比較像輕症、中等或重症風險，並給出明確的就醫建議（例如：可在家觀察多久、什麼狀況一定要立刻就醫）。",
        context_msgs=prompt_msgs,
    )
    add_mem(uid, "assistant", advice)

    # 用統一函式帶出「建議 + 科別 + 掛號」
    reply_advice_then_appt(
        reply_token=reply_token,
        advice_text=advice,
        dept=dept,
        show_doctors=True,
        user_text=full_text,
    )


    

# =========================================================
# 十四、結束關鍵字
# =========================================================
RESOLVED_RE = re.compile(r"(已解決|解決了|好了|搞定|謝謝|感謝|不用了|可以了|ok|okay|thx|thanks|問題已結束)", re.I)

# =========================================================
# 十五、Webhook 入口（修正版）
# =========================================================
@csrf_exempt
def callback(request):
    if request.method != "POST":
        return HttpResponseBadRequest("Only POST is allowed.")

    signature = request.META.get("HTTP_X_LINE_SIGNATURE", "")
    body = request.body.decode("utf-8")

    try:
        events = parser.parse(body, signature)
    except InvalidSignatureError:
        return HttpResponseForbidden()
    except Exception:
        return HttpResponseBadRequest("Parse error")

    for event in events:
        # -------- A. Postback --------
        if isinstance(event, PostbackEvent):
            data = event.postback.data or ""
            params = dict(x.split("=", 1) for x in data.split("&") if "=" in x)
            action = params.get("action")
            if action == "ask_more":
                safe_reply(
                    event.reply_token,
                    TextSendMessage(
                        text=(
                            "了解。我可以再精準一點。補充：年齡、慢性病/用藥、症狀多久或你現在最困擾的部位。"
                        )
                    ),
                )
            continue  # 處理完 Postback 就下一個 event

        # -------- B-1. Message（圖片訊息：例如健康分數截圖） --------
        if isinstance(event, MessageEvent) and isinstance(event.message, ImageMessage):
            uid = getattr(event.source, "user_id", "unknown")
            msg_id = event.message.id

            # 如果你想同時參考使用者上一句文字，可以從 USER_MEMORY 抓最後一則
            last_text = ""
            mem_list = USER_MEMORY.get(uid, [])
            for m in reversed(mem_list):
                if m.get("role") == "user":
                    last_text = m.get("content", "")
                    break

            reply_text = gpt_vision_on_line_image(msg_id, prompt_text=last_text)
            safe_reply(event.reply_token, TextSendMessage(text=reply_text))
            continue  # 處理完這個 event

        # -------- B-2. Message（文字訊息） --------
        if isinstance(event, MessageEvent) and isinstance(event.message, TextMessage):
            user_text = (event.message.text or "").strip()
            uid = getattr(event.source, "user_id", "unknown")

            # 0) 流程中續問
            st = get_state(uid)
            if st.get("flow") == "headache":
                triage_continue_headache_text(event.reply_token, uid, user_text)
                continue
            if st.get("flow") == "choose_primary":
                handle_chosen_primary(event.reply_token, uid, user_text)
                continue
            if st.get("flow") == "severity":
                triage_continue_severity_flow(event.reply_token, uid, user_text)
                continue
            if st.get("flow") == "primary_severity":
                handle_primary_severity(event.reply_token, uid, user_text)
                continue

            # ✅ 0.3) 先檢查是不是在問『健康檢查 / 健檢 / 健檢報告』
            if HEALTH_CHECK_RE.search(user_text):
                reply_health_check_with_gpt(event.reply_token, uid, user_text)
                continue


            # 0.5) 意圖
            intent = classify_intent(user_text)
            # 在 intent 判完之後，預先計算多部位數（只在 triage 情境）
            region_cnt_prefetch = count_body_regions(user_text) if intent == "triage" else 0

            # 1) 結束/致謝
            if RESOLVED_RE.search(user_text):
                safe_reply(
                    event.reply_token,
                    TextSendMessage(
                        text=random.choice(
                            [
                                "收到，我先退到旁邊；需要再叫我就好。",
                                "了解，祝順利！之後想再聊，直接傳訊息給我。",
                            ]
                        )
                    ),
                )
                continue

            # 1.5) 純招呼 → 交給 GPT 用「醫院小幫手」的口吻回
            if intent == "smalltalk":
                add_mem(uid, "user", user_text)
                reply_text = gpt_short(user_text, context_msgs=ctx(uid))
                add_mem(uid, "assistant", reply_text)
                safe_reply(event.reply_token, TextSendMessage(text=reply_text))
                continue


            # 1.6) 直接掛號
            if APPT_REQUEST_RE.search(user_text):
                reply_direct_appt(event.reply_token)
                continue

            # 2) 連結型意圖（官網 / 醫師 / 衛教）
            link_intent = detect_link_intent(user_text)
            if link_intent:
                if link_intent == "hospital_info":
                    reply_hospital_links(event.reply_token)
                elif link_intent == "doctor_info":
                    reply_doctor_links(event.reply_token)
                elif link_intent == "knowledge":
                    reply_knowledge_links(event.reply_token)
                continue

            # 3) 紅旗（急症）
            rf_msg, rf_force_depts = red_flag_eval(user_text)
            if rf_msg:
                text = (
                    f"⚠️ {rf_msg}\n"
                    f"📍 地址：{HOSPITAL_ADDRESS}\n"
                    f"📞 急診/總機：{HOSPITAL_CONTACT_PHONE_DISPLAY}\n"
                    "🚑 若症狀嚴重，請儘速就近急診或撥打 119。\n"
                    "請勿自行開車，可請家人或同事協助。"
            )

                safe_reply(event.reply_token, TextSendMessage(text=text))
                continue
            # 3.5) 明確問「要掛什麼科？」
            if intent == "triage" and ASK_WHICH_DEPT.search(user_text):
                dept = final_dept_candidates(user_text)[0]
                add_mem(uid, "user", user_text)
                advice = gpt_short(user_text, context_msgs=ctx(uid))
                add_mem(uid, "assistant", advice)
                reply_advice_then_appt(event.reply_token, advice_text=advice, dept=dept, show_doctors=True, user_text=user_text)
                continue


            # 4) 依意圖走路徑
            if intent == "education":
                # 衛教模式：不推科別、不附掛號
                reply_knowledge_links(event.reply_token)
                safe_reply(
                    event.reply_token,
                    TextSendMessage(
                        text="想聚焦哪個主題？可回：飲食、運動、睡眠、慢性病預防、疫苗、壓力管理、拉伸/復健等。"
                    ),
                )
                continue
            # 在 intent 判完之後先做多部位偵測（避免被 dept_req 搶先）
            region_cnt_prefetch = count_body_regions(user_text) if intent == "triage" else 0

            # 4.1) 院內科別優先（只有使用者明確說要看/掛某科才觸發；多部位則先家醫）
            if intent == "triage" and region_cnt_prefetch >= 2:
                # 多部位不適 → 先讓 GPT 說明，再由家醫整體評估
                add_mem(uid, "user", user_text)
                advice = gpt_short(user_text, context_msgs=ctx(uid))
                add_mem(uid, "assistant", advice)

                reply_advice_then_appt(
                    reply_token=event.reply_token,
                    advice_text=advice,
                    dept="家庭醫學科",
                    show_doctors=False,  # 多部位先不要亂推薦特定醫師
                    user_text=user_text,
                )
                continue


            dept_req = extract_requested_dept(user_text) if want_specific_dept(user_text) else ""
            if dept_req:
                if dept_exists_in_hospital(dept_req):
                    # 先給短建議，再附掛號與醫師
                    add_mem(uid, "user", user_text)
                    advice = gpt_short(user_text, context_msgs=ctx(uid))
                    add_mem(uid, "assistant", advice)
                    reply_advice_then_appt(event.reply_token, advice_text=advice, dept=dept_req, show_doctors=True, user_text=user_text)
                else:
                    safe_reply(
                        event.reply_token,
                        TextSendMessage(
                            text=(f"聽起來您想掛【{dept_req}】；目前聯新醫院未設此科別。\n"
                                "建議就近聯繫附近診所，盡量選今天或明天就醫。")
                        ),
                    )
                continue


            # 4.2) 分診模式
            if intent == "triage":
                # A) 多部位不適 → GPT 說明 + 家醫
                region_cnt = count_body_regions(user_text)
                if region_cnt >= 2:
                    add_mem(uid, "user", user_text)
                    advice = gpt_short(user_text, context_msgs=ctx(uid))
                    add_mem(uid, "assistant", advice)

                    reply_advice_then_appt(
                        reply_token=event.reply_token,
                        advice_text=advice,
                        dept="家庭醫學科",
                        show_doctors=False,
                        user_text=user_text,
                    )
                    continue

                # B) 類別初分
                cats, display_map = detect_symptom_categories(user_text)

                # （這裡把原本的「if region_cnt >= 3: ...」整段刪掉，
                #  因為 region_cnt >= 3 已經被上面的 >= 2 擋走了）

                # 類別 >=2 且「身體部位沒到處開花」→ 先請選主訴
                if len(cats) >= 2 and region_cnt < 3:
                    ask_primary_symptom(event.reply_token, uid, cats, display_map, original_text=user_text)
                    continue

                # 類別抓不到、或部位真的太多 → 走家醫
                if len(cats) == 0 or region_cnt >= 3:
                    add_mem(uid, "user", user_text)
                    advice = gpt_short(user_text, context_msgs=ctx(uid))
                    add_mem(uid, "assistant", advice)
                    reply_advice_then_appt(
                        reply_token=event.reply_token,
                        advice_text=advice,
                        dept="家庭醫學科",
                        show_doctors=False,
                        user_text=user_text,
                    )
                    continue


               # 類別 == 1 → 直接對應科別或進二問
                if len(cats) == 1:  # 這裡如果要寫中文，記得用 # 當註解
                    if cats[0] == "headache":
                        triage_start_headache_text(event.reply_token, uid, original_text=user_text)
                        continue

                    # 類別→科別對應
                    c = cats[0]
                    if c == "ent":
                        dept = "耳鼻喉科"
                    elif c == "resp":
                        dept = "胸腔內科"
                    elif c == "gi":
                        dept = "腸胃肝膽科"
                    elif c == "msk":
                        dept = "復健科"
                    elif c == "leg_swelling":
                        dept = "心臟內科"
                    elif c == "chest_pain":
                        dept = "心臟內科"
                    elif c == "dyspnea":
                        dept = "胸腔內科"
                    elif c == "hemoptysis":
                        dept = "胸腔內科"
                    elif c == "dizziness":
                        dept = "神經內科"
                    elif c == "syncope":
                        dept = "神經內科"
                    elif c == "urinary":
                        dept = "泌尿科"
                    elif c == "derm":
                        dept = "皮膚科"
                    elif c == "eye":
                        dept = "眼科"
                    elif c == "dental":
                        dept = "口腔顎面外科"
                    elif c == "gyn":
                        dept = "婦產科"
                    elif c == "radicular_back":
                        dept = "復健科"
                    elif c == "htn_urgency":
                        dept = "家庭醫學科"
                    elif c == "trauma":
                        dept = "骨科"
                    else:
                        dept = final_dept_candidates(user_text)[0]

                    # 先用 GPT 給短建議，再附掛號與（若有）醫師
                    add_mem(uid, "user", user_text)
                    advice = gpt_short(user_text, context_msgs=ctx(uid))
                    add_mem(uid, "assistant", advice)
                    reply_advice_then_appt(
                        reply_token=event.reply_token,
                        advice_text=advice,
                        dept=dept,
                        show_doctors=True,
                        user_text=user_text,
                    )
                    continue




                # B-4) 類別抓不到 → 交 GPT 短回覆
                add_mem(uid, "user", user_text)
                reply_text = gpt_short(user_text, context_msgs=ctx(uid))
                add_mem(uid, "assistant", reply_text)
                safe_reply(event.reply_token, TextSendMessage(text=reply_text))
                continue

            # 4.3) 其他（other）：給簡短澄清
            #    先處理「醫美 / 整形」需求，再交給 GPT 回覆其他情境
            if AESTHETIC_RE.search(user_text):
                handle_aesthetic_inquiry(event.reply_token, uid, user_text)
                continue

            add_mem(uid, "user", user_text)
            reply_text = gpt_short(user_text, context_msgs=ctx(uid))
            add_mem(uid, "assistant", reply_text)
            safe_reply(event.reply_token, TextSendMessage(text=reply_text))
            continue


    return HttpResponse("OK", status=200)
