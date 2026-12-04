import os
import asyncio
import re
import json
import logging
import tempfile
import httpx
import groq
from datetime import datetime, timedelta
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, ConversationHandler, ContextTypes, filters
)
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)  # не печатать токен в логах

TELEGRAM_TOKEN    = os.environ["TELEGRAM_BOT_TOKEN"]
GROQ_API_KEY      = os.environ["GROQ_API_KEY"]
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
GOOGLE_TOKEN_JSON = os.environ.get("GOOGLE_TOKEN_JSON", "")
WEBHOOK_URL       = os.environ.get("WEBHOOK_URL", "")

groq_client = groq.Groq(api_key=GROQ_API_KEY)
conversation_history = {}
MAX_HISTORY = 10

# ═══════════════════════════════════════════════════════════════════════════════
#  CAR-CHECK: состояния
# ═══════════════════════════════════════════════════════════════════════════════
FILLING, WAITING_TEXT_INPUT = range(2)

# ── Города ────────────────────────────────────────────────────────────────────
CITY_MAP = {
    "서울": "Сеул", "부산": "Пусан", "인천": "Инчхон", "대구": "Тэгу",
    "대전": "Тэджон", "광주": "Кванджу", "수원": "Сувон", "울산": "Ульсан",
    "성남": "Соннам", "용인": "Йонъин", "전주": "Чонджу", "창원": "Чханвон",
    "고양": "Коян", "안산": "Ансан", "안양": "Анян", "남양주": "Намянджу",
    "화성": "Хвасон", "평택": "Пхёнтхэк", "의정부": "Ыйджонбу",
    "시흥": "Сихын", "파주": "Паджу", "김포": "Кимпхо", "광명": "Кванмён",
    "경기": "Кёнги", "경남": "Кённам", "경북": "Кёнбук",
    "충남": "Чхунчхам", "충북": "Чхунбук", "전남": "Чоннам",
    "전북": "Чонбук", "강원": "Канвон", "제주": "Чеджу",
    "구리": "Гури", "하남": "Хасон", "오산": "Осан", "청주": "Чонджу",
    "군포": "Кунпхо", "의왕": "Ыйван", "양주": "Янджу",
    "천안": "Чхонан", "아산": "Асан", "원주": "Вонджу",
    "춘천": "Чхунчхон", "구미": "Куми", "포항": "Пхохан",
    "진주": "Чинджу", "목포": "Мокпхо", "여수": "Ёсу", "순천": "Сунчхон",
}

def translate_city(raw: str) -> str:
    for kr, ru in CITY_MAP.items():
        if kr in raw:
            return ru
    return raw.strip() or "—"

BRAND_MAP = {
    "기아": "KIA", "현대": "Hyundai", "제네시스": "Genesis",
    "쉐보레": "Chevrolet", "르노": "Renault", "삼성": "Samsung",
    "쌍용": "SsangYong", "벤츠": "Mercedes", "아우디": "Audi",
    "폭스바겐": "Volkswagen", "볼보": "Volvo", "렉서스": "Lexus",
    "토요타": "Toyota", "혼다": "Honda", "닛산": "Nissan",
    "포드": "Ford", "지프": "Jeep", "랜드로버": "Land Rover",
    "포르쉐": "Porsche", "미니": "MINI",
}
MODEL_MAP = {
    "스포티지": "Sportage", "쏘렌토": "Sorento", "카니발": "Carnival",
    "팰리세이드": "Palisade", "아반떼": "Avante", "소나타": "Sonata",
    "그랜저": "Grandeur", "투싼": "Tucson", "싼타페": "Santa Fe",
    "스타렉스": "Starex", "코나": "Kona", "아이오닉": "Ioniq",
    "트레일블레이저": "Trailblazer", "티볼리": "Tivoli", "렉스턴": "Rexton",
    "C클래스": "C-класс", "E클래스": "E-класс", "S클래스": "S-класс",
    "5시리즈": "5 Series", "3시리즈": "3 Series", "7시리즈": "7 Series",
}
NOISE = ["세대", "중고차", "프레스티지", "익스클루시브", "모던", "프리미엄",
         "럭셔리", "하이브리드", "터보", "가솔린", "디젤", "내차팔기", "내차사기"]

def translate_name(raw: str) -> str:
    if not raw:
        return "—"
    result = raw
    for kr, en in {**BRAND_MAP, **MODEL_MAP}.items():
        result = result.replace(kr, en)
    for w in NOISE:
        result = re.sub(rf'\d*\s*{w}', ' ', result)
    result = re.sub(r'\b\d+\.\d+\b', '', result)
    result = re.sub(r'\s+', ' ', result).strip()
    return result or "—"

# ── Чтение объявления с сайта (Encar / KBChaChaCha) ───────────────────────────
KR_PROXY_URL = os.environ.get("KR_PROXY_URL", "") or None   # необязательно: прокси с корейским IP

WEB_HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
                  "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1",
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5",
}

def _client(timeout=15):
    return httpx.AsyncClient(timeout=timeout, follow_redirects=True, proxy=KR_PROXY_URL)

def find_listing(text: str):
    """Ищет ссылку Encar / KBChaChaCha в тексте. Возвращает (сайт, id, url) или None."""
    m = re.search(r"https?://\S*encar\.com\S*?/(?:cars/detail|detail)/(\d+)\S*", text) \
        or re.search(r"https?://\S*encar\.com\S*carid=(\d+)\S*", text, re.I)
    if m:
        return "encar", m.group(1), m.group(0)
    m = re.search(r"https?://\S*kbchachacha\.com\S*?carSeq=(\d+)\S*", text, re.I)
    if m:
        return "kb", m.group(1), m.group(0)
    return None

# ── Разбор описания дилера (NO PAINT, TAX100%, KEY2EA ...) ────────────────────
TEXT_KEYS = {"text", "comment", "description", "memo", "content", "contents", "remark", "advertisementtext"}

def collect_dealer_text(node, found=None, under_text=False) -> str:
    """Собирает строки из полей JSON, где дилер пишет описание."""
    found = [] if found is None else found
    if isinstance(node, dict):
        for k, v in node.items():
            collect_dealer_text(v, found, under_text or str(k).lower() in TEXT_KEYS)
    elif isinstance(node, list):
        for v in node:
            collect_dealer_text(v, found, under_text)
    elif isinstance(node, str) and under_text and node.strip():
        found.append(node.strip())
    return "\n".join(found)

CLEAN_RE = re.compile(r"NO\s*PAINT|NO\s*ACCIDENT|노\s*페인트|무\s*도색|무\s*사고|무\s*판금", re.I)
DAMAGE_WORDS = [
    (re.compile(r"PAINT|도색|재도장|\b페인트", re.I), "окрас"),
    (re.compile(r"판금|PANEL|SHEET\s*METAL", re.I), "жестянка"),
    (re.compile(r"교환|EXCHANGE|REPLACE", re.I), "замена"),
    (re.compile(r"용접|WELD", re.I), "сварка"),
    (re.compile(r"단순\s*수리|SIMPLE\s*REPAIR", re.I), "простой ремонт"),
]

def parse_dealer_notes(text: str) -> dict:
    """Жёсткие правила: ключи, кесансо, состояние из текста дилера. Без нейросети."""
    out = {}
    if not text:
        return out
    m = re.search(r"KEYS?\s*[:=]?\s*(\d)", text, re.I) or re.search(r"(\d)\s*(?:EA\s*)?(?:SMART\s*)?KEYS?", text, re.I) or re.search(r"차\s*키\s*(\d)", text) \
        or re.search(r"키\s*(\d)\s*개", text) or re.search(r"스마트키\s*(\d)", text)
    if m and m.group(1) in ("1", "2"):
        out["keys"] = m.group(1)
    m = re.search(r"TAX\s*[:=]?\s*(\d{1,3})\s*%", text, re.I) or re.search(r"세금\s*(\d{1,3})\s*%", text) \
        or re.search(r"계산서\s*(\d{1,3})\s*%", text)
    if m:
        out["kesanso"] = f"{int(m.group(1))}%"
    elif re.search(r"세금\s*계산서(?!\s*(?:불가|없|별도|X))", text, re.I):
        out["kesanso"] = "100%"   # «세금계산서» без процента = кесансо 100%
    clean = bool(CLEAN_RE.search(text))
    rest = CLEAN_RE.sub(" ", text)
    found = [ru for rx, ru in DAMAGE_WORDS if rx.search(rest)]
    if found:
        out["condition"] = "есть " + ", ".join(found) + ", надо смотреть"
    elif clean:
        out["condition"] = "чистая"
    out["_damage"] = found
    out["_clean"] = clean
    return out

# ── Осмотр (성능점검) и страховая история (보험이력) ────────────────────────────
STATUS_RU = {"X": "замена", "W": "окрас", "A": "царапина", "U": "вмятина", "C": "коррозия", "T": "повреждение"}
PANEL_TOKENS = [
    ("라디에이터 서포트", "рамка радиатора"), ("라디에이터", "радиатор"),
    ("프론트 휀더", "переднее крыло"), ("프론트 펜더", "переднее крыло"), ("프론트휀더", "переднее крыло"),
    ("리어 휀더", "заднее крыло"), ("리어휀더", "заднее крыло"), ("휀더", "крыло"),
    ("본넷", "капот"), ("후드", "капот"),
    ("트렁크 리드", "крышка багажника"), ("트렁크 플로어", "пол багажника"), ("트렁크", "багажник"),
    ("프론트 도어", "передняя дверь"), ("리어 도어", "задняя дверь"), ("도어", "дверь"),
    ("루프 패널", "крыша"), ("루프", "крыша"),
    ("쿼터 패널", "задняя боковина"), ("쿼터", "задняя боковина"),
    ("사이드 실 패널", "порог"), ("사이드실 패널", "порог"), ("사이드실", "порог"),
    ("프론트 패널", "передняя панель"), ("리어 패널", "задняя панель"),
    ("필러 패널", "стойка"), ("필러", "стойка"), ("휠하우스", "арка"),
    ("크로스 멤버", "кросс-мембер"), ("크로스멤버", "кросс-мембер"),
    ("사이드 멤버", "лонжерон"), ("사이드멤버", "лонжерон"),
    ("플로어 패널", "пол"), ("패키지 트레이", "полка"), ("패키지트레이", "полка"),
    ("인사이드 패널", "внутр. панель"), ("대시 패널", "щиток"),
    ("(좌)", " лев."), ("(우)", " прав."), ("좌측", " лев."), ("우측", " прав."),
]

def translate_panel(title: str) -> str:
    t = title or ""
    for kr, ru in sorted(PANEL_TOKENS, key=lambda x: -len(x[0])):
        t = t.replace(kr, ru)
    return re.sub(r"\s+", " ", t).strip()

def parse_inspection(data):
    """Ищет в JSON осмотра детали с отметками X (замена), W (жестянка/окрас) и др.
    Возвращает ({код: [детали]}, сколько_узлов_с_statusTypes_увидели)."""
    found, seen = {}, [0]
    def walk(n, title=None):
        if isinstance(n, dict):
            ty = n.get("type")
            t = (ty.get("title") or ty.get("name")) if isinstance(ty, dict) else None
            t = t or n.get("title") or n.get("name") or title
            sts = n.get("statusTypes")
            if isinstance(sts, list):
                seen[0] += 1
                for st in sts:
                    code = st.get("code") if isinstance(st, dict) else st
                    if code in STATUS_RU and t:
                        lst = found.setdefault(code, [])
                        name = translate_panel(str(t))
                        if name not in lst:
                            lst.append(name)
            for v in n.values():
                walk(v, t)
        elif isinstance(n, list):
            for v in n:
                walk(v, title)
    walk(data)
    return found, seen[0]

def _int(x) -> int:
    try:
        return int(x or 0)
    except Exception:
        return 0

def parse_record(d: dict) -> list:
    """Страховая история: свои/чужие ДТП, полная потеря, затопление, угон."""
    bits = []
    my, other = _int(d.get("myAccidentCnt")), _int(d.get("otherAccidentCnt"))
    if my or other:
        bits.append(f"страховые случаи: свой {my}, чужой {other}")
    if _int(d.get("totalLossCnt")):
        bits.append("полная потеря")
    if _int(d.get("floodTotalLossCnt")) or _int(d.get("floodPartLossCnt")):
        bits.append("затопление")
    if _int(d.get("robberCnt")):
        bits.append("угон")
    return bits

def extract_dealer_name(d: dict) -> str:
    """Компания и имя дилера из объявления (поля Encar подбираются с запасом)."""
    def dig(node, *path):
        for p in path:
            node = node.get(p) if isinstance(node, dict) else None
        return node if isinstance(node, str) else ""
    firm = dig(d, "partnership", "dealer", "firm", "name") or dig(d, "partnership", "firm", "name") \
        or dig(d, "contact", "firmName") or dig(d, "seller", "firmName")
    person = dig(d, "partnership", "dealer", "name") or dig(d, "contact", "userName") \
        or dig(d, "contact", "name") or dig(d, "seller", "name")
    if not (firm or person):                       # запасной поиск по любым ключам
        keys = {"dealername": 1, "firmname": 0, "companyname": 0, "sellername": 1}
        res = {0: "", 1: ""}
        def walk(n):
            if isinstance(n, dict):
                for k, v in n.items():
                    if isinstance(v, str) and str(k).lower() in keys and v.strip():
                        res[keys[str(k).lower()]] = res[keys[str(k).lower()]] or v.strip()
                    else:
                        walk(v)
            elif isinstance(n, list):
                for v in n:
                    walk(v)
        walk(d)
        firm, person = res[0], res[1]
    return " ".join(x.strip() for x in (firm, person) if x and x.strip())

async def fetch_encar(car_id: str, log: list = None) -> dict:
    headers = {**WEB_HEADERS, "Origin": "https://fem.encar.com",
               "Referer": f"https://fem.encar.com/cars/detail/{car_id}"}
    url = f"https://api.encar.com/v1/readside/vehicle/{car_id}"
    async with _client() as client:
        resp = await client.get(url, headers=headers)
    msg = f"encar {resp.status_code} {len(resp.content)}b"
    logger.info(msg)
    if log is not None:
        log.append(f"{url} → {resp.status_code}, {len(resp.content)} байт\n{resp.text[:200]!r}")
    if resp.status_code != 200:
        return {}
    d = resp.json()
    cat = d.get("category", {}) or {}
    brand_kr = cat.get("manufacturerName", "") or ""
    brand = translate_name(brand_kr) if brand_kr in BRAND_MAP else (cat.get("manufacturerEnglishName") or brand_kr)
    model = cat.get("modelGroupEnglishName") or translate_name(cat.get("modelGroupName", "") or cat.get("modelName", ""))
    name = f"{brand} {model}".strip()
    price_man = (d.get("advertisement", {}) or {}).get("price")
    address = (d.get("contact", {}) or {}).get("address", "") or ""
    out = {}
    if name:
        out["name"] = name
    if d.get("vehicleNo"):
        out["plate"] = d["vehicleNo"]
    if price_man:
        out["price"] = str(int(price_man) * 10000)
    if address:
        out["city"] = translate_city(address)
    dealer_text = collect_dealer_text(d)
    dealer_name = extract_dealer_name(d)
    if dealer_name:
        out["dealer"] = dealer_name

    # осмотр и страховая история — параллельно
    plate = d.get("vehicleNo") or ""
    async def get_json(client, u, params=None):
        try:
            r = await client.get(u, headers=headers, params=params)
            if log is not None:
                log.append(f"{u} → {r.status_code}, {len(r.content)} байт\n{r.text[:200]!r}")
            return (r.json(), r.text) if r.status_code == 200 else (None, "")
        except Exception as e:
            logger.warning(f"encar extra failed: {e}")
            if log is not None:
                log.append(f"{u} → ошибка: {e}")
            return None, ""
    async with _client() as client:
        (insp_json, insp_text), (rec_json, rec_text) = await asyncio.gather(
            get_json(client, f"https://api.encar.com/v1/readside/inspection/vehicle/{car_id}"),
            get_json(client, f"https://api.encar.com/v1/readside/record/vehicle/{car_id}/open",
                     {"vehicleNo": plate} if plate else None),
        )
    marks, seen = parse_inspection(insp_json) if insp_json else ({}, 0)
    rec_bits = parse_record(rec_json) if isinstance(rec_json, dict) else []
    simple = any("단순수리" in t or re.search(r'"simpleRepair"\s*:\s*true', t)
                 for t in (resp.text, insp_text, rec_text))

    dealer = parse_dealer_notes(dealer_text)
    damage = dealer.pop("_damage", [])
    clean = dealer.pop("_clean", False)
    dealer.pop("condition", None)
    out.update(dealer)

    items = []
    for code in ("X", "W", "A", "U", "C", "T"):          # замена, окрас, прочее
        if marks.get(code):
            items.append(f"{STATUS_RU[code]}: " + ", ".join(marks[code]))
    for w in damage:                                      # слова из текста дилера, не дублируя осмотр
        if w == "окрас" and marks.get("W"):
            continue
        if w == "замена" and marks.get("X"):
            continue
        if w == "жестянка" and marks.get("W"):
            continue
        items.append(w)
    if simple and "простой ремонт" not in items:
        items.append("простой ремонт")
    items += rec_bits
    if insp_json and seen == 0:
        items.append("осмотр проверить вручную")        # структура не распознана — не утверждаем «чистая»
    if items:
        out["condition"] = "; ".join(items) + "; надо смотреть"
    elif clean:
        out["condition"] = "чистая"
    out["_text"] = dealer_text[:300]
    out["_marks"] = marks
    out["_rec"] = rec_bits
    return out

async def fetch_kb(car_seq: str, log: list = None) -> dict:
    url = f"https://www.kbchachacha.com/public/car/detail.kbc?carSeq={car_seq}"
    async with _client() as client:
        resp = await client.get(url, headers={**WEB_HEADERS, "Accept": "text/html"})
    logger.info(f"kb {resp.status_code} {len(resp.content)}b")
    if log is not None:
        log.append(f"{url} → {resp.status_code}, {len(resp.content)} байт\n{resp.text[:200]!r}")
    if resp.status_code != 200:
        return {}
    html = resp.text
    out = {}
    t = re.search(r'<meta property="og:title" content="([^"]+)"', html) or re.search(r"<title>([^<]+)</title>", html)
    if t:
        title = re.split(r"[|\-–]", t.group(1))[0]
        out["name"] = translate_name(title)
    p = re.search(r"([\d,]{3,})\s*만원", html)
    if p:
        out["price"] = str(int(p.group(1).replace(",", "")) * 10000)
    pl = re.search(r"(\d{2,3}\s?[가-힣]\s?\d{4})", html)
    if pl:
        out["plate"] = pl.group(1).replace(" ", "")
    return out

async def fetch_listing(url_text: str, log: list = None) -> dict:
    found = find_listing(url_text)
    if not found:
        return {}
    site, listing_id, _ = found
    try:
        return await (fetch_encar if site == "encar" else fetch_kb)(listing_id, log)
    except Exception as e:
        logger.warning(f"fetch {site} failed: {e}")
        if log is not None:
            log.append(f"ошибка: {e}")
        return {}

# ── Извлечение полей через LLM ────────────────────────────────────────────────
async def extract_fields_llm(text: str) -> dict:
    prompt = f"""Из текста извлеки данные об автомобиле и верни ТОЛЬКО JSON.

Текст: "{text}"

Поля:
- name: марка и модель (например "KIA K5", "BMW X5"). Если не упомянуто — null
- plate: номерной знак. Корейские номера: 3 цифры + слог + 4 цифры.
  Числительные: 영/공=0,일=1,이=2,삼=3,사=4,오=5,육=6,칠=7,팔=8,구=9
  Слоги (русские): бо→보,со→소,га→가,на→나,да→다,ра→라,ма→마,па→바,са→사,а→아,жа→자,ча→차,ха→하
  Если не упомянуто — null
- price: цена в вонах, только цифры (например "26500000"). Если не упомянута — null
- keys: количество ключей "1" или "2". Если не упомянуто — null
- condition: "чистая" или описание повреждений + "надо смотреть". Если не упомянуто — null
- kesanso: "100%" или "нет" или сумма. Если не упомянуто — null
- medobi: медоби только цифры (например "440000"). Если не упомянуто — null
- malso: "сразу", "завтра", "послезавтра", "1-2 недели" или дата. Если не упомянуто — null
- city: город на русском. Если не упомянуто — null

Верни строго JSON:
{{"name":"KIA K5","plate":"256수7232","price":"26500000","keys":"2","condition":"чистая","kesanso":"100%","medobi":"450000","malso":"сразу","city":"Сувон"}}"""

    response = await groq_client.chat.completions.create(
        model="openai/gpt-oss-20b",
        messages=[{"role": "user", "content": prompt}],
        temperature=0,
    )
    raw = response.choices[0].message.content.strip()
    raw = re.sub(r"```json|```", "", raw).strip()
    return json.loads(raw)

# ── Транскрипция ──────────────────────────────────────────────────────────────
async def transcribe(file_path: str, lang: str = "ru") -> str:
    with open(file_path, "rb") as f:
        result = groq_client.audio.transcriptions.create(
            file=(os.path.basename(file_path), f),
            model="whisper-large-v3",
            language=lang,
        )
    return result.text.strip()

# ── Форматирование ────────────────────────────────────────────────────────────
def fmt_money(val) -> str:
    if val is None:
        return "—"
    val = str(val)
    if val in ("—", "нет", ""):
        return val or "—"
    if "%" in val:          # «100%» оставляем как есть, а не превращаем в «100»
        return val
    nums = re.findall(r"\d+", val.replace(",", "").replace(" ", ""))
    if nums:
        try:
            return f"{int(''.join(nums)):,}"
        except Exception:
            pass
    return val

def get_last4(plate: str) -> str:
    if not plate or plate == "—":
        return ""
    digits = re.findall(r"\d+", plate)
    return digits[-1][-4:] if digits else ""

def format_car_card(d: dict) -> str:
    name  = d.get("name", "—")
    plate = d.get("plate", "—")
    last4 = get_last4(plate)
    return "\n".join([
        d.get("url", ""),
        "",
        f"{name} {last4}".strip() if last4 else name,
        plate,
        "",
        fmt_money(d.get("price", "—")),
        "",
        f"🔑 {d.get('keys', '—')}",
        "",
        f"Состояние: {d.get('condition', '—')}",
        "",
        f"Кесансо: {fmt_money(d.get('kesanso', '—'))}",
        "",
        f"Медоби: {fmt_money(d.get('medobi', '—'))}",
        "",
        f"Мальсо: {d.get('malso', '—')}",
        "",
        f"📍 {d.get('city', '—')}" + (f"\n🏢 {d['dealer']}" if d.get("dealer") and d.get("dealer") != "—" else ""),
        "",
        "⚠️ Перед осмотром обязательно связаться с дилером",
    ])

# ── Форма ─────────────────────────────────────────────────────────────────────
def md_escape(text) -> str:
    """Экранирует символы Markdown (Telegram, parse_mode=Markdown), чтобы имя дилера и т.п. не ломали сообщение."""
    return re.sub(r"([_*`\[])", r"\\\1", str(text))

def fv(d, key, fmt=False):
    v = d.get(key)
    if not v or v == "—":
        return "—"
    return md_escape(fmt_money(v) if fmt else v)

def dot(d, key, target):
    return " ✅" if d.get(key) == target else ""

def build_car_form(d: dict):
    text = (
        f"🚗 *Марка и модель:* {fv(d,'name')}\n"
        f"🔢 *Номер:* `{fv(d,'plate')}`\n"
        f"💵 *Цена:* `{fmt_money(fv(d,'price'))}`\n"
        f"🔑 *Ключи:* {fv(d,'keys')}\n"
        f"🚘 *Состояние:* {fv(d,'condition')}\n"
        f"📋 *Кесансо:* {fmt_money(fv(d,'kesanso'))}\n"
        f"💰 *Медоби:* {fmt_money(fv(d,'medobi'))}\n"
        f"📅 *Мальсо:* {fv(d,'malso')}\n"
        f"📍 *Город:* {fv(d,'city')}\n"
        f"🏢 *Дилер:* {fv(d,'dealer')}"
    )
    rows = [
        [InlineKeyboardButton(f"🚗 Марка и модель{' ✅' if d.get('name') and d.get('name') != '—' else ' ✏️'}", callback_data="cc_edit_name")],
        [InlineKeyboardButton(f"🔢 Номер авто{' ✅' if d.get('plate') else ' ✏️'}", callback_data="cc_edit_plate")],
        [InlineKeyboardButton(f"💵 Цена{' ✅' if d.get('price') else ' ✏️'}", callback_data="cc_edit_price")],
        [
            InlineKeyboardButton(f"🔑 1{dot(d,'keys','1')}", callback_data="cc_keys_1"),
            InlineKeyboardButton(f"🔑 2{dot(d,'keys','2')}", callback_data="cc_keys_2"),
        ],
        [
            InlineKeyboardButton(f"✅ Чистая{dot(d,'condition','чистая')}", callback_data="cc_cond_clean"),
            InlineKeyboardButton(f"🔍 Надо смотреть{dot(d,'condition','надо смотреть')}", callback_data="cc_cond_check"),
        ],
        [
            InlineKeyboardButton(f"100%{dot(d,'kesanso','100%')}", callback_data="cc_kes_100"),
            InlineKeyboardButton(f"Нет{dot(d,'kesanso','нет')}", callback_data="cc_kes_no"),
            InlineKeyboardButton("Ввести сумму", callback_data="cc_kes_input"),
        ],
        [
            InlineKeyboardButton(f"440,000{dot(d,'medobi','440000')}", callback_data="cc_med_440"),
            InlineKeyboardButton(f"450,000{dot(d,'medobi','450000')}", callback_data="cc_med_450"),
            InlineKeyboardButton(f"500,000{dot(d,'medobi','500000')}", callback_data="cc_med_500"),
            InlineKeyboardButton("Другое", callback_data="cc_med_input"),
        ],
        [
            InlineKeyboardButton(f"Сразу{dot(d,'malso','сразу')}", callback_data="cc_mal_now"),
            InlineKeyboardButton(f"Завтра{dot(d,'malso','завтра')}", callback_data="cc_mal_tomorrow"),
            InlineKeyboardButton(f"1-2 нед{dot(d,'malso','1-2 недели')}", callback_data="cc_mal_2weeks"),
            InlineKeyboardButton("Другое", callback_data="cc_mal_input"),
        ],
        [InlineKeyboardButton(f"📍 Город{' ✅' if d.get('city') and d.get('city') != '—' else ' ✏️'}", callback_data="cc_edit_city")],
        [InlineKeyboardButton(f"🏢 Дилер{' ✅' if d.get('dealer') and d.get('dealer') != '—' else ' ✏️'}", callback_data="cc_edit_dealer")],
    ]
    required = ["name", "plate", "price", "keys", "condition", "kesanso", "medobi", "malso", "city"]
    if all(d.get(k) and d.get(k) != "—" for k in required):
        rows.append([InlineKeyboardButton("✅ Отправить", callback_data="cc_send")])
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data="cc_cancel")])
    return text, InlineKeyboardMarkup(rows)

async def refresh_car_form(ctx: ContextTypes.DEFAULT_TYPE):
    text, kb = build_car_form(ctx.user_data.get("cc", {}))
    try:
        await ctx.bot.edit_message_text(
            chat_id=ctx.user_data["cc_chat"],
            message_id=ctx.user_data["cc_msg"],
            text=text, parse_mode="Markdown", reply_markup=kb,
        )
    except Exception:
        pass

# ═══════════════════════════════════════════════════════════════════════════════
#  ASSISTANT
# ═══════════════════════════════════════════════════════════════════════════════
async def get_exchange_rates() -> dict:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get("https://open.er-api.com/v6/latest/USD")
            data = resp.json()
            usd_to_krw = data["rates"]["KRW"]
            usd_to_rub = data["rates"]["RUB"]
            usd_to_eur = 1 / data["rates"]["EUR"]
            return {"usd_krw": usd_to_krw, "usd_rub": usd_to_rub, "eur_rub": usd_to_eur * usd_to_rub}
    except Exception:
        return {"usd_krw": 1350, "usd_rub": 1380, "eur_rub": 1500}

SYSTEM_PROMPT = """Ты умный универсальный ассистент. Специализируешься на экспорте автомобилей из Кореи в СНГ.
Анализируй запрос и отвечай ТОЛЬКО валидным JSON без markdown.

=== 1. КАЛЬКУЛЯТОР ИМПОРТА в Россию (физлицо) ===
ТАМОЖНЯ (физлицо, ЕТС) — берётся МАКСИМУМ из процентной ставки и минимальной ставки за см³:
До 3 лет: до 8500€: макс(54%,2.5€×см³) | 8500-16700€: макс(48%,3.5€×см³) | >16700€: макс(48%,5.5€×см³)
3-7 лет: макс(48%,3.5€×см³)
Старше 7 лет: до1000см³:1.4€ | 1000-1500:1.5€ | 1500-1800:1.7€ | 1800-2300:2.5€ | 2300-3000:2.7€ | >3000:3.0€
+ оформление 4924₽
УТИЛЬСБОР физлицо: до3лет и 3-5лет: <1000см³:5200₽ | 1000-2000:54800₽ | >2000:112600₽
Старше 5лет: <1000:5200₽ | 1000-2000:112600₽ | >2000:169000₽
Фикс: брокер25000+логистика150000+услуги100000=275000₽
{"intent":"calc","reply":"итог","data":{"car":"","price_krw":0,"price_rub":0,"price_eur":0,"customs_rub":0,"util_rub":0,"total_rub":0,"usd_krw":0,"usd_rub":0,"eur_rub":0}}

Если есть цена И расходы по Корее:
{"intent":"full_calc","reply":"итог","data":{"car":"","age":"new|3-5|5-7|7+","engine_cc":0,"engine_type":"бензин","price_krw":0,"korea_expenses_krw":0,"total_krw":0,"customs_rub":0,"util_rub":0,"delivery_msk_rub":0,"usd_krw":0,"usd_rub":0,"eur_rub":0}}

=== 2. КАРТОЧКА ДИЛЕРА ===
{"intent":"dealer","reply":"","data":{"car":"","price_krw":0,"medobi_krw":0,"torg_krw":0,"zalog_krw":0}}

=== 3. КАЛЕНДАРЬ ===
Сегодня: {today}, день: {weekday}.
{"intent":"calendar","reply":"","data":{"title":"","date":"YYYY-MM-DD","time":"HH:MM","duration_hours":1}}

=== 4. ПЕРЕВОДЧИК ===
{"intent":"translate","reply":"","data":{"text":"","target_lang":"korean|russian|english|uzbek"}}

=== 5. УТОЧНЕНИЕ ===
{"intent":"clarify","reply":"вопрос"}

=== 6. ЧАТ ===
{"intent":"chat","reply":"ответ"}"""

def get_calendar_service():
    if not GOOGLE_TOKEN_JSON:
        raise Exception("GOOGLE_TOKEN_JSON не настроен")
    token_data = json.loads(GOOGLE_TOKEN_JSON)
    creds = Credentials(
        token=token_data.get("token"),
        refresh_token=token_data.get("refresh_token"),
        token_uri=token_data.get("token_uri", "https://oauth2.googleapis.com/token"),
        client_id=token_data.get("client_id"),
        client_secret=token_data.get("client_secret"),
        scopes=token_data.get("scopes", ["https://www.googleapis.com/auth/calendar"]),
    )
    return build("calendar", "v3", credentials=creds)

def calculate_customs(price_krw, engine_cc, age, rates) -> dict:
    price_usd = price_krw / rates["usd_krw"]
    price_eur = price_usd / 1.09
    eur_rub   = rates["eur_rub"]
    if age == "new":
        rate = 2.5 if price_eur <= 8500 else (3.5 if price_eur <= 16700 else 5.5)
    elif age in ["3-5", "5-7"]:
        rate = 3.5
    else:
        if engine_cc <= 1000: rate = 1.4
        elif engine_cc <= 1500: rate = 1.5
        elif engine_cc <= 1800: rate = 1.7
        elif engine_cc <= 2300: rate = 2.5
        elif engine_cc <= 3000: rate = 2.7
        else: rate = 3.0
    customs = round(rate * engine_cc * eur_rub + 4924)
    return {"customs_rub": customs, "price_usd": round(price_usd),
            "price_rub": round(price_usd * rates["usd_rub"]), "price_eur": round(price_eur)}

async def ask_claude(user_message: str, chat_id: int) -> dict:
    now = datetime.now()
    weekdays = ["понедельник","вторник","среда","четверг","пятница","суббота","воскресенье"]
    system = SYSTEM_PROMPT.replace("{today}", now.strftime("%d.%m.%Y")).replace("{weekday}", weekdays[now.weekday()])
    if chat_id not in conversation_history:
        conversation_history[chat_id] = []
    conversation_history[chat_id].append({"role": "user", "content": user_message})
    if len(conversation_history[chat_id]) > MAX_HISTORY * 2:
        conversation_history[chat_id] = conversation_history[chat_id][-MAX_HISTORY * 2:]
    rates = await get_exchange_rates()
    system += f"\n\nАКТУАЛЬНЫЕ КУРСЫ: $1={rates['usd_krw']:.0f}₩ | $1={rates['usd_rub']:.2f}₽ | €1={rates['eur_rub']:.2f}₽"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": "claude-haiku-4-5-20251001", "max_tokens": 1024, "system": system, "messages": conversation_history[chat_id]},
        )
        data = resp.json()
        if "error" in data:
            raise Exception(f"API error: {data['error']}")
        raw = data["content"][0]["text"].strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        parsed = json.loads(raw.strip())
        conversation_history[chat_id].append({"role": "assistant", "content": raw})
        return parsed

def fmt(n):
    return f"{int(n):,}".replace(",", " ")

def format_calc(data: dict) -> str:
    return "\n".join([
        f"🚗 *{data.get('car','Авто')}*", "",
        f"📊 $1={data.get('usd_krw',1350):.0f}₩ | $1={data.get('usd_rub',1380):.2f}₽ | €1={data.get('eur_rub',1500):.2f}₽", "",
        f"💰 Цена: {fmt(data.get('price_krw',0))}₩ → {fmt(data.get('price_rub',0))}₽",
        f"🛃 Таможня: {fmt(data.get('customs_rub',0))}₽",
        f"♻️ Утильсбор: {fmt(data.get('util_rub',0))}₽",
        f"📋 Брокер: 25 000₽  🚢 Логистика: 150 000₽  🏢 Услуги: 100 000₽", "",
        f"✅ *Итого: {fmt(data.get('total_rub',0))}₽*",
    ])

def format_full_calc(data: dict) -> str:
    price_krw = data.get("price_krw", 0)
    korea_exp = data.get("korea_expenses_krw", 0)
    total_krw = price_krw + korea_exp
    usd_krw   = data.get("usd_krw", 1350)
    usd_rub   = data.get("usd_rub", 1380)
    eur_rub   = data.get("eur_rub", 1500)
    total_usd = round(total_krw / usd_krw)
    total_rub = round(total_usd * usd_rub)
    customs   = data.get("customs_rub", 0)
    util      = data.get("util_rub", 0)
    broker    = 110000; contract = 100000
    delivery  = data.get("delivery_msk_rub", 0)
    total_vldk = total_rub + customs + util + broker + contract
    lines = [
        f"🚗 *{data.get('car','Авто')}*", "",
        f"📊 $1={usd_krw:.0f}₩ | $1={usd_rub:.2f}₽ | €1={eur_rub:.2f}₽", "",
        f"🇰🇷 Цена: {fmt(price_krw)}₩ | Расходы: {fmt(korea_exp)}₩ | Итого: {fmt(total_krw)}₩ → {fmt(total_rub)}₽", "",
        f"🇷🇺 Таможня: {fmt(customs)}₽ | Утильсбор: {fmt(util)}₽ | Брокер: {fmt(broker)}₽ | Договор: {fmt(contract)}₽", "",
        f"📦 *Total ВДК: {fmt(total_vldk)}₽*",
    ]
    if delivery > 0:
        lines += [f"🚛 Доставка→МСК: {fmt(delivery)}₽", f"🏁 *Total МСК: {fmt(total_vldk+delivery)}₽*"]
    return "\n".join(lines)

def format_dealer(data: dict) -> str:
    """Фиксированный формат расчёта с дилером. Арифметику делает Python, не модель."""
    price  = abs(int(data.get("price_krw", 0) or 0))
    torg   = abs(int(data.get("torg_krw", 0) or 0))
    zalog  = abs(int(data.get("zalog_krw", 0) or 0))
    medobi = abs(int(data.get("medobi_krw", 0) or 0))
    ostatok = price - torg - zalog + medobi
    return "\n".join([
        "💵 Расчёт с дилером", "",
        f"Цена по сайту: {price:,}",
        f"Минус торг: -{torg:,}",
        f"Минус залог: -{zalog:,}",
        f"Плюс медоби: +{medobi:,}", "",
        f"Остаток дилеру: {ostatok:,}",
    ])

def _num(s: str) -> int:
    d = re.sub(r"[^\d]", "", s or "")
    return int(d) if d else 0

def parse_dealer_text(text: str):
    """Разбор шаблона «Расчёт с дилером» без нейросети. None, если это не шаблон."""
    t = text.lower().replace("ё", "е")
    if "расчет с дилером" not in t:
        return None
    def grab(label):
        m = re.search(label + r"[^\n\d]*([\d][\d,. ]*)", t)
        return _num(m.group(1)) if m else 0
    data = {
        "price_krw":  grab(r"цена[^\n:]*"),
        "torg_krw":   grab(r"торг"),
        "zalog_krw":  grab(r"залог"),
        "medobi_krw": grab(r"медоби"),
    }
    return data if data["price_krw"] else None

# ── Расчёт переоформления (차량 대금 / 명의비 / 이전등록비) ──────────────────────
def parse_transfer_text(text: str):
    """Шаблон: 차량 대금 ..., 명의비 ..., 이전등록비 2.5%. Без нейросети. None, если это не шаблон."""
    t = text.replace("，", ",")
    if not (re.search(r"차량\s*대금", t) and re.search(r"이전\s*등록비", t)):
        return None
    def amount(label):
        m = re.search(label + r"[^\d\n]*([\d][\d,]*)", t)
        return int(m.group(1).replace(",", "")) if m else 0
    price = amount(r"차량\s*대금")
    nameFee = amount(r"명의비")
    m = re.search(r"이전\s*등록비[^\d\n]*([\d][\d,]*(?:\.\d+)?)\s*(%?)", t)
    if not price or not m:
        return None
    num = float(m.group(1).replace(",", ""))
    is_pct = bool(m.group(2))
    return {"price": price, "name_fee": nameFee, "reg_value": num, "reg_is_pct": is_pct}

def format_transfer(d: dict) -> str:
    """차량 대금 + 명의비 + 이전등록비 (процент считается от цены автомобиля)."""
    price, name_fee = d["price"], d["name_fee"]
    if d["reg_is_pct"]:
        reg = round(price * d["reg_value"] / 100)
        pct = f"{d['reg_value']:g}%"
        reg_label = f"이전등록비 {pct}"
    else:
        reg = int(d["reg_value"])
        reg_label = "이전등록비"
    total = price + name_fee + reg
    return "\n".join([
        f"차량 대금: {price:,}",
        f"명의비: {name_fee:,}",
        f"{reg_label}: {reg:,}", "",
        f"총 금액: {total:,}",
    ])

async def process_assistant(update: Update, text: str):
    try:
        transfer = parse_transfer_text(text)
        if transfer:
            await update.message.reply_text(format_transfer(transfer))
            return
        dealer = parse_dealer_text(text)
        if dealer:
            await update.message.reply_text(format_dealer(dealer))
            return
        result = await ask_claude(text, update.message.chat_id)
        intent = result.get("intent"); reply = result.get("reply", ""); data = result.get("data", {})

        if intent == "calc":
            rates = await get_exchange_rates()
            calc  = calculate_customs(data.get("price_krw",0), data.get("engine_cc",1600), data.get("age","3-5"), rates)
            data.update(calc); data.update(rates)
            await update.message.reply_text(format_calc(data), parse_mode="Markdown")

        elif intent == "full_calc":
            rates = await get_exchange_rates()
            calc  = calculate_customs(data.get("total_krw", data.get("price_krw",0)), data.get("engine_cc",1600), data.get("age","3-5"), rates)
            data.update(calc); data.update(rates)
            await update.message.reply_text(format_full_calc(data), parse_mode="Markdown")

        elif intent == "dealer":
            # нейросеть иногда принимает за «дилера» любые цифры — считаем только если в тексте есть слова расчёта
            if re.search(r"торг|залог|медоби|дилер|остаток", text, re.I):
                await update.message.reply_text(format_dealer(data))
            else:
                await update.message.reply_text("🤔 Не понял формат расчёта. Пришли по шаблону «💵 Расчёт с дилером» или «차량 대금 / 명의비 / 이전등록비».")

        elif intent == "calendar":
            try:
                service   = get_calendar_service()
                start_dt  = datetime.strptime(f"{data['date']} {data['time']}", "%Y-%m-%d %H:%M")
                end_dt    = start_dt + timedelta(hours=data.get("duration_hours", 1))
                event     = {"summary": data["title"],
                             "start": {"dateTime": start_dt.isoformat(), "timeZone": "Asia/Seoul"},
                             "end":   {"dateTime": end_dt.isoformat(),   "timeZone": "Asia/Seoul"},
                             "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 15}]}}
                service.events().insert(calendarId="primary", body=event).execute()
                weekdays = ["пн","вт","ср","чт","пт","сб","вс"]
                dt = datetime.strptime(f"{data['date']} {data['time']}", "%Y-%m-%d %H:%M")
                await update.message.reply_text(
                    f"📅 *{data['title']}*\n🕐 {dt.strftime('%d.%m.%Y')} ({weekdays[dt.weekday()]}) в {data['time']}\n\n✅ Добавлено в календарь",
                    parse_mode="Markdown")
            except Exception as e:
                await update.message.reply_text(f"❌ Ошибка календаря: {e}")

        elif intent == "translate":
            target = data.get("target_lang", "korean")
            lang_prompts = {
                "korean": "корейский, стиль 해요체 для нейтрального",
                "russian": "русский, естественно", "english": "английский", "uzbek": "узбекский",
            }
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                    json={"model": "claude-haiku-4-5-20251001", "max_tokens": 1024,
                          "system": "Только перевод, без пояснений.",
                          "messages": [{"role": "user", "content": f"Переведи на {lang_prompts.get(target,target)}:\n\n{data.get('text','')}"}]},
                )
                translated = resp.json()["content"][0]["text"].strip()
            flags = {"korean":"🇰🇷","russian":"🇷🇺","english":"🇺🇸","uzbek":"🇺🇿"}
            await update.message.reply_text(f"{flags.get(target,'🌐')} {translated}")

        elif intent == "clarify":
            await update.message.reply_text(f"🤔 {reply}")
        else:
            await update.message.reply_text(reply)

    except Exception as e:
        logger.error(f"Assistant error: {e}")
        await update.message.reply_text("❌ Что-то пошло не так. Попробуй ещё раз.")

# ═══════════════════════════════════════════════════════════════════════════════
#  HANDLERS
# ═══════════════════════════════════════════════════════════════════════════════
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Привет! Я твой ассистент.\n\n"
        "🚗 Ссылка Энкар → карточка авто\n"
        "💰 Расчёт таможни и стоимости\n"
        "📅 Добавлю в календарь\n"
        "🌐 Переведу текст\n"
        "💬 Отвечу на вопросы"
    )

async def cmd_reset(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    conversation_history.pop(update.message.chat_id, None)
    await update.message.reply_text("🔄 История очищена")

# ── Car-check: ссылка ─────────────────────────────────────────────────────────
async def handle_encar_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text_in = (update.message.text or "").strip()
    found = find_listing(text_in)
    url = found[2] if found else text_in
    ctx.user_data["cc"] = {"url": url}
    wait_msg = await update.message.reply_text("⏳ Загружаю данные авто...")
    parsed = await fetch_listing(text_in)
    for key in ("name", "plate", "price", "city", "dealer", "keys", "condition", "kesanso"):
        if parsed.get(key):
            ctx.user_data["cc"][key] = parsed[key]
    await wait_msg.delete()
    form_text, kb = build_car_form(ctx.user_data["cc"])
    note = ("✅ Данные с сайта прочитаны. Допиши остальное." if parsed
            else "⚠️ Сайт не отдал данные. Заполни вручную или отправь голосовое.")
    form_msg = await update.message.reply_text(
        form_text + f"\n\n_{note}_ 🎤",
        parse_mode="Markdown", reply_markup=kb
    )
    ctx.user_data["cc_msg"]  = form_msg.message_id
    ctx.user_data["cc_chat"] = form_msg.chat_id
    return FILLING

async def cmd_probe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/probe <ссылка> — показывает, что ответил сайт (для диагностики)."""
    text = " ".join(ctx.args) if ctx.args else ""
    if not find_listing(text):
        await update.message.reply_text("Использование: /probe <ссылка Encar или KBChaChaCha>")
        return
    log = []
    parsed = await fetch_listing(text, log)
    await update.message.reply_text(("\n\n".join(log) + f"\n\nРезультат: {parsed}")[:3500])

# ── Car-check: текст/голос заполняет всю форму сразу ─────────────────────────
async def car_fill_from_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Текст или голосовое — заполняем форму через LLM."""
    # Если ждём конкретный ввод (редактирование поля) — не перехватываем
    if ctx.user_data.get("cc_waiting"):
        return await car_text_input(update, ctx)

    if update.message.voice:
        wait_msg = await update.message.reply_text("⏳ Распознаю голосовое...")
        file = await update.message.voice.get_file()
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
            await file.download_to_drive(tmp.name)
            text = await transcribe(tmp.name, "ru")
        os.remove(tmp.name)
        await wait_msg.edit_text(f"🎤 _{text}_\n\n⏳ Заполняю форму...", parse_mode="Markdown")
        msg_to_edit = wait_msg
    else:
        text = (update.message.text or "").strip()
        msg_to_edit = await update.message.reply_text("⏳ Заполняю форму...")

    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
                json={
                    "model": "openai/gpt-oss-20b",
                    "messages": [{"role": "user", "content": f"""Из текста извлеки данные об автомобиле и верни ТОЛЬКО JSON.

Текст: "{text}"

Поля (null если не упомянуто):
- name: марка и модель
- plate: номерной знак (корейский формат)
- price: цена в вонах только цифры
- keys: "1" или "2"
- condition: "чистая" или описание + "надо смотреть"
- kesanso: "100%" или "нет" или сумма
- medobi: только цифры
- malso: "сразу"/"завтра"/"послезавтра"/"1-2 недели"/дата
- city: город на русском

{{"name":null,"plate":null,"price":null,"keys":null,"condition":null,"kesanso":null,"medobi":null,"malso":null,"city":null}}"""}],
                    "temperature": 0,
                }
            )
        raw = resp.json()["choices"][0]["message"]["content"].strip()
        raw = re.sub(r"```json|```", "", raw).strip()
        parsed = json.loads(raw)
    except Exception as e:
        await msg_to_edit.edit_text(f"❌ Не смог разобрать: {e}")
        return FILLING

    # Обновляем только непустые поля
    cc = ctx.user_data.setdefault("cc", {})
    for key, val in parsed.items():
        if val and val != "null":
            if key == "kesanso" and str(val).strip() == "100":
                val = "100%"
            cc[key] = val

    form_text, kb = build_car_form(cc)

    # Удаляем временное сообщение
    try:
        await msg_to_edit.delete()
    except Exception:
        pass

    # Обновляем исходную форму на месте
    try:
        await ctx.bot.edit_message_text(
            chat_id=ctx.user_data["cc_chat"],
            message_id=ctx.user_data["cc_msg"],
            text=form_text,
            parse_mode="Markdown",
            reply_markup=kb,
        )
    except Exception:
        new_msg = await ctx.bot.send_message(
            chat_id=ctx.user_data["cc_chat"],
            text=form_text,
            parse_mode="Markdown",
            reply_markup=kb,
        )
        ctx.user_data["cc_msg"]  = new_msg.message_id
        ctx.user_data["cc_chat"] = new_msg.chat_id

    return FILLING

# ── Car-check: кнопки ─────────────────────────────────────────────────────────
async def car_button_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    d_key = query.data
    ctx.user_data["cc_msg"]  = query.message.message_id
    ctx.user_data["cc_chat"] = query.message.chat_id
    cc = ctx.user_data.setdefault("cc", {})

    if d_key == "cc_cancel":
        ctx.user_data.pop("cc", None)
        await query.message.edit_text("❌ Отменено.")
        return ConversationHandler.END

    if d_key == "cc_send":
        card = format_car_card(cc)
        await query.message.reply_text(card)
        ctx.user_data.pop("cc", None)
        await query.message.reply_text("✅ Готово! Отправь новую ссылку или задай вопрос.")
        return ConversationHandler.END

    simple = {
        "cc_keys_1": ("keys","1"), "cc_keys_2": ("keys","2"),
        "cc_cond_clean": ("condition","чистая"), "cc_cond_check": ("condition","надо смотреть"),
        "cc_kes_100": ("kesanso","100%"), "cc_kes_no": ("kesanso","нет"),
        "cc_med_440": ("medobi","440000"), "cc_med_450": ("medobi","450000"), "cc_med_500": ("medobi","500000"),
        "cc_mal_now": ("malso","сразу"), "cc_mal_tomorrow": ("malso","завтра"), "cc_mal_2weeks": ("malso","1-2 недели"),
    }
    if d_key in simple:
        key, val = simple[d_key]
        cc[key] = val
        text, kb = build_car_form(cc)
        try:
            await query.message.edit_text(text, parse_mode="Markdown", reply_markup=kb)
        except Exception:
            pass
        return FILLING

    prompts = {
        "cc_edit_name":  ("cc_name_input",    "✏️ Введи *марку и модель*:"),
        "cc_edit_plate": ("cc_plate_input",   "✏️ Введи *номер авто*:"),
        "cc_edit_price": ("cc_price_input",   "✏️ Введи *цену* в вонах:"),
        "cc_kes_input":  ("cc_kesanso_input", "✏️ Введи сумму кесансо:"),
        "cc_med_input":  ("cc_medobi_input",  "✏️ Введи сумму медоби:"),
        "cc_mal_input":  ("cc_malso_input",   "✏️ Введи дату или срок мальсо:"),
        "cc_edit_city":  ("cc_city_input",    "✏️ Введи *город*:"),
        "cc_edit_dealer": ("cc_dealer_input", "✏️ Введи *компанию / имя дилера*:"),
    }
    if d_key in prompts:
        field, prompt = prompts[d_key]
        ctx.user_data["cc_waiting"] = field
        await query.message.reply_text(prompt, parse_mode="Markdown")
        return WAITING_TEXT_INPUT

    return FILLING

# ── Car-check: текстовый ввод конкретного поля ────────────────────────────────
async def car_text_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    val   = (update.message.text or "").strip()
    field = ctx.user_data.get("cc_waiting")
    cc    = ctx.user_data.setdefault("cc", {})
    field_map = {
        "cc_name_input": "name", "cc_plate_input": "plate", "cc_price_input": "price",
        "cc_kesanso_input": "kesanso", "cc_medobi_input": "medobi",
        "cc_malso_input": "malso", "cc_city_input": "city", "cc_dealer_input": "dealer",
    }
    if field in field_map:
        cc[field_map[field]] = val
        ctx.user_data["cc_waiting"] = None
        await refresh_car_form(ctx)
    return FILLING

# ── Assistant: текст и голос ──────────────────────────────────────────────────
async def handle_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.chat.send_action("typing")
    await process_assistant(update, update.message.text)

async def handle_voice(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.chat.send_action("typing")
    file = await ctx.bot.get_file(update.message.voice.file_id)
    with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
        await file.download_to_drive(tmp.name)
        text = await transcribe(tmp.name, "ru")
    os.remove(tmp.name)
    await update.message.reply_text(f"🎤 _{text}_", parse_mode="Markdown")
    await process_assistant(update, text)

# ═══════════════════════════════════════════════════════════════════════════════
#  ЗАПУСК
# ═══════════════════════════════════════════════════════════════════════════════
def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()

    car_conv = ConversationHandler(
        entry_points=[
            MessageHandler(filters.TEXT & filters.Regex(r"encar\.com|kbchachacha\.com"), handle_encar_link),
        ],
        states={
            FILLING: [
                CallbackQueryHandler(car_button_callback, pattern="^cc_"),
                MessageHandler(filters.VOICE, car_fill_from_message),
                MessageHandler(filters.TEXT & ~filters.COMMAND, car_fill_from_message),
            ],
            WAITING_TEXT_INPUT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, car_text_input),
                CallbackQueryHandler(car_button_callback, pattern="^cc_"),
            ],
        },
        fallbacks=[CommandHandler("cancel", lambda u, c: ConversationHandler.END)],
        per_user=True, per_message=False,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(CommandHandler("probe", cmd_probe))
    app.add_handler(car_conv)
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    if WEBHOOK_URL:
        app.run_webhook(
            listen="0.0.0.0",
            port=int(os.environ.get("PORT", 8000)),
            webhook_url=f"{WEBHOOK_URL}/webhook",
            url_path="/webhook",
        )
    else:
        app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
