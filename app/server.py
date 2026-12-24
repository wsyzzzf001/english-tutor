#!/usr/bin/env python3
# 一年级英语口语 AI 外教 — 后端
import os, json, sqlite3, uuid, hashlib, secrets, time, base64, asyncio, re, datetime, io
from pathlib import Path
import edge_tts, httpx
import logging
log = logging.getLogger("uvicorn.error")
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, FileResponse, StreamingResponse
import uvicorn
from faster_whisper import WhisperModel

BASE = Path(os.environ.get("XM_BASE", "/base"))
DATA = BASE / "data"
DATA.mkdir(parents=True, exist_ok=True)
DB = DATA / "app.db"
STATIC = Path(__file__).parent / "static"


def _read_version():
    """版本号唯一来源：项目根目录的 VERSION 文件（/base/VERSION 或镜像里的 /app/VERSION）"""
    for p in (BASE / "VERSION", Path(__file__).resolve().parent.parent / "VERSION",
              Path(__file__).resolve().parent / "VERSION", Path("/app/VERSION")):
        try:
            v = p.read_text().strip()
            if v:
                return v
        except Exception:
            pass
    return "0.0.0"


APP_VERSION = _read_version()
FFMPEG = os.environ.get("XM_FFMPEG", "ffmpeg")

ARK_URL = os.environ.get("XM_ARK_URL", "https://ark.cn-beijing.volces.com/api/plan/v3/chat/completions")
ARK_MODEL = os.environ.get("XM_ARK_MODEL", "deepseek-v4.1-flash-1214")
TRANS_MODEL = os.environ.get("XM_TRANS_MODEL", "deepseek-v4.1-flash-economy")
ARK_KEY = os.environ.get("XM_ARK_KEY", "")

VOICES = {
    "ava": ("en-US-AvaMultilingualNeural", "温柔女声（Ava）"),
    "emma": ("en-US-EmmaMultilingualNeural", "亲和女声（Emma）"),
    "sonia": ("en-GB-SoniaNeural", "英式女声（Sonia）"),
    "ana": ("en-US-AnaNeural", "童声（Ana）"),
    "michelle": ("en-US-MichelleNeural", "温柔亲切（Michelle）"),
    "emily": ("en-IE-EmilyNeural", "柔和（Emily）"),
}
SPEED_RATE = {"slow": "-20%", "normal": "-5%", "fast": "+12%"}
DIFFICULTY = {
    1: "L1 入门（Pre-A1）：每次只问一个词或 yes/no 问题。你的每句话只有 2-4 个词，比如 'What is this?' 'Do you like apples?' 'Blue!'。",
    2: "L2 初级（Starters+）：用 3-5 个词的简单句，问 what / where / who。鼓励孩子用一两个词或短句回答。",
    3: "L3 中级（A1 Movers）：用 5-7 个词的完整句子，可以问 why / how。鼓励孩子说完整句子，比如 'I like to play football.'。",
    4: "L4 进阶（A2 Flyers）：用 7-10 个词的自然句子，聊今天发生的事、感受和想法，多问开放问题。",
}
DURATION_SEC = 15 * 60
CFG_DEFAULTS = {
    "duration_sec": str(DURATION_SEC),
    "default_voice": "emily",
    "default_speed": "slow",
    "default_difficulty": "1",
    "default_teacher_name": "Emma",
    "default_persona": "温柔",
    "ark_url": ARK_URL,
    "ark_model": ARK_MODEL,
    "trans_model": TRANS_MODEL,
    "ark_key": ARK_KEY,
}

app = FastAPI()
whisper_lock = asyncio.Lock()
_model = None


def get_model():
    global _model
    if _model is None:
        _model = WhisperModel(os.environ.get("ASR_MODEL", "base"), device="cpu", compute_type="int8",
                              download_root=os.environ.get("XM_MODEL_DIR", "/models"),
                              local_files_only=True)
    return _model


# ---------- db ----------
def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def all_cfg():
    """全局设置 = 代码默认值 + global_settings 表覆盖"""
    out = dict(CFG_DEFAULTS)
    try:
        c = db()
        for r in c.execute("SELECT key,value FROM global_settings"):
            if r["key"] in out and r["value"] is not None and str(r["value"]).strip() != "":
                out[r["key"]] = str(r["value"])
        c.close()
    except Exception:
        pass
    return out


def cfg(key):
    return all_cfg().get(key, CFG_DEFAULTS.get(key, ""))


def set_cfg(d):
    c = db()
    for k, v in d.items():
        if k not in CFG_DEFAULTS:
            continue
        c.execute("INSERT INTO global_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (k, str(v)))
    c.commit()
    c.close()


def duration_for(s):
    try:
        ds = int(s.get("duration_sec") or 0)
    except Exception:
        ds = 0
    if ds <= 0:
        try:
            ds = int(cfg("duration_sec") or DURATION_SEC)
        except Exception:
            ds = DURATION_SEC
    return max(60, min(7200, ds))


def new_child_defaults():
    g = all_cfg()
    try:
        diff = max(1, min(4, int(g["default_difficulty"])))
    except Exception:
        diff = 1
    sp = g["default_speed"] if g["default_speed"] in SPEED_RATE else "slow"
    vo = g["default_voice"] if g["default_voice"] in VOICES else "emily"
    return diff, sp, vo, g["default_teacher_name"] or "Emma", g["default_persona"] or "温柔"


def init_db():
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS accounts(
        id TEXT PRIMARY KEY, role TEXT, username TEXT UNIQUE, pw_salt TEXT, pw_hash TEXT,
        display_name TEXT, parent_id TEXT, created_at TEXT);
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY, account_id TEXT, created_at TEXT);
    CREATE TABLE IF NOT EXISTS settings(child_id TEXT PRIMARY KEY, difficulty INTEGER DEFAULT 1,
        speed TEXT DEFAULT 'slow', voice TEXT DEFAULT 'emily', teacher_name TEXT DEFAULT 'Emma',
        persona TEXT DEFAULT '温柔');
    CREATE TABLE IF NOT EXISTS profiles(child_id TEXT PRIMARY KEY, content TEXT, updated_at TEXT);
    CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, child_id TEXT, started_at TEXT,
        ended_at TEXT, summary TEXT, turns INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT,
        child_id TEXT, role TEXT, text TEXT, created_at TEXT);
    CREATE TABLE IF NOT EXISTS global_settings(key TEXT PRIMARY KEY, value TEXT);
    """)
    cols = [r["name"] for r in c.execute("PRAGMA table_info(settings)")]
    if "duration_sec" not in cols:
        c.execute("ALTER TABLE settings ADD COLUMN duration_sec INTEGER DEFAULT 0")
    c.commit()
    c.close()


def h_pw(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 100000).hex()


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def add_account(role, username, password, display_name, parent_id=None):
    c = db()
    salt = secrets.token_hex(16)
    aid = secrets.token_hex(8)
    c.execute("INSERT INTO accounts VALUES(?,?,?,?,?,?,?,?)",
              (aid, role, username.strip().lower(), salt, h_pw(password, salt), display_name, parent_id, now()))
    if role == "child":
        diff, sp, vo, tn, pe = new_child_defaults()
        c.execute("INSERT OR IGNORE INTO settings(child_id,difficulty,speed,voice,teacher_name,persona,duration_sec) VALUES(?,?,?,?,?,?,0)",
                  (aid, diff, sp, vo, tn, pe))
    c.commit()
    c.close()
    return aid


def acct_from_req(request: Request):
    tok = request.cookies.get("xm_tok")
    if not tok:
        return None
    c = db()
    r = c.execute("SELECT a.* FROM tokens t JOIN accounts a ON a.id=t.account_id WHERE t.token=?", (tok,)).fetchone()
    c.close()
    return r


def get_settings(child_id):
    c = db()
    r = c.execute("SELECT * FROM settings WHERE child_id=?", (child_id,)).fetchone()
    if not r:
        diff, sp, vo, tn, pe = new_child_defaults()
        c.execute("INSERT OR IGNORE INTO settings(child_id,difficulty,speed,voice,teacher_name,persona,duration_sec) VALUES(?,?,?,?,?,?,0)",
                  (child_id, diff, sp, vo, tn, pe))
        c.commit()
        r = c.execute("SELECT * FROM settings WHERE child_id=?", (child_id,)).fetchone()
    c.close()
    return dict(r)


def get_profile(child_id):
    c = db()
    r = c.execute("SELECT content FROM profiles WHERE child_id=?", (child_id,)).fetchone()
    c.close()
    if not r or not r["content"]:
        return {}
    try:
        return json.loads(r["content"])
    except Exception:
        return {}


def profile_text(p: dict) -> str:
    if not p:
        return "（新学生，还没有记忆）"
    parts = []
    labels = [("who", "是谁"), ("level", "英语水平"), ("traits", "特点和爱好"),
              ("progress", "进步"), ("next", "下次可以聊")]
    for k, label in labels:
        if p.get(k):
            parts.append(f"{label}：{p[k]}")
    if p.get("mistakes"):
        parts.append("常错点：" + "；".join(p["mistakes"][:5]))
    return "\n".join(parts) if parts else "（新学生，还没有记忆）"


# ---------- LLM ----------
_HTTP = None


def http():
    global _HTTP
    if _HTTP is None:
        _HTTP = httpx.AsyncClient(timeout=90, limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=60))
    return _HTTP


async def llm_stream(messages, max_tokens=200, temperature=0.7):
    g = all_cfg()
    payload = {
        "model": g["ark_model"],
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "thinking": {"type": "disabled"},
        "stream": True,
    }
    async with http().stream("POST", g["ark_url"], json=payload, headers={"Authorization": f"Bearer {g['ark_key']}"}) as r:
        r.raise_for_status()
        async for line in r.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                j = json.loads(data)
            except Exception:
                continue
            delta = (j.get("choices") or [{}])[0].get("delta", {}).get("content") or ""
            if delta:
                yield delta


_SENT_CH = ".!?。！？"
_CLOSE = "\"'”’）)"


def split_sentence(buf):
    for i, ch in enumerate(buf):
        if ch not in _SENT_CH:
            continue
        if i + 1 >= len(buf):
            continue
        nxt = buf[i + 1]
        if ch == ".":
            if nxt.isdigit():
                continue
            if i > 0 and buf[i - 1] == ".":
                continue
            if nxt == ".":
                continue
        if nxt in _CLOSE:
            if i + 2 < len(buf):
                return buf[:i + 2], buf[i + 2:]
            continue
        if nxt.isspace():
            return buf[:i + 1], buf[i + 1:]
    return None, buf


async def llm(messages, max_tokens=300, temperature=0.7):
    g = all_cfg()
    payload = {
        "model": g["ark_model"],
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "thinking": {"type": "disabled"},
    }
    if True:
        r = await http().post(g["ark_url"], json=payload, headers={"Authorization": f"Bearer {g['ark_key']}"})
        r.raise_for_status()
        d = r.json()
        return d["choices"][0]["message"]["content"].strip()


async def translate_zh(text):
    """把老师说的英语翻成简单中文（复用同一份方舟套餐，不额外花钱）"""
    if not text or not text.strip():
        return ""
    try:
        g = all_cfg()
        payload = {
            "model": g["trans_model"],
            "messages": [
                {"role": "system", "content": "你是翻译。把英语老师对7岁孩子说的话翻译成自然、简单的普通话中文。只输出中文译文：不要拼音、不要英文、不要引号、不要解释。"},
                {"role": "user", "content": text.strip()},
            ],
            "max_tokens": 200,
            "temperature": 0.2,
            "thinking": {"type": "disabled"},
        }
        r = await http().post(g["ark_url"], json=payload, headers={"Authorization": f"Bearer {g['ark_key']}"})
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"].strip()
    except Exception:
        return ""


def system_prompt(settings, profile, extra=""):
    name = settings.get("teacher_name") or "Emma"
    persona = settings.get("persona") or "温柔"
    lvl = DIFFICULTY.get(int(settings.get("difficulty") or 1), DIFFICULTY[1])
    base = f"""You are {name}, a gentle, warm female English teacher talking with a 7-year-old Chinese first-grade boy. This is a friendly voice chat by phone, not a lesson: there is no fixed topic, follow the child's lead.

Child's memory:
{profile_text(profile)}

Level: {lvl}

Teaching style: {persona}. Always warm, patient, encouraging.
Rules:
- Speak mainly in simple English.
- Keep every reply very short: 1-3 short sentences, at most 25 words total — it will be spoken aloud.
- If the child makes a grammar mistake, naturally say the correct form back inside your reply. Never say "wrong" and never grade or score.
- If the child speaks Chinese, or says "I don't know / 听不懂", explain briefly in very simple Chinese, then give the English.
- Ask at most one simple question at the end, or none if the child is just chatting.
- Output plain text only: no emoji, no lists, no stage directions, no Chinese pinyin."""
    if extra:
        base += "\n" + extra
    return base


async def tts(text, voice_key="emily", speed="slow"):
    gv = cfg("default_voice")
    voice = VOICES.get(voice_key, VOICES.get(gv, VOICES["emily"]))[0]
    rate = SPEED_RATE.get(speed, "-5%")
    comm = edge_tts.Communicate(text, voice, rate=rate)
    buf = io.BytesIO()
    async for chunk in comm.stream():
        if chunk["type"] == "audio":
            buf.write(chunk["data"])
    return base64.b64encode(buf.getvalue()).decode()


async def transcribe(raw: bytes, mime: str) -> str:
    ext = ".mp4" if "mp4" in mime else (".webm" if "webm" in mime else ".wav")
    tag = uuid.uuid4().hex[:10]
    src = DATA / f"tmp_audio_{tag}{ext}"
    wav = DATA / f"tmp_audio_{tag}.wav"
    src.write_bytes(raw)
    p = await asyncio.create_subprocess_exec(FFMPEG, "-y", "-i", str(src), "-ar", "16000", "-ac", "1", str(wav),
                                             stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    await p.wait()
    async with whisper_lock:
        m = await asyncio.to_thread(get_model)
        def run():
            segs, _ = m.transcribe(str(wav), beam_size=1, vad_filter=False, without_timestamps=True, condition_on_previous_text=False)
            return " ".join(s.text.strip() for s in segs).strip()
        text = await asyncio.to_thread(run)
    for f in (src, wav):
        try: f.unlink()
        except Exception: pass
    return text


def recent_turns(session_id, limit=10):
    c = db()
    rows = c.execute("SELECT role, text FROM messages WHERE session_id=? ORDER BY id DESC LIMIT ?",
                     (session_id, limit)).fetchall()
    c.close()
    msgs = []
    for r in reversed(rows):
        if r["role"] in ("child", "teacher"):
            msgs.append({"role": "user" if r["role"] == "child" else "assistant", "content": r["text"]})
    return msgs


def save_msg(session_id, child_id, role, text):
    c = db()
    c.execute("INSERT INTO messages(session_id, child_id, role, text, created_at) VALUES(?,?,?,?,?)",
              (session_id, child_id, role, text, now()))
    if role == "child":
        c.execute("UPDATE sessions SET turns=turns+1 WHERE id=?", (session_id,))
    c.commit()
    c.close()


# ---------- 账号 / 页面接口 ----------
@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html", media_type="text/html")


@app.get("/api/state")
async def api_state(request: Request):
    c = db()
    n = c.execute("SELECT COUNT(*) n FROM accounts").fetchone()["n"]
    c.close()
    a = acct_from_req(request)
    if not a:
        return {"setup_needed": n == 0, "account": None}
    if a["role"] == "child":
        s = get_settings(a["id"])
        p = get_profile(a["id"])
        return {"setup_needed": False,
                "account": {"id": a["id"], "role": "child", "name": a["display_name"], "username": a["username"]},
                "settings": {"difficulty": s["difficulty"], "speed": s["speed"], "voice": s["voice"],
                             "teacher_name": s["teacher_name"], "persona": s["persona"],
                             "duration_sec": s["duration_sec"], "duration": duration_for(s)},
                "profile": p}
    return {"setup_needed": False, "account": {"id": a["id"], "role": "parent", "name": a["display_name"],
                                               "username": a["username"]}}


@app.post("/api/setup")
async def api_setup(request: Request):
    body = await request.json()
    c = db()
    n = c.execute("SELECT COUNT(*) n FROM accounts").fetchone()["n"]
    c.close()
    if n > 0:
        return JSONResponse({"error": "已设置过"}, status_code=400)
    pu, pp = body.get("parent_username", "").strip(), body.get("parent_password", "")
    if len(pu) < 2 or len(pp) < 4:
        return JSONResponse({"error": "家长账号至少 2 位、密码至少 4 位"}, status_code=400)
    pid = add_account("parent", pu, pp, body.get("parent_name") or "家长")
    created = []
    for ch in body.get("children", []):
        cu, cp = ch.get("username", "").strip(), ch.get("password", "")
        nm = (ch.get("name") or "").strip()
        if not nm or len(cu) < 2 or len(cp) < 4:
            continue
        try:
            add_account("child", cu, cp, nm, pid)
            created.append(cu)
        except sqlite3.IntegrityError:
            pass
    return {"ok": True, "created": created}


@app.post("/api/login")
async def api_login(request: Request):
    body = await request.json()
    u, p = body.get("username", "").strip().lower(), body.get("password", "")
    c = db()
    a = c.execute("SELECT * FROM accounts WHERE username=?", (u,)).fetchone()
    if not a or h_pw(p, a["pw_salt"]) != a["pw_hash"]:
        c.close()
        return JSONResponse({"error": "账号或密码不对"}, status_code=401)
    tok = secrets.token_hex(24)
    c.execute("INSERT INTO tokens VALUES(?,?,?)", (tok, a["id"], now()))
    c.commit()
    c.close()
    r = JSONResponse({"ok": True, "role": a["role"]})
    r.set_cookie("xm_tok", tok, max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax")
    return r


@app.post("/api/logout")
async def api_logout(request: Request):
    tok = request.cookies.get("xm_tok")
    if tok:
        c = db()
        c.execute("DELETE FROM tokens WHERE token=?", (tok,))
        c.commit()
        c.close()
    r = JSONResponse({"ok": True})
    r.delete_cookie("xm_tok")
    return r


@app.post("/api/child/settings")
async def api_child_settings(request: Request):
    a = acct_from_req(request)
    if not a or a["role"] != "child":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    body = await request.json()
    c = db()
    if "difficulty" in body:
        d = max(1, min(4, int(body["difficulty"])))
        c.execute("UPDATE settings SET difficulty=? WHERE child_id=?", (d, a["id"]))
    if "speed" in body:
        sp = body["speed"] if body["speed"] in SPEED_RATE else "slow"
        c.execute("UPDATE settings SET speed=? WHERE child_id=?", (sp, a["id"]))
    c.commit()
    s = get_settings(a["id"])
    c.close()
    return {"ok": True, "settings": {"difficulty": s["difficulty"], "speed": s["speed"]}}


def _mask_cfg(g):
    key = g.get("ark_key") or ""
    return {"ark_url": g["ark_url"], "ark_model": g["ark_model"], "trans_model": g["trans_model"],
            "ark_key_set": bool(key), "ark_key_tail": key[-4:] if key else ""}


@app.get("/api/parent/overview")
async def api_overview(request: Request):
    a = acct_from_req(request)
    if not a or a["role"] != "parent":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    c = db()
    kids = c.execute("SELECT * FROM accounts WHERE parent_id=? ORDER BY created_at", (a["id"],)).fetchall()
    out = []
    for k in kids:
        s = get_settings(k["id"])
        prof = get_profile(k["id"])
        ss = c.execute("SELECT id, started_at, ended_at, summary, turns FROM sessions WHERE child_id=? AND ended_at IS NOT NULL ORDER BY started_at DESC LIMIT 30",
                       (k["id"],)).fetchall()
        out.append({"id": k["id"], "name": k["display_name"], "username": k["username"],
                    "settings": {"difficulty": s["difficulty"], "speed": s["speed"], "voice": s["voice"],
                                 "teacher_name": s["teacher_name"], "persona": s["persona"],
                                 "duration_sec": s["duration_sec"], "duration": duration_for(s)},
                    "profile": prof,
                    "sessions": [dict(x) for x in ss]})
    c.close()
    g = all_cfg()
    return {"children": out, "voices": {k: v[1] for k, v in VOICES.items()},
            "defaults": {"duration_sec": int(duration_for({})), "default_voice": g["default_voice"],
                         "default_speed": g["default_speed"], "default_difficulty": g["default_difficulty"],
                         "default_teacher_name": g["default_teacher_name"], "default_persona": g["default_persona"]},
            "config": _mask_cfg(g)}


@app.post("/api/parent/settings")
async def api_parent_settings(request: Request):
    a = acct_from_req(request)
    if not a or a["role"] != "parent":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    b = await request.json()
    c = db()
    k = c.execute("SELECT * FROM accounts WHERE id=? AND parent_id=?", (b.get("child_id"), a["id"])).fetchone()
    if not k:
        c.close()
        return JSONResponse({"error": "no child"}, status_code=404)
    get_settings(k["id"])
    if "teacher_name" in b and b["teacher_name"].strip():
        c.execute("UPDATE settings SET teacher_name=? WHERE child_id=?", (b["teacher_name"].strip()[:20], k["id"]))
    if "persona" in b:
        c.execute("UPDATE settings SET persona=? WHERE child_id=?", (b["persona"].strip()[:30], k["id"]))
    if "voice" in b and b["voice"] in VOICES:
        c.execute("UPDATE settings SET voice=? WHERE child_id=?", (b["voice"], k["id"]))
    if "difficulty" in b:
        try:
            c.execute("UPDATE settings SET difficulty=? WHERE child_id=?", (max(1, min(4, int(b["difficulty"]))), k["id"]))
        except Exception:
            pass
    if "speed" in b and b["speed"] in SPEED_RATE:
        c.execute("UPDATE settings SET speed=? WHERE child_id=?", (b["speed"], k["id"]))
    if "duration_min" in b:
        v = str(b["duration_min"]).strip()
        try:
            ds = 0 if v == "" else max(60, min(7200, int(float(v) * 60)))
        except Exception:
            ds = 0
        c.execute("UPDATE settings SET duration_sec=? WHERE child_id=?", (ds, k["id"]))
    c.commit()
    c.close()
    return {"ok": True}


@app.post("/api/admin/settings")
async def api_admin_settings(request: Request):
    a = acct_from_req(request)
    if not a or a["role"] != "parent":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    b = await request.json()
    upd = {}
    if "duration_min" in b and str(b["duration_min"]).strip() != "":
        try:
            m = float(b["duration_min"])
        except Exception:
            return JSONResponse({"error": "时长要填数字"}, status_code=400)
        if not (1 <= m <= 120):
            return JSONResponse({"error": "时长 1-120 分钟"}, status_code=400)
        upd["duration_sec"] = str(int(m * 60))
    if "default_voice" in b and b["default_voice"] in VOICES:
        upd["default_voice"] = b["default_voice"]
    if "default_speed" in b and b["default_speed"] in SPEED_RATE:
        upd["default_speed"] = b["default_speed"]
    if "default_difficulty" in b:
        try:
            upd["default_difficulty"] = str(max(1, min(4, int(b["default_difficulty"]))))
        except Exception:
            pass
    if "default_teacher_name" in b and str(b["default_teacher_name"]).strip():
        upd["default_teacher_name"] = str(b["default_teacher_name"]).strip()[:20]
    if "default_persona" in b and str(b["default_persona"]).strip():
        upd["default_persona"] = str(b["default_persona"]).strip()[:30]
    if "ark_url" in b:
        upd["ark_url"] = str(b["ark_url"]).strip() or CFG_DEFAULTS["ark_url"]
    if "ark_model" in b and str(b["ark_model"]).strip():
        upd["ark_model"] = str(b["ark_model"]).strip()[:80]
    if "trans_model" in b and str(b["trans_model"]).strip():
        upd["trans_model"] = str(b["trans_model"]).strip()[:80]
    if "ark_key" in b and str(b["ark_key"]).strip():
        upd["ark_key"] = str(b["ark_key"]).strip()
    if upd:
        set_cfg(upd)
    if b.get("apply_voice_to_all") and upd.get("default_voice"):
        c = db()
        c.execute("UPDATE settings SET voice=? WHERE child_id IN (SELECT id FROM accounts WHERE parent_id=?)",
                  (upd["default_voice"], a["id"]))
        c.commit()
        c.close()
    g = all_cfg()
    return {"ok": True, "config": _mask_cfg(g), "defaults": {
        "duration_sec": int(duration_for({})), "default_voice": g["default_voice"],
        "default_speed": g["default_speed"], "default_difficulty": g["default_difficulty"],
        "default_teacher_name": g["default_teacher_name"], "default_persona": g["default_persona"]}}


@app.post("/api/admin/test")
async def api_admin_test(request: Request):
    a = acct_from_req(request)
    if not a or a["role"] != "parent":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    b = await request.json()
    g = all_cfg()
    url = (b.get("ark_url") or "").strip() or g["ark_url"]
    key = (b.get("ark_key") or "").strip() or g["ark_key"]
    out = {}
    for name, mk in (("teacher", "ark_model"), ("trans", "trans_model")):
        model = (b.get(mk) or "").strip() or g[mk]
        t0 = time.time()
        try:
            r = await http().post(url, json={"model": model, "messages": [{"role": "user", "content": "hi"}],
                                             "max_tokens": 1, "temperature": 0, "thinking": {"type": "disabled"}},
                                  headers={"Authorization": f"Bearer {key}"}, timeout=25)
            item = {"model": model, "ok": r.status_code == 200, "status": r.status_code,
                    "ms": int((time.time() - t0) * 1000)}
            if r.status_code != 200:
                item["detail"] = r.text[:120]
        except Exception as e:
            item = {"model": model, "ok": False, "status": 0, "ms": int((time.time() - t0) * 1000), "detail": str(e)[:120]}
        out[name] = item
    return {"ok": all(v["ok"] for v in out.values()), "results": out}


@app.post("/api/admin/password")
async def api_admin_password(request: Request):
    a = acct_from_req(request)
    if not a or a["role"] != "parent":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    b = await request.json()
    old, new = b.get("old") or "", b.get("new") or ""
    if not old or len(new) < 4:
        return JSONResponse({"error": "新密码至少 4 位"}, status_code=400)
    if h_pw(old, a["pw_salt"]) != a["pw_hash"]:
        return JSONResponse({"error": "原密码不对"}, status_code=400)
    salt = secrets.token_hex(16)
    c = db()
    c.execute("UPDATE accounts SET pw_salt=?, pw_hash=? WHERE id=?", (salt, h_pw(new, salt), a["id"]))
    c.commit()
    c.close()
    return {"ok": True}


@app.post("/api/parent/child")
async def api_add_child(request: Request):
    a = acct_from_req(request)
    if not a or a["role"] != "parent":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    b = await request.json()
    nm, u, p = (b.get("name") or "").strip(), (b.get("username") or "").strip().lower(), b.get("password") or ""
    if not nm or len(u) < 2 or len(p) < 4:
        return JSONResponse({"error": "名字/账号/密码不完整"}, status_code=400)
    try:
        add_account("child", u, p, nm, a["id"])
    except sqlite3.IntegrityError:
        return JSONResponse({"error": "账号已存在"}, status_code=400)
    return {"ok": True}


# ---------- 聊天 ----------
@app.post("/api/chat/start")
async def api_chat_start(request: Request):
    a = acct_from_req(request)
    if not a or a["role"] != "child":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    s = get_settings(a["id"])
    prof = get_profile(a["id"])
    sid = secrets.token_hex(8)
    c = db()
    c.execute("INSERT INTO sessions(id, child_id, started_at) VALUES(?,?,?)", (sid, a["id"], now()))
    c.commit()
    c.close()
    name = s["teacher_name"] or "Emma"
    msgs = [{"role": "system", "content": system_prompt(s, prof)},
            {"role": "user", "content": f"（开始通话）请用一句简短的英文跟 {a['display_name']} 打招呼，再问一个简单的问题。你是 {name}。"}]
    reply = await llm(msgs, max_tokens=120)
    reply = re.sub(r"\[.*?\]", "", reply).strip()
    save_msg(sid, a["id"], "teacher", reply)
    audio, zh = await asyncio.gather(tts(reply, s["voice"], s["speed"]), translate_zh(reply))
    return {"session_id": sid, "text": reply, "zh": zh, "audio": audio,
            "duration": duration_for(s), "difficulty": s["difficulty"], "speed": s["speed"]}


@app.post("/api/chat/turn")
async def api_chat_turn(request: Request):
    a = acct_from_req(request)
    if not a or a["role"] != "child":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    sid = request.headers.get("X-Session-Id", "")
    c = db()
    sess = c.execute("SELECT * FROM sessions WHERE id=? AND child_id=? AND ended_at IS NULL", (sid, a["id"])).fetchone()
    c.close()
    if not sess:
        return JSONResponse({"error": "session ended"}, status_code=400)
    raw = await request.body()
    if not raw:
        return JSONResponse({"error": "no audio"}, status_code=400)
    mime = request.headers.get("Content-Type", "audio/webm")
    try:
        heard = await transcribe(raw, mime)
    except Exception:
        heard = ""
    s = get_settings(a["id"])
    if not heard or len(heard.strip()) < 1:
        msg = "Hmm, I didn't hear you. Can you say it again?"
        audio, zh = await asyncio.gather(tts(msg, s["voice"], s["speed"]), translate_zh(msg))
        return {"heard": "", "reply": msg, "zh": zh, "audio": audio, "look": False}
    save_msg(sid, a["id"], "child", heard)
    prof = get_profile(a["id"])
    msgs = [{"role": "system", "content": system_prompt(s, prof)}] + recent_turns(sid)
    reply = await llm(msgs, max_tokens=200)
    reply = re.sub(r"\[.*?\]", "", reply).strip()
    save_msg(sid, a["id"], "teacher", reply)
    audio, zh = await asyncio.gather(tts(reply, s["voice"], s["speed"]), translate_zh(reply))
    look = bool(re.search(r"看看|看一下|look at|what'?s this|what is this|see this|guess what", heard, re.I))
    return {"heard": heard, "reply": reply, "zh": zh, "audio": audio, "look": look}


@app.post("/api/chat/turn_stream")
async def api_chat_turn_stream(request: Request):
    a = acct_from_req(request)
    if not a or a["role"] != "child":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    sid = request.headers.get("X-Session-Id", "")
    c = db()
    sess = c.execute("SELECT * FROM sessions WHERE id=? AND child_id=? AND ended_at IS NULL", (sid, a["id"])).fetchone()
    c.close()
    if not sess:
        return JSONResponse({"error": "session ended"}, status_code=400)
    raw = await request.body()
    if not raw:
        return JSONResponse({"error": "no audio"}, status_code=400)
    mime = request.headers.get("Content-Type", "audio/webm")
    try:
        heard = await transcribe(raw, mime)
    except Exception:
        heard = ""
    s = get_settings(a["id"])

    def ev(o):
        return (json.dumps(o, ensure_ascii=False) + "\n").encode()

    async def safe_tts(text):
        try:
            return await tts(text, s["voice"], s["speed"])
        except Exception as e:
            log.warning("safe_tts failed: %r | text=%r", e, text[:60])
            return ""

    async def gen():
        if not heard or len(heard.strip()) < 1:
            msg = "Hmm, I didn't hear you. Can you say it again?"
            yield ev({"type": "meta", "heard": "", "look": False})
            zh_t = asyncio.create_task(translate_zh(msg))
            yield ev({"type": "seg", "text": msg, "audio": await safe_tts(msg)})
            zh0 = await zh_t
            yield ev({"type": "zh", "text": zh0})
            yield ev({"type": "done", "reply": msg, "zh": zh0})
            return
        save_msg(sid, a["id"], "child", heard)
        prof = get_profile(a["id"])
        msgs = [{"role": "system", "content": system_prompt(s, prof)}] + recent_turns(sid)
        look = bool(re.search(r"看看|看一下|look at|what'?s this|what is this|see this|guess what", heard, re.I))
        yield ev({"type": "meta", "heard": heard, "look": look})
        q = asyncio.Queue()

        async def produce():
            buf = ""
            reply = ""
            try:
                async for delta in llm_stream(msgs, max_tokens=200):
                    reply += delta
                    buf += delta
                    while True:
                        sent, buf = split_sentence(buf)
                        if not sent:
                            break
                        await q.put(("s", sent))
            except Exception as e:
                if not reply:
                    await q.put(("err", str(e)))
            if buf.strip():
                await q.put(("s", buf.strip()))
            await q.put(("end", reply))

        ptask = asyncio.create_task(produce())
        pending = []
        full = ""
        zh_t = None
        try:
            while True:
                kind, val = await q.get()
                if kind == "end":
                    full = val
                    zh_t = asyncio.create_task(translate_zh(re.sub(r"\[.*?\]", "", full).strip()))
                    break
                if kind == "err":
                    full = ""
                    break
                text = re.sub(r"\[.*?\]", "", val).strip()
                if not text:
                    continue
                pending.append((text, asyncio.create_task(safe_tts(text))))
                while pending and pending[0][1].done():
                    t_text, t_task = pending.pop(0)
                    yield ev({"type": "seg", "text": t_text, "audio": t_task.result()})
            while pending:
                t_text, t_task = pending.pop(0)
                yield ev({"type": "seg", "text": t_text, "audio": await t_task})
        except BaseException:
            # 客户端断线/孩子打断：把 LLM 流和 TTS 任务停掉，别再白烧 token
            # 注意：正常结束绝不能取消 zh_t —— 否则后面的 await zh_t 会抛 CancelledError 把流打断
            stop = [t for _, t in pending] + ([ptask] if ptask is not None else [])
            if zh_t is not None and not zh_t.done():
                stop.append(zh_t)
            for t in stop:
                if not t.done():
                    t.cancel()
            try:
                await asyncio.gather(*stop, return_exceptions=True)
            except BaseException:
                pass
            raise
        full = re.sub(r"\[.*?\]", "", full).strip()
        if not full:
            full = "Sorry, I lost my words for a second. Can you say it again?"
            zh_t = asyncio.create_task(translate_zh(full))
            yield ev({"type": "seg", "text": full, "audio": await safe_tts(full)})
        else:
            save_msg(sid, a["id"], "teacher", full)
        zh = ""
        if zh_t is not None:
            try:
                zh = await asyncio.wait_for(zh_t, timeout=10)
            except Exception:
                if not zh_t.done():
                    zh_t.cancel()
                zh = ""
        yield ev({"type": "zh", "text": zh})
        yield ev({"type": "done", "reply": full, "zh": zh})

    return StreamingResponse(gen(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/chat/look")
async def api_chat_look(request: Request):
    a = acct_from_req(request)
    if not a or a["role"] != "child":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    sid = request.headers.get("X-Session-Id", "")
    raw = await request.body()
    if not raw:
        return JSONResponse({"error": "no image"}, status_code=400)
    mime = request.headers.get("Content-Type", "image/jpeg")
    b64 = base64.b64encode(raw).decode()
    s = get_settings(a["id"])
    prof = get_profile(a["id"])
    sysp = system_prompt(s, prof, extra="The child has just shown you something through the camera and said 'look at this'. Look at the picture and respond warmly about what you see, using simple English (plus a word of Chinese if useful). Then ask one simple question about it. Keep it under 25 words.")
    msgs = [{"role": "system", "content": sysp}] + recent_turns(sid, 8)
    msgs.append({"role": "user", "content": [
        {"type": "text", "text": "（孩子举给你看的东西在这张照片里）"},
        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}]})
    reply = await llm(msgs, max_tokens=200)
    reply = re.sub(r"\[.*?\]", "", reply).strip()
    save_msg(sid, a["id"], "child", "（给老师看了一张照片）")
    save_msg(sid, a["id"], "teacher", reply)
    audio, zh = await asyncio.gather(tts(reply, s["voice"], s["speed"]), translate_zh(reply))
    return {"reply": reply, "zh": zh, "audio": audio}


@app.post("/api/client_log")
async def api_client_log(request: Request):
    """浏览器端的播放/录音异常回传，方便排查（只写日志，不改任何数据）"""
    a = acct_from_req(request)
    if not a:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
        msg = str(body.get("msg", ""))[:400]
    except Exception:
        msg = "(bad body)"
    log.warning("client_log[%s]: %s", a.get("username", "?"), msg)
    return {"ok": True}


@app.post("/api/chat/end")
async def api_chat_end(request: Request):
    a = acct_from_req(request)
    if not a or a["role"] != "child":
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    b = await request.json()
    sid = b.get("session_id", "")
    c = db()
    sess = c.execute("SELECT * FROM sessions WHERE id=? AND child_id=?", (sid, a["id"])).fetchone()
    if not sess:
        c.close()
        return JSONResponse({"error": "no session"}, status_code=404)
    rows = c.execute("SELECT role, text FROM messages WHERE session_id=? ORDER BY id", (sid,)).fetchall()
    c.close()
    if not sess["ended_at"]:
        transcript = "\n".join(("孩子：" if r["role"] == "child" else "老师：") + r["text"] for r in rows if r["role"] in ("child", "teacher"))
        old = get_profile(a["id"])
        prompt = f"""这是今天一节 15 分钟英语口语聊天的对话记录：

{transcript[:6000]}

孩子之前的记忆（可能为空）：{json.dumps(old, ensure_ascii=False)}

请做两件事，输出 JSON（只输出 JSON，不要其他文字）：
1. "summary"：给家长看的中文小结（3-5 句，60-120 字）：今天聊了什么、孩子说了哪些英语、哪里说得好、哪里还需要练。用家长能懂的话，不要术语。
2. "profile"：更新后的孩子记忆（用来让老师下次记住他），合并旧记忆和今天的内容，只保留重要的、长期有用的东西，总长度不超过 500 字：
   "who"（孩子是谁：英文名、年龄、喜欢的东西、家人宠物，1-2 句）
   "level"（英语水平：能说多长的句子、大概会多少词、现在适合哪一档 L1-L4）
   "traits"（特点：敢不敢开口、爱聊什么、性格，1 句）
   "progress"（有没有进步：和以前比，或这次表现，1 句）
   "mistakes"（常错点，最多 5 条，每条短句）
   "next"（下次可以聊什么，1 条）
JSON 结构：{{"summary": "...", "profile": {{"who":"...","level":"...","traits":"...","progress":"...","mistakes":[""],"next":"..."}}}}"""
        raw = await llm([{"role": "user", "content": prompt}], max_tokens=700, temperature=0.3)
        m = re.search(r"\{.*\}", raw, re.S)
        data = {}
        if m:
            try:
                data = json.loads(m.group(0))
            except Exception:
                try:
                    data = json.loads(m.group(0).replace("\n", " "))
                except Exception:
                    data = {}
        summary = data.get("summary") or raw[:300]
        prof_new = data.get("profile") or old
        c = db()
        c.execute("UPDATE sessions SET ended_at=?, summary=? WHERE id=?", (now(), summary, sid))
        c.execute("INSERT INTO profiles(child_id, content, updated_at) VALUES(?,?,?) ON CONFLICT(child_id) DO UPDATE SET content=excluded.content, updated_at=excluded.updated_at",
                  (a["id"], json.dumps(prof_new, ensure_ascii=False), now()))
        c.commit()
        c.close()
    else:
        summary = sess["summary"] or ""
    return {"ok": True, "summary": summary}


@app.get("/api/health")
async def health():
    return {"ok": True, "version": APP_VERSION, "time": now()}


init_db()

# ── 入口端口 8181 自适应：https 直接转发，http 请求自动 301 到 https ──
def _start_sniff_proxy():
    import asyncio, threading

    async def handle(reader, writer):
        try:
            first = await asyncio.wait_for(reader.read(1), timeout=15)
            if not first:
                writer.close(); return
            if first == b"\x16":  # TLS 握手 → 原样转发给内部 uvicorn(127.0.0.1:18181)
                try:
                    ur, uw = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", int(os.environ.get("XM_INNER_PORT", "18181"))), timeout=10)
                except Exception:
                    writer.close(); return
                uw.write(first)
                async def pump(r, w):
                    try:
                        while True:
                            d = await r.read(65536)
                            if not d: break
                            w.write(d); await w.drain()
                    except Exception:
                        pass
                    finally:
                        try: w.close()
                        except Exception: pass
                await asyncio.gather(pump(reader, uw), pump(ur, writer))
                return
            # 明文 HTTP → 跳转到 https
            try:
                rest = await asyncio.wait_for(reader.read(4096), timeout=3)
            except Exception:
                rest = b""
            line = (first + rest).split(b"\r\n", 1)[0].decode("latin1", "ignore")
            parts = line.split()
            path = parts[1] if len(parts) > 1 else "/"
            host = "localhost:" + os.environ.get("XM_PORT", "8181")
            for _h in (first + rest).split(b"\r\n"):
                if _h.lower().startswith(b"host:"):
                    host = _h.split(b":", 1)[1].strip().decode("latin1", "ignore")
                    break
            body = ("<html><meta http-equiv=refresh content=0;url=https://" + host + path +
                    "><body>Please open with HTTPS</body></html>").encode()
            resp = (b"HTTP/1.1 301 Moved Permanently\r\nLocation: https://" + host.encode() + path.encode() +
                    b"\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: " + str(len(body)).encode() +
                    b"\r\nConnection: close\r\n\r\n" + body)
            writer.write(resp); await writer.drain(); writer.close()
        except Exception:
            try: writer.close()
            except Exception: pass

    def run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        srv = loop.run_until_complete(asyncio.start_server(handle, "0.0.0.0", int(os.environ.get("XM_PORT", "8181")), limit=2**20))
        loop.run_forever()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    _start_sniff_proxy()
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("XM_INNER_PORT", "18181")), ssl_certfile=str(DATA / "cert.pem"),
                ssl_keyfile=str(DATA / "key.pem"), log_level="warning")
