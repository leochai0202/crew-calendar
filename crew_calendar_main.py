import re
import io
import json
import os
import csv
import base64
import shutil
import hashlib
import logging
from itertools import product
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps, ImageFilter
import pytesseract
from playwright.sync_api import sync_playwright

from crew_auth_session import (
    AuthBundle,
    AuthObservation,
    AuthSignals,
    AuthBundleError,
    AuthStatus,
    DYNAMIC_OTP_SELECTOR,
    DYNAMIC_PHONE_SELECTOR,
    DYNAMIC_REQUEST_SELECTOR,
    PASSWORD_CAPTCHA_INPUT_SELECTOR,
    PASSWORD_INPUT_SELECTOR,
    PASSWORD_USERNAME_SELECTOR,
    STATUS_EXIT_CODES,
    auth_bundle_to_dict,
    create_context_from_auth_bundle,
    decode_auth_bundle,
    load_auth_bundle_file,
    is_login_required_status,
    navigate_and_probe,
    restore_auth_bundle_to_existing_context,
    verify_auth_bundle,
)
from authenticate_crew_session import (
    AdditionalVerificationRequiredError,
    LOGIN_STAGE_NAMES,
    LoginPageStateError,
    LoginToggleError,
    capture_session_storage,
    capture_storage_state,
    collect_safe_login_page_snapshot,
    complete_dynamic_password_login,
    prepare_login_page_for_auth_method,
)
from imap_otp import (
    IMAP_HOST,
    IMAP_PORT,
    ImapOtpReader,
    OtpConfigurationError,
    OtpError,
    OtpMailboxError,
    OtpParseError,
    OtpTimeoutError,
)

try:
    import ddddocr  # type: ignore
    HAS_DDDDOCR = True
except Exception:
    HAS_DDDDOCR = False


LOGIN_URL = "https://cp.9cair.com"
MISSION_URL = "https://cp.9cair.com/html/task/mission.html"

USERNAME = os.environ.get("CREW_USERNAME") or os.environ.get("USERNAME")
PASSWORD = os.environ.get("CREW_PASSWORD") or os.environ.get("PASSWORD")

LEGACY_DIAGNOSTICS_ENABLED = os.environ.get("CREW_LEGACY_DIAGNOSTICS") == "1"
ARTIFACT_DIR = os.path.join(
    "playwright",
    ".auth-diagnostics",
    "legacy-scraper",
)
AIRPORT_ALIASES_FILE = "airport_aliases.json"
AIRPORTS_CSV_FILE = "airports.csv"

SH_TZ = ZoneInfo("Asia/Shanghai")

HEADLESS = os.environ.get("HEADLESS", "1") != "0"
ALARM_MINUTES = 90
LOAD_MORE_MAX_ROUNDS = 8
SEGMENT_CARD_MARKER = "__SEGMENT_CARD__"
AUTH_DIAGNOSTIC_PATH_ENV = "CREW_AUTH_DIAGNOSTIC_PATH"
PERSISTENT_PROFILE_DIR_ENV = "CREW_PERSISTENT_PROFILE_DIR"
AUTH_BACKUP_PATH_ENV = "CREW_AUTH_BACKUP_PATH"
AUTH_CONTROL_PATH_ENV = "CREW_AUTH_CONTROL_PATH"
AUTH_PASSWORD_SCREENSHOT_PATH_ENV = "CREW_AUTH_PASSWORD_SCREENSHOT_PATH"
BROWSER_CHANNEL_ENV = "CREW_BROWSER_CHANNEL"
ROUTE_DIAGNOSTIC_DIR_ENV = "CREW_ROUTE_DIAGNOSTIC_DIR"
ROUTE_DIAGNOSTIC_DIR = "debug_output"
WINDOWS_DEFAULT_PROFILE_DIR = Path(
    r"C:\crew-calendar-data\browser-profile"
)
AUTH_CONTROL_FORMAT = "crew-auth-control-v1"
OTP_COOLDOWN_DURATION = timedelta(hours=24)
PASSWORD_CAPTCHA_MAX_ATTEMPTS = 3
PASSWORD_CAPTCHA_IMAGE_SELECTOR = (
    "img#Validcode, img#validcode, img[id*='validcode' i], "
    "img[name*='validcode' i], img[src*='captcha' i], "
    "img[src*='validcode' i], img[alt*='图片验证码'], "
    "img[alt*='验证码'], img[src^='data:image']"
)
PASSWORD_LOGIN_BUTTON_CANDIDATES = (
    "#loginBtn1",
    "#logincontentFm1 button[type='submit']",
    "#logincontentFm1 input[type='submit']",
    "#logincontentFm1 button:has-text('Login')",
    "#logincontentFm1 button:has-text('登录')",
    "#logincontentFm1 input[type='button'][value='Login']",
    "#logincontentFm1 input[type='button'][value*='登录']",
)
PASSWORD_LOGIN_BUTTON_SELECTOR = ", ".join(
    PASSWORD_LOGIN_BUTTON_CANDIDATES
)
PASSWORD_LOGIN_ERROR_SELECTOR = (
    "#logincontentFm1 [role='alert'], "
    "#logincontentFm1 [class*='error' i], "
    "#logincontentFm1 [class*='message' i], "
    "#logincontentFm1 [class*='tips' i], "
    "#logincontentFm1 [class*='msg' i], "
    ".layui-layer-content, .el-message__content"
)
PASSWORD_LOGIN_NETWORK_HOSTS = {"cas.9cair.com", "cp.9cair.com"}
PASSWORD_POST_CLICK_DELAYS_MS = (500, 1_500, 3_000)
PASSWORD_POST_CLICK_LABELS = ("500MS", "2S", "5S")
PASSWORD_LOGIN_NETWORK_CAPTURE_TAIL_MS = 5_000


class OtpCooldownActiveError(RuntimeError):
    pass


def ensure_artifact_dir() -> bool:
    if not LEGACY_DIAGNOSTICS_ENABLED:
        return False
    os.makedirs(ARTIFACT_DIR, exist_ok=True)
    return True


def setup_logging():
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if ensure_artifact_dir():
        handlers.insert(
            0,
            logging.FileHandler(
                os.path.join(ARTIFACT_DIR, "execution.log"),
                encoding="utf-8",
            ),
        )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-8s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )
    return logging.getLogger(__name__)


logger = setup_logging()


BASE_AIRPORT_CN_TO_ICAO = {
    "上海虹桥": "ZSSS",
    "虹桥": "ZSSS",
    "上海浦东": "ZSPD",
    "浦东": "ZSPD",
    "西安咸阳": "ZLXY",
    "咸阳": "ZLXY",
    "重庆江北": "ZUCK",
    "江北": "ZUCK",
    "大连周水子": "ZYTL",
    "周水子": "ZYTL",
    "深圳宝安": "ZGSZ",
    "宝安": "ZGSZ",
    "济南遥墙": "ZSJN",
    "遥墙": "ZSJN",
    "哈尔滨太平": "ZYHB",
    "太平": "ZYHB",
    "淮安涟水": "ZSSH",
    "涟水": "ZSSH",
    "呼和浩特白塔": "ZBHH",
    "白塔": "ZBHH",
    "长春龙嘉": "ZYCC",
    "龙嘉": "ZYCC",
    "兰州中川": "ZLLL",
    "中川": "ZLLL",
    "广州白云": "ZGGG",
    "白云": "ZGGG",
    "揭阳潮汕": "ZGOW",
    "潮汕": "ZGOW",
    "南宁吴圩": "ZGNN",
    "吴圩": "ZGNN",
    "扬州泰州": "ZSYZ",
    "扬泰": "ZSYZ",
    "厦门高崎": "ZSAM",
    "高崎": "ZSAM",
    "泉州晋江": "ZSQZ",
    "晋江": "ZSQZ",
    "金边德崇": "VDTI",
    "德崇": "VDTI",
    "石家庄正定": "ZBSJ",
    "正定": "ZBSJ",
    "宁波栎社": "ZSNB",
    "栎社": "ZSNB",
    "天津滨海": "ZBTJ",
    "滨海": "ZBTJ",
    "东营胜利": "ZSDY",
    "东营": "ZSDY",
    "北京首都": "ZBAA",
    "首都": "ZBAA",
    "北京大兴": "ZBAD",
    "大兴": "ZBAD",
    "成都天府": "ZUTF",
    "天府": "ZUTF",
    "成都双流": "ZUUU",
    "双流": "ZUUU",
    "昆明长水": "ZPPP",
    "长水": "ZPPP",
    "武汉天河": "ZHHH",
    "天河": "ZHHH",
    "南京禄口": "ZSNJ",
    "禄口": "ZSNJ",
    "杭州萧山": "ZSHC",
    "萧山": "ZSHC",
    "青岛胶东": "ZSQD",
    "胶东": "ZSQD",
    "郑州新郑": "ZHCC",
    "新郑": "ZHCC",
    "长沙黄花": "ZGHA",
    "黄花": "ZGHA",
    "福州长乐": "ZSFZ",
    "长乐": "ZSFZ",
    "沈阳桃仙": "ZYTX",
    "桃仙": "ZYTX",
    "太原武宿": "ZBYN",
    "武宿": "ZBYN",
    "乌鲁木齐地窝堡": "ZWWW",
    "地窝堡": "ZWWW",
    "海口美兰": "ZJHK",
    "美兰": "ZJHK",
    "三亚凤凰": "ZJSY",
    "凤凰": "ZJSY",
    "合肥新桥": "ZSOF",
    "新桥": "ZSOF",
    "南昌昌北": "ZSCN",
    "昌北": "ZSCN",
    "贵阳龙洞堡": "ZUGY",
    "龙洞堡": "ZUGY",
    "桂林两江": "ZGKL",
    "两江": "ZGKL",
    "北海福成": "ZGBH",
    "福成": "ZGBH",
    "珠海金湾": "ZGSD",
    "金湾": "ZGSD",
    "湛江吴川": "ZGZJ",
    "吴川": "ZGZJ",
    "南通兴东": "ZSNT",
    "兴东": "ZSNT",
    "常州奔牛": "ZSCG",
    "奔牛": "ZSCG",
    "无锡硕放": "ZSWX",
    "硕放": "ZSWX",
    "盐城南洋": "ZSYN",
    "南洋": "ZSYN",
    "徐州观音": "ZSXZ",
    "观音": "ZSXZ",
    "连云港花果山": "ZSLG",
    "花果山": "ZSLG",
    "温州龙湾": "ZSWZ",
    "龙湾": "ZSWZ",
    "义乌": "ZSYW",
    "台州路桥": "ZSLQ",
    "路桥": "ZSLQ",
    "舟山普陀山": "ZSZS",
    "普陀山": "ZSZS",
    "烟台蓬莱": "ZSYT",
    "蓬莱": "ZSYT",
    "威海大水泊": "ZSWH",
    "大水泊": "ZSWH",
    "临沂启阳": "ZSLY",
    "启阳": "ZSLY",
    "潍坊": "ZSWF",
    "济宁曲阜": "ZSJG",
    "曲阜": "ZSJG",
    "日照山字河": "ZSRZ",
    "山字河": "ZSRZ",
    "洛阳北郊": "ZHLY",
    "北郊": "ZHLY",
    "南阳姜营": "ZHNY",
    "姜营": "ZHNY",
    "宜昌三峡": "ZHYC",
    "三峡": "ZHYC",
    "襄阳刘集": "ZHXF",
    "刘集": "ZHXF",
    "张家界荷花": "ZGDY",
    "荷花": "ZGDY",
    "常德桃花源": "ZGCD",
    "桃花源": "ZGCD",
    "衡阳南岳": "ZGHY",
    "南岳": "ZGHY",
    "南充高坪": "ZUNC",
    "高坪": "ZUNC",
    "绵阳南郊": "ZUMY",
    "南郊": "ZUMY",
    "泸州云龙": "ZULZ",
    "云龙": "ZULZ",
    "宜宾五粮液": "ZUYB",
    "五粮液": "ZUYB",
    "西昌青山": "ZUXC",
    "青山": "ZUXC",
    "九寨黄龙": "ZUJZ",
    "黄龙": "ZUJZ",
    "拉萨贡嘎": "ZULS",
    "贡嘎": "ZULS",
    "丽江三义": "ZPLJ",
    "三义": "ZPLJ",
    "大理凤仪": "ZPDL",
    "凤仪": "ZPDL",
    "西双版纳嘎洒": "ZPJH",
    "嘎洒": "ZPJH",
    "腾冲驼峰": "ZUTC",
    "驼峰": "ZUTC",
    "迪庆香格里拉": "ZPDQ",
    "香格里拉": "ZPDQ",
    "银川河东": "ZLIC",
    "河东": "ZLIC",
    "西宁曹家堡": "ZLXN",
    "曹家堡": "ZLXN",
    "格尔木": "ZLGM",
    "敦煌莫高": "ZLDH",
    "莫高": "ZLDH",
    "嘉峪关酒泉": "ZLJQ",
    "嘉峪关酒泉机场": "ZLJQ",
    "嘉峪关": "ZLJQ",
    "酒泉": "ZLJQ",
    "庆阳西峰": "ZLQY",
    "西峰": "ZLQY",
    "榆林榆阳": "ZLYL",
    "榆阳": "ZLYL",
    "延安南泥湾": "ZLYA",
    "南泥湾": "ZLYA",
    "包头东河": "ZBOW",
    "东河": "ZBOW",
    "鄂尔多斯伊金霍洛": "ZBDS",
    "伊金霍洛": "ZBDS",
    "赤峰玉龙": "ZBCF",
    "玉龙": "ZBCF",
    "通辽": "ZBTL",
    "海拉尔东山": "ZBLA",
    "东山": "ZBLA",
    "满洲里西郊": "ZBMZ",
    "西郊": "ZBMZ",
    "锡林浩特": "ZBXH",
    "大同云冈": "ZBDT",
    "云冈": "ZBDT",
    "运城张孝": "ZBYC",
    "张孝": "ZBYC",
    "长治王村": "ZBCZ",
    "王村": "ZBCZ",
    "大庆萨尔图": "ZYDQ",
    "萨尔图": "ZYDQ",
    "牡丹江海浪": "ZYMD",
    "海浪": "ZYMD",
    "佳木斯东郊": "ZYJM",
    "丹东浪头": "ZYDD",
    "浪头": "ZYDD",
    "延吉朝阳川": "ZYYJ",
    "朝阳川": "ZYYJ",
    "札幌新千岁": "RJCC",
    "新千岁": "RJCC",
    "东京成田": "RJAA",
    "成田": "RJAA",
    "东京羽田": "RJTT",
    "羽田": "RJTT",
    "大阪关西": "RJBB",
    "关西": "RJBB",
    "名古屋中部": "RJGG",
    "中部": "RJGG",
    "福冈": "RJFF",
    "冲绳那霸": "ROAH",
    "那霸": "ROAH",
    "首尔仁川": "RKSI",
    "仁川": "RKSI",
    "首尔金浦": "RKSS",
    "金浦": "RKSS",
    "济州": "RKPC",
    "釜山金海": "RKPK",
    "金海": "RKPK",
    "曼谷素旺那普": "VTBS",
    "曼谷素万那普": "VTBS",
    "素万那普": "VTBS",
    "素旺那普": "VTBS",
    "曼谷廊曼": "VTBD",
    "廊曼": "VTBD",
    "普吉": "VTSP",
    "清迈": "VTCC",
    "新加坡樟宜": "WSSS",
    "樟宜": "WSSS",
    "吉隆坡": "WMKK",
    "槟城": "WMKP",
    "雅加达苏加诺哈达": "WIII",
    "苏加诺哈达": "WIII",
    "巴厘岛登巴萨": "WADD",
    "登巴萨": "WADD",
    "马尼拉": "RPLL",
    "宿务": "RPVM",
    "胡志明": "VVTS",
    "河内内排": "VVNB",
    "内排": "VVNB",
    "岘港": "VVDN",
    "金边": "VDPP",
    "乌兰巴托成吉思汗": "ZMCK",
    "成吉思汗": "ZMCK",
    "乌兰巴托": "ZMCK",
    "香港": "VHHH",
    "香港赤鱲角": "VHHH",
    "赤鱲角": "VHHH",
    "澳门": "VMMC",
    "台北桃园": "RCTP",
    "桃园": "RCTP",
    "台北松山": "RCSS",
    "松山": "RCSS",
    "高雄": "RCKH",
}


# ICAO 反向映射的首选显示名。别名可以比首选名更长（例如带“机场”
# 后缀），因此不能简单地用最长字符串决定日历中的正式显示名称。
PREFERRED_AIRPORT_CN_BY_ICAO = {
    "ZLJQ": "嘉峪关酒泉",
}


AIRPORT_CN_TO_ICAO = {}
AIRPORT_ICAO_TO_CN = {}
AIRPORT_NAMES = []


KNOWN_PEOPLE = ["段洋硕"]


COMMON_SURNAMES = set(
    "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华"
    "金魏陶姜戚谢邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗凤花方"
    "俞任袁柳鲍史唐费廉岑薛雷贺倪汤滕殷罗毕郝邬安常乐于时傅皮"
    "卞齐康伍余元卜顾孟平黄和穆萧尹姚邵湛汪祁毛禹狄米贝明臧计"
    "伏成戴谈宋庞熊纪舒屈项祝董梁杜阮蓝闵席季麻强贾路娄危江童颜"
    "郭梅盛林刁钟徐邱骆高夏蔡田胡凌霍虞万支柯昝管卢莫经房裘缪干"
    "解应宗丁宣邓郁单杭洪包诸左石崔吉龚程邢裴陆荣翁荀羊於惠甄曲"
    "家封芮羿储靳汲邴糜松井段富巫乌焦巴弓牧隗山谷车侯宓蓬全郗班"
    "仰秋仲伊宫宁仇栾暴甘钭厉戎祖武符刘景詹束龙叶幸司韶郜黎蓟薄"
    "印宿白怀蒲邰从鄂索咸籍赖卓蔺屠蒙池乔阴胥能苍双闻莘党翟谭"
    "贡劳逄姬申扶堵冉宰郦雍璩桑桂濮牛寿通边扈燕冀郏浦尚农温别"
    "庄晏柴瞿阎充慕连茹习宦艾鱼容向古易慎戈廖庾终暨居衡步都耿满"
    "弘匡国文寇广禄阙东沃利蔚越隆师巩厍聂晁勾敖融冷訾辛阚"
    "那简饶空曾毋沙乜养鞠须丰巢关蒯相查后荆红游竺权逯盖益桓公官"
)

COMPOUND_SURNAMES = [
    "欧阳", "司马", "上官", "诸葛", "东方", "皇甫", "尉迟", "公羊",
    "赫连", "澹台", "公冶", "宗政", "濮阳", "淳于", "单于", "太叔",
    "申屠", "公孙", "仲孙", "轩辕", "令狐", "钟离", "宇文", "长孙",
    "慕容", "鲜于", "闾丘", "司徒", "司空", "亓官", "司寇", "仉督",
    "子车", "颛孙", "端木", "巫马", "公西", "漆雕", "乐正", "壤驷",
    "公良", "拓跋", "夹谷", "宰父", "谷梁", "段干", "百里", "东郭",
    "南门", "呼延", "羊舌", "微生", "梁丘", "左丘", "东门", "西门",
    "南宫",
]


FLIGHT_NO_RE = re.compile(r"9C\d{3,4}[A-Z]?")
REG_MODEL_RE = re.compile(r"^B[0-9A-Z]{4,5}A(?:319|320|321)$")
REG_AND_MODEL_RE = re.compile(r"\b(B[0-9A-Z]{4,5})(A319|A320|A321)\b")
REG_ONLY_RE = re.compile(r"\bB[0-9A-Z]{4,5}\b")
MODEL_ONLY_RE = re.compile(r"\bA(?:319|320|321)\b")
TIME_RANGE_RE = re.compile(r"(\d{2}:\d{2})\s*[-~～—–]+\s*(\d{2}:\d{2})")
PAGE_YEAR_MONTH_RE = re.compile(r"(\d{4})年(\d{1,2})月")
PURE_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
ICAO_RE = re.compile(r"\b[A-Z]{4}\b")
DAY_HEADER_RE = re.compile(r"^\d{2}月\d{2}日\s*周.")
DAY_SUMMARY_LINE_RE = re.compile(r"^(\d{2}月\d{2}日\s*周.)(.*)$")
LATIN_PERSON_RE = re.compile(r"[A-Za-z][A-Za-z.\-']*(?:\s+[A-Za-z][A-Za-z.\-']*){1,7}\s*\([^)]*\)")
LATIN_BARE_PERSON_RE = re.compile(r"[A-Za-z][A-Za-z.\-']*(?:\s+[A-Za-z][A-Za-z.\-']*){1,7}")
LATIN_BARE_BEFORE_CJK_RE = re.compile(r"[A-Za-z][A-Za-z.\-']*(?:\s+[A-Za-z][A-Za-z.\-']*){1,7}(?=[\u4e00-\u9fff])")
ZH_TAGGED_NAME_RE = re.compile(r"[\u4e00-\u9fff]{2,4}[0-9A-Za-z]?\([^)]*\)")
ZH_NAME_WITH_ROLE_RE = re.compile(r"[\u4e00-\u9fff]{2,4}[0-9A-Za-z]?(?:\([A-Z]\))?")
SHORT_ROLE_RE = re.compile(r"\([A-Z]\)")
ROLE_PAREN_RE = re.compile(r"\([^)]*\)")


ROLE_WORDS = {"机长", "副驾驶", "乘务长", "随机人员", "加机组人员", "观察员",
              "学员", "教员", "检查员", "参训人员", "人员名单", "人员名单："}

TRAINING_KEYWORDS = [
    "理论课", "模拟机", "训练", "复训", "检查", "熟练", "安保",
    "应急", "生存", "考试", "晋级", "课程", "地面课", "协同",
    "CRM", "EBT",
]

POSITIONING_KEYWORDS = ["置位"]
FERRY_KEYWORDS = ["摆渡"]
STOP_KEYWORDS = ["停飞", "Grounding", "grounding"]
ATTENDANCE_KEYWORDS = ["考勤"]
STANDBY_KEYWORDS = ["备份", "待命"]

DETAIL_SIGNAL_KEYWORDS = [
    "理论课",
    "模拟机",
    "教室",
    "春秋飞培",
    "人员名单",
    "机长",
    "副驾驶",
    "乘务长",
    "随机人员",
    "加机组人员",
    "航班动态",
    "签到",
    "地点",
    "候振",
]

DATE_SELECTED = "DATE_SELECTED"
DETAIL_EXPANDED = "DETAIL_EXPANDED"
DETAIL_COLLAPSED = "DETAIL_COLLAPSED"
CLICK_SENT = "CLICK_SENT"
DETAIL_READY = "DETAIL_READY"

TRANSPORT_HINT_WORDS = ["搭乘", "乘坐", "火车", "高铁", "动车", "去", "前往", "至", "返回"]

BAD_TITLE_WORDS = {
    "个起落",
    "90天3个起落",
    "90天三个起落",
    "三个起落",
    "3个起落",
}

GENERIC_TASK_WORDS = [
    "训练", "考勤", "摆渡", "置位", "航班", "备份", "待命", "停飞", "个起落",
]

TASK_TITLE_WORDS = {
    "理论课", "模拟机", "应急", "生存", "复训", "训练", "考勤",
    "检查", "定期", "熟练", "结合", "晋级", "考试", "安保",
    "程序", "停飞", "开会", "英语", "副驾驶", "机长", "乘务长",
    "随机人员", "加机组人员", "观察员", "检", "考", "协同",
    "签到", "劳动节", "立夏", "个起落", "Grounding",
}


def normalize_text(text: str) -> str:
    if text is None:
        return ""
    text = str(text).replace("\u00a0", " ").replace("\r", "")
    text = text.replace("（", "(").replace("）", ")")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def save_text(filename: str, text: str):
    if not ensure_artifact_dir():
        return
    with open(os.path.join(ARTIFACT_DIR, filename), "w", encoding="utf-8") as f:
        f.write(text)


def save_bytes(filename: str, content: bytes):
    if not ensure_artifact_dir():
        return
    with open(os.path.join(ARTIFACT_DIR, filename), "wb") as f:
        f.write(content)


def save_page_screenshot(page, filename: str):
    if not ensure_artifact_dir():
        return
    page.screenshot(
        path=os.path.join(ARTIFACT_DIR, filename),
        full_page=True,
    )


def route_diagnostic_dir() -> Path:
    return Path(os.environ.get(ROUTE_DIAGNOSTIC_DIR_ENV) or ROUTE_DIAGNOSTIC_DIR)


def sanitize_route_card_text(value: str) -> str:
    """Keep task facts while removing credentials and personnel-only content."""
    text = normalize_text(value)
    if not text:
        return ""

    text = re.split(r"(?:人员名单|机组人员|乘务组)\s*[:：]?", text, maxsplit=1)[0]
    safe_lines = []
    sensitive_label = re.compile(
        r"cookie|token|authorization|password|密码|授权码|验证码|手机号|邮箱",
        re.IGNORECASE,
    )
    for line in text.splitlines():
        if sensitive_label.search(line):
            safe_lines.append("[敏感字段已省略]")
            continue
        line = re.sub(r"(?<!\d)1\d{10}(?!\d)", "[手机号已省略]", line)
        line = re.sub(
            r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}",
            "[邮箱已省略]",
            line,
            flags=re.IGNORECASE,
        )
        safe_lines.append(line)
    return normalize_text("\n".join(safe_lines))[:12000]


def escape_ics_text(text: str) -> str:
    text = text or ""
    text = text.replace("\\", "\\\\")
    text = text.replace(";", r"\;")
    text = text.replace(",", r"\,")
    text = text.replace("\n", r"\n")
    return text


def format_dt_local(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%S")


def make_datetime_safe(year: int, month: int, day: int, hhmm: str):
    try:
        hh, mm = map(int, hhmm.split(":"))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return None, False
        return datetime(year, month, day, hh, mm, tzinfo=SH_TZ), True
    except Exception:
        return None, False


def safe_name(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z_-]+", "_", s).strip("_") or "unnamed"


def stable_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def page_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=8000)
    except Exception as e:
        logger.warning(f"页面文本读取失败: {type(e).__name__}: {str(e)[:200]}")
        return ""


def random_like_wait(page, base_ms: int, jitter_ms: int = 400):
    page.wait_for_timeout(base_ms + (hash(datetime.now().isoformat()) % max(1, jitter_ms)))


def safe_exception_message(error: Exception) -> str:
    message = " ".join(str(error).split())
    for name in (
        "CREW_STORAGE_STATE_B64",
        "CREW_PHONE",
        "IMAP_EMAIL",
        "IMAP_AUTH_CODE",
    ):
        value = os.environ.get(name, "")
        if value:
            message = message.replace(value, "<redacted>")
    message = re.sub(
        r"(https?://[^\s?#]+)(?:\?[^\s#]*)?(?:#[^\s]*)?",
        r"\1",
        message,
    )
    return message[:300] or "无可用错误详情"


def is_bad_title_text(text: str) -> bool:
    text = normalize_text(text)
    if not text:
        return False
    if text in BAD_TITLE_WORDS:
        return True
    if re.fullmatch(r"(90天)?[三3]个起落", text):
        return True
    return False


def load_airport_aliases():
    if not os.path.exists(AIRPORT_ALIASES_FILE):
        return {}
    try:
        with open(AIRPORT_ALIASES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_airport_aliases(data: dict):
    try:
        temp_file = AIRPORT_ALIASES_FILE + ".tmp"
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        if os.path.exists(AIRPORT_ALIASES_FILE):
            backup_file = AIRPORT_ALIASES_FILE + ".backup"
            try:
                shutil.copy(AIRPORT_ALIASES_FILE, backup_file)
            except Exception:
                pass
            os.remove(AIRPORT_ALIASES_FILE)
        os.rename(temp_file, AIRPORT_ALIASES_FILE)
    except Exception as e:
        logger.error(f"保存机场别名失败: {e}")


def load_airports_csv() -> dict:
    data = {}

    if not os.path.exists(AIRPORTS_CSV_FILE):
        return data

    try:
        with open(AIRPORTS_CSV_FILE, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                icao = normalize_text(row.get("icao", "")).upper()
                cn_name = normalize_text(row.get("cn_name", ""))
                aliases_raw = normalize_text(row.get("aliases", ""))

                if not re.fullmatch(r"[A-Z]{4}", icao):
                    continue

                names = []
                if cn_name:
                    names.append(cn_name)

                if aliases_raw:
                    for alias in re.split(r"[|,，、/]+", aliases_raw):
                        alias = normalize_text(alias)
                        if alias:
                            names.append(alias)

                for name in names:
                    if name and not re.fullmatch(r"[A-Z]{4}", name):
                        data[name] = icao

        logger.info(f"读取 airports.csv：{len(data)} 个机场别名")
    except Exception as e:
        logger.warning(f"读取 airports.csv 失败，跳过：{e}")

    return data


def put_airport_mapping(mapping: dict, name: str, icao: str, source: str):
    name = normalize_text(name)
    icao = normalize_text(icao).upper()

    if not name or not re.fullmatch(r"[A-Z]{4}", icao):
        return

    if name in mapping and mapping[name] != icao:
        logger.warning(
            f"机场别名冲突：{name} 已是 {mapping[name]}，{source} 想设为 {icao}，保留原值"
        )
        return

    mapping[name] = icao


def rebuild_airport_indexes():
    global AIRPORT_CN_TO_ICAO, AIRPORT_ICAO_TO_CN, AIRPORT_NAMES

    merged = {}

    for name, icao in BASE_AIRPORT_CN_TO_ICAO.items():
        put_airport_mapping(merged, name, icao, "BASE")

    csv_data = load_airports_csv()
    for name, icao in csv_data.items():
        put_airport_mapping(merged, name, icao, "airports.csv")

    alias_data = load_airport_aliases()
    for icao, aliases in alias_data.items():
        if not isinstance(aliases, list):
            continue
        for alias in aliases:
            put_airport_mapping(merged, str(alias), icao, "airport_aliases.json")

    AIRPORT_CN_TO_ICAO = merged

    AIRPORT_ICAO_TO_CN = {}
    for icao, preferred_name in PREFERRED_AIRPORT_CN_BY_ICAO.items():
        if AIRPORT_CN_TO_ICAO.get(preferred_name) == icao:
            AIRPORT_ICAO_TO_CN[icao] = preferred_name

    for name, icao in AIRPORT_CN_TO_ICAO.items():
        if (
            icao in PREFERRED_AIRPORT_CN_BY_ICAO
            and icao in AIRPORT_ICAO_TO_CN
        ):
            continue
        if icao not in AIRPORT_ICAO_TO_CN or len(name) > len(AIRPORT_ICAO_TO_CN[icao]):
            AIRPORT_ICAO_TO_CN[icao] = name

    AIRPORT_NAMES = sorted(AIRPORT_CN_TO_ICAO.keys(), key=len, reverse=True)

    save_text(
        "airport_index_debug.txt",
        "\n".join([f"{k}={v}" for k, v in sorted(AIRPORT_CN_TO_ICAO.items(), key=lambda x: x[0])]),
    )


def add_airport_alias(icao: str, alias: str):
    icao = normalize_text(icao).upper()
    alias = normalize_text(alias)

    if not re.fullmatch(r"[A-Z]{4}", icao):
        return
    if not alias or len(alias) < 2 or re.fullmatch(r"[A-Z]{4}", alias):
        return
    if alias in BASE_AIRPORT_CN_TO_ICAO:
        return

    current = AIRPORT_CN_TO_ICAO.get(alias)
    if current and current != icao:
        logger.warning(f"不写入机场别名冲突：{alias} 当前={current} 新={icao}")
        return

    data = load_airport_aliases()
    aliases = data.get(icao, [])

    if alias not in aliases:
        aliases.append(alias)
        data[icao] = sorted(set(aliases), key=lambda x: (len(x), x))
        save_airport_aliases(data)
        rebuild_airport_indexes()


def normalize_candidate(text: str) -> str:
    text = text.upper()
    text = re.sub(r"[^A-Z0-9]", "", text)
    if len(text) == 5:
        text = text[:4]
    return text


def score_candidate(text: str) -> int:
    if not text:
        return 0
    score = 0
    if len(text) == 4:
        score += 100
    elif len(text) == 5:
        score += 60
    elif len(text) == 3:
        score += 40
    else:
        score += 10
    score += sum(ch.isalnum() for ch in text)
    return score


def expand_char_options(ch: str) -> list:
    mapping = {
        "0": ["0", "O"],
        "O": ["O", "0"],
        "1": ["1", "I", "L"],
        "I": ["I", "1", "L"],
        "L": ["L", "1", "I"],
        "5": ["5", "S"],
        "S": ["S", "5"],
        "8": ["8", "B"],
        "B": ["B", "8", "3"],
        "2": ["2", "Z"],
        "Z": ["Z", "2"],
        "6": ["6", "G"],
        "G": ["G", "6"],
        "3": ["3", "B"],
        "7": ["7", "T"],
        "T": ["T", "7"],
        "9": ["9", "G"],
        "4": ["4", "A"],
        "A": ["A", "4"],
    }
    return mapping.get(ch, [ch])


def generate_code_candidates(code: str, limit: int = 20) -> list:
    pools = [expand_char_options(ch) for ch in code]
    all_codes = []

    for combo in product(*pools):
        cand = "".join(combo)
        if cand not in all_codes:
            all_codes.append(cand)
        if len(all_codes) >= limit:
            break

    return all_codes


def extract_captcha_bytes(page) -> bytes:
    imgs = page.locator("img")

    for i in range(imgs.count()):
        try:
            src = imgs.nth(i).get_attribute("src", timeout=1000)
            if src and src.startswith("data:image"):
                return base64.b64decode(src.split(",", 1)[1])
        except Exception:
            pass

    raise RuntimeError("未找到验证码图片")


def build_variants(img_bytes: bytes) -> list:
    img = Image.open(io.BytesIO(img_bytes)).convert("L")
    img = ImageOps.autocontrast(img)

    variants = [
        ("base_x3", img.resize((img.width * 3, img.height * 3))),
        ("base_x4", img.resize((img.width * 4, img.height * 4))),
    ]

    for threshold in [135, 145, 155, 165, 175, 185]:
        bw = img.point(lambda x, t=threshold: 255 if x > t else 0, mode="1")
        bw = bw.resize((bw.width * 3, bw.height * 3))
        variants.append((f"bw_{threshold}", bw))

    variants.append(("invert_x3", ImageOps.invert(img).resize((img.width * 3, img.height * 3))))
    variants.append(("sharp_x3", img.filter(ImageFilter.SHARPEN).resize((img.width * 3, img.height * 3))))
    variants.append(("median_x3", img.filter(ImageFilter.MedianFilter(size=3)).resize((img.width * 3, img.height * 3))))

    return variants


def solve_captcha_with_ddddocr(img_bytes: bytes) -> str:
    if not HAS_DDDDOCR:
        return ""

    try:
        ocr = ddddocr.DdddOcr(show_ad=False)
        return normalize_candidate(ocr.classification(img_bytes))[:4]
    except Exception as e:
        logger.warning(f"ddddocr 识别失败，回退 pytesseract: {e}")
        return ""


def solve_captcha_with_tesseract(img_bytes: bytes, attempt_no: int = 0) -> str:
    variants = build_variants(img_bytes)
    configs = [
        r"--psm 7 -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
        r"--psm 8 -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
        r"--psm 13 -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
    ]

    candidates = []
    raw_log = []

    for variant_name, variant in variants:
        for cfg in configs:
            raw = pytesseract.image_to_string(variant, config=cfg)
            cleaned = normalize_candidate(raw)
            raw_log.append(
                f"{variant_name} | {cfg} | "
                f"raw_length={len(raw)} | cleaned_length={len(cleaned)}"
            )
            if cleaned:
                candidates.append(cleaned)

    save_text(f"captcha_attempt_{attempt_no}_ocr.txt", "\n".join(raw_log))

    if not candidates:
        return ""

    candidates = sorted(candidates, key=score_candidate, reverse=True)
    return candidates[0][:4]


def solve_captcha(page, attempt_no: int = 0) -> str:
    img_bytes = extract_captcha_bytes(page)
    save_bytes(f"captcha_attempt_{attempt_no}.png", img_bytes)

    if HAS_DDDDOCR:
        result = solve_captcha_with_ddddocr(img_bytes)
        if len(result) == 4:
            save_text(
                f"captcha_attempt_{attempt_no}_ddddocr.txt",
                f"recognized_length={len(result)}",
            )
            return result

    return solve_captcha_with_tesseract(img_bytes, attempt_no=attempt_no)


def _optional_visible_auth_locator(page, selector: str):
    locator = page.locator(selector)
    for index in range(min(locator.count(), 8)):
        candidate = locator.nth(index)
        try:
            if candidate.is_visible(timeout=500):
                return candidate
        except Exception:
            continue
    return None


def _first_visible_auth_locator(page, selector: str, description: str):
    candidate = _optional_visible_auth_locator(page, selector)
    if candidate is not None:
        return candidate
    raise RuntimeError(f"未找到可见的{description}")


def extract_password_captcha_bytes(page) -> tuple[bytes, object]:
    image = _first_visible_auth_locator(
        page,
        PASSWORD_CAPTCHA_IMAGE_SELECTOR,
        "图片验证码",
    )
    try:
        content = image.screenshot(type="png")
    except Exception:
        src = image.get_attribute("src", timeout=1_000) or ""
        if not src.startswith("data:image") or "," not in src:
            raise RuntimeError("图片验证码无法安全截取")
        content = base64.b64decode(src.split(",", 1)[1])
    if not content:
        raise RuntimeError("图片验证码内容为空")
    return content, image


def solve_password_captcha_safely(img_bytes: bytes) -> str:
    candidate = solve_captcha_with_ddddocr(img_bytes)
    if len(candidate) == 4:
        return candidate

    configs = (
        r"--psm 7 -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
        r"--psm 8 -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
        r"--psm 13 -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
    )
    candidates: list[str] = []
    for _variant_name, variant in build_variants(img_bytes):
        for config in configs:
            try:
                raw = pytesseract.image_to_string(variant, config=config)
            except Exception:
                continue
            normalized = normalize_candidate(raw)
            if len(normalized) == 4:
                candidates.append(normalized)
    if not candidates:
        return ""
    return sorted(candidates, key=score_candidate, reverse=True)[0]


def _password_credentials_from_environment() -> tuple[str, str]:
    username = (
        os.environ.get("CREW_USERNAME", "").strip()
        or os.environ.get("USERNAME", "").strip()
    )
    password = (
        os.environ.get("CREW_PASSWORD", "")
        or os.environ.get("PASSWORD", "")
    )
    return username, password


def _clear_password_captcha_fields(page) -> None:
    for selector in (
        PASSWORD_USERNAME_SELECTOR,
        PASSWORD_INPUT_SELECTOR,
        PASSWORD_CAPTCHA_INPUT_SELECTOR,
    ):
        try:
            locator = page.locator(selector)
            for index in range(min(locator.count(), 8)):
                candidate = locator.nth(index)
                try:
                    if candidate.is_visible(timeout=200):
                        candidate.fill("")
                except Exception:
                    continue
        except Exception:
            continue


def _save_safe_password_captcha_diagnostic(page) -> None:
    configured = os.environ.get(
        AUTH_PASSWORD_SCREENSHOT_PATH_ENV,
        "",
    ).strip()
    if not configured:
        return
    _clear_password_captcha_fields(page)
    path = Path(configured)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(path), full_page=True)
        print("PASSWORD_CAPTCHA_DIAGNOSTIC_SAVED", flush=True)
    except Exception:
        print("PASSWORD_CAPTCHA_DIAGNOSTIC_SAVE_FAILED", flush=True)


def _safe_dom_token(value: object, *, max_length: int = 80) -> str:
    normalized = re.sub(
        r"[^A-Za-z0-9_.:-]+",
        "_",
        str(value or "").strip(),
    ).strip("_")
    return normalized[:max_length]


def _safe_auth_url(value: object) -> str:
    try:
        parsed = urlsplit(str(value or ""))
    except Exception:
        return ""
    path = parsed.path or "/"
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}{path}"
    if not parsed.scheme and not parsed.netloc:
        return path
    return ""


def _safe_element_attribute(element, name: str) -> str:
    try:
        value = element.get_attribute(name, timeout=500)
    except Exception:
        return ""
    return str(value or "")


def _safe_element_evaluate(element, script: str, argument=None):
    try:
        if argument is None:
            return element.evaluate(script)
        return element.evaluate(script, argument)
    except Exception:
        return ""


def _matched_password_submit_selector(element) -> str:
    for selector in PASSWORD_LOGIN_BUTTON_CANDIDATES:
        matched = _safe_element_evaluate(
            element,
            "(element, selector) => element.matches(selector)",
            selector,
        )
        if matched is True:
            return selector
    if _safe_element_attribute(element, "id") == "loginBtn1":
        return "#loginBtn1"
    form_id = str(
        _safe_element_evaluate(
            element,
            "element => { const form = element.form || "
            "element.closest('form'); return form ? form.id : ''; }",
        )
        or ""
    )
    tag = str(
        _safe_element_evaluate(
            element,
            "element => element.tagName ? element.tagName.toLowerCase() : ''",
        )
        or ""
    ).lower()
    element_type = _safe_element_attribute(element, "type").lower()
    if form_id == "logincontentFm1" and element_type == "submit":
        if tag == "button":
            return "#logincontentFm1 button[type='submit']"
        if tag == "input":
            return "#logincontentFm1 input[type='submit']"
    try:
        text = " ".join(str(element.inner_text(timeout=500)).split())
    except Exception:
        text = ""
    value = _safe_element_attribute(element, "value")
    if form_id == "logincontentFm1" and tag == "button":
        if "登录" in text:
            return "#logincontentFm1 button:has-text('登录')"
        if "login" in text.lower():
            return "#logincontentFm1 button:has-text('Login')"
    if (
        form_id == "logincontentFm1"
        and tag == "input"
        and element_type == "button"
    ):
        if "登录" in value:
            return "#logincontentFm1 input[type='button'][value*='登录']"
        if value == "Login":
            return "#logincontentFm1 input[type='button'][value='Login']"
    return "UNKNOWN_SCOPED_PASSWORD_SUBMIT"


def _password_submit_safe_details(element) -> dict:
    tag = _safe_dom_token(
        _safe_element_evaluate(
            element,
            "element => element.tagName ? element.tagName.toLowerCase() : ''",
        )
    ).lower()
    form_id = _safe_dom_token(
        _safe_element_evaluate(
            element,
            "element => { const form = element.form || "
            "element.closest('form'); return form ? form.id : ''; }",
        )
    )
    form_action = _safe_auth_url(
        _safe_element_evaluate(
            element,
            "element => { const form = element.form || "
            "element.closest('form'); return form ? "
            "(form.getAttribute('action') || form.action || '') : ''; }",
        )
    )
    form_method = _safe_dom_token(
        _safe_element_evaluate(
            element,
            "element => { const form = element.form || "
            "element.closest('form'); return form ? "
            "(form.getAttribute('method') || form.method || '') : ''; }",
        )
    ).upper()
    try:
        visible = bool(element.is_visible(timeout=500))
    except Exception:
        visible = False
    try:
        enabled = bool(element.is_enabled(timeout=500))
    except Exception:
        enabled = False
    return {
        "selector": _matched_password_submit_selector(element),
        "tag": tag,
        "id": _safe_dom_token(_safe_element_attribute(element, "id")),
        "type": _safe_dom_token(
            _safe_element_attribute(element, "type")
        ).lower(),
        "name": _safe_dom_token(_safe_element_attribute(element, "name")),
        "form_id": form_id,
        "form_action": form_action,
        "form_method": form_method,
        "visible": visible,
        "enabled": enabled,
    }


def _emit_password_submit_details(details: dict) -> None:
    print(
        f"PASSWORD_SUBMIT_SELECTOR={details.get('selector', '')}",
        flush=True,
    )
    for key in ("tag", "id", "type", "name", "form_id"):
        print(
            f"PASSWORD_SUBMIT_{key.upper()}={details.get(key, '')}",
            flush=True,
        )
    print(
        f"PASSWORD_SUBMIT_VISIBLE="
        f"{'true' if details.get('visible') else 'false'}",
        flush=True,
    )
    print(
        f"PASSWORD_SUBMIT_ENABLED="
        f"{'true' if details.get('enabled') else 'false'}",
        flush=True,
    )
    print(f"PASSWORD_FORM_ID={details.get('form_id', '')}", flush=True)
    print(
        f"PASSWORD_FORM_ACTION={details.get('form_action', '')}",
        flush=True,
    )
    print(
        f"PASSWORD_FORM_METHOD={details.get('form_method', '')}",
        flush=True,
    )


def _filled_field_length(field) -> int:
    try:
        value = field.input_value(timeout=1_000)
    except Exception:
        value = _safe_element_evaluate(field, "element => element.value || ''")
    return len(str(value or ""))


def _record_password_credential_fill_state(
    diagnostic: dict | None,
    username_field,
    password_field,
) -> bool:
    username_length = _filled_field_length(username_field)
    password_length = _filled_field_length(password_field)
    details = {
        "username_filled": username_length > 0,
        "username_length": username_length,
        "password_filled": password_length > 0,
        "password_length": password_length,
    }
    if diagnostic is not None:
        diagnostic["password_credentials"] = details
    print(
        "PASSWORD_USERNAME_FILLED="
        + ("true" if details["username_filled"] else "false"),
        flush=True,
    )
    print(f"PASSWORD_USERNAME_LENGTH={username_length}", flush=True)
    print(
        "PASSWORD_PASSWORD_FILLED="
        + ("true" if details["password_filled"] else "false"),
        flush=True,
    )
    print(f"PASSWORD_PASSWORD_LENGTH={password_length}", flush=True)
    return bool(details["username_filled"] and details["password_filled"])


def _network_property(value: object, name: str, default=""):
    try:
        result = getattr(value, name)
        return result() if callable(result) else result
    except Exception:
        return default


def _safe_password_network_event(request) -> dict | None:
    method = _safe_dom_token(_network_property(request, "method")).upper()
    try:
        parsed = urlsplit(str(_network_property(request, "url")))
    except Exception:
        return None
    host = parsed.hostname.lower() if parsed.hostname else ""
    if host not in PASSWORD_LOGIN_NETWORK_HOSTS:
        return None
    resource_type = str(
        _network_property(request, "resource_type", "")
    ).lower()
    if method != "POST" and resource_type != "document":
        return None
    return {
        "method": method,
        "host": host,
        "path": parsed.path or "/",
        "response_status": 0,
    }


def _start_password_login_network_capture(page) -> dict:
    state = {
        "events": [],
        "request_events": {},
        "request_handler": None,
        "response_handler": None,
        "listening": False,
    }

    def on_request(request) -> None:
        event = _safe_password_network_event(request)
        if event is None or len(state["events"]) >= 20:
            return
        state["events"].append(event)
        state["request_events"][id(request)] = event

    def on_response(response) -> None:
        request = _network_property(response, "request", None)
        if request is None:
            return
        event = state["request_events"].get(id(request))
        if event is None:
            event = _safe_password_network_event(request)
            if event is None or len(state["events"]) >= 20:
                return
            state["events"].append(event)
            state["request_events"][id(request)] = event
        try:
            event["response_status"] = max(
                0,
                min(599, int(_network_property(response, "status", 0))),
            )
        except (TypeError, ValueError):
            event["response_status"] = 0

    state["request_handler"] = on_request
    state["response_handler"] = on_response
    try:
        page.on("request", on_request)
        page.on("response", on_response)
        state["listening"] = True
    except Exception:
        state["listening"] = False
    return state


def _stop_password_login_network_capture(page, state: dict) -> dict:
    if state.get("listening"):
        for event_name, handler_key in (
            ("request", "request_handler"),
            ("response", "response_handler"),
        ):
            try:
                page.off(event_name, state.get(handler_key))
            except Exception:
                pass
    events = [dict(item) for item in state.get("events", ())]
    primary = next(
        (item for item in events if item.get("method") == "POST"),
        None,
    )
    return {
        "submit": primary is not None,
        "request_method": primary.get("method", "") if primary else "",
        "request_host": primary.get("host", "") if primary else "",
        "request_path": primary.get("path", "") if primary else "",
        "response_status": (
            int(primary.get("response_status", 0)) if primary else 0
        ),
        "events": events,
    }


def _emit_password_login_network_summary(
    summary: dict,
    diagnostic: dict | None,
) -> None:
    if diagnostic is not None:
        diagnostic["password_login_network"] = summary
    print(
        "PASSWORD_LOGIN_NETWORK_SUBMIT="
        + ("true" if summary.get("submit") else "false"),
        flush=True,
    )
    print(
        f"PASSWORD_LOGIN_REQUEST_METHOD="
        f"{summary.get('request_method', '')}",
        flush=True,
    )
    print(
        f"PASSWORD_LOGIN_REQUEST_HOST={summary.get('request_host', '')}",
        flush=True,
    )
    print(
        f"PASSWORD_LOGIN_REQUEST_PATH={summary.get('request_path', '')}",
        flush=True,
    )
    print(
        f"PASSWORD_LOGIN_RESPONSE_STATUS="
        f"{summary.get('response_status', 0)}",
        flush=True,
    )
    for event in summary.get("events", ()):
        print(
            "PASSWORD_LOGIN_NETWORK_EVENT="
            + json.dumps(
                event,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ),
            flush=True,
        )


def _safe_visible_password_login_error(
    page,
    *,
    secrets: tuple[str, ...] = (),
) -> str:
    error = _optional_visible_auth_locator(page, PASSWORD_LOGIN_ERROR_SELECTOR)
    if error is None:
        return "NONE"
    try:
        text = " ".join(str(error.inner_text(timeout=500)).split())
    except Exception:
        return "NONE"
    for secret in secrets:
        if len(secret) >= 3:
            text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()
    return text[:100] or "NONE"


def _password_post_click_snapshot(page, label: str) -> dict:
    snapshot = collect_safe_login_page_snapshot(page)
    visible = snapshot.get("visible_elements", {})
    details = {
        "label": label,
        "url": _safe_auth_url(getattr(page, "url", "")),
        "qr_visible": bool(visible.get("qr_login_page")),
        "username_visible": bool(visible.get("username_field")),
        "password_visible": bool(visible.get("password_field")),
        "captcha_visible": bool(visible.get("image_captcha_field")),
        "otp_visible": bool(visible.get("otp_field")),
        "mission_visible": bool(visible.get("mission_area")),
        "slider_visible": bool(visible.get("slider")),
    }
    print(f"PASSWORD_POST_CLICK_{label}_URL={details['url']}", flush=True)
    for key in (
        "qr_visible",
        "username_visible",
        "password_visible",
        "captcha_visible",
        "otp_visible",
        "mission_visible",
        "slider_visible",
    ):
        print(
            f"PASSWORD_POST_CLICK_{label}_{key.upper()}="
            + ("true" if details[key] else "false"),
            flush=True,
        )
    return details


def _collect_password_post_click_diagnostics(
    page,
    *,
    secrets: tuple[str, ...],
    diagnostic: dict | None,
) -> tuple[list[dict], str]:
    snapshots: list[dict] = []
    visible_error = "NONE"
    for delay_ms, label in zip(
        PASSWORD_POST_CLICK_DELAYS_MS,
        PASSWORD_POST_CLICK_LABELS,
    ):
        try:
            page.wait_for_timeout(delay_ms)
        except Exception:
            pass
        snapshots.append(_password_post_click_snapshot(page, label))
        current_error = _safe_visible_password_login_error(
            page,
            secrets=secrets,
        )
        if current_error != "NONE":
            visible_error = current_error
    print(f"PASSWORD_LOGIN_VISIBLE_ERROR={visible_error}", flush=True)
    if diagnostic is not None:
        diagnostic["password_post_click_snapshots"] = snapshots
        diagnostic["password_login_visible_error"] = visible_error
    return snapshots, visible_error


def _wait_for_password_network_capture_tail(page) -> None:
    try:
        page.wait_for_timeout(PASSWORD_LOGIN_NETWORK_CAPTURE_TAIL_MS)
    except Exception:
        pass


def _password_login_failure_reason(
    network: dict,
    snapshots: list[dict],
    visible_error: str,
) -> str:
    if not network.get("submit"):
        return "NO_NETWORK_SUBMIT"
    if visible_error != "NONE" and re.search(
        r"(?:用户名|账号|账户|密码|username|password|credential)"
        r".{0,24}(?:错误|不正确|失败|无效|锁定|禁用|incorrect|invalid|locked)",
        visible_error,
        flags=re.IGNORECASE,
    ):
        return "CREDENTIAL_REJECTED"
    if any(
        item.get("captcha_visible")
        or item.get("otp_visible")
        or item.get("slider_visible")
        for item in snapshots
    ):
        return "ADDITIONAL_VERIFICATION"
    if snapshots and snapshots[-1].get("qr_visible"):
        return "RETURNED_TO_QR"
    return "UNKNOWN"


def _record_password_login_failure_reason(
    diagnostic: dict | None,
    reason: str,
) -> None:
    safe_reason = _safe_auth_failure_reason(reason) or "UNKNOWN"
    if diagnostic is not None:
        diagnostic["password_login_failure_reason"] = safe_reason
    print(f"PASSWORD_LOGIN_FAILURE_REASON={safe_reason}", flush=True)


def attempt_cloud_password_captcha_login(
    page,
    *,
    max_attempts: int = PASSWORD_CAPTCHA_MAX_ATTEMPTS,
    diagnostic: dict | None = None,
) -> AuthObservation:
    if max_attempts != PASSWORD_CAPTCHA_MAX_ATTEMPTS:
        raise ValueError("账号密码图片验证码登录必须固定最多尝试3次")

    username, password = _password_credentials_from_environment()
    if not username or not password:
        logger.error("PASSWORD_CAPTCHA_CONFIGURATION_MISSING")
        missing_details = {
            "username_filled": False,
            "username_length": 0,
            "password_filled": False,
            "password_length": 0,
        }
        if diagnostic is not None:
            diagnostic["password_credentials"] = missing_details
        print("PASSWORD_USERNAME_FILLED=false", flush=True)
        print("PASSWORD_USERNAME_LENGTH=0", flush=True)
        print("PASSWORD_PASSWORD_FILLED=false", flush=True)
        print("PASSWORD_PASSWORD_LENGTH=0", flush=True)
        _record_password_login_failure_reason(
            diagnostic,
            "PASSWORD_CREDENTIALS_MISSING",
        )
        _save_safe_password_captcha_diagnostic(page)
        return AuthObservation(
            AuthStatus.LOGIN_REQUIRED_PASSWORD_CAPTCHA_FAILED,
            AuthSignals(password_captcha_form=True, login_url_hint=True),
        )

    captcha_attempts = 0
    direct_login_attempted = False
    last_failure_reason = "UNKNOWN"
    while True:
        network_state = None
        network_summary = {
            "submit": False,
            "request_method": "",
            "request_host": "",
            "request_path": "",
            "response_status": 0,
            "events": [],
        }
        snapshots: list[dict] = []
        visible_error = "NONE"
        captcha = ""
        network_emitted = False
        click_sent = False
        try:
            username_field = _first_visible_auth_locator(
                page,
                PASSWORD_USERNAME_SELECTOR,
                "账号输入框",
            )
            password_field = _first_visible_auth_locator(
                page,
                PASSWORD_INPUT_SELECTOR,
                "密码输入框",
            )
            captcha_field = _optional_visible_auth_locator(
                page,
                PASSWORD_CAPTCHA_INPUT_SELECTOR,
            )
            username_field.fill(username)
            password_field.fill(password)
            if not _record_password_credential_fill_state(
                diagnostic,
                username_field,
                password_field,
            ):
                last_failure_reason = "PASSWORD_CREDENTIALS_MISSING"
                _record_password_login_failure_reason(
                    diagnostic,
                    last_failure_reason,
                )
                break

            captcha_image = None
            if captcha_field is not None:
                if captcha_attempts >= max_attempts:
                    break
                captcha_attempts += 1
                logger.info(
                    "PASSWORD_CAPTCHA_ATTEMPT=%d CAPTCHA_PRESENT=true",
                    captcha_attempts,
                )
                captcha_bytes, captcha_image = (
                    extract_password_captcha_bytes(page)
                )
                captcha = solve_password_captcha_safely(captcha_bytes)
                if len(captcha) != 4:
                    logger.warning(
                        "PASSWORD_CAPTCHA_OCR_FAILED ATTEMPT=%d",
                        captcha_attempts,
                    )
                    try:
                        captcha_image.click(timeout=2_000)
                    except Exception:
                        pass
                    if captcha_attempts < max_attempts:
                        continue
                    break
                captcha_field.fill(captcha)
            else:
                if direct_login_attempted:
                    break
                direct_login_attempted = True
                logger.info(
                    "PASSWORD_LOGIN_ATTEMPT=1 CAPTCHA_PRESENT=false"
                )

            submit = _first_visible_auth_locator(
                page,
                PASSWORD_LOGIN_BUTTON_SELECTOR,
                "账号密码登录按钮",
            )
            submit_details = _password_submit_safe_details(submit)
            if diagnostic is not None:
                diagnostic["password_submit"] = submit_details
            _emit_password_submit_details(submit_details)

            network_state = _start_password_login_network_capture(page)
            click_sent = True
            submit.click(timeout=10_000)
            snapshots, visible_error = (
                _collect_password_post_click_diagnostics(
                    page,
                    secrets=(username, password, captcha),
                    diagnostic=diagnostic,
                )
            )
            _wait_for_password_network_capture_tail(page)
            network_summary = _stop_password_login_network_capture(
                page,
                network_state,
            )
            _emit_password_login_network_summary(
                network_summary,
                diagnostic,
            )
            network_emitted = True
            try:
                page.wait_for_load_state(
                    "domcontentloaded",
                    timeout=10_000,
                )
            except Exception:
                pass
            try:
                page.wait_for_timeout(1_000)
            except Exception:
                pass
            observation = navigate_and_probe(page, MISSION_URL)
            if observation.status == AuthStatus.AUTHENTICATED:
                logger.info("PASSWORD_CAPTCHA_LOGIN=AUTHENTICATED")
                return observation
            if observation.status == AuthStatus.NETWORK_OR_SITE_ERROR:
                return observation
            if observation.status == AuthStatus.LOGIN_REQUIRED_DYNAMIC_OTP:
                return observation
            if observation.status == AuthStatus.LOGIN_REQUIRED_PASSWORD_CAPTCHA:
                last_failure_reason = _password_login_failure_reason(
                    network_summary,
                    snapshots,
                    visible_error,
                )
                _record_password_login_failure_reason(
                    diagnostic,
                    last_failure_reason,
                )
                if _optional_visible_auth_locator(
                    page,
                    PASSWORD_CAPTCHA_INPUT_SELECTOR,
                ) is not None:
                    continue
                break
            if not is_login_required_status(observation.status):
                return observation
        except Exception as exc:
            if network_state is not None and not network_emitted:
                if click_sent and not snapshots:
                    snapshots, visible_error = (
                        _collect_password_post_click_diagnostics(
                            page,
                            secrets=(username, password, captcha),
                            diagnostic=diagnostic,
                        )
                    )
                    _wait_for_password_network_capture_tail(page)
                network_summary = _stop_password_login_network_capture(
                    page,
                    network_state,
                )
                _emit_password_login_network_summary(
                    network_summary,
                    diagnostic,
                )
            last_failure_reason = _password_login_failure_reason(
                network_summary,
                snapshots,
                visible_error,
            )
            _record_password_login_failure_reason(
                diagnostic,
                last_failure_reason,
            )
            logger.warning(
                "PASSWORD_LOGIN_ATTEMPT_FAILED CAPTCHA_ATTEMPTS=%d ERROR=%s",
                captcha_attempts,
                type(exc).__name__,
            )
            if captcha_attempts >= max_attempts or direct_login_attempted:
                break

    if diagnostic is not None and not diagnostic.get(
        "password_login_failure_reason"
    ):
        _record_password_login_failure_reason(
            diagnostic,
            last_failure_reason,
        )
    _save_safe_password_captcha_diagnostic(page)
    return AuthObservation(
        AuthStatus.LOGIN_REQUIRED_PASSWORD_CAPTCHA_FAILED,
        AuthSignals(password_captcha_form=True, login_url_hint=True),
    )


def fill_login_form(page, code: str):
    inputs = page.locator("input")

    if inputs.count() < 3:
        raise RuntimeError("登录页输入框数量异常")

    inputs.nth(0).fill(USERNAME)
    inputs.nth(1).fill(PASSWORD)
    inputs.nth(2).fill(code)


def login(page, max_retries: int = 10):
    for attempt in range(1, max_retries + 1):
        try:
            logger.info(f"登录尝试 {attempt}/{max_retries}")
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=90000)
            random_like_wait(page, 4500, 1200)
            save_page_screenshot(page, f"login_page_{attempt}.png")
            save_text(f"login_page_{attempt}.txt", page_text(page))
        except Exception as e:
            logger.error(f"登录页加载失败: {e}")
            if attempt == max_retries:
                raise
            continue

        best_code = solve_captcha(page, attempt_no=attempt)

        if len(best_code) != 4:
            continue

        candidates = generate_code_candidates(best_code, limit=20)
        save_text(
            f"login_attempt_{attempt}_candidates.txt",
            f"candidate_count={len(candidates)}",
        )

        for idx, cand in enumerate(candidates, start=1):
            try:
                fill_login_form(page, cand)

                try:
                    page.locator("text=Login").first.click(timeout=3000)
                except Exception:
                    try:
                        page.locator("button").first.click(timeout=3000)
                    except Exception:
                        page.keyboard.press("Enter")

                random_like_wait(page, 4200, 900)

                body_text = page_text(page)

                save_page_screenshot(
                    page,
                    f"login_attempt_{attempt}_{idx}.png",
                )
                save_text(f"login_attempt_{attempt}_{idx}.txt", body_text)

                if ("统一认证中心" not in body_text) and ("Login" not in body_text):
                    logger.info("登录成功")
                    return

                try:
                    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=90000)
                    random_like_wait(page, 2200, 700)
                except Exception:
                    pass

            except Exception as e:
                logger.error("验证码尝试失败: %s", type(e).__name__)

    raise RuntimeError("多次尝试后仍无法登录")


def _is_mission_url(url: str) -> bool:
    try:
        current = urlsplit(url)
        target = urlsplit(MISSION_URL)
        return (
            current.netloc.lower() == target.netloc.lower()
            and current.path.rstrip("/") == target.path.rstrip("/")
        )
    except Exception:
        return False


def _mission_content_loaded(page) -> bool:
    return re.search(r"\d{2}月\d{2}日\s*周.", page_text(page)) is not None


def _navigation_was_interrupted(exc: Exception) -> bool:
    message = str(exc).lower()
    return (
        "interrupted by another navigation" in message
        or "another navigation started" in message
    )


def _wait_for_current_navigation(
    page,
    *,
    timeout_ms: int = 5000,
) -> None:
    """Give an active SSO navigation time to finish without requiring idleness."""
    try:
        page.wait_for_load_state(
            "domcontentloaded",
            timeout=timeout_ms,
        )
    except Exception as exc:
        message = str(exc).lower()
        if (
            "net::err_" in message
            or "connection reset" in message
            or "name_not_resolved" in message
        ):
            raise RuntimeError("登录后的页面发生明确网络错误") from exc
        logger.info("页面仍有后台活动，直接按当前可见任务内容继续判断")


def _wait_for_mission_content(page, *, timeout_ms: int = 15000) -> None:
    checks = max(1, timeout_ms // 500)
    clicked_mission_tab = False

    for _ in range(checks):
        body_text = page_text(page)
        if re.search(r"\d{2}月\d{2}日\s*周.", body_text):
            logger.info("任务页面已加载")
            return

        if "我的任务" in body_text and not clicked_mission_tab:
            try:
                page.locator("text=我的任务").first.click(timeout=5000)
                clicked_mission_tab = True
            except Exception:
                pass

        page.wait_for_timeout(500)

    raise RuntimeError("任务页已打开，但真实任务内容未加载")


MISSION_DAY_HEADER_PATTERN = re.compile(
    r"\d{2}月\d{2}日\s*周[一二三四五六日天]"
)


def _wait_for_mission_day_list(page, timeout_ms: int = 15000) -> bool:
    poll_ms = 250
    for _ in range((timeout_ms // poll_ms) + 1):
        if (
            _is_mission_url(page.url)
            and MISSION_DAY_HEADER_PATTERN.search(page_text(page))
        ):
            return True
        page.wait_for_timeout(poll_ms)
    return False


def _wait_for_mission_url(page, timeout_ms: int = 15000) -> bool:
    poll_ms = 250
    for _ in range((timeout_ms // poll_ms) + 1):
        if _is_mission_url(page.url):
            return True
        page.wait_for_timeout(poll_ms)
    return False


def _top_visible_mission_navigation(page):
    candidates = page.get_by_text("我的任务", exact=True)
    visible = []
    for index in range(candidates.count()):
        candidate = candidates.nth(index)
        if not candidate.is_visible():
            continue
        box = candidate.bounding_box()
        if box and box["width"] > 0 and box["height"] > 0:
            visible.append((box["y"], candidate))
    if not visible:
        raise RuntimeError("首页未找到可见的“我的任务”顶部导航")
    return min(visible, key=lambda item: item[0])[1]


def open_mission_page(page):
    if _is_mission_url(page.url) and _wait_for_mission_day_list(page):
        logger.info("任务列表已加载")
        return

    last_error = None
    for attempt in range(1, 4):
        try:
            logger.info(f"从首页打开任务列表，尝试 {attempt}/3")
            if not _is_mission_url(page.url):
                navigation = _top_visible_mission_navigation(page)
                navigation.scroll_into_view_if_needed()
                navigation.click(timeout=5000)
                if not _wait_for_mission_url(page):
                    last_error = RuntimeError(
                        "点击“我的任务”后 URL 未进入任务页"
                    )
                    continue
            if _wait_for_mission_day_list(page):
                logger.info("任务列表已加载")
                return
            last_error = RuntimeError("点击“我的任务”后未出现日期任务列表")
        except Exception as error:
            last_error = error
            logger.error(
                "打开任务列表失败（%s）：%s",
                type(error).__name__,
                safe_exception_message(error),
            )

    if last_error is not None:
        raise RuntimeError(
            f"未能进入任务列表页：{safe_exception_message(last_error)}"
        ) from last_error
    raise RuntimeError("未能进入任务列表页")


def get_day_headers(page) -> list:
    text = page_text(page)
    headers = []

    for line in text.splitlines():
        line = normalize_text(line)
        m = re.match(r"^(\d{2}月\d{2}日\s*周.)", line)
        if m:
            headers.append(m.group(1))

    seen = set()
    out = []

    for h in headers:
        if h not in seen:
            seen.add(h)
            out.append(h)

    return out


def get_load_more_labels(page) -> list:
    text = page_text(page)
    labels = []

    for line in text.splitlines():
        line = normalize_text(line)
        if "查看更多" in line:
            labels.append(line)

    return labels


def click_load_more(page) -> bool:
    try:
        loc = page.locator("text=查看更多")
        count = loc.count()

        if count == 0:
            return False

        target = loc.nth(count - 1)

        try:
            target.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass

        random_like_wait(page, 500, 300)
        target.click(timeout=4000)
        random_like_wait(page, 1800, 900)
        return True

    except Exception as e:
        logger.info(f"点击查看更多失败: {e}")
        return False


def load_all_visible_tasks(page, max_rounds: int = LOAD_MORE_MAX_ROUNDS):
    prev_signature = None

    for round_no in range(1, max_rounds + 1):
        headers_before = get_day_headers(page)
        more_before = get_load_more_labels(page)

        save_text(f"load_round_{round_no}_headers_before.txt", "\n".join(headers_before))
        save_text(f"load_round_{round_no}_more_before.txt", "\n".join(more_before))

        logger.info(
            f"第 {round_no} 轮加载前：日期头 {len(headers_before)} 个，查看更多 {len(more_before)} 个"
        )

        signature_before = (
            len(headers_before),
            tuple(headers_before[-10:]),
            len(more_before),
            tuple(more_before[-5:]),
        )

        if not more_before:
            logger.info("没有查看更多了")
            return

        if not click_load_more(page):
            logger.info("查看更多无法继续点击")
            return

        headers_after = get_day_headers(page)
        more_after = get_load_more_labels(page)

        save_text(f"load_round_{round_no}_headers_after.txt", "\n".join(headers_after))
        save_text(f"load_round_{round_no}_more_after.txt", "\n".join(more_after))

        logger.info(
            f"第 {round_no} 轮加载后：日期头 {len(headers_after)} 个，查看更多 {len(more_after)} 个"
        )

        signature_after = (
            len(headers_after),
            tuple(headers_after[-10:]),
            len(more_after),
            tuple(more_after[-5:]),
        )

        if signature_after == signature_before or signature_after == prev_signature:
            logger.info("点了查看更多但页面签名没继续变化，停止扩展")
            return

        prev_signature = signature_after


def inspect_day_detail_panel(page, header: str) -> dict:
    """Return a safe DOM snapshot for one date without changing toggle state."""
    try:
        result = page.evaluate(
            """
            (header) => {
                function norm(value) {
                    return String(value || "")
                        .replace(/\\u00a0/g, " ")
                        .replace(/[ \\t]+/g, " ")
                        .replace(/\\r/g, "")
                        .trim();
                }

                function visible(element) {
                    if (!element) return false;
                    const style = window.getComputedStyle(element);
                    const rect = element.getBoundingClientRect();
                    return style.display !== "none"
                        && style.visibility !== "hidden"
                        && Number(style.opacity) !== 0
                        && rect.width > 0
                        && rect.height > 0;
                }

                function collectRouteHints(card) {
                    const routeName = /(?:route|origin|destination|departure|arrival|airport|station|(?:^|[-_\\s])(?:from|to|dep|arr)(?:$|[-_\\s])|航线|出发|起飞|始发|到达|目的)/i;
                    const routeLabel = /^(?:航线|出发站|到达站|起飞机场|到达机场|始发站|目的站|始发|到达|出发|目的地)$/;
                    const fields = [];
                    const leafTexts = [];
                    const seenFields = new Set();
                    const seenLeaves = new Set();

                    function addField(label, value) {
                        label = norm(label);
                        value = norm(value);
                        if (!value || value.length > 160) return;
                        const key = `${label}=${value}`;
                        if (seenFields.has(key)) return;
                        seenFields.add(key);
                        fields.push({label, value});
                    }

                    for (const element of Array.from(card.querySelectorAll("*"))) {
                        if (!visible(element)) continue;
                        const text = norm(element.innerText || element.textContent);
                        const visibleChildren = Array.from(element.children || []).filter(visible);
                        if (text && text.length <= 80 && visibleChildren.length === 0 && !seenLeaves.has(text)) {
                            seenLeaves.add(text);
                            leafTexts.push(text);
                        }

                        const identifier = [
                            element.id,
                            element.className,
                            element.getAttribute("name"),
                            element.getAttribute("data-field"),
                            element.getAttribute("data-name"),
                            element.getAttribute("data-type")
                        ].map(norm).filter(Boolean).join(" ");
                        if (routeName.test(identifier)) {
                            addField(identifier, text);
                            addField(identifier, element.getAttribute("title"));
                            addField(identifier, element.getAttribute("aria-label"));
                            for (const attribute of Array.from(element.attributes || [])) {
                                if (routeName.test(attribute.name)) {
                                    addField(attribute.name, attribute.value);
                                }
                            }
                        }

                        if (routeLabel.test(text)) {
                            const sibling = element.nextElementSibling;
                            if (sibling && visible(sibling)) {
                                addField(text, sibling.innerText || sibling.textContent);
                            }
                            const parent = element.parentElement;
                            if (parent && visible(parent)) {
                                addField(text, parent.innerText || parent.textContent);
                            }
                        }
                    }
                    return {fields, leafTexts};
                }

                const rows = Array.from(document.querySelectorAll(".cal_outlist"));
                const row = rows.find((candidate) => {
                    const head = candidate.querySelector(".cal-head");
                    return visible(head) && norm(head.innerText || head.textContent).startsWith(header);
                });

                if (!row) {
                    return {
                        state: "DATE_NOT_FOUND",
                        date_selected: false,
                        detail_visible: false,
                        toggle_found: false,
                        cards: []
                    };
                }

                const detail = row.querySelector(".cal-cnt");
                const toggle = row.querySelector(".cal-head > i, .cal-head [aria-expanded]");
                const expectedFlights = Array.from(
                    new Set((norm(row.textContent).match(/9C\\d{3,4}[A-Z]?/g) || []))
                );
                const selectedClasses = `${row.className || ""} ${(row.querySelector(".cal-head") || {}).className || ""}`;

                const localCards = Array.from(row.querySelectorAll(".cal-schedule"));
                const dateMatch = header.match(/(\\d{2})月(\\d{2})日/);
                const sourceDays = typeof vm !== 'undefined' && Array.isArray(vm.scheduleItems)
                    ? vm.scheduleItems.filter(d => dateMatch && String(d.dayDate || '').slice(5) === `${dateMatch[1]}-${dateMatch[2]}`) : [];
                const sourceTasks = sourceDays.length === 1 ? sourceDays[0].items : [];
                const independentCards = Array.from(document.querySelectorAll(".cal-schedule"))
                    .filter((card) => !row.contains(card))
                    .filter((card) => !card.closest('.cal_outlist'))
                    .filter(visible)
                    .filter((card) => {
                        if (!expectedFlights.length) return false;
                        const datedPanel = card.closest('[data-date]');
                        const panelId = (row.querySelector('[aria-controls]') || {}).getAttribute?.('aria-controls');
                        const selectedPanel = panelId ? document.getElementById(panelId) : null;
                        if (!(datedPanel && sourceDays.length === 1 && datedPanel.getAttribute('data-date') === sourceDays[0].dayDate)
                            && !(selectedPanel && selectedPanel.contains(card))) return false;
                        const text = norm(card.innerText || card.textContent);
                        const flight = (text.match(/9C\\d{3,4}[A-Z]?/) || [])[0];
                        const times = text.match(/(\\d{2}:\\d{2})\\s*[-~～—–]+\\s*(\\d{2}:\\d{2})/);
                        return times && sourceTasks.filter(task => task.info && task.info.flight
                            && task.info.flight.flightno === flight
                            && String(task.startDate).slice(11,16) === times[1]
                            && String(task.endDate).slice(11,16) === times[2]).length === 1;
                    });

                const seen = new Set();
                const cards = [];
                for (const [cardIndex, card] of [...localCards, ...independentCards].entries()) {
                    if (!visible(card)) continue;
                    const text = norm(card.innerText || card.textContent);
                    if (!text || seen.has(text)) continue;
                    seen.add(text);
                    const hints = collectRouteHints(card);
                    const peopleNodes = Array.from(card.querySelectorAll('p'))
                        .filter(p => p.querySelector('.icon-CP004, .icon-CP063, .icon-CP066'))
                        .flatMap(p => Array.from(p.querySelectorAll('a')).filter(visible))
                        .map(a => norm(a.innerText || a.textContent)).filter(Boolean);
                    const sourceKind = card.classList.contains('zw') ? 'positioning'
                        : card.classList.contains('hb') ? 'flight'
                        : card.classList.contains('xl') ? 'training' : '';
                    cards.push({
                        text,
                        card_index: cardIndex,
                        route_fields: hints.fields,
                        dom_leaf_texts: hints.leafTexts,
                        people_nodes: peopleNodes,
                        source_kind: sourceKind
                    });
                }

                const detailVisible = visible(detail);
                let state = "DATE_SELECTED";
                if (cards.length) {
                    state = "DETAIL_EXPANDED";
                } else if (detail && !detailVisible) {
                    state = "DETAIL_COLLAPSED";
                } else if (detailVisible) {
                    state = "DETAIL_EXPANDED";
                }

                return {
                    state,
                    date_selected: true,
                    detail_visible: detailVisible,
                    toggle_found: Boolean(toggle),
                    toggle_class: toggle ? String(toggle.className || "") : "",
                    toggle_aria_expanded: toggle ? toggle.getAttribute("aria-expanded") : null,
                    row_class: String(row.className || ""),
                    selected_class_hint: /(?:active|selected|current|open|expand)/i.test(selectedClasses),
                    expected_flights: expectedFlights,
                    source_tasks: sourceTasks,
                    cards
                };
            }
            """,
            header,
        )
    except Exception as error:
        logger.warning(
            "%s 详情面板状态读取失败（%s）：%s",
            header,
            type(error).__name__,
            safe_exception_message(error),
        )
        return {
            "state": "PAGE_READ_ERROR",
            "date_selected": False,
            "detail_visible": False,
            "toggle_found": False,
            "cards": [],
        }

    if not isinstance(result, dict):
        return {
            "state": "PAGE_READ_ERROR",
            "date_selected": False,
            "detail_visible": False,
            "toggle_found": False,
            "cards": [],
        }
    return result


def bind_card_task_source(card: dict, tasks: list, header: str) -> dict:
    """Bind only a unique same-date, same-flight/time source record; never by ordinal."""
    card = dict(card)
    if 'people_nodes' in card:
        card['people_nodes'] = [n for n in card['people_nodes'] if normalize_text(n).rstrip('：:') not in ROLE_WORDS]
    text = card.get('text', '')
    flight_no = extract_flight_no(text)
    start, end = extract_start_end_time(text)
    date_match = re.search(r'(\d{2})月(\d{2})日', header)
    matches = []
    for task in tasks:
        if not isinstance(task, dict) or not date_match:
            continue
        source_start, source_end = task.get('startDate', ''), task.get('endDate', '')
        if source_start[5:10] != f'{date_match[1]}-{date_match[2]}':
            continue
        info = task.get('info') or {}
        source_flight = info.get('flight') or {}
        if source_flight.get('flightno', '') != flight_no:
            continue
        if (source_start[11:16], source_end[11:16]) != (start, end) or not start or not end:
            continue
        matches.append(task)
    if len(matches) != 1:
        return card
    task = matches[0]
    kinds = {'航班':'flight', '置位':'positioning', '摆渡':'ferry', '训练':'training',
             '停飞':'stop', '考勤':'attendance', '待命':'standby'}
    if task.get('typeName') in kinds:
        card['source_kind'] = kinds[task['typeName']]
    info = task.get('info') or {}
    source_flight = info.get('flight')
    groups = ('flyers', 'stewards', 'follows') if source_flight is not None else ('trainees', 'teachers', 'inspectors')
    container = source_flight if source_flight is not None else info
    if not any(k in container for k in groups):
        return card
    people = []
    nodes = card.get('people_nodes') or []
    for group in groups:
        records = container.get(group) or []
        if isinstance(records, dict):
            records = records.values()
        for person in records:
            if not isinstance(person, dict):
                continue
            name = normalize_text(person.get('userName') or person.get('empname') or '')
            if not name:
                continue
            # Preserve the page's original radio/other tags without inferring rank.
            tagged = [node for node in nodes if normalize_text(ROLE_PAREN_RE.sub('', node)) == name]
            people.append(tagged[0] if len(tagged) == 1 else name)
    bases = lambda values: [normalize_text(ROLE_PAREN_RE.sub('', n)) for n in values]
    if all(name in bases(nodes) for name in bases(people)):
        # Independent same-card nodes retain both source order and original tags,
        # including additional people omitted from a partial JSON group.
        people = list(nodes)
    else:
        people.extend(node for node in nodes if normalize_text(ROLE_PAREN_RE.sub('', node)) not in bases(people))
    if people:
        card['source_people'] = people
    return card


def card_people(card: dict, fallback: list) -> list:
    for key in ('source_people', 'people_nodes'):
        if card.get(key):
            return list(dict.fromkeys(normalize_person_display_token(p) for p in card[key] if normalize_text(p)))
    return fallback


def get_selected_day_detail_cards(page, header: str) -> list:
    snapshot = inspect_day_detail_panel(page, header)
    cards = []
    for card in snapshot.get("cards") or []:
        text = normalize_text(card.get("text", "")) if isinstance(card, dict) else ""
        if text:
            normalized_card = {"text": text}
            for key in ("route_fields", "dom_leaf_texts", "card_index", "source_kind", "people_nodes"):
                if card.get(key) not in (None, [], ""):
                    normalized_card[key] = card.get(key)
            cards.append(bind_card_task_source(normalized_card, snapshot.get('source_tasks') or [], header))
    return cards


def click_day_toggle(page, header: str, strategy: int = 0) -> bool:
    """Click the real date toggle once, and only while detail is collapsed."""
    del strategy  # Compatibility with older callers; coordinate strategies are retired.
    before = inspect_day_detail_panel(page, header)
    if before.get("state") != DETAIL_COLLAPSED:
        logger.info(
            "%s toggle未点击：当前状态=%s",
            header,
            before.get("state", "UNKNOWN"),
        )
        return False

    try:
        rows = page.locator(".cal_outlist")
        for index in range(rows.count()):
            row = rows.nth(index)
            head = row.locator(".cal-head")
            if not head.count() or not head.first.is_visible():
                continue
            if not normalize_text(head.first.inner_text()).startswith(header):
                continue

            toggles = row.locator(".cal-head > i, .cal-head [aria-expanded]")
            for toggle_index in range(toggles.count()):
                toggle = toggles.nth(toggle_index)
                if not toggle.is_visible():
                    continue
                box = toggle.bounding_box()
                if not box or box.get("width", 0) <= 0 or box.get("height", 0) <= 0:
                    continue
                toggle.scroll_into_view_if_needed(timeout=5000)
                toggle.click(timeout=5000)
                logger.info("%s 状态=%s", header, CLICK_SENT)
                return True

        logger.warning("%s 已确认收起，但未找到可见toggle", header)
        return False
    except Exception as error:
        logger.warning(
            "%s toggle点击失败（%s）：%s",
            header,
            type(error).__name__,
            safe_exception_message(error),
        )
        return False


def expand_day(page, header: str, strategy: int = 0) -> bool:
    return click_day_toggle(page, header, strategy=strategy)


def collapse_day(page, header: str):
    """Legacy helper retained for compatibility; formal collection never calls it."""
    logger.info("%s 保持当前详情状态，不执行自动收起", header)


def get_day_block_by_body_text(page, header: str, next_header=None) -> str:
    try:
        body_text_all = normalize_text(page.locator("body").inner_text(timeout=8000))
    except Exception:
        body_text_all = normalize_text(page_text(page))

    start = body_text_all.find(header)

    if start == -1:
        return ""

    if next_header:
        end = body_text_all.find(next_header, start + len(header))
        if end != -1:
            return body_text_all[start:end].strip()

    remaining = body_text_all[start:]
    lines = remaining.splitlines()
    result_lines = []

    for line in lines:
        line_stripped = normalize_text(line)

        if "查看更多" in line_stripped and re.search(r"\d{4}-\d{2}-\d{2}", line_stripped):
            break

        if DAY_HEADER_RE.match(line_stripped) and line_stripped != header:
            break

        result_lines.append(line)

    return "\n".join(result_lines).strip()


def get_day_block_by_dom(page, header: str, next_header=None) -> str:
    """
    严格版 DOM 读取：
    只读取“当前日期行所在任务列表区域”下面、下一个日期头之前的可见详情。
    不再全页面按 Y 坐标大范围扫，避免把 Grounding / 其它日期串进当前日期。
    """
    try:
        result = page.evaluate(
            """
            ({header, nextHeader}) => {
                function norm(s) {
                    return String(s || "")
                        .replace(/\\u00a0/g, " ")
                        .replace(/[ \\t]+/g, " ")
                        .replace(/\\r/g, "")
                        .trim();
                }

                function visible(el) {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (!style) return false;
                    if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) return false;
                    const r = el.getBoundingClientRect();
                    if (!r || r.width < 1 || r.height < 1) return false;
                    return true;
                }

                function rectInfo(el) {
                    const r = el.getBoundingClientRect();
                    return {
                        top: r.top,
                        bottom: r.bottom,
                        left: r.left,
                        right: r.right,
                        width: r.width,
                        height: r.height
                    };
                }

                function countDateHeaders(s) {
                    const m = String(s || "").match(/\\d{2}月\\d{2}日\\s*周./g);
                    return m ? m.length : 0;
                }

                const all = Array.from(document.querySelectorAll("body *"));
                let headerCandidates = [];

                for (const el of all) {
                    if (!visible(el)) continue;

                    const text = norm(el.innerText || el.textContent || "");
                    if (!text) continue;
                    if (!text.includes(header)) continue;

                    const r = el.getBoundingClientRect();

                    // 排除全页面大容器：包含太多日期头的一律不要
                    if (countDateHeaders(text) >= 3) continue;

                    let score = 0;

                    if (text === header) score += 30;
                    if (text.startsWith(header)) score += 50;
                    if (/\\d{2}:\\d{2}\\s*[-~～—–]+\\s*\\d{2}:\\d{2}/.test(text)) score += 30;
                    if (/(训练|航班|置位|摆渡|备份|待命|考勤|停飞|Grounding)/.test(text)) score += 30;

                    // 右侧任务列表通常较宽，左侧日历小格子较窄
                    if (r.width >= 300) score += 20;
                    if (r.left >= 250) score += 20;

                    // 过大的容器扣分
                    if (r.height > 180) score -= 40;
                    if (text.length > 300) score -= 40;

                    headerCandidates.push({el, text, score, rect: rectInfo(el)});
                }

                if (!headerCandidates.length) {
                    return {ok: false, reason: "header_not_found", text: "", debug: {}};
                }

                headerCandidates.sort((a, b) => b.score - a.score);
                const headerEl = headerCandidates[0].el;

                // 向上找“日期任务行”容器，但不能找到整页大容器
                let rowNode = headerEl;
                for (let i = 0; i < 8; i++) {
                    if (!rowNode || !rowNode.parentElement) break;

                    const parent = rowNode.parentElement;
                    const pr = parent.getBoundingClientRect();
                    const pt = norm(parent.innerText || parent.textContent || "");

                    if (countDateHeaders(pt) >= 3) break;
                    if (pt.length > 600) break;

                    if (pr.width >= 350 && pr.height >= 28 && pr.height <= 160) {
                        rowNode = parent;
                    }

                    if (pr.width >= 500 && pr.height >= 35 && pr.height <= 120) {
                        rowNode = parent;
                        break;
                    }
                }

                const rowRect = rowNode.getBoundingClientRect();
                const headerTop = rowRect.top;
                const rowBottom = rowRect.bottom;

                // 只允许读取当前任务列表横向区域，避免读到左侧日历或其它面板
                const regionLeft = Math.max(0, rowRect.left - 30);
                const regionRight = Math.min(window.innerWidth, rowRect.right + 30);

                let nextTop = Infinity;

                if (nextHeader) {
                    let nextCandidates = [];

                    for (const el of all) {
                        if (!visible(el)) continue;

                        const text = norm(el.innerText || el.textContent || "");
                        if (!text || !text.includes(nextHeader)) continue;
                        if (countDateHeaders(text) >= 3) continue;

                        const r = el.getBoundingClientRect();

                        if (r.top <= headerTop + 5) continue;

                        // 必须和当前任务列表横向区域有交集
                        const overlap = Math.min(r.right, regionRight) - Math.max(r.left, regionLeft);
                        if (overlap <= 20) continue;

                        let score = 0;
                        if (text.startsWith(nextHeader)) score += 50;
                        if (/\\d{2}:\\d{2}\\s*[-~～—–]+\\s*\\d{2}:\\d{2}/.test(text)) score += 20;
                        if (r.width >= 300) score += 20;
                        if (r.height > 180) score -= 30;

                        nextCandidates.push({el, score, top: r.top});
                    }

                    if (nextCandidates.length) {
                        nextCandidates.sort((a, b) => {
                            if (b.score !== a.score) return b.score - a.score;
                            return a.top - b.top;
                        });
                        nextTop = nextCandidates[0].top;
                    }
                }

                const rows = [];

                for (const el of all) {
                    if (!visible(el)) continue;

                    const r = el.getBoundingClientRect();

                    // 只读日期行下方到下一个日期头之前
                    if (r.bottom < rowBottom - 3) continue;
                    if (r.top > nextTop - 5) continue;

                    // 必须在同一个任务列表横向区域
                    const overlap = Math.min(r.right, regionRight) - Math.max(r.left, regionLeft);
                    if (overlap <= 20) continue;

                    const text = norm(el.innerText || el.textContent || "");
                    if (!text) continue;
                    if (text.length > 800) continue;
                    if (countDateHeaders(text) >= 2) continue;

                    // 只取更像叶子节点的文本，避免父容器重复吞大段
                    let childTextCount = 0;
                    for (const child of Array.from(el.children || [])) {
                        if (!visible(child)) continue;
                        const ct = norm(child.innerText || child.textContent || "");
                        if (ct && text.includes(ct)) childTextCount++;
                    }

                    if (childTextCount >= 3 && text.length > 120) continue;

                    rows.push({
                        top: r.top,
                        left: r.left,
                        bottom: r.bottom,
                        text,
                        tag: el.tagName,
                        cls: String(el.className || "").slice(0, 100)
                    });
                }

                rows.sort((a, b) => {
                    if (Math.abs(a.top - b.top) > 3) return a.top - b.top;
                    return a.left - b.left;
                });

                // 保留每一段 .cal-schedule 的完整文本。
                // 普通去重文本会把后续航段重复出现的机组名单吞掉，
                // 导致多个航段错误继承第一段人员/注册号。
                const segmentCards = [];
                const segmentSeen = new Set();

                for (const el of all) {
                    if (!visible(el)) continue;
                    if (!el.classList || !el.classList.contains("cal-schedule")) continue;

                    const r = el.getBoundingClientRect();
                    if (r.bottom < rowBottom - 3) continue;
                    if (r.top > nextTop - 5) continue;

                    const overlap = Math.min(r.right, regionRight) - Math.max(r.left, regionLeft);
                    if (overlap <= 20) continue;

                    const text = norm(el.innerText || el.textContent || "");
                    if (!text) continue;
                    if (!/9C\\d{3,4}[A-Z]?/.test(text)) continue;
                    if (!/\\d{2}:\\d{2}\\s*[-~～—–]+\\s*\\d{2}:\\d{2}/.test(text)) continue;

                    const key = `${Math.round(r.top)}|${text}`;
                    if (segmentSeen.has(key)) continue;
                    segmentSeen.add(key);

                    segmentCards.push({
                        top: r.top,
                        left: r.left,
                        text,
                        cls: String(el.className || "").slice(0, 100)
                    });
                }

                segmentCards.sort((a, b) => {
                    if (Math.abs(a.top - b.top) > 3) return a.top - b.top;
                    return a.left - b.left;
                });

                const seen = new Set();
                const lines = [];

                function addLine(s) {
                    s = norm(s);
                    if (!s) return;
                    if (s.length > 300) return;
                    if (nextHeader && s.includes(nextHeader)) return;
                    if (seen.has(s)) return;
                    seen.add(s);
                    lines.push(s);
                }

                addLine(header);

                for (const row of rows) {
                    const parts = row.text.split(/\\n+/).map(norm).filter(Boolean);

                    for (const p of parts) {
                        if (p === header) continue;

                        if (p.includes(header)) {
                            const after = norm(p.slice(p.indexOf(header) + header.length));
                            if (after) addLine(after);
                            continue;
                        }

                        addLine(p);
                    }
                }

                let finalText = lines.join("\\n");

                if (segmentCards.length) {
                    const preserved = segmentCards
                        .map(x => "__SEGMENT_CARD__\\n" + x.text)
                        .join("\\n");
                    finalText = finalText ? finalText + "\\n" + preserved : preserved;
                }

                return {
                    ok: true,
                    reason: "ok",
                    text: finalText,
                    debug: {
                        selectedHeaderText: headerCandidates[0].text,
                        selectedHeaderScore: headerCandidates[0].score,
                        selectedHeaderRect: headerCandidates[0].rect,
                        rowRect: rectInfo(rowNode),
                        regionLeft,
                        regionRight,
                        nextTop,
                        segmentCards: segmentCards.slice(0, 12),
                        sample: rows.slice(0, 40)
                    }
                };
            }
            """,
            {"header": header, "nextHeader": next_header or ""},
        )

        save_text(
            f"dom_read_{safe_name(header)}.json",
            json.dumps(result, ensure_ascii=False, indent=2),
        )

        if isinstance(result, dict) and result.get("ok") and result.get("text"):
            return normalize_text(result.get("text", ""))

    except Exception as e:
        logger.warning(f"{header} DOM 严格区域读取失败：{e}")

    return ""


def block_looks_polluted(day_block: str, header: str, fallback_text: str = "") -> bool:
    """
    防串卡污染：
    如果当前日期摘要是训练/航班/置位/摆渡，
    但 DOM 详情里读出了 Grounding/停飞，判定为污染块，不写入。
    """
    day_block = normalize_text(day_block)
    fallback_text = normalize_text(fallback_text)

    if not day_block:
        return False

    lines = [normalize_text(x) for x in day_block.splitlines() if normalize_text(x)]
    joined = "\n".join(lines)

    other_headers = []
    for line in lines:
        if DAY_HEADER_RE.match(line) and line != header:
            other_headers.append(line)

    if other_headers:
        return True

    date_header_count = len(re.findall(r"\d{2}月\d{2}日\s*周.", joined))
    if date_header_count >= 2:
        return True

    fallback_kind = classify_card_kind(fallback_text, header) if fallback_text else "generic"
    block_kind = classify_card_kind(day_block, header)

    fallback_is_training = fallback_kind == "training" or any(k in fallback_text for k in TRAINING_KEYWORDS)
    fallback_is_flight = fallback_kind == "flight" or bool(FLIGHT_NO_RE.search(fallback_text))
    fallback_is_positioning = fallback_kind == "positioning"
    fallback_is_ferry = fallback_kind == "ferry"

    block_has_grounding = any(k in joined for k in STOP_KEYWORDS)
    block_has_training = any(k in joined for k in TRAINING_KEYWORDS)

    if block_has_grounding and (fallback_is_training or fallback_is_flight or fallback_is_positioning or fallback_is_ferry):
        return True

    if block_kind == "stop" and fallback_kind in {"training", "flight", "positioning", "ferry", "standby", "attendance"}:
        return True

    # 同一块里既有训练细节又有 Grounding，通常是串读
    if block_has_grounding and block_has_training:
        return True

    # 一个日期块里出现过多不同任务关键词，容易是读串
    kind_hits = 0
    for group in [
        POSITIONING_KEYWORDS,
        FERRY_KEYWORDS,
        TRAINING_KEYWORDS,
        STOP_KEYWORDS,
        ATTENDANCE_KEYWORDS,
        STANDBY_KEYWORDS,
    ]:
        if any(k in joined for k in group):
            kind_hits += 1

    if kind_hits >= 3:
        return True

    return False


def get_day_block(page, header: str, next_header=None, fallback_text: str = "") -> str:
    dom_block = get_day_block_by_dom(page, header, next_header=next_header)
    body_block = get_day_block_by_body_text(page, header, next_header=next_header)

    if dom_block and block_looks_polluted(dom_block, header, fallback_text=fallback_text):
        save_text(f"polluted_dom_block_{safe_name(header)}.txt", dom_block)
        dom_block = ""

    if body_block and block_looks_polluted(body_block, header, fallback_text=fallback_text):
        save_text(f"polluted_body_block_{safe_name(header)}.txt", body_block)
        body_block = ""

    if dom_block and not body_block:
        return dom_block

    if body_block and not dom_block:
        return body_block

    if dom_block and body_block:
        dom_score = len(dom_block)
        body_score = len(body_block)

        if any(k in dom_block for k in DETAIL_SIGNAL_KEYWORDS):
            dom_score += 500

        if any(k in body_block for k in DETAIL_SIGNAL_KEYWORDS):
            body_score += 500

        if "航班动态" in dom_block:
            dom_score += 500

        if SEGMENT_CARD_MARKER in dom_block:
            dom_score += 5000

        if "航班动态" in body_block:
            body_score += 500

        chosen = dom_block if dom_score >= body_score else body_block

        if block_looks_polluted(chosen, header, fallback_text=fallback_text):
            save_text(f"polluted_chosen_block_{safe_name(header)}.txt", chosen)
            return ""

        return chosen

    return ""


def detect_page_year(page) -> int:
    text = page_text(page)
    m = PAGE_YEAR_MONTH_RE.search(text)

    if m:
        return int(m.group(1))

    return datetime.now(SH_TZ).year


def is_day_header(line: str) -> bool:
    return DAY_HEADER_RE.match(line) is not None


def split_prefix_time_suffix(line: str):
    m = TIME_RANGE_RE.search(line)

    if not m:
        return "", "", "", ""

    return (
        normalize_text(line[:m.start()]),
        m.group(1),
        m.group(2),
        normalize_text(line[m.end():]),
    )


def has_next_day_marker(text: str) -> bool:
    text = normalize_text(text)
    return any(x in text for x in ["(+1)", "（+1）", "＋1", "+1", "次日", "第二天", "翌日"])


def strip_time_from_title(title: str) -> str:
    title = TIME_RANGE_RE.sub("", title).strip()
    title = re.sub(r"[\s~～\-–—]+$", "", title).strip()
    return title


def has_any_keyword(text: str, keywords: list) -> bool:
    return any(k in text for k in keywords)


def line_has_task_keyword(line: str) -> bool:
    line = normalize_text(line)
    keywords = (
        POSITIONING_KEYWORDS
        + FERRY_KEYWORDS
        + TRAINING_KEYWORDS
        + STOP_KEYWORDS
        + ATTENDANCE_KEYWORDS
        + STANDBY_KEYWORDS
    )
    return any(k in line for k in keywords)


def line_has_summary_task_signal(line: str) -> bool:
    line = normalize_text(line)

    if not line:
        return False

    if not TIME_RANGE_RE.search(line):
        return False

    keywords = (
        POSITIONING_KEYWORDS
        + FERRY_KEYWORDS
        + TRAINING_KEYWORDS
        + STOP_KEYWORDS
        + ATTENDANCE_KEYWORDS
        + STANDBY_KEYWORDS
        + ["航班"]
    )

    return any(k in line for k in keywords)


def get_day_summary_task_map(page) -> dict:
    text = page_text(page)
    result = {}

    for raw_line in text.splitlines():
        line = normalize_text(raw_line)

        if not line:
            continue

        m = DAY_SUMMARY_LINE_RE.match(line)

        if not m:
            continue

        header = normalize_text(m.group(1))
        tail = normalize_text(m.group(2))

        if not tail:
            continue

        if "查看更多" in tail:
            continue

        if line_has_summary_task_signal(tail):
            result[header] = tail

    save_text(
        "day_summary_fallback_map.txt",
        "\n".join([f"{k} => {v}" for k, v in result.items()]),
    )

    return result


def is_summary_like_line_for_header(line: str, header: str) -> bool:
    line = normalize_text(line)
    header = normalize_text(header)

    if not line:
        return False

    if header and line.startswith(header):
        tail = normalize_text(line[len(header):])
        return line_has_summary_task_signal(tail)

    return line_has_summary_task_signal(line)


def remove_summary_like_lines(lines: list, header: str, fallback_text: str = "") -> list:
    cleaned = []
    fallback_text = normalize_text(fallback_text)

    for line in lines:
        line = normalize_text(line)

        if not line:
            continue

        if is_summary_like_line_for_header(line, header):
            continue

        if fallback_text and line == fallback_text:
            continue

        if "查看更多" in line:
            continue

        if PURE_DATE_PREFIX_RE.match(line):
            continue

        cleaned.append(line)

    return cleaned


def day_block_has_real_detail(day_block: str, header: str, fallback_text: str = "") -> bool:
    day_block = normalize_text(day_block)

    if not day_block:
        return False

    lines = [normalize_text(x) for x in day_block.splitlines() if normalize_text(x)]

    if not lines:
        return False

    useful_lines = []

    for line in lines:
        if line == header:
            continue

        if header in line and is_summary_like_line_for_header(line, header):
            continue

        useful_lines.append(line)

    useful_lines = remove_summary_like_lines(useful_lines, header, fallback_text=fallback_text)

    if not useful_lines:
        return False

    joined = "\n".join(useful_lines)

    if any(k in joined for k in DETAIL_SIGNAL_KEYWORDS):
        return True

    if "航班动态" in joined:
        return True

    if FLIGHT_NO_RE.search(joined) and (
        REG_AND_MODEL_RE.search(joined)
        or REG_ONLY_RE.search(joined)
        or len(ICAO_RE.findall(joined)) >= 2
    ):
        return True

    if len(useful_lines) >= 2:
        has_text_detail = any(re.search(r"[\u4e00-\u9fffA-Za-z]", x) for x in useful_lines)
        has_time = any(TIME_RANGE_RE.search(x) for x in useful_lines)
        if has_text_detail and has_time:
            return True

    if len(useful_lines) == 1:
        one = useful_lines[0]
        if not line_has_summary_task_signal(one) and re.search(r"[\u4e00-\u9fffA-Za-z]", one):
            detail_words = (
                TRAINING_KEYWORDS
                + POSITIONING_KEYWORDS
                + FERRY_KEYWORDS
                + STOP_KEYWORDS
                + ATTENDANCE_KEYWORDS
                + STANDBY_KEYWORDS
            )
            if any(k in one for k in detail_words):
                return True

    return False


def cards_have_real_detail(cards: list, header: str, fallback_text: str = "") -> bool:
    if not cards:
        return False

    for card in cards:
        text = detail_card_parse_text(card)
        if not text:
            continue

        flight_number = FLIGHT_NO_RE.search(text)
        if flight_number:
            has_time = TIME_RANGE_RE.search(text) is not None
            icao_codes = set(ICAO_RE.findall(text))
            airport_mapping = {
                **BASE_AIRPORT_CN_TO_ICAO,
                **AIRPORT_CN_TO_ICAO,
            }
            airport_codes = {
                code
                for name, code in airport_mapping.items()
                if name in text and code
            }
            if has_time and (len(icao_codes) >= 2 or len(airport_codes) >= 2):
                return True
            continue

        if day_block_has_real_detail(text, header, fallback_text=fallback_text):
            return True

    return False


def build_day_block_from_detail_cards(header: str, cards: list) -> str:
    parts = [normalize_text(header)]
    for card in cards:
        text = detail_card_parse_text(card)
        if text:
            parts.append(f"{SEGMENT_CARD_MARKER}\n{text}")
    return "\n".join(part for part in parts if part).strip()


def wait_for_real_day_detail(page, header: str, next_header=None, fallback_text: str = "", max_wait_ms: int = 10000):
    deadline = datetime.now() + timedelta(milliseconds=max_wait_ms)

    last_block = ""
    last_cards = []
    has_real_detail = False

    while datetime.now() < deadline:
        try:
            visible_cards = get_selected_day_detail_cards(page, header)
            if visible_cards:
                visible_block = build_day_block_from_detail_cards(
                    header,
                    visible_cards,
                )
                last_block = visible_block
                last_cards = visible_cards
                if cards_have_real_detail(
                    visible_cards,
                    header,
                    fallback_text=fallback_text,
                ):
                    return last_block, last_cards, True

            day_block = get_day_block(
                page,
                header,
                next_header=next_header,
                fallback_text=fallback_text,
            )

            if block_looks_polluted(day_block, header, fallback_text=fallback_text):
                save_text(f"polluted_wait_block_{safe_name(header)}.txt", day_block)
                day_block = ""

            cards = split_day_block_into_cards(header, day_block)

            last_block = day_block
            last_cards = cards

            if day_block_has_real_detail(day_block, header, fallback_text=fallback_text):
                has_real_detail = True
                return last_block, last_cards, has_real_detail

            if cards_have_real_detail(cards, header, fallback_text=fallback_text):
                has_real_detail = True
                return last_block, last_cards, has_real_detail

        except Exception as e:
            logger.warning(f"等待 {header} 详情时读取失败: {e}")

        page.wait_for_timeout(250)

    return last_block, last_cards, has_real_detail


def expand_day_get_real_detail(page, header: str, next_header=None, fallback_text: str = "", retries: int = 1):
    del retries  # Blind multi-click retries can invert a correct expanded state.

    # Highest priority: consume detail already visible on entry. Never toggle first.
    day_block, cards, has_real_detail = wait_for_real_day_detail(
        page,
        header,
        next_header=next_header,
        fallback_text=fallback_text,
        max_wait_ms=1500,
    )
    if has_real_detail:
        logger.info("%s 状态=%s；直接读取，不点击toggle", header, DETAIL_READY)
        return False, day_block, cards, True

    state = inspect_day_detail_panel(page, header).get("state", "UNKNOWN")
    logger.info("%s 当前详情状态=%s", header, state)
    if state != DETAIL_COLLAPSED:
        return False, day_block, cards, False

    click_sent = click_day_toggle(page, header)
    if not click_sent:
        return False, day_block, cards, False

    opened_block, opened_cards, opened_real_detail = wait_for_real_day_detail(
        page,
        header,
        next_header=next_header,
        fallback_text=fallback_text,
        max_wait_ms=15000,
    )
    if opened_real_detail:
        logger.info("%s 状态=%s", header, DETAIL_READY)
    else:
        logger.warning("%s 已发送点击，但未达到%s", header, DETAIL_READY)
    return click_sent, opened_block, opened_cards, opened_real_detail


def classify_card_kind(card_text: str, day_header: str = "", source_kind: str = "") -> str:
    if source_kind in {'flight', 'positioning', 'ferry', 'training', 'stop', 'attendance', 'standby'}:
        return source_kind
    text = normalize_text(card_text)
    # Narrative remarks, people and aircraft details are not a task-type label.
    lines = []
    for line in text.splitlines():
        line = normalize_text(line)
        if line in ROLE_WORDS or FLIGHT_NO_RE.fullmatch(line):
            break
        if not re.match(r'^(?:备注|说明)\s*[:：]', line):
            lines.append(line)
    text = '\n'.join(lines)

    if has_any_keyword(text, POSITIONING_KEYWORDS):
        return "positioning"

    if has_any_keyword(text, FERRY_KEYWORDS):
        return "ferry"

    if has_any_keyword(text, TRAINING_KEYWORDS):
        return "training"

    if has_any_keyword(text, STOP_KEYWORDS):
        return "stop"

    if has_any_keyword(text, ATTENDANCE_KEYWORDS):
        return "attendance"

    if has_any_keyword(text, STANDBY_KEYWORDS):
        return "standby"

    if re.search(r'(?:^|\n)(?:任务类型[:：]\s*)?航班(?:\s|$)', text):
        return "flight"

    return "generic"


def task_type_from_kind(kind: str) -> str:
    return {
        "positioning": "置位",
        "ferry": "摆渡",
        "training": "训练",
        "flight": "航班",
        "stop": "停飞",
        "attendance": "考勤",
        "standby": "待命",
        "generic": "其他",
    }.get(kind, "其他")


def task_bucket(task_type: str) -> str:
    return {
        "航班": "flight",
        "置位": "positioning",
        "训练": "training",
        "摆渡": "ferry",
        "停飞": "other",
        "考勤": "other",
        "待命": "other",
        "备份": "other",
        "其他": "other",
    }.get(task_type, "other")


def extract_date(text: str, page_year: int):
    m = re.search(r"(\d{2})月(\d{2})日", text)

    if not m:
        return None

    return page_year, int(m.group(1)), int(m.group(2))


def is_flight_line(s: str) -> bool:
    return FLIGHT_NO_RE.fullmatch(s) is not None


def is_reg_model_line(s: str) -> bool:
    return REG_MODEL_RE.fullmatch(s) is not None


def is_old_style_header_line(s: str) -> bool:
    s = normalize_text(s)
    return re.fullmatch(r"9C\d{3,4}[A-Z]?\s+B[0-9A-Z]{4,5}\s+A(?:319|320|321)", s) is not None


def clean_tail_noise(lines: list) -> list:
    cleaned = []

    for line in lines:
        if not line:
            continue
        if "查看更多" in line:
            continue
        if PURE_DATE_PREFIX_RE.match(line):
            continue

        cleaned.append(line)

    return cleaned


def is_card_start_line(line: str, prev_line: str = "") -> bool:
    line = normalize_text(line)

    if not line:
        return False

    if is_old_style_header_line(line) or is_flight_line(line):
        return True

    if TIME_RANGE_RE.search(line) and line_has_task_keyword(line):
        return True

    if TIME_RANGE_RE.search(line) and ("Grounding" in line or "grounding" in line or "停飞" in line):
        return True

    return False


def split_day_block_into_cards(day_header: str, day_block: str) -> list:
    lines = [normalize_text(x) for x in day_block.splitlines() if normalize_text(x)]
    lines = clean_tail_noise(lines)

    if lines and day_header in lines[0]:
        lines = lines[1:]

    if not lines:
        return []

    cards = []
    current = []

    def flush_current():
        nonlocal current, cards

        if not current:
            return

        chunk = clean_tail_noise(current)

        if not chunk:
            current = []
            return

        cards.append({"text": "\n".join(chunk).strip()})
        current = []

    for i, line in enumerate(lines):
        prev = lines[i - 1] if i > 0 else ""
        is_start = is_card_start_line(line, prev)

        if is_start and current:
            flush_current()

        current.append(line)

    flush_current()

    return [c for c in cards if c["text"]]


ROUTE_FIELD_LABEL_RE = re.compile(
    r"^(?:航线|出发站|到达站|起飞机场|到达机场|始发站|目的站|"
    r"始发|到达|出发|目的地|route|origin|destination|departure|arrival)$",
    re.IGNORECASE,
)
ROUTE_FIELD_NAME_RE = re.compile(
    r"route|origin|destination|departure|arrival|airport|station|"
    r"(?:^|[-_\s])(?:from|to|dep|arr)(?:$|[-_\s])|"
    r"航线|出发|起飞|始发|到达|目的",
    re.IGNORECASE,
)


def extract_known_airport_candidates(value: str) -> list[dict]:
    """Return longest, non-overlapping airport aliases in source order."""
    text = normalize_text(value)
    candidates = []
    index = 0
    names = AIRPORT_NAMES or sorted(AIRPORT_CN_TO_ICAO, key=len, reverse=True)
    while index < len(text):
        matched = next((name for name in names if name and text.startswith(name, index)), "")
        if not matched:
            index += 1
            continue
        icao = AIRPORT_CN_TO_ICAO.get(matched, "")
        preferred = AIRPORT_ICAO_TO_CN.get(icao, matched) if icao else matched
        candidates.append(
            {
                "name": matched,
                "preferred_name": preferred,
                "icao": icao,
                "start": index,
                "end": index + len(matched),
            }
        )
        index += len(matched)
    return candidates


def _route_endpoint(value: str) -> tuple[str, str]:
    text = normalize_text(value).strip(" ：:，,;；")
    if ICAO_RE.fullmatch(text):
        return text, AIRPORT_ICAO_TO_CN.get(text, "")
    matches = extract_known_airport_candidates(text)
    exact = [
        item
        for item in matches
        if item["start"] == 0 and item["end"] == len(text) and item["icao"]
    ]
    if len(exact) == 1:
        return exact[0]["icao"], exact[0]["preferred_name"]
    return "", ""


def _parse_explicit_route_pair(value: str) -> tuple[str, str, str, str]:
    text = normalize_text(value)
    text = TIME_RANGE_RE.sub("", text)
    text = FLIGHT_NO_RE.sub("", text)
    text = REG_AND_MODEL_RE.sub("", text)
    text = REG_ONLY_RE.sub("", text)
    text = MODEL_ONLY_RE.sub("", text)
    text = re.sub(r"^(?:航线|route)\s*[:：]?\s*", "", text, flags=re.IGNORECASE)
    text = text.replace("(+1)", "").replace("（+1）", "").strip()

    for separator in ("→", "—", "–", "-", "/"):
        if separator not in text:
            continue
        left, right = [normalize_text(part) for part in text.split(separator, 1)]
        dep, dep_cn = _route_endpoint(left)
        arr, arr_cn = _route_endpoint(right)
        if dep and arr and dep != arr:
            return dep, arr, dep_cn, arr_cn

    dep_cn, arr_cn = split_concat_airport_route(text)
    dep = AIRPORT_CN_TO_ICAO.get(dep_cn, "")
    arr = AIRPORT_CN_TO_ICAO.get(arr_cn, "")
    if dep and arr and dep != arr:
        return dep, arr, dep_cn, arr_cn
    return "", "", "", ""


def detail_card_parse_text(card: dict | str) -> str:
    if isinstance(card, str):
        return normalize_text(card)
    text = normalize_text(card.get("text", ""))
    additions = []
    for field in card.get("route_fields") or []:
        if not isinstance(field, dict):
            continue
        label = normalize_text(field.get("label", ""))
        value = normalize_text(field.get("value", ""))
        if value and (ROUTE_FIELD_NAME_RE.search(label) or ROUTE_FIELD_LABEL_RE.fullmatch(label)):
            additions.append(f"航线字段 {label}：{value}")
    for value in card.get("dom_leaf_texts") or []:
        value = normalize_text(value)
        if not value:
            continue
        airport_matches = extract_known_airport_candidates(value)
        if ICAO_RE.fullmatch(value) or any(
            match["start"] == 0 and match["end"] == len(value)
            for match in airport_matches
        ):
            additions.append(value)
    return "\n".join(dict.fromkeys([text, *additions])).strip()


def extract_detail_card_route(
    card_text: str,
    checkin_place: str = "",
) -> tuple[tuple[str, str, str, str], list[dict]]:
    """Extract a route only from explicit fields or two confirmed card endpoints."""
    text = normalize_text(card_text)
    lines = [normalize_text(line) for line in text.splitlines() if normalize_text(line)]
    stages = []

    departure = None
    arrival = None
    for line in lines:
        field_match = re.match(
            r"^(?:航线字段\s+)?(?P<label>[^:：]{1,80})\s*[:：]\s*(?P<value>.+)$",
            line,
        )
        if not field_match:
            continue
        label = normalize_text(field_match.group("label"))
        value = normalize_text(field_match.group("value"))
        direct = _parse_explicit_route_pair(value if label != "航线" else line)
        if direct[0] and direct[1]:
            stages.append({"stage": "explicit_route_field", "result": list(direct)})
            return direct, stages
        endpoint = _route_endpoint(value)
        if re.search(r"出发|起飞|始发|origin|departure|from|\bdep\b", label, re.I):
            departure = endpoint if endpoint[0] else departure
        if re.search(r"到达|目的|destination|arrival|\bto\b|\barr\b", label, re.I):
            arrival = endpoint if endpoint[0] else arrival
    if departure and arrival and departure[0] != arrival[0]:
        result = (departure[0], arrival[0], departure[1], arrival[1])
        stages.append({"stage": "explicit_endpoint_fields", "result": list(result)})
        return result, stages
    stages.append({"stage": "explicit_dom_or_labeled_fields", "result": "not_found"})

    for line in lines:
        route = _parse_explicit_route_pair(line)
        if route[0] and route[1]:
            stages.append({"stage": "explicit_route_text", "result": list(route)})
            return route, stages
    stages.append({"stage": "explicit_route_text", "result": "not_found"})

    task_time_indexes = [
        index
        for index, line in enumerate(lines)
        if TIME_RANGE_RE.search(line) and "航班动态" not in line
    ]
    nearby_codes = []
    if task_time_indexes and FLIGHT_NO_RE.search(text):
        task_index = task_time_indexes[-1]
        for index, line in enumerate(lines):
            if abs(index - task_index) > 6:
                continue
            for match in extract_known_airport_candidates(line):
                if match["icao"] and match["icao"] not in [item[0] for item in nearby_codes]:
                    nearby_codes.append((match["icao"], match["preferred_name"], index))
            if ICAO_RE.fullmatch(line) and line not in [item[0] for item in nearby_codes]:
                nearby_codes.append((line, AIRPORT_ICAO_TO_CN.get(line, ""), index))

    if len(nearby_codes) == 2 and all(item[1] for item in nearby_codes):
        first, second = sorted(nearby_codes, key=lambda item: item[2])
        checkin_icao = AIRPORT_CN_TO_ICAO.get(normalize_text(checkin_place), "")
        if checkin_icao == second[0] and checkin_icao != first[0]:
            first, second = second, first
        result = (first[0], second[0], first[1], second[1])
        stages.append({"stage": "adjacent_detail_airport_nodes", "result": list(result)})
        return result, stages

    stages.append(
        {
            "stage": "adjacent_detail_airport_nodes",
            "result": "not_found",
            "candidate_count": len(nearby_codes),
        }
    )
    return ("", "", "", ""), stages


def extract_icao_pairs_from_card(card_text: str):
    lines = [normalize_text(x) for x in card_text.splitlines() if normalize_text(x)]
    seq = []

    for line in lines:
        if ICAO_RE.fullmatch(line):
            seq.append(line)
        elif seq:
            break

    if len(seq) >= 2:
        return seq[0], seq[-1]

    all_icao = []

    for m in ICAO_RE.finditer(card_text):
        code = m.group(0)
        if code not in all_icao:
            all_icao.append(code)

    if len(all_icao) >= 2:
        return all_icao[0], all_icao[-1]

    return "", ""


def _extract_cn_route_from_card(card_text: str, dep_icao: str, arr_icao: str):
    dep_cn = ""
    arr_cn = ""
    lines = [normalize_text(x) for x in card_text.splitlines() if normalize_text(x)]

    for line in lines:
        if "航班动态" in line or MODEL_ONLY_RE.fullmatch(line):
            continue

        for sep in ["→", "——", "-", "─"]:
            if sep not in line:
                continue

            left, right = line.split(sep, 1)

            left = normalize_text(TIME_RANGE_RE.sub("", left))
            right = normalize_text(TIME_RANGE_RE.sub("", right))

            left = normalize_text(REG_AND_MODEL_RE.sub("", left))
            right = normalize_text(REG_AND_MODEL_RE.sub("", right))

            left = normalize_text(REG_ONLY_RE.sub("", left))
            right = normalize_text(REG_ONLY_RE.sub("", right))

            left = normalize_text(MODEL_ONLY_RE.sub("", left))
            right = normalize_text(MODEL_ONLY_RE.sub("", right))

            if re.fullmatch(r"[\u4e00-\u9fff]{2,10}", left):
                left_icao = AIRPORT_CN_TO_ICAO.get(left, "")
                if left_icao == dep_icao or (not dep_cn and not left_icao):
                    dep_cn = left

            if re.fullmatch(r"[\u4e00-\u9fff]{2,10}", right):
                right_icao = AIRPORT_CN_TO_ICAO.get(right, "")
                if right_icao == arr_icao or (not arr_cn and not right_icao):
                    arr_cn = right

            if dep_cn or arr_cn:
                break

        if dep_cn and arr_cn:
            break

    return dep_cn, arr_cn


def resolve_airport_names(dep_icao: str, arr_icao: str, card_text: str, checkin_place: str = ""):
    dep_cn = AIRPORT_ICAO_TO_CN.get(dep_icao, "")
    arr_cn = AIRPORT_ICAO_TO_CN.get(arr_icao, "")

    if not dep_cn and checkin_place and re.fullmatch(r"[\u4e00-\u9fff]{2,12}", checkin_place):
        dep_cn = checkin_place

    if not dep_cn or not arr_cn:
        dep_cn2, arr_cn2 = _extract_cn_route_from_card(card_text, dep_icao, arr_icao)
        dep_cn = dep_cn or dep_cn2
        arr_cn = arr_cn or arr_cn2

    if dep_icao and dep_cn:
        add_airport_alias(dep_icao, dep_cn)

    if arr_icao and arr_cn:
        add_airport_alias(arr_icao, arr_cn)

    return dep_cn, arr_cn


def get_code_pair_from_day_block(day_block: str, flight_no: str):
    lines = [normalize_text(x) for x in day_block.splitlines() if normalize_text(x)]
    lines = clean_tail_noise(lines)

    first_detail_idx = None

    for i in range(len(lines)):
        if i + 1 < len(lines) and is_flight_line(lines[i]) and is_reg_model_line(lines[i + 1]):
            first_detail_idx = i
            break

        if is_old_style_header_line(lines[i]):
            first_detail_idx = i
            break

    prefix_lines = lines[:first_detail_idx] if first_detail_idx is not None else lines

    flight_order = []
    codes = []

    for line in prefix_lines:
        if is_flight_line(line):
            flight_order.append(line)
        elif ICAO_RE.fullmatch(line):
            codes.append(line)

    if flight_no not in flight_order:
        return "", ""

    idx = flight_order.index(flight_no)

    if len(codes) >= idx + 2:
        return codes[idx], codes[idx + 1]

    return "", ""


def extract_airports_with_diagnostics(
    card_text: str,
    day_block: str,
    flight_no: str,
    checkin_place: str = "",
):
    diagnostics = {"stages": []}
    detail_route, detail_stages = extract_detail_card_route(
        card_text,
        checkin_place=checkin_place,
    )
    diagnostics["stages"].extend(detail_stages)
    detail_dep, detail_arr, detail_dep_cn, detail_arr_cn = detail_route

    dep, arr = extract_icao_pairs_from_card(card_text)
    diagnostics["stages"].append(
        {
            "stage": "card_icao_pair",
            "result": [dep, arr] if dep and arr else "not_found",
        }
    )

    if not dep or not arr:
        dep2, arr2 = get_code_pair_from_day_block(day_block, flight_no)
        dep = dep or dep2
        arr = arr or arr2
        diagnostics["stages"].append(
            {
                "stage": "day_block_icao_pair",
                "result": [dep2, arr2] if dep2 and arr2 else "not_found",
            }
        )

    if dep and arr:
        dep_cn, arr_cn = resolve_airport_names(
            dep,
            arr,
            card_text,
            checkin_place=checkin_place,
        )
        if detail_dep and detail_arr and (detail_dep != dep or detail_arr != arr):
            logger.warning(
                "任务卡中文/DOM航线与ICAO端点冲突，保留ICAO端点：%s→%s",
                dep,
                arr,
            )
            diagnostics["stages"].append(
                {
                    "stage": "icao_conflict_resolution",
                    "result": "kept_icao",
                    "detail_route": [detail_dep, detail_arr],
                }
            )
        diagnostics["final_stage"] = "reliable_icao_pair"
        return dep, arr, dep_cn, arr_cn, diagnostics

    if detail_dep and detail_arr and detail_dep_cn and detail_arr_cn:
        diagnostics["final_stage"] = "detail_card_route"
        return (
            detail_dep,
            detail_arr,
            detail_dep_cn,
            detail_arr_cn,
            diagnostics,
        )

    dep_cn, arr_cn = _extract_cn_route_from_card(card_text, "", "")
    dep = AIRPORT_CN_TO_ICAO.get(dep_cn, "")
    arr = AIRPORT_CN_TO_ICAO.get(arr_cn, "")
    diagnostics["stages"].append(
        {
            "stage": "legacy_card_text_route",
            "result": [dep, arr, dep_cn, arr_cn] if dep and arr else "not_found",
        }
    )
    diagnostics["final_stage"] = "legacy_card_text_route" if dep and arr else "failed"
    return dep, arr, dep_cn, arr_cn, diagnostics


def extract_airports(card_text: str, day_block: str, flight_no: str, checkin_place: str = ""):
    dep, arr, dep_cn, arr_cn, _ = extract_airports_with_diagnostics(
        card_text,
        day_block,
        flight_no,
        checkin_place=checkin_place,
    )
    return dep, arr, dep_cn, arr_cn


def extract_flight_no(card_text: str) -> str:
    lines = [normalize_text(x) for x in card_text.splitlines() if normalize_text(x)]

    for line in lines:
        if is_flight_line(line):
            return line

        m = re.match(r"(9C\d{3,4}[A-Z]?)\s+B[0-9A-Z]{4,5}\s+A(?:319|320|321)", line)
        if m:
            return m.group(1)

    m = FLIGHT_NO_RE.search(card_text)
    return m.group(0) if m else ""


def extract_reg_and_model(card_text: str):
    m = REG_AND_MODEL_RE.search(card_text)

    if m:
        return m.group(1), m.group(2)

    m_old = re.search(r"9C\d{3,4}[A-Z]?\s+(B[0-9A-Z]{4,5})\s+(A319|A320|A321)", card_text)

    if m_old:
        return m_old.group(1), m_old.group(2)

    reg = ""
    model = ""

    m_reg = REG_ONLY_RE.search(card_text)
    if m_reg:
        reg = m_reg.group(0)

    m_model = re.search(r"\b(A319|A320|A321)\b", card_text)
    if m_model:
        model = m_model.group(0)

    return reg, model


def extract_checkin(card_text: str):
    m = re.search(r"(\d{2}:\d{2})\s*([^\s]{2,30})\s*航班动态", card_text)

    if m:
        return m.group(1), m.group(2)

    lines = [normalize_text(x) for x in card_text.splitlines() if normalize_text(x)]

    for line in lines:
        if "航班动态" not in line:
            continue

        m_old = re.search(r"(\d{2}:\d{2})\s+([^\s]{2,30})", line)

        if not m_old:
            continue

        hhmm = m_old.group(1)
        place = m_old.group(2)

        if f"{hhmm}-" in line or f"{hhmm}~" in line or f"{hhmm}～" in line:
            continue

        if place in ["A319", "A320", "A321", "航班动态"]:
            continue

        if FLIGHT_NO_RE.fullmatch(place):
            continue

        return hhmm, place

    return "", ""


def extract_start_end_time(card_text: str):
    lines = [normalize_text(x) for x in card_text.splitlines() if normalize_text(x)]
    candidate_lines = []

    for line in lines:
        if "航班动态" in line:
            continue

        if FLIGHT_NO_RE.fullmatch(line) or is_old_style_header_line(line) or is_reg_model_line(line):
            continue

        if TIME_RANGE_RE.search(line):
            candidate_lines.append(line)

    if candidate_lines:
        m = TIME_RANGE_RE.search(candidate_lines[-1])
        if m:
            return m.group(1), m.group(2)

    all_matches = TIME_RANGE_RE.findall(card_text)

    if all_matches:
        return all_matches[-1][0], all_matches[-1][1]

    return "", ""


def standardize_people_text(text: str) -> str:
    text = normalize_text(text)

    if not text:
        return ""

    text = text.replace("（", "(").replace("）", ")")
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"(\([A-Z]\))", r"\1 ", text)
    text = re.sub(r"\s{2,}", " ", text)

    return text.strip()


def has_clear_delimiters(text: str) -> bool:
    text = standardize_people_text(text)

    if not text:
        return False

    return any(sep in text for sep in [" ", "　", "、", "，", ",", "/", "\n", "\t"])


def split_by_clear_delimiters(text: str) -> list:
    text = standardize_people_text(text)

    if not text:
        return []

    parts = re.split(r"[\s　、，,/]+", text)
    return [normalize_text(x) for x in parts if normalize_text(x)]


def looks_like_person_token(token: str) -> bool:
    token = normalize_text(token)

    if not token:
        return False

    if token in ROLE_WORDS or token in TASK_TITLE_WORDS or token in GENERIC_TASK_WORDS:
        return False

    if is_bad_title_text(token):
        return False

    if LATIN_PERSON_RE.fullmatch(token):
        return True

    if ZH_TAGGED_NAME_RE.fullmatch(token):
        return True

    if ZH_NAME_WITH_ROLE_RE.fullmatch(token):
        return True

    if re.fullmatch(r"[\u4e00-\u9fff]{2,4}[0-9A-Za-z]?", token):
        return True

    return False


def is_non_person_name_noise(token: str) -> bool:
    token = normalize_text(token)

    if not token:
        return True

    # 非 R 的单字母标记先去掉，例如 衡佳远(B) -> 衡佳远
    token_no_non_r_tag = re.sub(r"\((?!R\))[A-Z]\)", "", token)
    plain = SHORT_ROLE_RE.sub("", token_no_non_r_tag)
    plain = normalize_text(plain)

    if not plain:
        return True

    if is_bad_title_text(plain):
        return True

    if plain in ROLE_WORDS or plain in TASK_TITLE_WORDS or plain in GENERIC_TASK_WORDS:
        return True

    if FLIGHT_NO_RE.fullmatch(plain):
        return True

    if REG_ONLY_RE.fullmatch(plain) or REG_MODEL_RE.fullmatch(plain):
        return True

    if MODEL_ONLY_RE.fullmatch(plain):
        return True

    if ICAO_RE.fullmatch(plain) and plain in AIRPORT_ICAO_TO_CN and not ROLE_PAREN_RE.search(token):
        return True

    if TIME_RANGE_RE.search(plain) or re.fullmatch(r"\d{2}:\d{2}", plain):
        return True

    if "航班动态" in plain:
        return True

    if plain in AIRPORT_CN_TO_ICAO:
        return True

    if plain in AIRPORT_ICAO_TO_CN:
        return True

    # 过滤机场中文名拼在一起的航线串，例如 上海浦东名古屋中部 / 名古屋中部上海浦东
    if re.fullmatch(r"[\u4e00-\u9fff]{4,40}", plain):
        matched_names = []
        temp = plain

        for airport_name in AIRPORT_NAMES:
            if airport_name and airport_name in temp:
                matched_names.append(airport_name)
                temp = temp.replace(airport_name, "", 1)

        if len(matched_names) >= 2 and not temp:
            return True

        # 如果包含一个已知机场名，且整体很长，也大概率是航线串，
        # 例如“上海浦东某某新机场”，不能拆成姓名。
        if len(matched_names) >= 1 and len(plain) >= 7:
            return True

    return False


def normalize_person_display_token(token: str) -> str:
    token = normalize_text(token)
    # 保留网页中的人员角色标记，例如 (R)、(P)、(B)、(P,B)、(T2,R)。
    # 角色属于人员信息，不能在标准化阶段丢弃。
    return normalize_text(token)


def is_summary_only_card(card_text: str, day_header: str = "") -> bool:
    lines = [normalize_text(x) for x in normalize_text(card_text).splitlines() if normalize_text(x)]

    if len(lines) != 1:
        return False

    line = lines[0]

    if day_header and line.startswith(day_header):
        line = normalize_text(line[len(day_header):])

    if not line:
        return False

    # 摘要行一般是：航班 11:00- 17:10 / 训练 09:00-17:30
    if not line_has_summary_task_signal(line):
        return False

    # 只要有真实航班号、注册号、机型、航班动态，就不是摘要兜底。
    if FLIGHT_NO_RE.search(line):
        return False

    if REG_ONLY_RE.search(line) or REG_AND_MODEL_RE.search(line) or MODEL_ONLY_RE.search(line):
        return False

    if "航班动态" in line:
        return False

    return True

def normalize_people_output(items: list) -> list:
    normalized = []

    for x in items:
        x = normalize_person_display_token(x)

        if not x:
            continue

        if is_non_person_name_noise(x):
            continue

        normalized.append(x)

    # 如果已经有 田鸿飞(R)，就不要再显示无角色版 田鸿飞。
    tagged_bases = set()
    for x in normalized:
        if ROLE_PAREN_RE.search(x):
            base = normalize_text(ROLE_PAREN_RE.sub("", x))
            if base:
                tagged_bases.add(base)

    out = []
    seen = set()

    for x in normalized:
        base = normalize_text(ROLE_PAREN_RE.sub("", x))

        if base in tagged_bases and not ROLE_PAREN_RE.search(x):
            continue

        if x not in seen:
            out.append(x)
            seen.add(x)

    return out

def contains_suspicious_half_name(token: str) -> bool:
    token = normalize_text(token)

    m_role = SHORT_ROLE_RE.search(token)
    if m_role:
        token = token.replace(m_role.group(0), "")

    if len(token) <= 1:
        return True

    risky_prefixes = {
        name[:2]
        for name in KNOWN_PEOPLE
        if isinstance(name, str) and len(name) >= 3
    }

    if token in risky_prefixes:
        return True

    return False


def score_compact_split(tokens: list) -> int:
    score = 0
    anchor_count = 0
    role_count = 0

    for t in tokens:
        base = t

        if SHORT_ROLE_RE.search(t):
            role_count += 1
            base = SHORT_ROLE_RE.sub("", t)

        if base in KNOWN_PEOPLE:
            anchor_count += 1
            score += 10

        if len(base) == 3:
            score += 4
        elif len(base) == 2:
            score += 2
        elif len(base) == 4:
            score += 1

    score += role_count * 3
    score += anchor_count * 5
    score -= max(0, len(tokens) - 3)

    return score


def compact_people_candidates(text: str) -> list:
    text = standardize_people_text(text)

    if not text:
        return []

    if len(text) > 12:
        return []

    if not re.fullmatch(r"[\u4e00-\u9fff()A-Z]+", text):
        return []

    anchor_tokens = set(KNOWN_PEOPLE)

    for name in KNOWN_PEOPLE:
        anchor_tokens.add(f"{name}(R)")

    memo = {}

    def dfs(idx: int):
        if idx == len(text):
            return [[]]

        if idx in memo:
            return memo[idx]

        res = []

        for tok in sorted(anchor_tokens, key=len, reverse=True):
            if text.startswith(tok, idx):
                for tail in dfs(idx + len(tok)):
                    res.append([tok] + tail)

        for ln in [2, 3, 4]:
            if idx + ln <= len(text):
                base = text[idx:idx + ln]

                if re.fullmatch(r"[\u4e00-\u9fff]{2,4}", base):
                    for tail in dfs(idx + ln):
                        res.append([base] + tail)

                    role = "(R)"

                    if text.startswith(role, idx + ln):
                        for tail in dfs(idx + ln + len(role)):
                            res.append([base + role] + tail)

        memo[idx] = res
        return res

    all_splits = dfs(0)
    candidates = []

    for tokens in all_splits:
        if not tokens:
            continue

        if len(tokens) > 5:
            continue

        if "".join(tokens) != text:
            continue

        if not all(looks_like_person_token(x) for x in tokens):
            continue

        if any(contains_suspicious_half_name(x) for x in tokens):
            continue

        candidates.append((score_compact_split(tokens), tokens))

    unique = {}

    for score, tokens in candidates:
        key = tuple(tokens)
        if key not in unique or score > unique[key]:
            unique[key] = score

    ranked = sorted(unique.items(), key=lambda kv: kv[1], reverse=True)
    return [list(k) for k, _ in ranked]


def smart_split_short_compact_people(line: str) -> list:
    line = standardize_people_text(line)

    if not line:
        return []

    if len(line) > 12:
        return []

    if has_clear_delimiters(line):
        return []

    candidates = compact_people_candidates(line)

    if not candidates:
        return []

    best = candidates[0]

    if len(best) <= 1:
        return []

    has_anchor = any(SHORT_ROLE_RE.sub("", x) in KNOWN_PEOPLE for x in best)
    has_role = any(SHORT_ROLE_RE.search(x) for x in best)
    all_normal_zh = all(re.fullmatch(r"[\u4e00-\u9fff]{2,4}(?:\([A-Z]\))?", x) for x in best)

    if has_anchor or has_role:
        return best

    if 2 <= len(best) <= 4 and all_normal_zh:
        pure_len = len(SHORT_ROLE_RE.sub("", line))
        if pure_len <= 8:
            return best

    return []


def get_surname_lengths_at(text: str, idx: int) -> list:
    lens = []

    for s in COMPOUND_SURNAMES:
        if text.startswith(s, idx):
            lens.append(len(s))

    if idx < len(text) and text[idx] in COMMON_SURNAMES:
        lens.append(1)

    return sorted(set(lens), reverse=True)


def split_chinese_flight_people_by_surname(text: str) -> list:
    text = standardize_people_text(text)
    text = SHORT_ROLE_RE.sub("", text)
    text = normalize_text(text)

    if not text:
        return []

    if is_bad_title_text(text):
        return []

    if not re.fullmatch(r"[\u4e00-\u9fff]{2,24}", text):
        return [text]

    if len(text) > 15:
        return [text]

    memo = {}

    def dfs(idx: int):
        if idx == len(text):
            return [[]]

        if idx in memo:
            return memo[idx]

        remaining = len(text) - idx

        if remaining == 1:
            return []

        surname_lengths = get_surname_lengths_at(text, idx)
        if not surname_lengths:
            return []

        results = []

        for surname_len in surname_lengths:
            candidate_name_lens = [surname_len + 2, surname_len + 1]

            if remaining == 4 and surname_len == 1:
                candidate_name_lens = [2, 3]

            for name_len in candidate_name_lens:
                if name_len > remaining:
                    continue
                if name_len < surname_len + 1:
                    continue

                rest = remaining - name_len
                if rest == 1:
                    continue

                name = text[idx:idx + name_len]

                if len(name) < 2 or len(name) > 4:
                    continue

                tails = dfs(idx + name_len)

                for tail in tails:
                    results.append([name] + tail)

        memo[idx] = results
        return results

    candidates = dfs(0)

    if not candidates:
        return [text]

    def score_candidate_names(names: list) -> int:
        score = 0

        for n in names:
            if n in KNOWN_PEOPLE:
                score += 20
            if len(n) == 3:
                score += 5
            elif len(n) == 2:
                score += 4
            elif len(n) == 4:
                score += 2

        if 2 <= len(names) <= 5:
            score += 5
        else:
            score -= 10

        if any(contains_suspicious_half_name(x) for x in names):
            score -= 50

        return score

    best = max(candidates, key=score_candidate_names)

    if len(best) <= 1:
        return [text]

    if any(contains_suspicious_half_name(x) for x in best):
        return [text]

    return best


def parse_people_line_conservatively(line: str):
    line = standardize_people_text(line)

    if not line:
        return "skip", []

    if is_bad_title_text(line):
        return "skip", []

    if line in ROLE_WORDS:
        return "skip", []

    if is_day_header(line) or "查看更多" in line:
        return "skip", []

    if is_flight_line(line) or is_reg_model_line(line) or is_old_style_header_line(line):
        return "skip", []

    if ICAO_RE.fullmatch(line) or MODEL_ONLY_RE.fullmatch(line):
        return "skip", []

    if re.fullmatch(r"\d{2}:\d{2}", line):
        return "skip", []

    if LATIN_PERSON_RE.fullmatch(line) or LATIN_BARE_PERSON_RE.fullmatch(line) or ZH_TAGGED_NAME_RE.fullmatch(line):
        return "split", [line]

    if not has_clear_delimiters(line):
        if re.fullmatch(r"[\u4e00-\u9fff]{2,4}(?:\([A-Z]\))?", line):
            if contains_suspicious_half_name(line):
                return "keep", [line]
            return "split", [line]

        if re.fullmatch(r"[\u4e00-\u9fff()A-Za-z0-9'’ .-]+", line):
            return "keep", [line]

        return "skip", []

    parts = split_by_clear_delimiters(line)

    if not parts:
        return "skip", []

    valid = [p for p in parts if not is_non_person_name_noise(p)]

    if not valid:
        return "skip", []

    if len(valid) < len(parts):
        ratio = len(valid) / max(1, len(parts))
        if ratio < 0.8:
            return "keep", [line]

    if len(valid) <= 5:
        return "split", valid

    return "keep", [line]



def split_compact_people_tokens(text: str) -> list:
    """
    拆分无分隔符的中文人员串，支持真实姓名后的字母/数字后缀：
    王健林官亮段洋硕 -> 王健林 / 官亮 / 段洋硕
    张磊A段洋硕 -> 张磊A / 段洋硕
    """
    text = standardize_people_text(text)
    text = re.sub(r"\s+", "", text)

    if not text:
        return []

    if re.fullmatch(r"[\u4e00-\u9fff]{2,3}[0-9A-Za-z]?", text):
        return [text]

    # 四字中文串既可能是复姓姓名，也可能是两个双字姓名紧连。
    # 已知人员直接保留；未知四字串继续进入拆分逻辑。
    if re.fullmatch(r"[\u4e00-\u9fff]{4}[0-9A-Za-z]?", text) and text in KNOWN_PEOPLE:
        return [text]

    if len(text) > 30:
        return [text]

    memo = {}

    def dfs(pos: int):
        if pos == len(text):
            return [[]]
        if pos in memo:
            return memo[pos]
        if not ("\u4e00" <= text[pos] <= "\u9fff"):
            return []

        results = []
        surname_lengths = get_surname_lengths_at(text, pos)

        for surname_len in surname_lengths:
            for chinese_len in (surname_len + 2, surname_len + 1):
                end = pos + chinese_len
                if end > len(text):
                    continue

                base = text[pos:end]
                if not re.fullmatch(r"[\u4e00-\u9fff]{2,4}", base):
                    continue

                token = base
                next_pos = end

                # 允许姓名后的真实字母/数字后缀，例如 张磊A、王磊1。
                if next_pos < len(text) and re.fullmatch(r"[0-9A-Za-z]", text[next_pos]):
                    token += text[next_pos]
                    next_pos += 1

                if len(text) - next_pos == 1:
                    continue

                for tail in dfs(next_pos):
                    results.append([token] + tail)

        memo[pos] = results
        return results

    candidates = dfs(0)
    if not candidates:
        surname_split = split_chinese_flight_people_by_surname(text)
        if surname_split and len(surname_split) > 1 and all(n in KNOWN_PEOPLE for n in surname_split):
            return surname_split
        return [text]

    def candidate_key(names: list):
        score = 0
        base_lengths = []

        for name in names:
            base = re.sub(r"[0-9A-Za-z]$", "", name)
            base_lengths.append(len(base))

            if base in KNOWN_PEOPLE:
                score += 30
            if len(base) == 3:
                score += 6
            elif len(base) == 2:
                score += 5
            elif len(base) == 4:
                score += 2

            if re.search(r"[0-9A-Za-z]$", name):
                score += 1

            if contains_suspicious_half_name(base):
                score -= 50

        if 2 <= len(names) <= 6:
            score += 5
        else:
            score -= 10

        # 同分时优先让靠前姓名更完整：
        # 王健林/官亮 优于 王健/林官亮。
        return score, tuple(base_lengths)

    best = max(candidates, key=candidate_key)

    if any(contains_suspicious_half_name(re.sub(r"[0-9A-Za-z]$", "", x)) for x in best):
        return [text]

    # 对“王伟李雷”“张三李四”这类 4 字紧凑双人名单，通用 DFS 可能
    # 把整串当作一个四字姓名；此时用姓氏边界结果纠正。
    if len(best) == 1 and re.fullmatch(r"[\u4e00-\u9fff]{4,15}", text):
        surname_split = split_chinese_flight_people_by_surname(text)
        if surname_split and len(surname_split) > 1 and all(n in KNOWN_PEOPLE for n in surname_split):
            return surname_split

    # Surname/length scores alone are not evidence of a name boundary.
    return best if all(re.sub(r'[0-9A-Za-z]$', '', n) in KNOWN_PEOPLE for n in best) else [text]


def parse_compact_people_with_roles(line: str) -> list:
    """
    按角色括号切分人员串，角色只附着到括号前最后一个姓名。
    避免把“王健林段伟(R)”贪婪识别成“健林段伟(R)”。
    """
    line = standardize_people_text(line)
    if not line:
        return []

    markers = list(ROLE_PAREN_RE.finditer(line))
    if not markers:
        return split_compact_people_tokens(line)

    out = []
    cursor = 0

    for marker in markers:
        chunk = re.sub(r"\s+", "", line[cursor:marker.start()])
        tokens = split_compact_people_tokens(chunk) if chunk else []

        if tokens:
            tokens[-1] = tokens[-1] + marker.group(0)
            out.extend(tokens)

        cursor = marker.end()

    tail = re.sub(r"\s+", "", line[cursor:])
    if tail:
        out.extend(split_compact_people_tokens(tail))

    return normalize_people_output(out)


def parse_people_line_flight(line: str) -> list:
    line = standardize_people_text(line)

    if not line:
        return []

    if is_bad_title_text(line):
        return []

    # 纯英文姓名：允许带角色或不带角色。无角色英文姓名仅在整行就是姓名时接受，
    # 避免把普通英文说明误识别成人员。
    if LATIN_PERSON_RE.fullmatch(line) or LATIN_BARE_PERSON_RE.fullmatch(line):
        return normalize_people_output([line])

    # 角色括号内部可能含逗号，例如 (T2,R)/(P,B)；
    # 必须先按角色边界解析，不能先把括号里的逗号当作人员分隔符。
    if ROLE_PAREN_RE.search(line):
        return normalize_people_output(parse_compact_people_with_roles(line))

    if has_clear_delimiters(line):
        parts = split_by_clear_delimiters(line)
        valid = []

        for p in parts:
            p = normalize_text(p)
            if not p or is_bad_title_text(p):
                continue
            if not is_non_person_name_noise(p):
                valid.append(p)

        return normalize_people_output(valid)

    parsed = parse_compact_people_with_roles(line)
    return normalize_people_output(parsed or ([line] if not is_non_person_name_noise(line) else []))


def parse_mixed_people_line_flight(line: str) -> list:
    """
    按原始顺序解析中英文混排人员名单。

    支持：
      ALVARO CEMBRANOS GARCIA(R)徐宝建(R)段洋硕
      John Smith(R)王伟李雷(P)
      张三李四ALVARO CEMBRANOS GARCIA(R)
      ALVARO(R)（单词外籍姓名需带角色）

    规则：
    1. 带角色的英文姓名优先识别，不受同一行中文影响；
    2. 两个及以上英文单词组成的无角色姓名，可在整行或紧邻中文时识别；
    3. 英文姓名之间及中英文之间保持原始顺序；
    4. 剩余中文片段继续使用原有稳定的中文紧凑名单解析逻辑。
    """
    line = standardize_people_text(line)
    if not line:
        return []

    # 先收集所有可靠的英文姓名跨度。
    matches = list(LATIN_PERSON_RE.finditer(line))

    # 支持无角色的多词英文姓名紧邻中文，例如 John Smith王伟。
    occupied = [(m.start(), m.end()) for m in matches]
    for m in LATIN_BARE_BEFORE_CJK_RE.finditer(line):
        if any(not (m.end() <= a or m.start() >= b) for a, b in occupied):
            continue
        matches.append(m)
        occupied.append((m.start(), m.end()))

    matches.sort(key=lambda m: m.start())

    if not matches:
        return parse_people_line_flight(line)

    out = []
    cursor = 0

    for m in matches:
        if m.start() > cursor:
            chunk = normalize_text(line[cursor:m.start()])
            if chunk:
                out.extend(parse_people_line_flight(chunk))

        token = normalize_person_display_token(m.group(0))
        if token and not is_non_person_name_noise(token):
            out.append(token)

        cursor = m.end()

    if cursor < len(line):
        tail = normalize_text(line[cursor:])
        if tail:
            out.extend(parse_people_line_flight(tail))

    return normalize_people_output(out)


def extract_people_lines_flight(card_text: str) -> list:
    lines = [normalize_text(x) for x in card_text.splitlines() if normalize_text(x)]
    people = []
    capture = False

    for line in lines:
        if line in ROLE_WORDS:
            capture = True
            continue

        if not capture:
            continue

        if is_flight_line(line) or is_reg_model_line(line) or is_old_style_header_line(line):
            break

        if PURE_DATE_PREFIX_RE.match(line):
            break

        if "航班动态" in line or "查看更多" in line or TIME_RANGE_RE.search(line):
            continue

        if re.fullmatch(r"\d{2}:\d{2}", line) or len(line) == 1:
            continue

        if is_non_person_name_noise(line):
            continue

        # 中英文混排名单统一按原始顺序解析。英文姓名即使与中文同处一行也不能丢失。
        result = parse_mixed_people_line_flight(line)
        if result:
            people.extend(result)

    return normalize_people_output(people)


def _parse_ferry_route_from_description(desc: str):
    dep_cn = ""
    arr_cn = ""
    found_airports = []
    temp = desc

    for name in AIRPORT_NAMES:
        if name in temp:
            pos = temp.find(name)
            found_airports.append((pos, name))
            temp = temp.replace(name, "〇" * len(name), 1)

    found_airports.sort(key=lambda x: x[0])

    if len(found_airports) >= 2:
        return found_airports[0][1], found_airports[-1][1]

    for keyword in ["去", "前往", "至", "返回"]:
        if keyword in desc:
            left_part, right_part = desc.split(keyword, 1)

            for name in AIRPORT_NAMES:
                if name in left_part and not dep_cn:
                    dep_cn = name
                if name in right_part and not arr_cn:
                    arr_cn = name

            if dep_cn or arr_cn:
                return dep_cn, arr_cn

    return dep_cn, arr_cn


def is_probably_people_zone(line: str) -> bool:
    line = standardize_people_text(line)

    if not line:
        return False

    if is_bad_title_text(line):
        return False

    if any(w in line for w in TRANSPORT_HINT_WORDS):
        return False

    if any(w in line for w in TASK_TITLE_WORDS):
        return False

    if "地点" in line or "任务" in line or "事项" in line or "类型" in line:
        return False

    if re.search(r"[：:。，、]", line) and not has_clear_delimiters(line):
        return False

    mode, result = parse_people_line_conservatively(line)
    return mode in ("split", "keep") and bool(result)


def extract_people_lines_generic(lines: list, consumed_idx: set, title_text: str = "", location: str = ""):
    people = []
    extra_lines = []

    title_text = normalize_text(title_text)
    location = normalize_text(location)

    tail_candidates = []
    explicit_people_idx = set()
    # Explicit person sections can precede remarks; don't inspect only the tail.
    in_people = False
    for idx, raw in enumerate(lines):
        line = normalize_text(raw)
        if line.rstrip('：:') in ROLE_WORDS:
            in_people = True
            continue
        if in_people and (idx in consumed_idx or re.match(r'^(?:备注|说明|地点|任务|类型)\s*[:：]', line)):
            in_people = False
        if in_people and line and not is_non_person_name_noise(line):
            tail_candidates.append((idx, line))
            explicit_people_idx.add(idx)

    for idx in (range(len(lines) - 1, -1, -1) if not tail_candidates else []):
        if idx in consumed_idx:
            continue

        line = normalize_text(lines[idx])

        if not line:
            continue

        if is_probably_people_zone(line):
            tail_candidates.append((idx, line))
        else:
            if tail_candidates:
                break

    tail_candidates.sort(key=lambda entry: entry[0])
    consumed_people_idx = set()

    for idx, line in tail_candidates:
        if idx in explicit_people_idx:
            people.extend(parse_mixed_people_line_flight(line) or [line])
            consumed_people_idx.add(idx)
            continue
        mode, result = parse_people_line_conservatively(line)

        if mode in ("split", "keep"):
            people.extend(result)
            consumed_people_idx.add(idx)

    for idx, line in enumerate(lines):
        if idx in consumed_idx or idx in consumed_people_idx:
            continue

        line = normalize_text(line)

        if not line:
            continue

        if is_bad_title_text(line):
            continue

        if line in ROLE_WORDS or is_day_header(line) or "查看更多" in line:
            continue

        if is_flight_line(line) or is_reg_model_line(line) or is_old_style_header_line(line):
            continue

        if ICAO_RE.fullmatch(line) or MODEL_ONLY_RE.fullmatch(line):
            continue

        if re.fullmatch(r"\d{2}:\d{2}", line) or len(line) == 1:
            continue

        if title_text and line == title_text:
            continue

        if location and line == location:
            continue

        if any(x in line for x in TRANSPORT_HINT_WORDS):
            extra_lines.append(line)
            continue

        is_title_like = (
            len(line) > 8
            or any(w in line for w in TASK_TITLE_WORDS)
            or any(w in line for w in GENERIC_TASK_WORDS)
        )

        if is_title_like and not is_bad_title_text(line):
            extra_lines.append(line)

    people = normalize_people_output(people)
    extra_lines = normalize_people_output(extra_lines)

    return people, extra_lines


def should_block_new_dirty_grounding(item: dict) -> bool:
    title_text = normalize_text(item.get("title_text", ""))
    raw_card_text = normalize_text(item.get("raw_card_text", ""))
    people = item.get("people_lines", [])
    location = normalize_text(item.get("location", ""))
    extra_lines = item.get("extra_lines", [])

    if item.get("task_type") not in {"停飞", "考勤", "其他"}:
        return False

    grounding_like = (
        "Grounding" in title_text
        or "grounding" in title_text
        or "Grounding" in raw_card_text
        or "grounding" in raw_card_text
        or "停飞" in title_text
    )

    people_bad = (not people) or all(is_bad_title_text(p) for p in people)
    no_useful_location = (not location) or is_bad_title_text(location)
    no_useful_extra = not [x for x in extra_lines if not is_bad_title_text(x)]
    weak_title = title_text in {"停飞Grounding", "Grounding", "grounding", "停飞"} or is_bad_title_text(title_text)

    if grounding_like and people_bad and no_useful_location and no_useful_extra and weak_title:
        return True

    return False


def parse_generic_card(card_text: str, day_header: str, page_year: int, day_task_text: str, forced_kind: str):
    lines = [normalize_text(x) for x in card_text.splitlines() if normalize_text(x)]

    if not lines:
        return None

    date_info = extract_date(day_header, page_year)

    if not date_info:
        return None

    year, month, day_num = date_info

    task_type = task_type_from_kind(forced_kind)
    title_text = ""
    location = ""
    start_time = ""
    end_time = ""
    dep = arr = dep_cn = arr_cn = ""
    reg = ""
    model = ""
    consumed_idx = set()
    next_day = has_next_day_marker(card_text)

    for line in lines:
        m_model = MODEL_ONLY_RE.search(line)
        if m_model and not model:
            model = m_model.group(0)

        m_reg = REG_ONLY_RE.search(line)
        if m_reg and not reg:
            reg = m_reg.group(0)

    time_line_idx = None
    time_line_prefix = ""

    for idx, line in enumerate(lines):
        prefix, st, et, suffix = split_prefix_time_suffix(line)

        if st and et:
            time_line_idx = idx
            start_time, end_time = st, et
            time_line_prefix = prefix

            if suffix and not is_bad_title_text(suffix):
                location = suffix

            if has_next_day_marker(line):
                next_day = True

            consumed_idx.add(idx)
            break

    if time_line_idx is not None and time_line_idx > 0:
        for look_back in range(time_line_idx - 1, -1, -1):
            candidate = lines[look_back]

            if is_day_header(candidate) or ICAO_RE.fullmatch(candidate) or MODEL_ONLY_RE.fullmatch(candidate):
                continue

            if is_bad_title_text(candidate):
                continue

            if re.search(r"[\u4e00-\u9fffA-Za-z]", candidate):
                title_text = strip_time_from_title(candidate)
                consumed_idx.add(look_back)
                break

    if not title_text and time_line_prefix and not is_bad_title_text(time_line_prefix):
        title_text = strip_time_from_title(time_line_prefix)

    dep_icao_seq = [line for line in lines if ICAO_RE.fullmatch(line)]

    if len(dep_icao_seq) >= 2:
        dep = dep_icao_seq[0]
        arr = dep_icao_seq[-1]
        dep_cn = AIRPORT_ICAO_TO_CN.get(dep, "")
        arr_cn = AIRPORT_ICAO_TO_CN.get(arr, "")

    if forced_kind in {"ferry", "positioning"} and (not dep_cn or not arr_cn):
        for line in lines:
            if any(x in line for x in TRANSPORT_HINT_WORDS) or any(name in line for name in AIRPORT_NAMES):
                dep_cn2, arr_cn2 = _parse_ferry_route_from_description(line)
                dep_cn = dep_cn or dep_cn2
                arr_cn = arr_cn or arr_cn2

                if dep_cn or arr_cn:
                    break

    if dep and dep_cn:
        add_airport_alias(dep, dep_cn)

    if arr and arr_cn:
        add_airport_alias(arr, arr_cn)

    if forced_kind in {"ferry", "positioning"}:
        if dep_cn and arr_cn:
            title_text = f"{dep_cn}→{arr_cn}"
        elif dep and arr:
            title_text = f"{dep}→{arr}"
        elif not title_text:
            title_text = task_type

    if not title_text:
        for line in lines:
            line_clean = strip_time_from_title(line)

            if is_bad_title_text(line_clean):
                continue

            if (
                line_clean
                and line_clean not in TASK_TITLE_WORDS
                and not ICAO_RE.fullmatch(line_clean)
                and not MODEL_ONLY_RE.fullmatch(line_clean)
            ):
                title_text = line_clean
                break

    people_lines, extra_lines = extract_people_lines_generic(
        lines,
        consumed_idx,
        title_text=title_text,
        location=location,
    )

    if task_type in {"停飞", "考勤"}:
        people_lines = [p for p in people_lines if not is_bad_title_text(p)]

        if is_bad_title_text(title_text):
            title_text = task_type

    if not start_time or not end_time:
        return None

    start_dt, valid_start = make_datetime_safe(year, month, day_num, start_time)
    end_dt, valid_end = make_datetime_safe(year, month, day_num, end_time)

    if not valid_start or not valid_end:
        return None

    diff_minutes = (end_dt - start_dt).total_seconds() / 60

    if next_day or diff_minutes < 0:
        end_dt += timedelta(days=1)

    item = {
        "day_header": day_header,
        "task_type": task_type,
        "flight_no": "",
        "title_text": title_text or task_type,
        "dep": dep,
        "arr": arr,
        "dep_cn": dep_cn,
        "arr_cn": arr_cn,
        "start_time": start_time,
        "end_time": end_time,
        "checkin_time": "",
        "checkin_place": "",
        "location": location,
        "model": model,
        "reg": reg,
        "people_lines": people_lines,
        "extra_lines": extra_lines,
        "start_dt": start_dt,
        "end_dt": end_dt,
        "raw_card_text": normalize_text(card_text),
        "kind": forced_kind,
    }

    if should_block_new_dirty_grounding(item):
        logger.info(f"拦截旧错误样式新生成：{day_header} | {title_text}")
        return None

    return item


def _route_failure_date_key(day_header: str, page_year: int) -> str:
    date_info = extract_date(day_header, page_year)
    if not date_info:
        return "unknown-date"
    year, month, day_num = date_info
    return f"{year:04d}{month:02d}{day_num:02d}"


def write_route_parse_failure_diagnostic(
    *,
    day_header: str,
    page_year: int,
    flight_no: str,
    start_time: str,
    end_time: str,
    checkin_place: str,
    card_text: str,
    diagnostics: dict,
    detail_state: str = DETAIL_READY,
) -> Path | None:
    directory = route_diagnostic_dir()
    filename = (
        f"route_parse_failed_{_route_failure_date_key(day_header, page_year)}_"
        f"{safe_name(flight_no)}.txt"
    )
    try:
        directory.mkdir(parents=True, exist_ok=True)
        airport_candidates = []
        for candidate in extract_known_airport_candidates(card_text):
            entry = {
                "name": candidate["name"],
                "preferred_name": candidate["preferred_name"],
                "icao": candidate["icao"],
            }
            if entry not in airport_candidates:
                airport_candidates.append(entry)
        payload = {
            "status": "ROUTE_PARSE_FAILED",
            "detail_state": detail_state,
            "date": _route_failure_date_key(day_header, page_year),
            "day_header": normalize_text(day_header),
            "flight_no": normalize_text(flight_no),
            "start_time": normalize_text(start_time),
            "end_time": normalize_text(end_time),
            "checkin_place": normalize_text(checkin_place),
            "sanitized_card_text": sanitize_route_card_text(card_text),
            "detected_icao_candidates": list(dict.fromkeys(ICAO_RE.findall(card_text))),
            "detected_airport_name_candidates": airport_candidates,
            "parser": diagnostics,
        }
        path = directory / filename
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return path
    except Exception as error:
        logger.warning(
            "ROUTE_PARSE_DIAGNOSTIC_WRITE_FAILED error_type=%s message=%s",
            type(error).__name__,
            safe_exception_message(error),
        )
        return None


def capture_route_parse_failure_card(page, flight_no: str, day_header: str, page_year: int) -> Path | None:
    directory = route_diagnostic_dir()
    filename = (
        f"route_parse_failed_{_route_failure_date_key(day_header, page_year)}_"
        f"{safe_name(flight_no)}.png"
    )
    try:
        directory.mkdir(parents=True, exist_ok=True)
        cards = page.locator(".cal-schedule")
        for index in range(cards.count()):
            card = cards.nth(index)
            if not card.is_visible():
                continue
            if flight_no not in normalize_text(card.inner_text()):
                continue
            path = directory / filename
            card.screenshot(path=str(path))
            return path
    except Exception as error:
        logger.warning(
            "ROUTE_PARSE_DIAGNOSTIC_SCREENSHOT_FAILED error_type=%s message=%s",
            type(error).__name__,
            safe_exception_message(error),
        )
    return None


def existing_last_good_route_for_task(
    day_header: str,
    page_year: int,
    flight_no: str,
    start_time: str,
    end_time: str,
) -> bool:
    target_date = _route_failure_date_key(day_header, page_year)
    start_suffix = f"T{start_time.replace(':', '')}00" if start_time else ""
    end_suffix = f"T{end_time.replace(':', '')}00" if end_time else ""
    for filename in ("flight.ics", "crew_schedule.ics"):
        for block in read_existing_events(filename).values():
            if extract_event_date_from_block(block) != target_date:
                continue
            summary = normalize_text(extract_summary_from_vevent(block))
            if flight_no not in summary:
                continue
            if start_suffix and not extract_dtstart_from_vevent(block).endswith(start_suffix):
                continue
            if end_suffix and not extract_dtend_from_vevent(block).endswith(end_suffix):
                continue
            if "航线：" in block and "→" in block:
                return True
    return False


def parse_flight_card(
    card_text: str,
    day_header: str,
    page_year: int,
    day_task_text: str,
):
    date_info = extract_date(day_header, page_year)

    if not date_info:
        return None

    year, month, day_num = date_info

    flight_no = extract_flight_no(card_text)
    reg, model = extract_reg_and_model(card_text)
    start_time, end_time = extract_start_end_time(card_text)
    checkin_time, checkin_place = extract_checkin(card_text)
    dep, arr, dep_cn, arr_cn, route_diagnostics = extract_airports_with_diagnostics(
        card_text,
        day_task_text,
        flight_no,
        checkin_place=checkin_place,
    )
    people_lines = extract_people_lines_flight(card_text)
    next_day = has_next_day_marker(card_text)

    if not flight_no or not start_time or not end_time:
        return None

    start_dt, valid_start = make_datetime_safe(year, month, day_num, start_time)
    end_dt, valid_end = make_datetime_safe(year, month, day_num, end_time)

    if not valid_start or not valid_end:
        return None

    diff_minutes = (end_dt - start_dt).total_seconds() / 60

    if next_day or diff_minutes < 0:
        end_dt += timedelta(days=1)

    route_parse_failed = not all((dep, arr, dep_cn, arr_cn))
    preserve_last_good = False
    if route_parse_failed:
        write_route_parse_failure_diagnostic(
            day_header=day_header,
            page_year=page_year,
            flight_no=flight_no,
            start_time=start_time,
            end_time=end_time,
            checkin_place=checkin_place,
            card_text=card_text,
            diagnostics=route_diagnostics,
        )
        logger.warning(
            "ROUTE_PARSE_FAILED date=%s flight_no=%s start=%s end=%s final_stage=%s",
            _route_failure_date_key(day_header, page_year),
            flight_no,
            start_time,
            end_time,
            route_diagnostics.get("final_stage", "failed"),
        )
        preserve_last_good = existing_last_good_route_for_task(
            day_header,
            page_year,
            flight_no,
            start_time,
            end_time,
        )
        if preserve_last_good:
            logger.warning(
                "ROUTE_PARSE_FAILED_USING_LAST_GOOD_DATA date=%s flight_no=%s",
                _route_failure_date_key(day_header, page_year),
                flight_no,
            )
        else:
            logger.warning(
                "ROUTE_PARSE_FAILED_NO_LAST_GOOD_DATA date=%s flight_no=%s",
                _route_failure_date_key(day_header, page_year),
                flight_no,
            )

    return {
        "day_header": day_header,
        "task_type": "航班",
        "flight_no": flight_no,
        "title_text": "",
        "dep": dep,
        "arr": arr,
        "dep_cn": dep_cn,
        "arr_cn": arr_cn,
        "start_time": start_time,
        "end_time": end_time,
        "checkin_time": checkin_time,
        "checkin_place": checkin_place,
        "location": checkin_place,
        "model": model,
        "reg": reg,
        "people_lines": people_lines,
        "extra_lines": [],
        "start_dt": start_dt,
        "end_dt": end_dt,
        "raw_card_text": normalize_text(card_text),
        "kind": "flight",
        "route_parse_failed": route_parse_failed,
        "preserve_last_good_date": preserve_last_good,
        "route_parse_diagnostics": route_diagnostics,
    }


def title_icon(task_type: str) -> str:
    return {
        "航班": "✈️",
        "置位": "📍",
        "训练": "🎓",
        "摆渡": "🚐",
        "备份": "🗂",
        "待命": "🕒",
        "考勤": "📋",
        "停飞": "📋",
        "其他": "🗂",
    }.get(task_type, "🗂")


def build_title(item: dict) -> str:
    icon = title_icon(item["task_type"])
    flight_no = item["flight_no"]
    dep_cn = item["dep_cn"]
    arr_cn = item["arr_cn"]
    dep = item["dep"]
    arr = item["arr"]
    title_text = item.get("title_text", "").strip()
    cross_day = item["end_dt"].date() > item["start_dt"].date()
    suffix = "(+1)" if cross_day else ""

    if flight_no:
        if dep_cn and arr_cn:
            return f"{icon} {flight_no} {dep_cn}→{arr_cn}{suffix}"
        if dep_cn and arr:
            return f"{icon} {flight_no} {dep_cn}→{arr}{suffix}"
        if dep and arr_cn:
            return f"{icon} {flight_no} {dep}→{arr_cn}{suffix}"
        if dep and arr:
            return f"{icon} {flight_no} {dep}-{arr}{suffix}"
        return f"{icon} {flight_no}"

    if item["task_type"] in {"摆渡", "置位"}:
        if dep_cn and arr_cn:
            return f"{icon} {dep_cn}→{arr_cn}{suffix}"
        if dep and arr:
            return f"{icon} {dep}→{arr}{suffix}"

    if item["task_type"] == "停飞":
        clean_title = re.sub(
            r"\s*00:00\s*[~～\-–—]\s*(17:30|23:59)\s*$",
            "",
            title_text,
        ).strip()
        clean_title = clean_title.replace("Grounding", "").replace("grounding", "").strip()

        if clean_title and not is_bad_title_text(clean_title):
            return f"{icon} {clean_title}"

        return f"{icon} 停飞"

    if title_text and not is_bad_title_text(title_text):
        return f"{icon} {title_text}"

    return f"{icon} {item['task_type']}"


def build_description(item: dict) -> str:
    lines = [item["day_header"], f"类型：{item['task_type']}"]

    if item["flight_no"]:
        lines.append(f"航班：{item['flight_no']}")
    elif item.get("title_text") and not is_bad_title_text(item.get("title_text", "")):
        lines.append(f"事项：{item['title_text']}")

    if item["dep_cn"] and item["arr_cn"]:
        cross = "(+1)" if item["end_dt"].date() > item["start_dt"].date() else ""
        lines.append(f"航线：{item['dep_cn']} → {item['arr_cn']}{cross}")
    elif item["dep"] and item["arr"]:
        cross = "(+1)" if item["end_dt"].date() > item["start_dt"].date() else ""
        lines.append(f"航线：{item['dep']} → {item['arr']}{cross}")

    if item["location"] and not is_bad_title_text(item["location"]):
        lines.append(f"地点：{item['location']}")

    if item["checkin_time"] and item["checkin_place"]:
        lines.append(f"签到：{item['checkin_time']}｜{item['checkin_place']}")
    elif item["checkin_time"]:
        lines.append(f"签到：{item['checkin_time']}")

    lines.append(f"任务：{item['start_time']} - {item['end_time']}")

    if item["model"] and item["reg"]:
        lines.append(f"机型：{item['model']}｜注册号：{item['reg']}")
    elif item["model"]:
        lines.append(f"机型：{item['model']}")
    elif item["reg"]:
        lines.append(f"注册号：{item['reg']}")

    clean_extra = [x for x in item["extra_lines"] if not is_bad_title_text(x)]
    if clean_extra:
        lines.append("")
        lines.append("说明：")
        for x in clean_extra:
            lines.append(f"• {x}")

    clean_people = (card_people({'source_people': item['people_lines']}, [])
                    if item.get('people_source_trusted') else normalize_people_output(item["people_lines"]))
    if clean_people:
        lines.append("")
        lines.append("人员名单：")
        for p in clean_people:
            lines.append(f"• {p}")

    return "\n".join(lines)


def stable_uid_seed(item: dict) -> str:
    date_key = item["start_dt"].strftime("%Y-%m-%d")
    task_type = item["task_type"]
    flight_no = item.get("flight_no", "")
    time_key = f"{item.get('start_time', '')}-{item.get('end_time', '')}"
    route_key = f"{item.get('dep_cn', '')}-{item.get('arr_cn', '')}-{item.get('dep', '')}-{item.get('arr', '')}"
    loc_key = normalize_text(item.get("location", ""))
    reg_key = normalize_text(item.get("reg", ""))
    model_key = normalize_text(item.get("model", ""))

    stable_parts = [
        date_key,
        task_type,
        time_key,
        flight_no,
        route_key,
        loc_key,
        reg_key,
        model_key,
    ]

    if not flight_no and not route_key.replace("-", "") and not loc_key:
        stable_parts.append(normalize_text(item.get("title_text", "")))

    seed = "|".join(stable_parts)
    return stable_hash(seed)[:32]


def exact_content_signature(item: dict) -> str:
    payload = {
        "task_type": item["task_type"],
        "flight_no": item["flight_no"],
        "title_text": item.get("title_text", ""),
        "start_dt": item["start_dt"].isoformat(),
        "end_dt": item["end_dt"].isoformat(),
        "dep": item["dep"],
        "arr": item["arr"],
        "dep_cn": item["dep_cn"],
        "arr_cn": item["arr_cn"],
        "location": item["location"],
        "checkin_time": item["checkin_time"],
        "checkin_place": item["checkin_place"],
        "model": item["model"],
        "reg": item["reg"],
        "people_lines": item["people_lines"],
        "extra_lines": item["extra_lines"],
    }
    return stable_hash(json.dumps(payload, ensure_ascii=False, sort_keys=True))[:32]


def build_vevent(item: dict, version_tag: str = "") -> str:
    title = build_title(item)
    desc = build_description(item)

    if version_tag:
        desc = f"{desc}\n\n版本：{version_tag}"

    alarm_desc = f"{item['flight_no']} 签到提醒" if item["flight_no"] else f"{item.get('title_text', '任务')} 提醒"
    uid_base = stable_uid_seed(item)

    now_utc = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VEVENT",
        f"UID:{item.get('existing_uid') or uid_base + '@crew-calendar'}",
        f"DTSTAMP:{now_utc}",
        f"CREATED:{now_utc}",
        f"LAST-MODIFIED:{now_utc}",
        "SEQUENCE:1",
        f"SUMMARY:{escape_ics_text(title)}",
        f"DTSTART;TZID=Asia/Shanghai:{format_dt_local(item['start_dt'])}",
        f"DTEND;TZID=Asia/Shanghai:{format_dt_local(item['end_dt'])}",
        f"DESCRIPTION:{escape_ics_text(desc)}",
        f"X-CONTENT-SIGNATURE:{exact_content_signature(item)}",
    ]

    if item["location"] and not is_bad_title_text(item["location"]):
        lines.append(f"LOCATION:{escape_ics_text(item['location'])}")

    lines.extend(
        [
            "BEGIN:VALARM",
            f"TRIGGER:-PT{ALARM_MINUTES}M",
            f"DESCRIPTION:{escape_ics_text(alarm_desc)}",
            "ACTION:DISPLAY",
            "END:VALARM",
            "END:VEVENT",
        ]
    )

    return "\n".join(lines)


def extract_uid_from_vevent(vevent: str) -> str:
    m = re.search(r"^UID:(.+)$", vevent, flags=re.M)
    return m.group(1).strip() if m else ""


def extract_summary_from_vevent(vevent: str) -> str:
    m = re.search(r"^SUMMARY:(.+)$", vevent, flags=re.M)
    return m.group(1).strip() if m else ""


def extract_dtstart_from_vevent(vevent: str) -> str:
    m = re.search(r"^DTSTART(?:;[^:]+)?:([0-9T]+)$", vevent, flags=re.M)
    return m.group(1).strip() if m else "99999999T999999"


def extract_dtend_from_vevent(vevent: str) -> str:
    m = re.search(r"^DTEND(?:;[^:]+)?:([0-9T]+)$", vevent, flags=re.M)
    return m.group(1).strip() if m else "99999999T999999"


def extract_event_date_from_block(block: str) -> str:
    dt = extract_dtstart_from_vevent(block)
    return dt[:8] if len(dt) >= 8 else ""


def normalize_similarity_title(text: str) -> str:
    text = normalize_text(text)
    text = re.sub(r"\s*00:00\s*[~～\-–—]\s*(17:30|23:59)", "", text)
    text = text.replace("Grounding", "").replace("grounding", "")
    text = text.replace(" ", "")
    return text


def are_high_confidence_duplicates(block_a: str, block_b: str) -> bool:
    if extract_dtstart_from_vevent(block_a) != extract_dtstart_from_vevent(block_b):
        return False

    if extract_dtend_from_vevent(block_a) != extract_dtend_from_vevent(block_b):
        return False

    sa = normalize_similarity_title(extract_summary_from_vevent(block_a))
    sb = normalize_similarity_title(extract_summary_from_vevent(block_b))

    if not sa or not sb:
        return False

    if sa == sb:
        return True

    fa = FLIGHT_NO_RE.search(sa)
    fb = FLIGHT_NO_RE.search(sb)

    if fa and fb and fa.group(0) == fb.group(0):
        return True

    return False


def block_quality(block: str) -> int:
    score = 0
    summary = normalize_text(extract_summary_from_vevent(block))

    score += len(summary)

    if "航班：" in block:
        score += 10
    if "地点：" in block:
        score += 10
    if "航线：" in block:
        score += 10
    if "签到：" in block:
        score += 10
    if "机型：" in block:
        score += 10
    if "人员名单：" in block:
        score += 10

    if any(bad in block for bad in BAD_TITLE_WORDS):
        score -= 100

    if "Grounding" in block and ("00:00" in block):
        score -= 20

    return score


def cleanup_duplicate_blocks(blocks: list) -> list:
    groups = {}

    for block in blocks:
        key = (extract_dtstart_from_vevent(block), extract_dtend_from_vevent(block))
        groups.setdefault(key, []).append(block)

    final_blocks = []

    for _, group in groups.items():
        if len(group) == 1:
            final_blocks.extend(group)
            continue

        used = set()

        for i, a in enumerate(group):
            if i in used:
                continue

            cluster = [a]
            used.add(i)

            for j in range(i + 1, len(group)):
                if j in used:
                    continue

                b = group[j]

                if are_high_confidence_duplicates(a, b):
                    cluster.append(b)
                    used.add(j)

            best = max(cluster, key=block_quality)
            final_blocks.append(best)

    final_blocks.sort(key=lambda x: (extract_dtstart_from_vevent(x), extract_uid_from_vevent(x)))
    return final_blocks


def event_quality(item: dict) -> int:
    score = 0

    if item["flight_no"]:
        score += 30
    if item["dep"] or item["dep_cn"]:
        score += 10
    if item["arr"] or item["arr_cn"]:
        score += 10
    if item["dep_cn"] and item["arr_cn"]:
        score += 10
    if item["reg"]:
        score += 10
    if item["model"]:
        score += 10
    if item["checkin_time"]:
        score += 10
    if item["checkin_place"]:
        score += 10
    if item["location"]:
        score += 10
    if item["people_lines"]:
        score += 10
    if item.get("title_text") and not is_bad_title_text(item.get("title_text", "")):
        score += 10

    return score


def read_existing_events(filename: str) -> dict:
    existing = {}

    if not os.path.exists(filename):
        return existing

    try:
        with open(filename, "r", encoding="utf-8") as f:
            content = f.read()

        blocks = re.findall(r"BEGIN:VEVENT\s.*?END:VEVENT", content, flags=re.S)

        for block in blocks:
            uid = extract_uid_from_vevent(block.strip())
            if uid:
                existing[uid] = block.strip()

    except Exception as e:
        logger.warning(f"读取现有事件失败: {e}")

    return existing


def write_calendar_from_vevents(filename: str, vevents: list) -> bool:
    unique = {}

    for block in vevents:
        uid = extract_uid_from_vevent(block)
        if uid:
            unique[uid] = block.strip()

    ordered = sorted(
        unique.values(),
        key=lambda x: (extract_dtstart_from_vevent(x), extract_uid_from_vevent(x)),
    )

    content = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Crew Calendar//CN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Crew Calendar",
        "X-WR-TIMEZONE:Asia/Shanghai",
    ]
    content.extend(ordered)
    content.append("END:VCALENDAR")

    final_text = "\n".join(content)

    old_text = None

    if os.path.exists(filename):
        try:
            with open(filename, "r", encoding="utf-8") as f:
                old_text = f.read()
        except Exception:
            pass

    if old_text == final_text:
        logger.info(f"{filename} 内容未变化")
        return False

    with open(filename, "w", encoding="utf-8") as f:
        f.write(final_text)

    logger.info(f"写入 {filename}: {len(ordered)} 个事件")
    return True



def split_concat_airport_route(text: str):
    """
    解析类似：上海浦东名古屋中部 / 乌兰巴托成吉思汗上海浦东。
    返回：dep_cn, arr_cn。核心原则：按页面里的航线文字拆，不按航班号排序。

    修复点：
    - 支持“乌兰巴托成吉思汗”。
    - 避免把“上海浦东乌兰巴托成吉思汗”误拆成“上海浦东→浦东”。
    - 只接受两个完整、不重叠的机场名。
    """
    text = normalize_text(text)
    text = TIME_RANGE_RE.sub("", text)
    # 修复：跨日航段行可能残留 (+1)，例如“上海浦东大连周水子 22:50-00:55(+1)”。
    # 如果不先去掉 (+1)，后面的纯中文航线匹配会失败，导致第三段 9C8981 被漏掉。
    text = text.replace("(+1)", "").replace("（+1）", "")
    text = FLIGHT_NO_RE.sub("", text)
    text = REG_AND_MODEL_RE.sub("", text)
    text = REG_ONLY_RE.sub("", text)
    text = MODEL_ONLY_RE.sub("", text)
    text = re.sub(r"[\s→\-—–~～:：]+", "", text)

    if not text or not re.fullmatch(r"[\u4e00-\u9fff]{4,40}", text):
        return "", ""

    def preferred_name(name: str) -> str:
        icao = AIRPORT_CN_TO_ICAO.get(name, "")
        return AIRPORT_ICAO_TO_CN.get(icao, name) if icao else name

    # 第一优先级：完整前缀 + 完整后缀。
    # 例如：上海浦东 + 乌兰巴托成吉思汗。
    for dep_name in AIRPORT_NAMES:
        if not dep_name or not text.startswith(dep_name):
            continue
        rest = text[len(dep_name):]
        if not rest:
            continue
        for arr_name in AIRPORT_NAMES:
            if arr_name and rest == arr_name:
                return preferred_name(dep_name), preferred_name(arr_name)

    # 第二优先级：枚举两个不重叠机场名，要求拼起来正好覆盖全文。
    # 这样可以避免“上海浦东...浦东”这种子串误判。
    candidates = []
    for dep_name in AIRPORT_NAMES:
        if not dep_name:
            continue
        dep_start = text.find(dep_name)
        if dep_start != 0:
            continue
        dep_end = dep_start + len(dep_name)
        for arr_name in AIRPORT_NAMES:
            if not arr_name:
                continue
            arr_start = text.find(arr_name, dep_end)
            if arr_start != dep_end:
                continue
            arr_end = arr_start + len(arr_name)
            if arr_end != len(text):
                continue
            candidates.append((len(dep_name) + len(arr_name), dep_name, arr_name))

    if candidates:
        candidates.sort(reverse=True)
        return preferred_name(candidates[0][1]), preferred_name(candidates[0][2])

    def contains_known_airport_fragment(candidate: str) -> bool:
        """Reject an unknown endpoint that already contains a known airport.

        Such a value is usually a failed boundary, for example
        ``酒泉沈阳桃仙``. Returning no route is safer than inventing an airport.
        """
        return any(
            name
            and name != candidate
            and (candidate.startswith(name) or candidate.endswith(name))
            for name in AIRPORT_NAMES
        )

    # 第三优先级：已知机场 + 未知机场。
    # 这是为了以后遇到机场字典里暂时没有的新机场，也能按页面原文拆。
    # 例如：上海浦东某某新机场 -> 上海浦东 / 某某新机场；
    #       某某新机场上海浦东 -> 某某新机场 / 上海浦东。
    # 只在航线字符串本身非常干净时启用，避免把人员名单误当机场。
    if re.fullmatch(r"[\u4e00-\u9fff]{6,40}", text):
        bad_route_words = set(TRAINING_KEYWORDS + STOP_KEYWORDS + ATTENDANCE_KEYWORDS + STANDBY_KEYWORDS)
        if not any(w in text for w in bad_route_words):
            for dep_name in AIRPORT_NAMES:
                if not dep_name or not text.startswith(dep_name):
                    continue
                rest = normalize_text(text[len(dep_name):])
                if (
                    2 <= len(rest) <= 20
                    and re.fullmatch(r"[\u4e00-\u9fff]{2,20}", rest)
                    and not contains_known_airport_fragment(rest)
                ):
                    if rest not in ROLE_WORDS and rest not in TASK_TITLE_WORDS:
                        return preferred_name(dep_name), rest

            for arr_name in AIRPORT_NAMES:
                if not arr_name or not text.endswith(arr_name):
                    continue
                prefix = normalize_text(text[:len(text) - len(arr_name)])
                if (
                    2 <= len(prefix) <= 20
                    and re.fullmatch(r"[\u4e00-\u9fff]{2,20}", prefix)
                    and not contains_known_airport_fragment(prefix)
                ):
                    if prefix not in ROLE_WORDS and prefix not in TASK_TITLE_WORDS:
                        return prefix, preferred_name(arr_name)

    return "", ""


def extract_route_time_segments_from_day_block(day_block: str) -> list:
    """
    从整天 day_block 中提取多个航段：
    上海浦东名古屋中部 11:00-13:25
    名古屋中部上海浦东 14:25-17:10
    支持 1-4 段，也允许更多，按页面顺序返回。
    """
    lines = [normalize_text(x) for x in day_block.splitlines() if normalize_text(x)]
    segments = []
    seen = set()

    for line in lines:
        if not TIME_RANGE_RE.search(line):
            continue

        if "航班动态" in line:
            continue

        if is_summary_only_card(line):
            continue

        if any(k in line for k in TRAINING_KEYWORDS + STOP_KEYWORDS + ATTENDANCE_KEYWORDS + STANDBY_KEYWORDS):
            continue

        # 去掉开头的航班号/机型注册号等噪音，只保留可能的航线文字。
        route_part = TIME_RANGE_RE.sub("", line)
        route_part = FLIGHT_NO_RE.sub("", route_part)
        route_part = REG_AND_MODEL_RE.sub("", route_part)
        route_part = REG_ONLY_RE.sub("", route_part)
        route_part = MODEL_ONLY_RE.sub("", route_part)
        route_part = normalize_text(route_part)

        dep_cn, arr_cn = split_concat_airport_route(route_part)
        if not dep_cn or not arr_cn:
            continue

        m = TIME_RANGE_RE.search(line)
        if not m:
            continue

        key = (dep_cn, arr_cn, m.group(1), m.group(2))
        if key in seen:
            continue
        seen.add(key)

        segments.append(
            {
                "dep_cn": dep_cn,
                "arr_cn": arr_cn,
                "dep": AIRPORT_CN_TO_ICAO.get(dep_cn, ""),
                "arr": AIRPORT_CN_TO_ICAO.get(arr_cn, ""),
                "start_time": m.group(1),
                "end_time": m.group(2),
                "raw_line": line,
            }
        )

    # 航段顺序以页面顺序为主；如果页面读取顺序偶发错乱，再用起飞时间兜底从早到晚排序。
    # Python 排序稳定：同一时间仍保持原页面顺序。
    def _time_key(seg):
        try:
            hh, mm = map(int, seg.get("start_time", "99:99").split(":"))
            return hh * 60 + mm
        except Exception:
            return 9999

    ordered_by_time = sorted(segments, key=_time_key)
    if [x.get("start_time") for x in ordered_by_time] != [x.get("start_time") for x in segments]:
        save_text("segments_reordered_by_time.txt", "\n".join([x.get("raw_line", "") for x in ordered_by_time]))
        return ordered_by_time

    return segments


def extract_flight_numbers_from_day_block(day_block: str) -> list:
    lines = [normalize_text(x) for x in day_block.splitlines() if normalize_text(x)]
    out = []
    seen = set()

    for line in lines:
        # 优先取独立航班号行，避免描述里重复出现造成乱序。
        if is_flight_line(line) and line not in seen:
            out.append(line)
            seen.add(line)

    if out:
        return out

    for m in FLIGHT_NO_RE.finditer(day_block):
        fn = m.group(0)
        if fn not in seen:
            out.append(fn)
            seen.add(fn)

    return out




def extract_segment_checkins_from_day_block(day_block: str, segments: list) -> list:
    """
    多航段当天，逐段绑定自己附近的签到时间。
    规则：按页面行顺序扫描，遇到“HH:MM 地点 航班动态”记录为当前签到；
    遇到某段航线时间行时，把最近一次签到绑定给该航段。
    这样避免 9C8981 继承当天第一段 9C6391 的 07:55 签到。
    """
    lines = [normalize_text(x) for x in day_block.splitlines() if normalize_text(x)]
    out = [{"checkin_time": "", "checkin_place": ""} for _ in segments]
    assigned = set()

    current_time = ""
    current_place = ""

    def _parse_checkin_line(line: str):
        # 标准：07:55 上海浦东 航班动态 / 21:00 上海浦东 航班动态
        m = re.search(r"^(\d{2}:\d{2})(?:\s+([^\s]{2,30}))?\s+航班动态$", line)
        if not m:
            return "", ""

        hhmm = m.group(1)
        place = (m.group(2) or "").strip()

        if place in ["A319", "A320", "A321", "航班动态"]:
            place = ""

        if FLIGHT_NO_RE.fullmatch(place):
            place = ""

        return hhmm, place

    def _line_to_segment_key(line: str):
        if not TIME_RANGE_RE.search(line):
            return None

        if "航班动态" in line:
            return None

        if is_summary_only_card(line):
            return None

        route_part = TIME_RANGE_RE.sub("", line)
        route_part = FLIGHT_NO_RE.sub("", route_part)
        route_part = REG_AND_MODEL_RE.sub("", route_part)
        route_part = REG_ONLY_RE.sub("", route_part)
        route_part = MODEL_ONLY_RE.sub("", route_part)
        route_part = normalize_text(route_part)

        dep_cn, arr_cn = split_concat_airport_route(route_part)
        if not dep_cn or not arr_cn:
            return None

        m = TIME_RANGE_RE.search(line)
        if not m:
            return None

        return dep_cn, arr_cn, m.group(1), m.group(2)

    for line in lines:
        ci_time, ci_place = _parse_checkin_line(line)
        if ci_time:
            current_time = ci_time
            current_place = ci_place
            continue

        key = _line_to_segment_key(line)
        if not key:
            continue

        for idx, seg in enumerate(segments):
            if idx in assigned:
                continue

            seg_key = (
                seg.get("dep_cn", ""),
                seg.get("arr_cn", ""),
                seg.get("start_time", ""),
                seg.get("end_time", ""),
            )

            if key != seg_key:
                continue

            # 如果签到行没有地点，例如“11:00 航班动态”，用本航段起飞机场兜底。
            out[idx] = {
                "checkin_time": current_time,
                "checkin_place": current_place or seg.get("dep_cn", ""),
            }
            assigned.add(idx)
            break

    fallback_time, fallback_place = extract_checkin(day_block)

    for idx, seg in enumerate(segments):
        if not out[idx]["checkin_time"]:
            out[idx] = {
                "checkin_time": fallback_time,
                "checkin_place": fallback_place or seg.get("dep_cn", ""),
            }

    return out


def extract_preserved_segment_cards(day_block: str) -> list:
    """读取 DOM 阶段保留下来的每个独立航段卡片。"""
    if SEGMENT_CARD_MARKER not in day_block:
        return []

    parts = day_block.split(SEGMENT_CARD_MARKER)
    cards = []

    for part in parts[1:]:
        text = normalize_text(part)
        if not text:
            continue
        if not FLIGHT_NO_RE.search(text):
            continue
        if not TIME_RANGE_RE.search(text):
            continue
        cards.append(text)

    return cards


def extract_segment_details_from_day_block(day_block: str, flight_numbers: list) -> list:
    """
    为每个航班号提取同一张航段卡片里的签到、注册号、机型和人员名单。
    关键原则：不再把整天第一段的人员/注册号复制给后续所有航段。
    """
    cards = extract_preserved_segment_cards(day_block)
    by_flight = {}
    ordered = []

    for card in cards:
        flight_no = extract_flight_no(card)
        if not flight_no:
            continue

        reg, model = extract_reg_and_model(card)
        checkin_time, checkin_place = extract_checkin(card)
        people_lines = normalize_people_output(extract_people_lines_flight(card))
        card_segments = extract_route_time_segments_from_day_block(card)
        card_segment = card_segments[0] if card_segments else {}
        start_time, end_time = extract_start_end_time(card)
        dep_icao, arr_icao, dep_cn, arr_cn, route_diagnostics = (
            extract_airports_with_diagnostics(
                card,
                day_block,
                flight_no,
                checkin_place=checkin_place,
            )
        )
        if not dep_icao and card_segment.get("dep"):
            dep_icao = card_segment.get("dep", "")
            dep_cn = card_segment.get("dep_cn", "")
        if not arr_icao and card_segment.get("arr"):
            arr_icao = card_segment.get("arr", "")
            arr_cn = card_segment.get("arr_cn", "")

        detail = {
            "flight_no": flight_no,
            "reg": reg,
            "model": model,
            "checkin_time": checkin_time,
            "checkin_place": checkin_place,
            "people_lines": people_lines,
            "dep": dep_icao or card_segment.get("dep", ""),
            "arr": arr_icao or card_segment.get("arr", ""),
            "dep_cn": dep_cn,
            "arr_cn": arr_cn,
            "start_time": start_time or card_segment.get("start_time", ""),
            "end_time": end_time or card_segment.get("end_time", ""),
            "raw_line": card_segment.get("raw_line", card),
            "raw_card_text": card,
            "route_parse_diagnostics": route_diagnostics,
        }

        # 同一航班号只取页面中第一张完整卡片。
        if flight_no not in by_flight:
            by_flight[flight_no] = detail
            ordered.append(detail)

    # 返回与 flight_numbers 严格对齐的列表。
    result = []
    used_ordered = set()

    for idx, flight_no in enumerate(flight_numbers):
        detail = by_flight.get(flight_no)

        result.append(detail or {})

    return result


def parse_multi_segment_flight_items(day_header: str, day_block: str, page_year: int, cards: list | None = None) -> list:
    """
    通用多段航班解析。
    每一段的航班号、签到、注册号、机型和人员名单均从同一张航段卡片提取。
    """
    date_info = extract_date(day_header, page_year)
    if not date_info:
        return []

    year, month, day_num = date_info
    flight_numbers = extract_flight_numbers_from_day_block(day_block)
    segment_details = extract_segment_details_from_day_block(day_block, flight_numbers)
    detailed_segments = [
        {
            "dep": detail.get("dep", ""),
            "arr": detail.get("arr", ""),
            "dep_cn": detail.get("dep_cn", ""),
            "arr_cn": detail.get("arr_cn", ""),
            "start_time": detail.get("start_time", ""),
            "end_time": detail.get("end_time", ""),
            "raw_line": detail.get("raw_line", ""),
        }
        for detail in segment_details
        if all(
            detail.get(key)
            for key in ("dep", "arr", "dep_cn", "arr_cn", "start_time", "end_time")
        )
    ]
    if len(detailed_segments) == len(flight_numbers) and len(detailed_segments) >= 2:
        segments = detailed_segments
    else:
        segments = extract_route_time_segments_from_day_block(day_block)

    if len(flight_numbers) < 2 or len(segments) < 2:
        return []

    count = min(len(flight_numbers), len(segments))
    if count < 2:
        return []

    day_reg, day_model = extract_reg_and_model(day_block)
    segment_checkins = extract_segment_checkins_from_day_block(day_block, segments)
    summary_kinds = build_summary_kind_by_time(cards or [], day_header)

    items = []

    for i in range(count):
        seg = segments[i]
        flight_no = flight_numbers[i]
        detail = segment_details[i] if i < len(segment_details) else {}

        start_dt, valid_start = make_datetime_safe(year, month, day_num, seg["start_time"])
        end_dt, valid_end = make_datetime_safe(year, month, day_num, seg["end_time"])

        if not valid_start or not valid_end:
            continue

        # 跨日只按当前航段判断，不能污染同一天其它航段。
        seg_next_day_marker = "(+1)" in seg.get("raw_line", "") or "（+1）" in seg.get("raw_line", "")
        if seg_next_day_marker or (end_dt - start_dt).total_seconds() < 0:
            end_dt += timedelta(days=1)

        fallback_checkin = segment_checkins[i] if i < len(segment_checkins) else {}

        checkin_time = detail.get("checkin_time", "") or fallback_checkin.get("checkin_time", "")
        checkin_place = (
            detail.get("checkin_place", "")
            or fallback_checkin.get("checkin_place", "")
            or seg["dep_cn"]
        )

        reg = detail.get("reg", "") or day_reg
        model = detail.get("model", "") or day_model
        source_cards = [c for c in (cards or [])
                        if extract_flight_no(c.get('text', '')) == flight_no
                        and extract_start_end_time(c.get('text', '')) == (seg['start_time'], seg['end_time'])]
        source_card = source_cards[0] if len(source_cards) == 1 else {}
        kind = classify_card_kind(detail.get('raw_card_text', ''), day_header, source_card.get('source_kind', ''))
        if kind == 'generic':
            kind = summary_kinds.get((seg['start_time'], seg['end_time']), kind)
        own_people = extract_people_lines_flight(source_card.get('text', '')) if source_card else detail.get('people_lines', [])
        people_lines = card_people(source_card, own_people)

        item = {
            "day_header": day_header,
            "task_type": task_type_from_kind(kind),
            "flight_no": flight_no,
            "title_text": "",
            "dep": seg["dep"],
            "arr": seg["arr"],
            "dep_cn": seg["dep_cn"],
            "arr_cn": seg["arr_cn"],
            "start_time": seg["start_time"],
            "end_time": seg["end_time"],
            "checkin_time": checkin_time,
            "checkin_place": checkin_place,
            "location": checkin_place or seg["dep_cn"],
            "model": model,
            "reg": reg,
            "people_lines": people_lines,
            "people_source_trusted": bool(source_card.get('source_people') or source_card.get('people_nodes')),
            "preserve_last_good_date": kind == 'generic',
            "extra_lines": [],
            "start_dt": start_dt,
            "end_dt": end_dt,
            "raw_card_text": detail.get("raw_card_text") or normalize_text(day_block),
            "kind": kind,
            "multi_segment": True,
        }
        items.append(item)

    return items


def card_belongs_to_multi_segment_flight(card_text: str) -> bool:
    text = normalize_text(card_text)
    if not text:
        return False

    if is_summary_only_card(text):
        return True

    if FLIGHT_NO_RE.search(text):
        return True

    if "航班动态" in text:
        return True

    if REG_AND_MODEL_RE.search(text) or REG_ONLY_RE.search(text) or MODEL_ONLY_RE.search(text):
        return True

    segments = extract_route_time_segments_from_day_block(text)
    if segments:
        return True

    return False

def build_summary_kind_by_time(cards: list, day_header: str) -> dict:
    """
    将“置位 09:55-12:00”这类摘要卡按时间绑定到真实详情卡。
    只做精确时间匹配，避免把同一天其他正常航班误分类。
    """
    mapping = {}
    ambiguous = set()

    for card in cards:
        card_text = card.get("text", "")

        if not is_summary_only_card(card_text, day_header):
            continue

        kind = classify_card_kind(card_text, day_header)

        if kind == 'generic':
            continue

        start_time, end_time = extract_start_end_time(card_text)

        if start_time and end_time:
            key = (start_time, end_time)
            if key in mapping:
                ambiguous.add(key)
            mapping[key] = kind

    details = {}
    for card in cards:
        text = card.get('text', '')
        if is_summary_only_card(text, day_header):
            continue
        key = extract_start_end_time(text)
        details.setdefault(key, set()).add((extract_flight_no(text), normalize_text(text)))
    return {key: kind for key, kind in mapping.items() if key not in ambiguous and len(details.get(key, ())) == 1}


def prepare_items(day_blocks, page_year: int) -> list:
    raw_items = []
    classification_log = []

    for day in day_blocks:
        day_header = day["day_header"]
        day_block = day["day_block"]
        cards = day["cards"]
        summary_kind_by_time = build_summary_kind_by_time(cards, day_header)

        # 页面有时同时返回“整块详情卡”和拆出的单航段卡。
        # 记录干净单航段卡，后面跳过同航班同时间的整块卡，避免重复和人员噪声。
        clean_segment_keys = set()
        for clean_card in cards:
            clean_text = detail_card_parse_text(clean_card)
            if SEGMENT_CARD_MARKER in clean_text:
                continue
            clean_flight_no = extract_flight_no(clean_text)
            clean_start, clean_end = extract_start_end_time(clean_text)
            if clean_flight_no and clean_start and clean_end:
                clean_segment_keys.add((clean_flight_no, clean_start, clean_end))

        multi_flight_items = parse_multi_segment_flight_items(day_header, day_block, page_year, cards)

        if multi_flight_items:
            classification_log.append(
                f"{day_header} | MULTI_SEGMENT_FLIGHT | count={len(multi_flight_items)}\n"
                + "\n".join(
                    [
                        f"{build_title(item)} | {item['start_time']}-{item['end_time']}"
                        for item in multi_flight_items
                    ]
                )
                + "\n---"
            )
            raw_items.extend(multi_flight_items)

        # 如果同一天已经存在真实详情卡片，就跳过“航班 11:00-17:10”这类摘要兜底卡。
        # 如果已启用多段航班解析，则跳过属于航班详情的卡片，避免重复生成单段航班。
        day_has_real_detail_card = bool(multi_flight_items)
        if not day_has_real_detail_card:
            for c in cards:
                text = detail_card_parse_text(c)
                if not text:
                    continue
                if is_summary_only_card(text, day_header):
                    continue
                k = classify_card_kind(text, day_header, c.get('source_kind', ''))
                if k in {"flight", "training", "positioning", "ferry", "standby", "attendance", "stop"} or (extract_flight_no(text) and all(extract_start_end_time(text))):
                    day_has_real_detail_card = True
                    break

        for idx, card in enumerate(cards, start=1):
            card_text = detail_card_parse_text(card)
            if card.get("summary_fallback"):
                classification_log.append(
                    f"{day_header} | card#{idx} | title=SKIPPED_SUMMARY_FALLBACK\n{card_text}\n---"
                )
                continue
            kind = classify_card_kind(card_text, day_header, card.get('source_kind', ''))
            forced_summary_kind = None

            card_flight_no = extract_flight_no(card_text)
            card_start, card_end = extract_start_end_time(card_text)
            card_key = (card_flight_no, card_start, card_end)

            if SEGMENT_CARD_MARKER in card_text and card_key in clean_segment_keys:
                classification_log.append(
                    f"{day_header} | card#{idx} | kind={kind} | title=SKIPPED_COMPOSITE_DUPLICATE\n{card_text}\n---"
                )
                continue

            # 详情卡本身常包含“航班动态”，容易被识别为航班。
            # 若同一天存在时间完全一致的“置位/摆渡”摘要，则以摘要任务类型为准。
            if not is_summary_only_card(card_text, day_header) and not card.get('source_kind') and kind == "generic":
                card_start, card_end = extract_start_end_time(card_text)
                forced_summary_kind = summary_kind_by_time.get((card_start, card_end))

                if forced_summary_kind:
                    kind = forced_summary_kind

            if any((i['flight_no'], i['start_time'], i['end_time']) == card_key for i in multi_flight_items):
                classification_log.append(
                    f"{day_header} | card#{idx} | kind={kind} | title=SKIPPED_BY_MULTI_SEGMENT\n{card_text}\n---"
                )
                continue

            if day_has_real_detail_card and is_summary_only_card(card_text, day_header):
                classification_log.append(
                    f"{day_header} | card#{idx} | kind={kind} | title=SKIPPED_SUMMARY_DUPLICATE\n{card_text}\n---"
                )
                continue

            if kind == "flight" or (card_flight_no and card_start and card_end and kind in {'positioning', 'ferry', 'generic'}):
                item = parse_flight_card(card_text, day_header, page_year, day_block)
                if item:
                    item['task_type'] = task_type_from_kind(kind)
                    item['kind'] = kind
            elif kind in {"positioning", "ferry"} and forced_summary_kind == kind:
                # 详情卡具有完整航班结构，只是任务类型来自同时间摘要。
                # 先按航班卡解析，保留航班号/航线/人员，再覆盖任务类型。
                item = parse_flight_card(card_text, day_header, page_year, day_block)

                if item:
                    item["task_type"] = task_type_from_kind(kind)
                    item["kind"] = kind
            else:
                item = parse_generic_card(
                    card_text,
                    day_header,
                    page_year,
                    day_block,
                    forced_kind=kind,
                )

            if item and card.get("summary_fallback"):
                item["summary_fallback"] = True

                if not item.get("extra_lines"):
                    item["extra_lines"] = []

                item["extra_lines"].append("来源：页面摘要行，未展开到详细任务卡片")

            if item:
                item["people_lines"] = card_people(card, normalize_people_output(item.get("people_lines", [])))
                item['people_source_trusted'] = bool(card.get('source_people') or card.get('people_nodes'))
                if card_flight_no and kind == 'generic':
                    item['preserve_last_good_date'] = True

            title = build_title(item) if item else "SKIPPED"
            fallback_mark = " | SUMMARY_FALLBACK" if card.get("summary_fallback") else ""

            classification_log.append(
                f"{day_header} | card#{idx} | kind={kind}{fallback_mark} | title={title}\n{card_text}\n---"
            )

            if item:
                raw_items.append(item)

    save_text("classification_log.txt", "\n\n".join(classification_log))

    best_map = {}

    for item in raw_items:
        key = exact_content_signature(item)
        q = event_quality(item)
        item["quality"] = q

        if key not in best_map or q > best_map[key]["quality"]:
            best_map[key] = item

    items = list(best_map.values())

    for item in items:
        item.pop("quality", None)

    # Updating a task's type/roster must update the subscribed event, not replace
    # its identity. Only reuse a uniquely matched existing same-flight/time UID.
    old_uids = {}
    for block in read_existing_events('crew_schedule.ics').values():
        number = FLIGHT_NO_RE.search(extract_summary_from_vevent(block))
        if number:
            key = (number[0], extract_dtstart_from_vevent(block), extract_dtend_from_vevent(block))
            old_uids.setdefault(key, set()).add(extract_uid_from_vevent(block))
    for item in items:
        key = (item.get('flight_no'), item['start_dt'].strftime('%Y%m%dT%H%M%S'), item['end_dt'].strftime('%Y%m%dT%H%M%S'))
        uids = old_uids.get(key, set())
        if len(uids) == 1:
            item['existing_uid'] = next(iter(uids))
    items.sort(key=lambda x: (x["start_dt"], build_title(x)))
    return items

def build_version_tag() -> str:
    return datetime.now(SH_TZ).strftime("%Y-%m-%d %H:%M")


def merge_history_replace_scraped_dates(filename: str, bucket_items: list, scraped_dates: set, version_tag: str) -> list:
    existing_map = read_existing_events(filename)
    existing_blocks = list(existing_map.values())
    new_blocks = [build_vevent(item, version_tag=version_tag) for item in bucket_items]

    kept_old_blocks = []
    removed_count = 0

    for block in existing_blocks:
        event_date = extract_event_date_from_block(block)

        if event_date in scraped_dates:
            removed_count += 1
            continue

        kept_old_blocks.append(block)

    merged_blocks = kept_old_blocks + new_blocks
    merged_blocks = cleanup_duplicate_blocks(merged_blocks)

    logger.info(
        f"{filename}: scraped_dates={sorted(scraped_dates)} removed_old={removed_count} add_new={len(new_blocks)} final={len(merged_blocks)}"
    )

    return merged_blocks


def exclude_dates_protected_by_last_good_route(items: list[dict]) -> tuple[list[dict], set[str]]:
    protected_dates = {
        item["start_dt"].strftime("%Y%m%d")
        for item in items
        if item.get("preserve_last_good_date")
    }
    if protected_dates:
        logger.warning(
            "ROUTE_PARSE_FAILED_USING_LAST_GOOD_DATA protected_dates=%s",
            sorted(protected_dates),
        )
        items = [
            item
            for item in items
            if item["start_dt"].strftime("%Y%m%d") not in protected_dates
        ]
    return items, protected_dates


def create_multi_calendars_from_blocks(day_blocks, page_year: int):
    items = prepare_items(day_blocks, page_year)
    items, _ = exclude_dates_protected_by_last_good_route(items)
    version_tag = build_version_tag()

    buckets = {
        "flight": [],
        "positioning": [],
        "training": [],
        "ferry": [],
        "other": [],
    }

    for item in items:
        buckets[task_bucket(item["task_type"])].append(item)

    total_items = (
        buckets["flight"]
        + buckets["positioning"]
        + buckets["training"]
        + buckets["ferry"]
        + buckets["other"]
    )
    total_items.sort(key=lambda x: (x["start_dt"], build_title(x)))

    scraped_dates = {item["start_dt"].strftime("%Y%m%d") for item in total_items}

    save_text("scraped_dates.txt", "\n".join(sorted(scraped_dates)))

    save_text(
        "items_summary.txt",
        "\n".join(
            [
                f"{item['start_dt'].strftime('%Y-%m-%d %H:%M')} | {item['task_type']} | {build_title(item)}"
                for item in total_items
            ]
        ),
    )

    changed_root = False

    changed_root |= write_calendar_from_vevents(
        "flight.ics",
        merge_history_replace_scraped_dates("flight.ics", buckets["flight"], scraped_dates, version_tag),
    )

    changed_root |= write_calendar_from_vevents(
        "positioning.ics",
        merge_history_replace_scraped_dates("positioning.ics", buckets["positioning"], scraped_dates, version_tag),
    )

    changed_root |= write_calendar_from_vevents(
        "training.ics",
        merge_history_replace_scraped_dates("training.ics", buckets["training"], scraped_dates, version_tag),
    )

    changed_root |= write_calendar_from_vevents(
        "ferry.ics",
        merge_history_replace_scraped_dates("ferry.ics", buckets["ferry"], scraped_dates, version_tag),
    )

    changed_root |= write_calendar_from_vevents(
        "other.ics",
        merge_history_replace_scraped_dates("other.ics", buckets["other"], scraped_dates, version_tag),
    )

    changed_root |= write_calendar_from_vevents(
        "crew_schedule.ics",
        merge_history_replace_scraped_dates("crew_schedule.ics", total_items, scraped_dates, version_tag),
    )

    if ensure_artifact_dir():
        write_calendar_from_vevents(
            os.path.join(ARTIFACT_DIR, "flight.ics"),
            [
                build_vevent(item, version_tag=version_tag)
                for item in buckets["flight"]
            ],
        )

        write_calendar_from_vevents(
            os.path.join(ARTIFACT_DIR, "positioning.ics"),
            [
                build_vevent(item, version_tag=version_tag)
                for item in buckets["positioning"]
            ],
        )

        write_calendar_from_vevents(
            os.path.join(ARTIFACT_DIR, "training.ics"),
            [
                build_vevent(item, version_tag=version_tag)
                for item in buckets["training"]
            ],
        )

        write_calendar_from_vevents(
            os.path.join(ARTIFACT_DIR, "ferry.ics"),
            [build_vevent(item, version_tag=version_tag) for item in buckets["ferry"]],
        )

        write_calendar_from_vevents(
            os.path.join(ARTIFACT_DIR, "other.ics"),
            [build_vevent(item, version_tag=version_tag) for item in buckets["other"]],
        )

        write_calendar_from_vevents(
            os.path.join(ARTIFACT_DIR, "crew_schedule.ics"),
            [build_vevent(item, version_tag=version_tag) for item in total_items],
        )

    save_text("changed_root_flag.txt", str(changed_root))

    logger.info(
        f"本次抓到 {len(total_items)} 个任务；保留历史，只替换本次抓到日期；分类强约束已启用"
    )


def existing_last_good_detail_for_day(day_header: str, page_year: int) -> bool:
    date_info = extract_date(day_header, page_year)
    if not date_info:
        return False
    year, month, day_num = date_info
    target_date = f"{year:04d}{month:02d}{day_num:02d}"

    for filename in ("flight.ics", "crew_schedule.ics"):
        for block in read_existing_events(filename).values():
            if extract_event_date_from_block(block) != target_date:
                continue
            summary = normalize_text(extract_summary_from_vevent(block))
            if "页面摘要行" in block or "航班详情待同步" in summary:
                continue
            if summary in {"航班", "🗂 航班"} and not FLIGHT_NO_RE.search(summary):
                continue
            return True
    return False


def log_detail_refresh_failure(day_header: str, page_year: int) -> None:
    if existing_last_good_detail_for_day(day_header, page_year):
        logger.warning(
            "DETAIL_REFRESH_FAILED_USING_LAST_GOOD_DATA date=%s",
            day_header,
        )
    else:
        logger.warning(
            "DETAIL_REFRESH_FAILED_NO_LAST_GOOD_DATA date=%s",
            day_header,
        )


def capture_visible_route_failures(
    page,
    day_header: str,
    page_year: int,
    day_block: str,
    cards: list,
) -> None:
    """Persist a card-only diagnostic only for a real flight with no route."""
    for card in cards:
        card_text = detail_card_parse_text(card)
        if classify_card_kind(card_text, day_header) != "flight":
            continue
        flight_no = extract_flight_no(card_text)
        start_time, end_time = extract_start_end_time(card_text)
        if not flight_no or not start_time or not end_time:
            continue
        checkin_time, checkin_place = extract_checkin(card_text)
        del checkin_time
        dep, arr, dep_cn, arr_cn, diagnostics = extract_airports_with_diagnostics(
            card_text,
            day_block,
            flight_no,
            checkin_place=checkin_place,
        )
        if all((dep, arr, dep_cn, arr_cn)):
            continue
        write_route_parse_failure_diagnostic(
            day_header=day_header,
            page_year=page_year,
            flight_no=flight_no,
            start_time=start_time,
            end_time=end_time,
            checkin_place=checkin_place,
            card_text=card_text,
            diagnostics=diagnostics,
        )
        capture_route_parse_failure_card(page, flight_no, day_header, page_year)


def collect_day_blocks(page, page_year: int | None = None) -> list:
    load_all_visible_tasks(page)

    if page_year is None:
        page_year = detect_page_year(page)

    day_headers = get_day_headers(page)
    save_text("day_headers.txt", "\n".join(day_headers))

    summary_task_map = get_day_summary_task_map(page)

    result = []

    for idx, header in enumerate(day_headers):
        next_header = day_headers[idx + 1] if idx + 1 < len(day_headers) else None
        key = safe_name(header)

        day_block = ""
        cards = []
        has_real_detail = False

        fallback_text = normalize_text(summary_task_map.get(header, ""))

        try:
            _, day_block, cards, has_real_detail = expand_day_get_real_detail(
                page,
                header,
                next_header=next_header,
                fallback_text=fallback_text,
                retries=1,
            )

            if has_real_detail:
                logger.info(f"日期 {header} 使用真实详情卡片")
                capture_visible_route_failures(
                    page,
                    header,
                    page_year,
                    day_block,
                    cards,
                )
            else:
                logger.warning(f"日期 {header} 未确认真实详情；摘要不写入ICS")
                log_detail_refresh_failure(header, page_year)
                day_block = ""
                cards = []

            save_text(f"block_{key}.txt", day_block)

            save_text(
                f"cards_{key}.txt",
                "\n\n==========\n\n".join(
                    [
                        f"[card]{' SUMMARY_FALLBACK' if c.get('summary_fallback') else ''}\n{c['text']}"
                        for c in cards
                    ]
                ),
            )

            if has_real_detail and cards:
                result.append(
                    {
                        "day_header": header,
                        "day_block": day_block,
                        "cards": cards,
                    }
                )

        except Exception as e:
            logger.error(f"处理日期 {header} 失败: {e}", exc_info=True)
            log_detail_refresh_failure(header, page_year)

    logger.info(f"收集了 {len(result)} 个日期的数据")
    return result


def snapshot_existing_calendars():
    if not ensure_artifact_dir():
        return

    backups = []

    for name in [
        "crew_schedule.ics",
        "flight.ics",
        "ferry.ics",
        "training.ics",
        "positioning.ics",
        "other.ics",
    ]:
        if os.path.exists(name):
            backup_path = os.path.join(ARTIFACT_DIR, f"backup_{name}")
            shutil.copy(name, backup_path)
            backups.append(name)

    save_text("backed_up_files.txt", "\n".join(backups))


def emit_auth_status(status: AuthStatus) -> None:
    print(f"AUTH_STATUS={status.value}", flush=True)


def _new_cloud_login_diagnostic() -> dict:
    return {
        "format": "crew-cloud-login-diagnostic-v1",
        "stages": [],
        "last_stage": "",
        "error_category": "",
        "guard_status": "",
        "auth_status": "",
        "auth_page_type": "",
        "auth_method": "",
        "otp_requests": 0,
        "imap_reads": 0,
        "page": {},
    }


def _safe_cookie_names(values) -> list[str]:
    names: set[str] = set()
    for value in values or []:
        name = str(value)[:64]
        if re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            names.add(name)
    return sorted(names)[:20]


def _cloud_stage_reporter(diagnostic: dict):
    def report(stage: str, details: dict) -> None:
        if stage not in LOGIN_STAGE_NAMES:
            return
        entry = {"stage": stage}
        if stage == "DYNAMIC_TAB_OPENED":
            diagnostic["auth_page_type"] = "DYNAMIC_OTP"
            print("AUTH_PAGE_TYPE=DYNAMIC_OTP", flush=True)
        if stage == "OTP_REQUEST_CLICKED":
            diagnostic["otp_requests"] = max(
                int(diagnostic.get("otp_requests", 0)),
                max(1, int(details.get("attempt", 1))),
            )
        if stage == "IMAP_BASELINE_RECORDED":
            diagnostic["imap_reads"] = max(
                int(diagnostic.get("imap_reads", 0)),
                max(1, int(details.get("attempt", 1))),
            )
        if stage == "OTP_MAIL_RECEIVED":
            otp_length = int(details.get("otp_length", 0))
            entry["otp_length"] = otp_length
            print(
                f"LOGIN_STAGE={stage} OTP_LENGTH={otp_length}",
                flush=True,
            )
        elif stage in {
            "OTP_ATTEMPT_STARTED",
            "IMAP_BASELINE_RECORDED",
            "OTP_REQUEST_CLICKED",
            "OTP_ATTEMPT_TIMEOUT",
            "OTP_RETRY_WAIT_STARTED",
            "OTP_RETRY_READY",
        }:
            attempt = min(3, max(1, int(details.get("attempt", 1))))
            entry["attempt"] = attempt
            print(
                f"LOGIN_STAGE={stage} ATTEMPT={attempt}",
                flush=True,
            )
        elif stage in {
            "SSO_SESSION_PROBE",
            "MISSION_SINGLE_NAVIGATION_RESULT",
        }:
            domain = str(details.get("domain", "")).lower()
            path = str(details.get("path", ""))
            main_frame_domain = str(
                details.get("main_frame_domain", "")
            ).lower()
            main_frame_path = str(details.get("main_frame_path", ""))
            http_status = max(
                0,
                min(599, int(details.get("http_status", 0))),
            )
            task_area_visible = bool(
                details.get("task_area_visible", False)
            )
            entry.update(
                {
                    "domain": domain,
                    "path": path,
                    "main_frame_domain": main_frame_domain,
                    "main_frame_path": main_frame_path,
                    "http_status": http_status,
                    "task_area_visible": task_area_visible,
                }
            )
            if stage == "SSO_SESSION_PROBE":
                entry["cp_cookie_names"] = _safe_cookie_names(
                    details.get("cp_cookie_names", [])
                )
                entry["business_cookie_names"] = _safe_cookie_names(
                    details.get("business_cookie_names", [])
                )
            print(
                f"{stage}="
                + json.dumps(
                    entry,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ),
                flush=True,
            )
        elif stage == "SSO_BUSINESS_COOKIE_READY":
            entry["cookie_names"] = _safe_cookie_names(
                details.get("cookie_names", [])
            )
            print(
                "SSO_BUSINESS_COOKIE_READY="
                + json.dumps(
                    entry,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ),
                flush=True,
            )
        elif stage == "LOGIN_STATE_WAIT_STARTED":
            print("LOGIN_STATE_WAIT_STARTED", flush=True)
        elif stage == "LOGIN_STATE_CONFIRMED":
            state = str(details.get("state", ""))
            entry["state"] = state
            print(f"LOGIN_STATE_CONFIRMED={state}", flush=True)
        elif stage == "QR_HEADING_FIRST_SEEN_MS":
            elapsed_ms = max(0, int(details.get("elapsed_ms", 0)))
            entry["elapsed_ms"] = elapsed_ms
            print(
                f"QR_HEADING_FIRST_SEEN_MS={elapsed_ms}",
                flush=True,
            )
        elif stage == "TOGGLE_CANDIDATES_INSPECTED":
            safe_diagnostic = details.get("diagnostic", {})
            entry["diagnostic"] = safe_diagnostic
            print(
                "LOGIN_TOGGLE_DIAGNOSTIC="
                + json.dumps(
                    safe_diagnostic,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ),
                flush=True,
            )
        else:
            print(f"LOGIN_STAGE={stage}", flush=True)
        diagnostic["stages"].append(entry)
        diagnostic["last_stage"] = stage

    return report


def _emit_auth_io_counts(diagnostic: dict) -> None:
    otp_requests = max(0, int(diagnostic.get("otp_requests", 0)))
    imap_reads = max(0, int(diagnostic.get("imap_reads", 0)))
    print(f"OTP_REQUESTS={otp_requests}", flush=True)
    print(f"IMAP_READS={imap_reads}", flush=True)


def _cloud_error_category(diagnostic: dict) -> str:
    stages = {
        item.get("stage")
        for item in diagnostic.get("stages", ())
        if isinstance(item, dict)
    }
    if "DYNAMIC_TAB_OPENED" not in stages:
        return "LOGIN_SWITCH_FAILED"
    if "OTP_REQUEST_CLICKED" not in stages:
        return "OTP_REQUEST_FAILED"
    if "OTP_ATTEMPT_TIMEOUT" in stages and "OTP_FIELD_FILLED" not in stages:
        return "OTP_TIMEOUT"
    if "OTP_FIELD_FILLED" not in stages:
        return "OTP_PARSE_FAILED"
    if "LOGIN_BUTTON_CLICKED" in stages:
        return "POST_LOGIN_HANDOFF_INCOMPLETE"
    return "LOGIN_RESULT_UNKNOWN"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc_timestamp(value: datetime) -> str:
    return (
        value.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _parse_utc_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _read_auth_control_state(path: Path | None) -> dict:
    if path is None or not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    if payload.get("format") != AUTH_CONTROL_FORMAT:
        return {}
    return payload


def _otp_guard_status(
    path: Path | None,
    *,
    now: datetime | None = None,
) -> AuthStatus | None:
    if path is None or not path.exists():
        return None
    raw = _read_auth_control_state(path).get("last_otp_request_at")
    requested_at = _parse_utc_timestamp(raw)
    if requested_at is None or _format_utc_timestamp(requested_at) != raw:
        print("OTP_CONTROL_INVALID", flush=True)
        return AuthStatus.PAGE_CHANGED_OR_UNKNOWN
    current = (now or _utc_now()).astimezone(timezone.utc)
    if current - requested_at < OTP_COOLDOWN_DURATION:
        return AuthStatus.AUTH_DEFERRED_OTP_COOLDOWN
    return None


def _otp_cooldown_active(path: Path | None, *, now: datetime | None = None) -> bool:
    return _otp_guard_status(path, now=now) is not None


def _safe_auth_failure_reason(value: str) -> str:
    normalized = re.sub(r"[^A-Z0-9_]+", "_", str(value).upper()).strip("_")
    return normalized[:64]


def _write_auth_control_state(
    path: Path | None,
    *,
    requested_at: datetime,
    result: str,
    failure_reason: str = "",
) -> None:
    if path is None:
        return
    payload = {
        "format": AUTH_CONTROL_FORMAT,
        "last_otp_request_at": _format_utc_timestamp(requested_at),
        "last_otp_result": _safe_auth_failure_reason(result),
        "last_failure_reason": _safe_auth_failure_reason(failure_reason),
    }
    temporary = path.with_suffix(path.suffix + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _emit_page_changed_snapshot(snapshot: dict) -> None:
    print(f"LOGIN_PAGE_DOMAIN={snapshot.get('domain', '')}", flush=True)
    print(f"LOGIN_PAGE_PATH={snapshot.get('path', '')}", flush=True)
    print(f"LOGIN_PAGE_TITLE={snapshot.get('title', '')}", flush=True)
    visible = snapshot.get("visible_elements", {})
    for key in (
        "qr_login_page",
        "password_login_tab",
        "dynamic_login_tab",
        "username_field",
        "password_field",
        "image_captcha_field",
        "phone_field",
        "otp_request_button",
        "otp_field",
        "slider",
        "mission_area",
    ):
        value = "true" if bool(visible.get(key)) else "false"
        print(f"LOGIN_VISIBLE_{key.upper()}={value}", flush=True)


def _write_cloud_auth_diagnostic(
    page,
    diagnostic: dict,
    observation: AuthObservation,
    error_category: str = "",
) -> None:
    diagnostic["auth_status"] = observation.status.value
    diagnostic["error_category"] = error_category
    diagnostic["page"] = collect_safe_login_page_snapshot(page)
    if error_category:
        print(f"LOGIN_ERROR_CATEGORY={error_category}", flush=True)
    if observation.status == AuthStatus.PAGE_CHANGED_OR_UNKNOWN:
        _emit_page_changed_snapshot(diagnostic["page"])

    configured_path = os.environ.get(AUTH_DIAGNOSTIC_PATH_ENV, "").strip()
    if not configured_path:
        return
    path = Path(configured_path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(
                diagnostic,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    except Exception:
        print("AUTH_DIAGNOSTIC_WRITE_FAILED", flush=True)
        try:
            temporary.unlink(missing_ok=True)
        except Exception:
            pass


def attempt_cloud_dynamic_password_login(
    page,
    *,
    auth_control_path: Path | None = None,
    now: datetime | None = None,
) -> AuthObservation:
    diagnostic = _new_cloud_login_diagnostic()
    diagnostic["auth_method"] = "DYNAMIC_OTP"
    print("AUTH_METHOD=DYNAMIC_OTP", flush=True)
    stage_reporter = _cloud_stage_reporter(diagnostic)
    request_timestamp = (now or _utc_now()).astimezone(timezone.utc)
    phone_number = os.environ.get("CREW_PHONE", "").strip()
    email_address = os.environ.get("IMAP_EMAIL", "").strip()
    auth_code = os.environ.get("IMAP_AUTH_CODE", "")
    if not phone_number or not email_address or not auth_code:
        observation = AuthObservation(
            AuthStatus.LOGIN_REQUIRED_DYNAMIC_OTP,
            AuthSignals(dynamic_otp_form=True, login_url_hint=True),
        )
        _write_cloud_auth_diagnostic(
            page,
            diagnostic,
            observation,
            "OTP_REQUEST_FAILED",
        )
        _emit_auth_io_counts(diagnostic)
        return observation

    if _otp_cooldown_active(auth_control_path, now=request_timestamp):
        diagnostic["guard_status"] = "OTP_COOLDOWN_ACTIVE"
        print("OTP_COOLDOWN_ACTIVE", flush=True)
        observation = AuthObservation(
            AuthStatus.AUTH_DEFERRED_OTP_COOLDOWN,
            AuthSignals(dynamic_otp_form=True, login_url_hint=True),
        )
        _write_cloud_auth_diagnostic(
            page,
            diagnostic,
            observation,
            "OTP_COOLDOWN_ACTIVE",
        )
        _emit_auth_io_counts(diagnostic)
        return observation

    request_recorded = False

    def reserve_otp_event(_attempt: int) -> None:
        nonlocal request_recorded, request_timestamp
        if request_recorded:
            return
        request_timestamp = (now or _utc_now()).astimezone(timezone.utc)
        if _otp_cooldown_active(auth_control_path, now=request_timestamp):
            raise OtpCooldownActiveError("OTP_COOLDOWN_ACTIVE")
        _write_auth_control_state(
            auth_control_path,
            requested_at=request_timestamp,
            result="REQUESTED",
        )
        diagnostic["otp_requests"] = max(
            1,
            int(diagnostic.get("otp_requests", 0)),
        )
        request_recorded = True

    otp_reader = ImapOtpReader(
        email_address,
        auth_code,
        host=IMAP_HOST,
        port=IMAP_PORT,
    )
    try:
        observation = complete_dynamic_password_login(
            page,
            otp_reader,
            manual_timeout_seconds=1,
            phone_number=phone_number,
            allow_manual_slider=False,
            save_diagnostics=False,
            stage_reporter=stage_reporter,
            expected_otp_length=6,
            max_otp_attempts=1,
            before_otp_request=reserve_otp_event,
        )
    except OtpCooldownActiveError:
        diagnostic["guard_status"] = "OTP_COOLDOWN_ACTIVE"
        print("OTP_COOLDOWN_ACTIVE", flush=True)
        observation = AuthObservation(
            AuthStatus.AUTH_DEFERRED_OTP_COOLDOWN,
            AuthSignals(dynamic_otp_form=True, login_url_hint=True),
        )
        error_category = "OTP_COOLDOWN_ACTIVE"
    except LoginToggleError as exc:
        observation = AuthObservation(
            AuthStatus.PAGE_CHANGED_OR_UNKNOWN,
            AuthSignals(),
        )
        error_category = exc.category
    except LoginPageStateError as exc:
        observation = AuthObservation(
            AuthStatus.PAGE_CHANGED_OR_UNKNOWN,
            AuthSignals(),
        )
        error_category = exc.category
    except AdditionalVerificationRequiredError:
        observation = AuthObservation(
            AuthStatus.ADDITIONAL_VERIFICATION_REQUIRED,
            AuthSignals(additional_verification=True),
        )
        error_category = "ADDITIONAL_VERIFICATION_REQUIRED"
    except OtpParseError:
        observation = AuthObservation(
            AuthStatus.PAGE_CHANGED_OR_UNKNOWN,
            AuthSignals(),
        )
        error_category = "OTP_PARSE_FAILED"
    except (OtpConfigurationError, OtpMailboxError, OtpTimeoutError):
        observation = AuthObservation(
            AuthStatus.NETWORK_OR_SITE_ERROR,
            AuthSignals(network_or_site_error=True),
        )
        error_category = _cloud_error_category(diagnostic)
    except OtpError:
        observation = AuthObservation(
            AuthStatus.PAGE_CHANGED_OR_UNKNOWN,
            AuthSignals(),
        )
        error_category = _cloud_error_category(diagnostic)
    except Exception:
        observation = AuthObservation(
            AuthStatus.NETWORK_OR_SITE_ERROR,
            AuthSignals(network_or_site_error=True),
        )
        error_category = _cloud_error_category(diagnostic)
    else:
        error_category = (
            _cloud_error_category(diagnostic)
            if observation.status == AuthStatus.PAGE_CHANGED_OR_UNKNOWN
            else ""
        )
    finally:
        otp_reader.close()

    if request_recorded:
        result = (
            "AUTHENTICATED"
            if observation.status == AuthStatus.AUTHENTICATED
            else "FAILED"
        )
        failure_reason = "" if result == "AUTHENTICATED" else (
            error_category or observation.status.value
        )
        try:
            _write_auth_control_state(
                auth_control_path,
                requested_at=request_timestamp,
                result=result,
                failure_reason=failure_reason,
            )
        except Exception:
            print("OTP_CONTROL_UPDATE_FAILED", flush=True)

    _write_cloud_auth_diagnostic(
        page,
        diagnostic,
        observation,
        error_category,
    )
    _emit_auth_io_counts(diagnostic)
    return observation


def attempt_cloud_adaptive_login(
    page,
    *,
    auth_control_path: Path | None = None,
    now: datetime | None = None,
) -> AuthObservation:
    diagnostic = _new_cloud_login_diagnostic()
    stage_reporter = _cloud_stage_reporter(diagnostic)
    try:
        requirement = prepare_login_page_for_auth_method(
            page,
            stage_reporter=stage_reporter,
        )
    except (LoginToggleError, LoginPageStateError) as exc:
        observation = AuthObservation(
            AuthStatus.PAGE_CHANGED_OR_UNKNOWN,
            AuthSignals(),
        )
        category = getattr(exc, "category", type(exc).__name__)
        _write_cloud_auth_diagnostic(
            page,
            diagnostic,
            observation,
            str(category),
        )
        _emit_auth_io_counts(diagnostic)
        return observation
    except Exception:
        observation = AuthObservation(
            AuthStatus.NETWORK_OR_SITE_ERROR,
            AuthSignals(network_or_site_error=True),
        )
        _write_cloud_auth_diagnostic(
            page,
            diagnostic,
            observation,
            "LOGIN_PAGE_TYPE_DETECTION_FAILED",
        )
        _emit_auth_io_counts(diagnostic)
        return observation

    if requirement.status == AuthStatus.LOGIN_REQUIRED_PASSWORD_CAPTCHA:
        diagnostic["auth_page_type"] = "PASSWORD_CAPTCHA"
        diagnostic["auth_method"] = "PASSWORD_CAPTCHA"
        print("AUTH_PAGE_TYPE=PASSWORD_CAPTCHA", flush=True)
        print("AUTH_METHOD=PASSWORD_CAPTCHA", flush=True)
        observation = attempt_cloud_password_captcha_login(
            page,
            diagnostic=diagnostic,
        )
        if observation.status == AuthStatus.LOGIN_REQUIRED_DYNAMIC_OTP:
            print("AUTH_PAGE_TYPE=DYNAMIC_OTP", flush=True)
            print("AUTH_METHOD=DYNAMIC_OTP", flush=True)
            return attempt_cloud_dynamic_password_login(
                page,
                auth_control_path=auth_control_path,
                now=now,
            )
        error_category = (
            "PASSWORD_CAPTCHA_FAILED"
            if observation.status
            == AuthStatus.LOGIN_REQUIRED_PASSWORD_CAPTCHA_FAILED
            else ""
        )
        _write_cloud_auth_diagnostic(
            page,
            diagnostic,
            observation,
            error_category,
        )
        _emit_auth_io_counts(diagnostic)
        return observation

    if requirement.status == AuthStatus.LOGIN_REQUIRED_DYNAMIC_OTP:
        print("AUTH_PAGE_TYPE=DYNAMIC_OTP", flush=True)
        print("AUTH_METHOD=DYNAMIC_OTP", flush=True)
        return attempt_cloud_dynamic_password_login(
            page,
            auth_control_path=auth_control_path,
            now=now,
        )

    observation = (
        requirement
        if requirement.status
        in {
            AuthStatus.NETWORK_OR_SITE_ERROR,
            AuthStatus.PAGE_CHANGED_OR_UNKNOWN,
        }
        else AuthObservation(
            AuthStatus.PAGE_CHANGED_OR_UNKNOWN,
            requirement.signals,
        )
    )
    _write_cloud_auth_diagnostic(
        page,
        diagnostic,
        observation,
        "LOGIN_PAGE_TYPE_UNKNOWN",
    )
    _emit_auth_io_counts(diagnostic)
    return observation


def resolve_persistent_profile_dir() -> Path | None:
    configured = os.environ.get(PERSISTENT_PROFILE_DIR_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if os.name == "nt":
        return WINDOWS_DEFAULT_PROFILE_DIR
    return None


def _path_is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _validate_persistent_profile_dir(profile_dir: Path) -> None:
    repository_dir = Path(__file__).resolve().parent
    if _path_is_within(profile_dir, repository_dir):
        raise RuntimeError("持久浏览器目录必须位于Git仓库之外")

    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        daily_edge_dir = (
            Path(local_app_data)
            / "Microsoft"
            / "Edge"
            / "User Data"
        )
        if _path_is_within(profile_dir, daily_edge_dir):
            raise RuntimeError("不得使用日常Edge用户目录作为自动化profile")


def resolve_auth_control_path(profile_dir: Path | None) -> Path | None:
    configured = os.environ.get(AUTH_CONTROL_PATH_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if profile_dir is None:
        return None
    return profile_dir.parent / "auth-control.json"


def _validate_auth_control_path(path: Path | None) -> None:
    if path is None:
        return
    repository_dir = Path(__file__).resolve().parent
    if _path_is_within(path, repository_dir):
        raise RuntimeError("验证码熔断状态必须位于Git仓库之外")


def resolve_auth_backup_path(profile_dir: Path | None) -> Path | None:
    configured = os.environ.get(AUTH_BACKUP_PATH_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if profile_dir is None:
        return None
    return profile_dir.parent / "auth-backup" / "crew-auth-session.json"


def _load_local_auth_backup(path: Path | None) -> AuthBundle | None:
    if path is None or not path.exists():
        return None
    try:
        return load_auth_bundle_file(path)
    except AuthBundleError:
        return None


def _recover_persistent_authentication(
    playwright,
    context,
    page,
    *,
    initial_observation: AuthObservation,
    local_backup: AuthBundle | None,
    secret_bundle: AuthBundle | None,
    channel: str,
) -> AuthObservation:
    if not is_login_required_status(initial_observation.status):
        return initial_observation

    uncertain_observation: AuthObservation | None = None
    for source, candidate in (
        ("LOCAL_BACKUP", local_backup),
        ("SECRET_BUNDLE", secret_bundle),
    ):
        if candidate is None:
            continue
        try:
            verification = verify_auth_bundle(
                playwright,
                candidate,
                channel=channel,
            )
        except Exception:
            verification = AuthObservation(
                AuthStatus.NETWORK_OR_SITE_ERROR,
                AuthSignals(network_or_site_error=True),
            )
        logger.info(
            "AUTH_RECOVERY_SOURCE=%s STATUS=%s",
            source,
            verification.status.value,
        )
        if verification.status == AuthStatus.AUTHENTICATED:
            try:
                restore_auth_bundle_to_existing_context(context, candidate)
                recovered = navigate_and_probe(page)
            except Exception:
                return AuthObservation(
                    AuthStatus.NETWORK_OR_SITE_ERROR,
                    AuthSignals(network_or_site_error=True),
                )
            if recovered.status == AuthStatus.AUTHENTICATED:
                logger.info("AUTH_RECOVERY_APPLIED=%s", source)
                return recovered
            if not is_login_required_status(recovered.status):
                return recovered
            continue
        if not is_login_required_status(verification.status):
            uncertain_observation = verification

    # An uncertain bundle verification is not proof that authentication has
    # expired, so it must not be followed by an OTP request.
    return uncertain_observation or initial_observation


def _write_filtered_auth_backup(context, path: Path | None) -> None:
    if path is None:
        return
    repository_dir = Path(__file__).resolve().parent
    if _path_is_within(path, repository_dir):
        raise RuntimeError("本地认证备份必须位于Git仓库之外")

    bundle = AuthBundle(
        capture_storage_state(context),
        capture_session_storage(context),
    )
    payload = json.dumps(
        auth_bundle_to_dict(bundle),
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    ) + "\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        temporary.write_text(payload, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def run() -> int:
    logger.info("=" * 60)
    logger.info("开始执行航班日历爬虫")
    logger.info("代码版本: multi-task-v15-positioning-time-bound")
    logger.info("=" * 60)

    secret_bundle = None
    try:
        secret_bundle = decode_auth_bundle(
            os.environ.get("CREW_STORAGE_STATE_B64", "")
        )
    except AuthBundleError:
        pass

    profile_dir = resolve_persistent_profile_dir()
    backup_path = resolve_auth_backup_path(profile_dir)
    local_backup = None
    if profile_dir is not None:
        _validate_persistent_profile_dir(profile_dir)
        local_backup = _load_local_auth_backup(backup_path)
    auth_control_path = resolve_auth_control_path(profile_dir)
    _validate_auth_control_path(auth_control_path)

    browser = None
    context = None
    channel = ""

    try:
        with sync_playwright() as p:
            try:
                if profile_dir is not None:
                    profile_dir.mkdir(parents=True, exist_ok=True)
                    configured_channel = os.environ.get(
                        BROWSER_CHANNEL_ENV,
                        "",
                    ).strip()
                    channel = (
                        configured_channel
                        or ("msedge" if os.name == "nt" else "")
                    )
                    launch_options = {
                        "user_data_dir": str(profile_dir),
                        "headless": HEADLESS,
                        "viewport": {"width": 1400, "height": 1000},
                    }
                    if channel:
                        launch_options["channel"] = channel
                    context = p.chromium.launch_persistent_context(
                        **launch_options
                    )
                else:
                    browser = p.chromium.launch(headless=HEADLESS)
                    if secret_bundle is None:
                        context = browser.new_context(
                            viewport={"width": 1400, "height": 1000},
                        )
                    else:
                        context = create_context_from_auth_bundle(
                            browser,
                            secret_bundle,
                            viewport={"width": 1400, "height": 1000},
                        )

                if profile_dir is not None and context.pages:
                    page = context.pages[0]
                else:
                    page = context.new_page()
                page.set_default_timeout(90000)
                page.set_default_navigation_timeout(90000)

                observation = navigate_and_probe(page)
                if profile_dir is not None:
                    observation = _recover_persistent_authentication(
                        p,
                        context,
                        page,
                        initial_observation=observation,
                        local_backup=local_backup,
                        secret_bundle=secret_bundle,
                        channel=channel,
                    )
                used_cloud_fallback = False
                if is_login_required_status(observation.status):
                    used_cloud_fallback = True
                    # The supported automatic recovery path is deliberately
                    # limited to the dynamic-password tab.  Account/password
                    # variants may be detected, but are never submitted.
                    observation = attempt_cloud_dynamic_password_login(
                        page,
                        auth_control_path=auth_control_path,
                    )
                    if (
                        observation.status == AuthStatus.AUTHENTICATED
                        and profile_dir is not None
                    ):
                        _write_filtered_auth_backup(context, backup_path)
                if (
                    observation.status
                    == AuthStatus.PAGE_CHANGED_OR_UNKNOWN
                    and not used_cloud_fallback
                ):
                    diagnostic = _new_cloud_login_diagnostic()
                    _write_cloud_auth_diagnostic(
                        page,
                        diagnostic,
                        observation,
                        "LOGIN_RESULT_UNKNOWN",
                    )
                emit_auth_status(observation.status)
                if observation.status != AuthStatus.AUTHENTICATED:
                    return STATUS_EXIT_CODES[observation.status]

                snapshot_existing_calendars()
                rebuild_airport_indexes()
                open_mission_page(page)
                if profile_dir is not None:
                    _write_filtered_auth_backup(context, backup_path)

                page_year = detect_page_year(page)
                save_text("page_year.txt", str(page_year))
                logger.info(f"页面年份: {page_year}")

                recognized_day_headers = get_day_headers(page)
                day_blocks = collect_day_blocks(page)
                total_cards = sum(
                    len(day.get("cards") or [])
                    for day in day_blocks
                    if isinstance(day, dict)
                )

                if recognized_day_headers and total_cards == 0:
                    raise RuntimeError(
                        "已识别日期块但未抓到任何任务卡片，"
                        "停止写入，保护现有 ICS"
                    )
                if not day_blocks:
                    raise RuntimeError(
                        "未抓到任何任务块，停止写入，保护现有 ICS"
                    )

                create_multi_calendars_from_blocks(day_blocks, page_year)

                logger.info("=" * 60)
                logger.info("执行完成")
                logger.info("=" * 60)
                return STATUS_EXIT_CODES[AuthStatus.AUTHENTICATED]
            finally:
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass
                if browser is not None:
                    try:
                        browser.close()
                    except Exception:
                        pass

    except Exception as error:
        logger.error(
            "正式抓取执行失败（%s）：%s；现有 ICS 不会由失败步骤提交。",
            type(error).__name__,
            safe_exception_message(error),
        )
        return 1

if __name__ == "__main__":
    raise SystemExit(run())
