"""Bot quản lý kênh: thống kê YouTube, chèn link tiếp thị, gợi ý trả lời bình luận, báo cáo tuần.

Chạy: python bot/bot.py [check_videos|stats|affiliate|comments|report|draft_posts|publish_posts|all]
Với YouTube bot chỉ ĐỌC bằng khóa API công khai; không đăng, không trả lời, không sửa video.
Bài viết Facebook: bot soạn nháp vào tab "Bai viet" (Chờ duyệt); chỉ đăng bài bạn đã chuyển sang "Chờ đăng".
Mọi kết quả ghi vào Google Sheet để bạn duyệt.
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.parse

import requests

SHEET = os.environ.get("SHEET_ID", "")
YT_KEY = os.environ.get("YOUTUBE_API_KEY", "")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
SA_JSON = os.environ.get("GOOGLE_SA_JSON", "")
FB_TOKEN = os.environ.get("FB_PAGE_TOKEN", "")
FB_PAGE = os.environ.get("FB_PAGE_ID", "1401373186393078")
FB_API = "https://graph.facebook.com/v21.0"
PIXABAY = os.environ.get("PIXABAY_API_KEY", "")
SHOPEE_ID = os.environ.get("SHOPEE_APP_ID", "")
SHOPEE_SECRET = os.environ.get("SHOPEE_SECRET", "")
SHOPEE_URL = "https://open-api.affiliate.shopee.vn/graphql"
POST_TAB = "Bai viet"
MAX_POSTS_PER_DAY = int(os.environ.get("MAX_POSTS_PER_DAY", "2"))
MAX_OPEN_DRAFTS = 4
PEAK = ((11 * 60 + 30, 13 * 60), (19 * 60 + 30, 22 * 60))
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
TZ = dt.timezone(dt.timedelta(hours=7))
DISCLOSURE = "(Link tiếp thị liên kết: mình có thể nhận hoa hồng khi bạn mua qua link, giá bạn trả không đổi.) #quảngcáo"
AFF_MARK = "AFF"
BOT_TAG = "[BOT]"

_creds = None


def now():
    return dt.datetime.now(TZ)


# ---------------------------------------------------------------- Google Sheets
def _headers():
    global _creds
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account
    if _creds is None:
        _creds = service_account.Credentials.from_service_account_info(
            json.loads(SA_JSON), scopes=["https://www.googleapis.com/auth/spreadsheets"])
    if not _creds.valid:
        _creds.refresh(Request())
    return {"Authorization": "Bearer " + _creds.token}


def _sheet_call(method, url, **kw):
    """Gọi Google Sheets, tự chờ và thử lại khi bị giới hạn tốc độ (429) hoặc lỗi tạm thời (5xx)."""
    for attempt in range(6):
        r = requests.request(method, url, headers=_headers(), timeout=30, **kw)
        if r.status_code in (429, 500, 502, 503) and attempt < 5:
            wait = 20 * (attempt + 1)
            print(f"sheets {r.status_code}: chờ {wait}s rồi thử lại", flush=True)
            time.sleep(wait)
            continue
        r.raise_for_status()
        return r
    r.raise_for_status()


def sheet_get(rng):
    r = _sheet_call("GET", f"{SHEETS}/{SHEET}/values/{urllib.parse.quote(rng)}")
    return r.json().get("values", [])


def sheet_put(rng, values):
    _sheet_call("PUT", f"{SHEETS}/{SHEET}/values/{urllib.parse.quote(rng)}",
                params={"valueInputOption": "RAW"}, json={"values": values})


def sheet_append(rng, values):
    _sheet_call("POST", f"{SHEETS}/{SHEET}/values/{urllib.parse.quote(rng)}:append",
                params={"valueInputOption": "RAW", "insertDataOption": "OVERWRITE"}, json={"values": values})


def cell(row, i):
    return row[i] if len(row) > i and row[i] is not None else ""


# ---------------------------------------------------------------- Gemini
def gemini(prompt, json_mode=False, tokens=900):
    if not GEMINI_KEY:
        raise RuntimeError("thiếu GEMINI_API_KEY")
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.6, "maxOutputTokens": tokens}}
    if json_mode:
        body["generationConfig"]["responseMimeType"] = "application/json"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
    last = None
    for attempt in range(3):
        r = requests.post(url, params={"key": GEMINI_KEY}, json=body, timeout=60)
        if r.status_code in (429, 500, 502, 503):
            last = RuntimeError(f"Gemini {r.status_code}")
            time.sleep(5 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()["candidates"][0]["content"]["parts"][0]["text"]
    raise last


def gemini_json(prompt):
    text = gemini(prompt, json_mode=True)
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0) if m else text)


# ---------------------------------------------------------------- dữ liệu video
def yt_id(post_cell):
    m = re.search(r"youtu\.be/([\w-]{11})", post_cell or "") or re.search(r"[?&]v=([\w-]{11})", post_cell or "")
    return m.group(1) if m else ""


def load_videos():
    rows = sheet_get("'Noi dung'!A2:L300")
    out = []
    for i, r in enumerate(rows):
        if not cell(r, 3):
            continue
        out.append({"row": i + 2, "stt": cell(r, 0), "link": cell(r, 6),
                    "topic": cell(r, 2), "title": cell(r, 3), "desc": cell(r, 5),
                    "status": cell(r, 8), "post": cell(r, 9), "mark": cell(r, 11), "yt": yt_id(cell(r, 9))})
    return out


def yt_get(path, **params):
    if not YT_KEY:
        raise RuntimeError("thiếu YOUTUBE_API_KEY")
    r = requests.get("https://www.googleapis.com/youtube/v3/" + path, params={**params, "key": YT_KEY}, timeout=30)
    r.raise_for_status()
    return r.json()


def num(x):
    try:
        return int(x)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- 0) kiểm tra link video
def age_minutes(stt):
    """STT dạng YYMMDDHHmm theo giờ Việt Nam → số phút đã trôi qua (None nếu không đọc được)."""
    try:
        t = dt.datetime.strptime(str(stt)[:10], "%y%m%d%H%M").replace(tzinfo=TZ)
        return (now() - t).total_seconds() / 60
    except ValueError:
        return None


def task_check_videos():
    bad = 0
    for v in load_videos():
        if v["status"] not in ("Chờ duyệt", "Chờ đăng") or not v["link"].startswith("http"):
            continue
        age = age_minutes(v["stt"])
        if age is not None and age < 20:
            continue  # video có thể còn đang được tạo
        try:
            r = requests.head(v["link"], timeout=20, allow_redirects=True)
            if r.status_code == 405:
                r = requests.get(v["link"], timeout=20, stream=True)
            missing = r.status_code >= 400
        except requests.RequestException:
            continue  # lỗi mạng tạm thời, để lần sau
        if missing:
            sheet_put(f"'Noi dung'!I{v['row']}", [["Lỗi"]])
            sheet_put(f"'Noi dung'!K{v['row']}", [["Video chưa tạo được (file không tồn tại). Hãy bấm Tạo video mới."]])
            bad += 1
            print("check_videos: link hỏng ở hàng", v["row"])
    print(f"check_videos: đánh dấu {bad} video lỗi")


# ---------------------------------------------------------------- 1) thống kê
def task_stats():
    vids = [v for v in load_videos() if v["status"] == "Đã đăng" and v["yt"]]
    if not vids:
        print("stats: chưa có video YouTube đã đăng")
        return
    channel_id = ""
    for k in range(0, len(vids), 50):
        chunk = vids[k:k + 50]
        data = yt_get("videos", part="snippet,statistics", id=",".join(v["yt"] for v in chunk))
        by = {it["id"]: it for it in data.get("items", [])}
        for v in chunk:
            it = by.get(v["yt"])
            if not it:
                print("stats: không thấy video", v["yt"])
                continue
            channel_id = channel_id or it["snippet"].get("channelId", "")
            st = it.get("statistics", {})
            sheet_put(f"'Thong ke'!G{v['row']}:H{v['row']}", [[num(st.get("viewCount")), num(st.get("likeCount"))]])
            v["views"] = num(st.get("viewCount"))
    if channel_id:
        ch = yt_get("channels", part="statistics", id=channel_id).get("items", [{}])[0].get("statistics", {})
        hidden = ch.get("hiddenSubscriberCount")
        subs = "" if hidden else num(ch.get("subscriberCount"))
        pct = "" if hidden else f"{min(100, round(subs / 10, 1))}%"
        sheet_put("'Bao cao'!B2:B5", [[now().strftime("%d/%m/%Y %H:%M")], [subs if subs != "" else "ẩn"],
                                      [num(ch.get("viewCount"))], [pct or "ẩn"]])
    print(f"stats: cập nhật {len(vids)} video")


# ---------------------------------------------------------------- 2) tiếp thị liên kết
def load_catalog():
    rows = sheet_get("'Affiliate'!A2:D200")
    cat = []
    for r in rows:
        link = cell(r, 2).strip()
        if link.lower().startswith("http") and cell(r, 1).strip():
            cat.append({"kw": cell(r, 0), "name": cell(r, 1).strip(), "link": link, "net": cell(r, 3)})
    return cat


def affiliate_block(picks):
    lines = ["🛒 Sản phẩm liên quan:"] + [f"• {p['name']}: {p['link']}" for p in picks]
    return "\n\n" + "\n".join(lines) + "\n" + DISCLOSURE


# --- Shopee Affiliate Open API (GraphQL): tìm sản phẩm theo từ khóa và tạo link tiếp thị riêng của bạn
def shopee_call(query):
    import hashlib
    payload = json.dumps({"query": query}, ensure_ascii=False, separators=(",", ":"))
    ts = str(int(time.time()))
    sig = hashlib.sha256((SHOPEE_ID + ts + payload + SHOPEE_SECRET).encode("utf-8")).hexdigest()
    r = requests.post(SHOPEE_URL, data=payload.encode("utf-8"), timeout=30, headers={
        "Content-Type": "application/json",
        "Authorization": f"SHA256 Credential={SHOPEE_ID}, Timestamp={ts}, Signature={sig}"})
    try:
        d = r.json()
    except ValueError:
        raise RuntimeError(f"Shopee trả về không phải JSON ({r.status_code})")
    if d.get("errors"):
        e = d["errors"][0]
        code = (e.get("extensions") or {}).get("code", "")
        raise RuntimeError(f"Shopee lỗi {code}: {e.get('message', '')[:200]}")
    return d.get("data", {})


def shopee_search(keyword, limit=8):
    q = ("{ productOfferV2(keyword: %s, sortType: 1, page: 1, limit: %d) { nodes { itemId productName shopName "
         "priceMin priceMax commissionRate sales productLink offerLink } } }") % (json.dumps(keyword, ensure_ascii=False), limit)
    return (shopee_call(q).get("productOfferV2") or {}).get("nodes") or []


def shopee_short(url, sub):
    q = ('mutation { generateShortLink(input: {originUrl: %s, subIds: [%s]}) { shortLink } }'
         % (json.dumps(url), json.dumps(sub)))
    return (shopee_call(q).get("generateShortLink") or {}).get("shortLink", "")


def shopee_pick(title, text, sub):
    """Chọn tối đa 1 sản phẩm Shopee THẬT SỰ liên quan nội dung; trả về [{name, link}] hoặc []."""
    plan = gemini_json(
        "Bạn chọn sản phẩm tiếp thị liên kết Shopee cho một nội dung ngắn tiếng Việt.\\n"
        f"Tiêu đề: {title}\\nNội dung: {text[:500]}\\n\\n"
        "Chỉ đề xuất nếu có một loại sản phẩm vật lý, phổ thông, liên quan TRỰC TIẾP và hữu ích cho người xem nội dung này "
        "(ví dụ nội dung về mẹo tiết kiệm điện thì bóng đèn LED, ổ cắm đo điện). Nếu nội dung là tin tức, cảnh báo lừa đảo, "
        "chủ đề trừu tượng, y tế, tài chính, chính trị hoặc không có sản phẩm hợp lý thì để rỗng. Không ép.\\n"
        'Trả về JSON: {"keyword": "từ khóa tìm sản phẩm trên Shopee (tiếng Việt, 2-5 từ) hoặc rỗng"}')
    kw = (plan.get("keyword") or "").strip()
    if not kw:
        return []
    nodes = shopee_search(kw)
    if not nodes:
        return []
    listing = "\\n".join(f"{i}. {n.get('productName', '')[:90]} | giá {n.get('priceMin', '')} | đã bán {n.get('sales', '')} | "
                        f"hoa hồng {n.get('commissionRate', '')}" for i, n in enumerate(nodes))
    ch = gemini_json(
        f"Nội dung: {title}\\nTừ khóa: {kw}\\nDanh sách sản phẩm Shopee:\\n{listing}\\n\\n"
        "Chọn 1 sản phẩm hợp lý nhất cho người xem (đúng loại, bán chạy, giá phải chăng, tên không đáng ngờ). "
        "Hoa hồng chỉ dùng để chọn khi hai sản phẩm tương đương. Nếu không có sản phẩm nào thật sự phù hợp thì chọn -1.\\n"
        'Trả về JSON: {"pick": số thứ tự hoặc -1}')
    i = ch.get("pick")
    if not isinstance(i, int) or not 0 <= i < len(nodes):
        return []
    n = nodes[i]
    link = shopee_short(n.get("productLink") or n.get("offerLink") or "", sub)
    return [{"name": n.get("productName", "")[:80], "link": link}] if link else []


AFFILIATE_INLINE = os.environ.get("AFFILIATE_INLINE", "1") == "1"  # mặc định BẬT: chèn sản phẩm liên quan vào video/bài chưa đăng (đặt AFFILIATE_INLINE=0 để tắt)


def task_affiliate():
    if not AFFILIATE_INLINE:
        print("affiliate: đang tắt (AFFILIATE_INLINE=0)")
        return
    cat = load_catalog()
    use_shopee = bool(SHOPEE_ID and SHOPEE_SECRET)
    if not cat and not use_shopee:
        print("affiliate: chưa có danh mục (tab Affiliate) và chưa có khóa Shopee (SHOPEE_APP_ID, SHOPEE_SECRET)")
        return
    listing = "\\n".join(f"{i}. {c['name']} (từ khóa: {c['kw']})" for i, c in enumerate(cat))

    def pick_manual(title, topic, desc):
        if not cat:
            return []
        res = gemini_json(
            "Bạn chọn sản phẩm tiếp thị liên kết cho một nội dung ngắn tiếng Việt.\\n"
            f"Chủ đề: {topic}\\nTiêu đề: {title}\\nMô tả: {desc[:400]}\\n\\n"
            f"Danh mục sản phẩm:\\n{listing}\\n\\n"
            "Chỉ chọn sản phẩm THẬT SỰ liên quan trực tiếp tới nội dung và có ích cho người xem. "
            "Không ép chọn: nếu không có thì trả về danh sách rỗng. Tối đa 2 sản phẩm.\\n"
            'Trả về JSON đúng dạng: {"picks": [số thứ tự, ...]}')
        idx = [i for i in res.get("picks", []) if isinstance(i, int) and 0 <= i < len(cat)][:2]
        return [cat[i] for i in idx]

    def pick(title, topic, desc, sub):
        got = []
        if use_shopee:
            try:
                got = shopee_pick(title, desc, sub)
            except Exception as e:
                print("affiliate: Shopee lỗi:", str(e)[:200])
        return got or pick_manual(title, topic, desc)

    done = total = 0
    # 1) video chưa đăng: chèn vào mô tả (cột F), đánh dấu ở cột L
    for v in [v for v in load_videos() if v["status"] in ("Chờ duyệt", "Chờ đăng") and not v["mark"].startswith(AFF_MARK)]:
        total += 1
        picks = pick(v["title"], v["topic"], v["desc"], f"video{v['row']}")
        if picks:
            sheet_put(f"'Noi dung'!F{v['row']}", [[v["desc"].rstrip() + affiliate_block(picks)]])
            sheet_put(f"'Noi dung'!L{v['row']}", [[AFF_MARK]])
            done += 1
        else:
            sheet_put(f"'Noi dung'!L{v['row']}", [[AFF_MARK + "-khong"]])
    # 2) bài viết chưa đăng: chèn cuối bài (cột C), đánh dấu ở cột H
    posts_raw = sheet_get(f"'{POST_TAB}'!A2:H500")
    for i, r in enumerate(posts_raw):
        if cell(r, 5) not in ("Chờ duyệt", "Chờ đăng") or not cell(r, 2).strip() or cell(r, 7).startswith(AFF_MARK):
            continue
        row = i + 2
        total += 1
        picks = pick(cell(r, 1), cell(r, 1), cell(r, 2), f"post{row}")
        if picks:
            sheet_put(f"'{POST_TAB}'!C{row}", [[cell(r, 2).rstrip() + affiliate_block(picks)]])
            sheet_put(f"'{POST_TAB}'!H{row}", [[AFF_MARK]])
            done += 1
        else:
            sheet_put(f"'{POST_TAB}'!H{row}", [[AFF_MARK + "-khong"]])
    print(f"affiliate: xử lý {total} mục, chèn link cho {done}")


# ---------------------------------------------------------------- 3) gợi ý trả lời bình luận
def task_comments():
    vids = [v for v in load_videos() if v["status"] == "Đã đăng" and v["yt"]]
    if not vids:
        print("comments: chưa có video YouTube đã đăng")
        return
    known = {cell(r, 6) for r in sheet_get("'Binh luan'!A2:H3000")}
    added = 0
    for v in vids:
        try:
            data = yt_get("commentThreads", part="snippet", videoId=v["yt"], maxResults=30, order="time", textFormat="plainText")
        except requests.HTTPError as e:
            print("comments: bỏ qua", v["yt"], e.response.status_code)
            continue
        for th in data.get("items", []):
            top = th["snippet"]["topLevelComment"]
            sn = top["snippet"]
            cid = top["id"]
            if cid in known:
                continue
            if added >= 15:
                break
            text = sn.get("textDisplay", "")[:500]
            res = gemini_json(
                "Bạn thay chủ kênh video ngắn tiếng Việt soạn câu trả lời bình luận. Quy tắc: thân thiện, tự nhiên, "
                "tối đa 200 ký tự, tiếng Việt, không chèn link, không hứa hẹn, không đưa lời khuyên y tế hay đầu tư. "
                "Nếu bình luận là spam, quảng cáo, chửi bới hoặc không đáng trả lời thì bỏ qua.\n"
                f"Video: {v['title']}\nBình luận của {sn.get('authorDisplayName', '')}: {text}\n"
                'Trả về JSON: {"action": "reply" hoặc "skip", "reply": "câu trả lời"}')
            reply = res.get("reply", "") if res.get("action") == "reply" else "(bỏ qua: spam hoặc không cần trả lời)"
            status = "Chờ duyệt" if res.get("action") == "reply" else "Bỏ qua"
            link = f"https://www.youtube.com/watch?v={v['yt']}&lc={cid}"
            sheet_append("'Binh luan'!A:H", [[now().strftime("%d/%m/%Y %H:%M"), v["title"], sn.get("authorDisplayName", ""),
                                              text, reply, link, cid, status]])
            known.add(cid)
            added += 1
    print(f"comments: thêm {added} bình luận mới")


# ---------------------------------------------------------------- 4) báo cáo tuần
def task_report():
    vids = [v for v in load_videos() if v["status"] == "Đã đăng"]
    stats = sheet_get("'Thong ke'!G2:K300")
    rows = []
    for v in vids:
        s = stats[v["row"] - 2] if v["row"] - 2 < len(stats) else []
        total = sum(num(cell(s, i)) for i in (0, 2, 4))
        rows.append((total, num(cell(s, 1)), v["topic"], v["title"]))
    rows = [r for r in rows if r[0] > 0]
    if len(rows) < 3:
        print("report: chưa đủ dữ liệu (cần ít nhất 3 video có lượt xem)")
        sheet_put("'Bao cao'!B8", [["Chưa đủ dữ liệu: cần ít nhất 3 video đã đăng có số liệu."]])
        return
    rows.sort(reverse=True)
    table = "\n".join(f"- {t} lượt xem, {l} like | chủ đề: {tp} | {ti}" for t, l, tp, ti in rows[:20])
    res = gemini_json(
        "Bạn là cố vấn tăng trưởng cho kênh video ngắn tiếng Việt. Dựa trên số liệu dưới đây, viết nhận định ngắn gọn, "
        "chỉ dựa vào số liệu có sẵn, không bịa. Nếu mẫu quá ít, nói rõ là chưa chắc chắn.\n" + table + "\n"
        'Trả về JSON: {"report": "3-5 câu: video và chủ đề tốt nhất, điều nên thay đổi", '
        '"topics": "tối đa 3 chủ đề nên làm thêm tuần tới, ngăn cách bằng dấu phẩy"}')
    stamp = now().strftime("%d/%m/%Y")
    sheet_put("'Bao cao'!A8:B8", [["Báo cáo tuần " + stamp, res.get("report", "")]])
    cur = (sheet_get("'Xu huong'!B2") or [[""]])[0]
    old = cell(cur, 0)
    base = old.split(BOT_TAG)[0].rstrip()
    new = (base + "\n" if base else "") + f"{BOT_TAG} {stamp}: nên làm thêm {res.get('topics', '')}"
    sheet_put("'Xu huong'!B2", [[new]])
    print("report: đã ghi báo cáo và gợi ý chủ đề")

# ---------------------------------------------------------------- 5) bài viết Facebook
# Tab "Bai viet": A Ngày | B Chủ đề | C Nội dung bài | D Từ khóa ảnh | E Link ảnh | F Trạng thái | G Link bài đăng | H Ghi chú
def load_posts():
    rows = sheet_get(f"'{POST_TAB}'!A2:H500")
    return [{"row": i + 2, "date": cell(r, 0), "topic": cell(r, 1), "text": cell(r, 2), "kw": cell(r, 3),
             "img": cell(r, 4), "status": cell(r, 5), "link": cell(r, 6)}
            for i, r in enumerate(rows) if cell(r, 2).strip()]


def fetch_text(url):
    try:
        r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        return re.sub(r"<[^>]+>", " ", r.text)[:3500] if r.ok else ""
    except requests.RequestException:
        return ""


def pixabay_photo(keyword):
    """Trả về link ảnh Pixabay (ảnh dọc/vuông, miễn phí dùng) hoặc rỗng."""
    if not PIXABAY or not keyword:
        return ""
    try:
        r = requests.get("https://pixabay.com/api/", timeout=20, params={
            "key": PIXABAY, "q": keyword, "image_type": "photo", "orientation": "horizontal",
            "safesearch": "true", "per_page": 12, "min_width": 800})
        hits = r.json().get("hits", []) if r.ok else []
    except (requests.RequestException, ValueError):
        return ""
    return hits[0].get("largeImageURL", "") if hits else ""


def clean_post(text):
    """Bỏ các dòng nhãn nền tảng (TikTok:/Facebook:/YouTube:) nếu Gemini lỡ chép từ ghi chú biên tập."""
    lines = [l for l in text.strip().splitlines() if not re.match(r"^\s*(tiktok|facebook|youtube)\s*:", l, re.I)]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


STALE_HOURS = int(os.environ.get("STALE_HOURS", "36"))


def expire_stale_posts(posts):
    """Bài nháp quá STALE_HOURS giờ mà chưa duyệt thì tin đã cũ: chuyển sang Hủy để bot soạn bài mới."""
    n = 0
    for p in posts:
        if p["status"] != "Chờ duyệt":
            continue
        try:
            t = dt.datetime.strptime(p["date"][:16], "%d/%m/%Y %H:%M").replace(tzinfo=TZ)
        except ValueError:
            continue
        if (now() - t).total_seconds() > STALE_HOURS * 3600:
            sheet_put(f"'{POST_TAB}'!F{p['row']}:H{p['row']}", [["Hủy", p["link"], "Quá hạn chưa duyệt, tin đã cũ (bot tự hủy)"]])
            p["status"] = "Hủy"
            n += 1
    if n:
        print(f"draft_posts: tự hủy {n} bài nháp quá hạn")


def task_draft_posts():
    posts = load_posts()
    expire_stale_posts(posts)
    open_n = sum(1 for p in posts if p["status"] in ("Chờ duyệt", "Chờ đăng"))
    today = now().strftime("%d/%m/%Y")
    made_today = sum(1 for p in posts if p["date"].startswith(today))
    if open_n >= MAX_OPEN_DRAFTS:
        print(f"draft_posts: còn {open_n} bài chờ, chưa soạn thêm")
        return
    if made_today >= MAX_POSTS_PER_DAY + 1:
        print("draft_posts: hôm nay đã soạn đủ")
        return
    trends = fetch_text("https://trends.google.com/trending/rss?geo=VN")
    news = fetch_text("https://news.google.com/rss?hl=vi&gl=VN&ceid=VN:vi")
    hand = (sheet_get("'Xu huong'!B2") or [[""]])[0]
    recent = "\n".join("- " + t for t in ([p["topic"] for p in posts[-15:]] + [v["topic"] for v in load_videos()[-15:]])) or "(chưa có)"
    res = gemini_json(
        f"Hôm nay là {today}. Bạn quản lý một Fanpage tiếng Việt về mẹo hay, đời sống, mua sắm thông minh, tin thú vị. "
        "Mục tiêu: bài viết ngắn khiến nhiều người bình luận, thích và chia sẻ. Chọn MỘT chủ đề đang được quan tâm "
        "rộng rãi từ dữ liệu bên dưới và viết bài. Bài chỉ gồm nội dung đăng, không có nhãn nền tảng như TikTok:, Facebook:, YouTube:.\n"
        f"Ưu tiên ghi tay của biên tập (chỉ để tham khảo chủ đề, KHÔNG chép lại nguyên văn, bỏ qua nếu là mẫu trống): {cell(hand, 0)[:600]}\n"
        f"Từ khóa thịnh hành Google Trends VN: {trends}\nTin nổi bật Google News VN: {news}\n"
        f"Các bài gần đây, KHÔNG lặp chủ đề:\n{recent}\n\n"
        "Chọn một dạng bài khác các bài gần đây: câu hỏi gây tranh luận nhẹ, mẹo 3 ý, kể chuyện ngắn, "
        "bình chọn A hay B, sự thật thú vị. Văn nói gần gũi, 400-700 ký tự, xuống dòng cho dễ đọc, 1-3 emoji, "
        "kết bằng câu hỏi mời bình luận, thêm 3-5 hashtag cuối bài. TRÁNH: chính trị, tôn giáo, tai nạn, án mạng, "
        "scandal hay buộc tội người thật, tin đồn, 18+, lời khuyên y tế hoặc đầu tư, giá vàng/bạc, chứng khoán, tiền ảo, hứa hẹn kiếm tiền. "
        "Chỉ nêu thông tin có trong dữ liệu hoặc chắc chắn đúng, không bịa số liệu, tên người, trích dẫn. Không dùng markdown.\n"
        'Trả về JSON: {"topic": "chủ đề tối đa 10 từ", "text": "nội dung bài", '
        '"image_keyword": "1-2 từ khóa tiếng Anh đơn giản để tìm ảnh minh họa, hoặc rỗng nếu không cần ảnh"}')
    text = clean_post(res.get("text") or "")
    if len(text) < 80:
        print("draft_posts: Gemini trả về bài quá ngắn, bỏ qua")
        return
    kw = (res.get("image_keyword") or "").strip()
    sheet_append(f"'{POST_TAB}'!A:H", [[now().strftime("%d/%m/%Y %H:%M"), res.get("topic", ""), text, kw,
                                        pixabay_photo(kw), "Chờ duyệt", "", ""]])
    print("draft_posts: đã soạn 1 bài nháp (Chờ duyệt)")


def task_recent_topics():
    """Ghi các chủ đề video/bài đã làm gần đây vào Xu huong!B4 để Make A (Gemini) tránh lặp chủ đề."""
    vids = [v["topic"].strip() for v in load_videos() if v["topic"].strip()][-25:]
    posts = [p["topic"].strip() for p in load_posts() if p["topic"].strip()][-10:]
    seen, items = set(), []
    for t in reversed(vids + posts):
        k = t.lower()
        if k not in seen:
            seen.add(k)
            items.append(t)
    sheet_put("'Xu huong'!A4:B4", [["Chủ đề đã làm gần đây (bot tự cập nhật, Make A đọc để không lặp)", "; ".join(items[:30])]])
    print(f"recent_topics: đã ghi {len(items[:30])} chủ đề")


AUTO_APPROVE = os.environ.get("AUTO_APPROVE", "1") == "1"  # mặc định BẬT: tự duyệt nội dung an toàn (đặt AUTO_APPROVE=0 để quay lại duyệt tay)
AUTO_MAX = 2  # số video và số bài tối đa tự duyệt mỗi lần chạy, để không dồn cục


def moderate(kind, title, body):
    """Nhờ Gemini kiểm tra an toàn trước khi tự duyệt. Lỗi hoặc không chắc chắn -> không duyệt (để xem tay)."""
    try:
        res = gemini_json(
            f"Bạn kiểm duyệt nội dung ({kind}) tiếng Việt cho một kênh đa nền tảng (YouTube, Facebook, TikTok) trước khi đăng tự động. "
            "Nội dung KHÔNG được vi phạm nguyên tắc cộng đồng hay làm kênh rủi ro. Chỉ trả ok=true khi chắc chắn an toàn. "
            "Trả ok=false nếu có: chính trị nhạy cảm, tôn giáo, tai nạn hoặc án mạng chi tiết, tin đồn hoặc scandal hay buộc tội người thật, "
            "thông tin y tế hoặc đầu tư có nguy cơ, hứa hẹn kiếm tiền, 18+, bạo lực, chửi bới hoặc thù ghét, số liệu hoặc trích dẫn có vẻ bịa, "
            "ngôn từ giật gân sai sự thật, tin hết hạn không còn đúng. Link tiếp thị kèm ghi chú quảng cáo là chấp nhận được.\n\n"
            f"Tiêu đề: {title}\nNội dung:\n{body[:2500]}\n\n"
            'Trả về JSON: {"ok": true hoặc false, "reason": "lý do ngắn bằng tiếng Việt"}')
        return bool(res.get("ok")) and res.get("ok") is True, str(res.get("reason", ""))[:200]
    except Exception as e:
        return False, f"kiểm duyệt lỗi: {str(e)[:100]}"


def incomplete(script, desc):
    """Kịch bản bị cụt (Gemini hết lượt ra) hoặc thiếu mô tả -> không được tự duyệt."""
    sc = (script or "").strip()
    d = (desc or "").split("🛒")[0].strip()
    if len(sc) < 250:
        return "kịch bản quá ngắn"
    if sc[-1] not in ".?!…\"”)":
        return "kịch bản bị cụt giữa chừng"
    if len(d) < 20:
        return "thiếu mô tả"
    return ""


def task_auto_approve():
    if not AUTO_APPROVE:
        print("auto_approve: đang tắt (AUTO_APPROVE=0), duyệt tay")
        return
    ok_v = ok_p = held = 0
    for v in load_videos():
        if ok_v >= AUTO_MAX:
            break
        if v["status"] != "Chờ duyệt" or not v["link"].startswith("http"):
            continue
        age = age_minutes(v["stt"])
        if age is None or age < 20:
            continue  # video có thể còn đang được tạo
        if AFFILIATE_INLINE and not v["mark"].startswith(AFF_MARK):
            continue  # chờ bước chèn link xong
        try:
            r = requests.head(v["link"], timeout=20, allow_redirects=True)
            if r.status_code >= 400:
                continue
        except requests.RequestException:
            continue
        sc = sheet_get(f"'Noi dung'!E{v['row']}")
        script = sc[0][0] if sc and sc[0] else ""
        bad = incomplete(script, v["desc"])
        if bad:
            ok, why = False, bad
        else:
            ok, why = moderate("kịch bản giọng đọc của video", v["title"], script + "\n\nMô tả: " + v["desc"])
        if ok:
            sheet_put(f"'Noi dung'!I{v['row']}", [["Chờ đăng"]])
            sheet_put(f"'Noi dung'!K{v['row']}", [["Bot tự duyệt " + now().strftime("%d/%m %H:%M")]])
            ok_v += 1
        else:
            sheet_put(f"'Noi dung'!I{v['row']}", [["Cần xem tay"]])
            sheet_put(f"'Noi dung'!K{v['row']}", [["Bot không tự duyệt: " + why]])
            held += 1
    for p in load_posts():
        if ok_p >= AUTO_MAX:
            break
        if p["status"] != "Chờ duyệt":
            continue
        raw = sheet_get(f"'{POST_TAB}'!H{p['row']}")
        mark = raw[0][0] if raw and raw[0] else ""
        if AFFILIATE_INLINE and not mark.startswith(AFF_MARK):
            continue
        if p["img"].startswith("http"):
            try:
                if requests.head(p["img"], timeout=20, allow_redirects=True).status_code >= 400:
                    continue  # ảnh hết hạn, refresh_images sẽ làm mới ở lần sau
            except requests.RequestException:
                continue
        if len(p["text"].split("🛒")[0].strip()) < 120:
            ok, why = False, "bài quá ngắn hoặc bị cụt"
        else:
            ok, why = moderate("bài viết Facebook", p["topic"], p["text"])
        if ok:
            sheet_put(f"'{POST_TAB}'!F{p['row']}", [["Chờ đăng"]])
            ok_p += 1
        else:
            sheet_put(f"'{POST_TAB}'!F{p['row']}", [["Cần xem tay"]])
            sheet_put(f"'{POST_TAB}'!H{p['row']}", [[(mark + " | " if mark else "") + "Bot không tự duyệt: " + why]])
            held += 1
    print(f"auto_approve: duyệt {ok_v} video, {ok_p} bài; giữ lại {held} để xem tay")


# ---------------------------------------------------------------- TikTok (Content Posting API)
TT_KEY = os.environ.get("TIKTOK_CLIENT_KEY", "")
TT_SECRET = os.environ.get("TIKTOK_CLIENT_SECRET", "")
TT_REDIRECT = "https://minhthai16129-ctrl.github.io/video-service/callback.html"
TT_TAB = "TikTok"
TT_API = "https://open.tiktokapis.com"


def _tt_ensure_tab():
    r = _sheet_call("GET", f"{SHEETS}/{SHEET}", params={"fields": "sheets.properties.title"})
    if TT_TAB not in [x["properties"]["title"] for x in r.json().get("sheets", [])]:
        _sheet_call("POST", f"{SHEETS}/{SHEET}:batchUpdate", json={"requests": [{"addSheet": {"properties": {"title": TT_TAB}}}]})


def _tt_save(d):
    _tt_ensure_tab()
    exp = int(time.time()) + int(d.get("expires_in", 86400))
    rows = [["access_token", d["access_token"]], ["refresh_token", d.get("refresh_token", "")],
            ["expires_at", exp], ["open_id", d.get("open_id", "")], ["scope", d.get("scope", "")],
            ["cập nhật", now().strftime("%d/%m/%Y %H:%M")]]
    sheet_put(f"'{TT_TAB}'!A1:B6", rows)


def _tt_token_call(data):
    r = requests.post(f"{TT_API}/v2/oauth/token/", data={**data, "client_key": TT_KEY, "client_secret": TT_SECRET},
                      headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=30)
    d = r.json()
    if "access_token" not in d:
        raise RuntimeError(f"TikTok token lỗi: {d.get('error')} {d.get('error_description', '')}"[:300])
    return d


def task_tiktok_auth():
    code = os.environ.get("TIKTOK_CODE", "").strip()
    if not code:
        raise RuntimeError("thiếu mã cấp quyền (nhập vào ô 'code' khi chạy tác vụ)")
    d = _tt_token_call({"code": code, "grant_type": "authorization_code", "redirect_uri": TT_REDIRECT})
    _tt_save(d)
    print(f"tiktok_auth: đã lưu token cho open_id {d.get('open_id', '')[:6]}…, quyền: {d.get('scope')}")


def tt_access_token():
    rows = {r[0]: (r[1] if len(r) > 1 else "") for r in sheet_get(f"'{TT_TAB}'!A1:B6") if r}
    if not rows.get("refresh_token"):
        raise RuntimeError("chưa kết nối TikTok (chạy tiktok_auth trước)")
    if int(rows.get("expires_at") or 0) - time.time() < 600:
        d = _tt_token_call({"grant_type": "refresh_token", "refresh_token": rows["refresh_token"]})
        _tt_save(d)
        return d["access_token"]
    return rows["access_token"]


def task_tiktok_publish():
    """Đăng lên TikTok các video đã được Make B đăng (Đã đăng) mà chưa gửi TikTok (cột N trống). Mỗi lần 1 video."""
    tok = tt_access_token()
    hdr = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json; charset=UTF-8"}
    rows = sheet_get("'Noi dung'!A2:N300")
    cand = None
    for i, r in enumerate(rows):
        if cell(r, 8) == "Đã đăng" and not cell(r, 13) and cell(r, 6).startswith("http") and cell(r, 3):
            age = age_minutes(cell(r, 0))
            if age is not None and age < 72 * 60:
                cand = (i + 2, r)
                break
    if not cand:
        print("tiktok_publish: không có video mới cần gửi TikTok")
        return
    row, r = cand
    sheet_put("'Noi dung'!N1", [["TikTok"]])
    info = requests.post(f"{TT_API}/v2/post/publish/creator_info/query/", headers=hdr, timeout=30).json()
    opts = (info.get("data") or {}).get("privacy_level_options") or ["SELF_ONLY"]
    privacy = "PUBLIC_TO_EVERYONE" if "PUBLIC_TO_EVERYONE" in opts else ("SELF_ONLY" if "SELF_ONLY" in opts else opts[0])
    tags = " ".join(re.findall(r"#\w+", cell(r, 5).split("🛒")[0])[:5])
    title = (cell(r, 3)[:120] + " " + tags).strip()[:2000]
    import subprocess
    import tempfile
    tmp = tempfile.mkdtemp()
    src, dst = f"{tmp}/in.mp4", f"{tmp}/out.mp4"
    open(src, "wb").write(requests.get(cell(r, 6), timeout=120).content)
    # TikTok yêu cầu tối thiểu ~23 khung hình/giây; video gốc 15 fps nên nhân khung lên 30 fps trước khi gửi
    import imageio_ffmpeg
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-i", src, "-r", "30", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
                    "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", dst], check=True, capture_output=True)
    vid = open(dst, "rb").read()
    size = len(vid)
    body = {"post_info": {"title": title, "privacy_level": privacy, "disable_comment": False, "is_aigc": True},
            "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": size, "total_chunk_count": 1}}
    d = requests.post(f"{TT_API}/v2/post/publish/video/init/", headers=hdr, json=body, timeout=60).json()
    if (d.get("error") or {}).get("code") == "unaudited_client_can_only_post_to_private_accounts":
        # ứng dụng chưa được TikTok duyệt: gửi vào hộp thư nháp của tài khoản (người dùng bấm đăng trong app TikTok)
        print("tiktok_publish: chưa được duyệt đăng trực tiếp, gửi bản nháp vào hộp thư TikTok", flush=True)
        privacy = "NHÁP"
        d = requests.post(f"{TT_API}/v2/post/publish/inbox/video/init/", headers=hdr, timeout=60,
                          json={"source_info": body["source_info"]}).json()
    if (d.get("error") or {}).get("code") in ("access_token_invalid", "scope_not_authorized"):
        raise RuntimeError("token TikTok không còn hợp lệ: cần kết nối lại và chạy tiktok_auth với mã mới")
    if (d.get("error") or {}).get("code") not in ("ok", None, ""):
        sheet_put(f"'Noi dung'!N{row}", [["Lỗi TikTok: " + str(d.get("error"))[:200]]])
        raise RuntimeError("TikTok init lỗi: " + str(d.get("error"))[:200])
    pid, up = d["data"]["publish_id"], d["data"]["upload_url"]
    u = requests.put(up, data=vid, timeout=300, headers={"Content-Type": "video/mp4", "Content-Length": str(size),
                                                       "Content-Range": f"bytes 0-{size - 1}/{size}"})
    if u.status_code >= 300:
        sheet_put(f"'Noi dung'!N{row}", [[f"Lỗi tải lên TikTok {u.status_code}"]])
        raise RuntimeError(f"TikTok upload {u.status_code}: {u.text[:150]}")
    st = ""
    for _ in range(12):
        time.sleep(10)
        sd = requests.post(f"{TT_API}/v2/post/publish/status/fetch/", headers=hdr, json={"publish_id": pid}, timeout=30).json()
        st = (sd.get("data") or {}).get("status", "")
        if st in ("PUBLISH_COMPLETE", "FAILED", "SEND_TO_USER_INBOX"):
            break
    why = (sd.get("data") or {}).get("fail_reason", "")
    sheet_put(f"'Noi dung'!N{row}", [[f"{st or 'ĐÃ GỬI'} ({privacy}) {pid} {now().strftime('%d/%m %H:%M')} {why}".strip()]])
    print(f"tiktok_publish: hàng {row} -> {st or 'đã gửi'} ({privacy})")


def in_peak():
    t = now().hour * 60 + now().minute
    return any(a <= t <= b for a, b in PEAK)


_PAGE_TOKEN = None


def page_token():
    """FB_PAGE_TOKEN có thể là mã người dùng: tự đổi sang mã của Page (qua GET /{page}?fields=access_token)."""
    global _PAGE_TOKEN
    if _PAGE_TOKEN:
        return _PAGE_TOKEN
    if not FB_TOKEN:
        raise RuntimeError("thiếu FB_PAGE_TOKEN")
    r = requests.get(f"{FB_API}/{FB_PAGE}", params={"fields": "id,name,access_token", "access_token": FB_TOKEN}, timeout=30)
    d = r.json() if r.ok else {}
    _PAGE_TOKEN = d.get("access_token") or FB_TOKEN
    return _PAGE_TOKEN


def fb_post(text, img_url):
    """Đăng lên Page. Có ảnh thì tải ảnh về rồi tải lên (không phụ thuộc hotlink). Trả về (id, link)."""
    if not FB_TOKEN:
        raise RuntimeError("thiếu FB_PAGE_TOKEN")
    tok = page_token()
    if img_url:
        try:
            img = requests.get(img_url, timeout=30)
            img.raise_for_status()
            r = requests.post(f"{FB_API}/{FB_PAGE}/photos", timeout=90,
                              data={"caption": text, "published": "true", "access_token": FB_TOKEN},
                              files={"source": ("anh.jpg", img.content, "image/jpeg")})
        except requests.RequestException as e:
            print("publish_posts: lỗi ảnh, đăng bản chữ:", str(e)[:120])
            r = None
        if r is not None:
            if not r.ok:
                raise RuntimeError(f"Facebook {r.status_code}: {r.text[:300]}")
            d = r.json()
            pid = d.get("post_id") or d.get("id", "")
            return pid, f"https://www.facebook.com/{pid}"
    r = requests.post(f"{FB_API}/{FB_PAGE}/feed", data={"message": text, "access_token": tok}, timeout=60)
    if not r.ok:
        raise RuntimeError(f"Facebook {r.status_code}: {r.text[:300]}")
    pid = r.json().get("id", "")
    return pid, f"https://www.facebook.com/{pid}"


BOT_PUBLISH = os.environ.get("BOT_PUBLISH") == "1"  # mặc định TẮT: Make B là nơi duy nhất đăng bài (tránh đăng trùng)


def task_publish_posts():
    if not BOT_PUBLISH:
        print("publish_posts: đã tắt (Make B đăng bài). Đặt BOT_PUBLISH=1 nếu muốn bot đăng thay Make.")
        return
    force = os.environ.get("FORCE_PUBLISH") == "1"
    if not force and not in_peak():
        print("publish_posts: ngoài khung giờ đông người xem, để lần sau")
        return
    posts = load_posts()
    today = now().strftime("%d/%m/%Y")
    done_today = sum(1 for p in posts if p["status"] == "Đã đăng" and p["date"].startswith(today))
    queue = [p for p in posts if p["status"] == "Chờ đăng"]
    if not queue:
        print("publish_posts: không có bài nào Chờ đăng")
        return
    if not force and done_today >= MAX_POSTS_PER_DAY:
        print("publish_posts: hôm nay đã đăng đủ số bài")
        return
    p = queue[0]
    try:
        _, link = fb_post(p["text"], p["img"])
        sheet_put(f"'{POST_TAB}'!F{p['row']}:H{p['row']}", [["Đã đăng", link, ""]])
        print("publish_posts: đã đăng", link)
    except Exception as e:
        sheet_put(f"'{POST_TAB}'!F{p['row']}:H{p['row']}", [["Lỗi", "", str(e)[:200]]])
        raise


def task_fb_check():
    """Kiểm tra FB_PAGE_TOKEN: chỉ đọc, không đăng gì, không in token."""
    if not FB_TOKEN:
        raise RuntimeError("thiếu FB_PAGE_TOKEN")
    r = requests.get(f"{FB_API}/{FB_PAGE}", params={"fields": "id,name,access_token", "access_token": FB_TOKEN}, timeout=30)
    if not r.ok:
        raise RuntimeError(f"Không đọc được Page {FB_PAGE}: {r.status_code} {r.text[:200]}")
    d = r.json()
    if not d.get("access_token"):
        raise RuntimeError(f"Đọc được Page '{d.get('name')}' nhưng không lấy được mã Page (thiếu quyền quản trị)")
    me = requests.get(f"{FB_API}/{FB_PAGE}", params={"fields": "id", "access_token": d["access_token"]}, timeout=30)
    print(f"fb_check: OK - Page '{d.get('name')}' (id {d.get('id')}), lấy được mã Page; kiểm tra mã Page: {me.status_code}")
    if not me.ok:
        raise RuntimeError("Mã Page lấy được nhưng không dùng được")


def task_ping_render():
    """Gọi thử máy chủ dựng video (chỉ GET, không dựng gì) để xem có đang chạy không."""
    import time as _t
    out = []
    for u in ("https://kenh-ai-video.onrender.com/", "https://kenh-ai-video.onrender.com/health"):
        t0 = _t.time()
        try:
            r = requests.get(u, timeout=150)
            out.append(f"{u} -> {r.status_code} sau {_t.time()-t0:.0f}s: {r.text[:100]!r}")
        except Exception as e:
            out.append(f"{u} -> LỖI sau {_t.time()-t0:.0f}s: {str(e)[:120]}")
    raise RuntimeError("PING: " + " || ".join(out))  # cố ý báo qua annotation để đọc được


def task_probe_shopee():
    """Thử lấy ảnh sản phẩm từ link tiếp thị (chỉ đọc). Báo kết quả qua thông báo lỗi để đọc được."""
    import re as _re
    cat = load_catalog()
    out = []
    ua = {"User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36", "Accept-Language": "vi-VN,vi;q=0.9"}
    for c in cat[:3]:
        link = c.get("link") or c.get("url") or ""
        try:
            r = requests.get(link, headers=ua, timeout=40, allow_redirects=True)
            html = r.text
            og = _re.findall(r'property="og:image"[^>]*content="([^"]+)"', html) or _re.findall(r'content="([^"]+)"[^>]*property="og:image"', html)
            imgs = _re.findall(r'https://down-[a-z\-]+\.img\.susercontent\.com/file/[A-Za-z0-9_\-]+', html)
            m = _re.search(r'/product/(\d+)/(\d+)|i\.(\d+)\.(\d+)', r.url)
            out.append(f"{c['name'][:25]}: {r.status_code} {r.url[:90]} len={len(html)} og={og[:1]} imgs={len(set(imgs))} ids={m.groups() if m else None}")
        except Exception as e:
            out.append(f"{c['name'][:25]}: LỖI {str(e)[:100]}")
    raise RuntimeError("PROBE: " + " || ".join(out))


def task_probe_videos():
    """Kiểm tra link video đang Chờ đăng: trạng thái HTTP + dung lượng (chỉ đọc)."""
    out = []
    for v in load_videos():
        if v["status"] == "Chờ đăng":
            try:
                r = requests.get(v["link"], stream=True, timeout=40)
                n = 0
                for ch in r.iter_content(1 << 20):
                    n += len(ch)
                    if n > 60 << 20:
                        break
                out.append(f"row{v['row']} {v['status']} -> HTTP {r.status_code} {r.headers.get('content-type')} tai_duoc={n} body={r.text[:80] if r.status_code >= 400 else ''}")
            except Exception as e:
                out.append(f"row{v['row']} LOI {str(e)[:100]}")
    raise RuntimeError("PROBEV: " + " || ".join(out))


def task_probe_posts():
    """Kiểm tra link ảnh của bài viết Chờ đăng (chỉ đọc)."""
    out = []
    for p in load_posts():
        if p["status"] == "Chờ đăng":
            try:
                r = requests.get(p["img"], timeout=40)
                out.append(f"row{p['row']} -> HTTP {r.status_code} {r.headers.get('content-type')} {len(r.content)}B {r.text[:60] if r.status_code >= 400 else ''}")
            except Exception as e:
                out.append(f"row{p['row']} LOI {str(e)[:80]}")
    raise RuntimeError("PROBEP: " + " || ".join(out))


def task_refresh_images():
    """Link ảnh Pixabay hết hạn sau ~24 giờ (báo 'URL invalid or expired' làm Make B lỗi).
    Làm mới link cho bài viết chưa đăng nếu link cũ đã chết hoặc chưa có."""
    n = 0
    for p in load_posts():
        if p["status"] not in ("Chờ duyệt", "Chờ đăng"):
            continue
        ok = False
        if p["img"].startswith("http"):
            try:
                ok = requests.get(p["img"], stream=True, timeout=30).status_code == 200
            except requests.RequestException:
                ok = False
        if ok:
            continue
        new = pixabay_photo(p["kw"]) or pixabay_photo("news")
        if new:
            sheet_put(f"'{POST_TAB}'!E{p['row']}", [[new]])
            n += 1
        else:
            print(f"refresh_images: không lấy được ảnh mới cho dòng {p['row']}")
    print(f"refresh_images: đã làm mới ảnh cho {n} bài")


TASKS = {"tiktok_auth": task_tiktok_auth, "tiktok_publish": task_tiktok_publish, "auto_approve": task_auto_approve, "recent_topics": task_recent_topics, "check_videos": task_check_videos, "stats": task_stats, "affiliate": task_affiliate, "comments": task_comments, "report": task_report,
         "draft_posts": task_draft_posts, "publish_posts": task_publish_posts, "fb_check": task_fb_check, "ping_render": task_ping_render, "probe_shopee": task_probe_shopee, "probe_videos": task_probe_videos, "probe_posts": task_probe_posts, "refresh_images": task_refresh_images}


NEEDS = {"tiktok_auth": ["SHEET_ID", "GOOGLE_SA_JSON", "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET"], "tiktok_publish": ["SHEET_ID", "GOOGLE_SA_JSON", "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET"], "auto_approve": ["SHEET_ID", "GOOGLE_SA_JSON", "GEMINI_API_KEY"], "recent_topics": ["SHEET_ID", "GOOGLE_SA_JSON"], "check_videos": ["SHEET_ID", "GOOGLE_SA_JSON"],
         "stats": ["SHEET_ID", "GOOGLE_SA_JSON", "YOUTUBE_API_KEY"],
         "affiliate": ["SHEET_ID", "GOOGLE_SA_JSON", "GEMINI_API_KEY"],
         "comments": ["SHEET_ID", "GOOGLE_SA_JSON", "YOUTUBE_API_KEY", "GEMINI_API_KEY"],
         "report": ["SHEET_ID", "GOOGLE_SA_JSON", "GEMINI_API_KEY"],
         "draft_posts": ["SHEET_ID", "GOOGLE_SA_JSON", "GEMINI_API_KEY"],
         "publish_posts": ["SHEET_ID", "GOOGLE_SA_JSON", "FB_PAGE_TOKEN"],
         "fb_check": ["FB_PAGE_TOKEN"], "ping_render": [], "probe_shopee": ["SHEET_ID", "GOOGLE_SA_JSON"], "probe_videos": ["SHEET_ID", "GOOGLE_SA_JSON"], "probe_posts": ["SHEET_ID", "GOOGLE_SA_JSON"], "refresh_images": ["SHEET_ID", "GOOGLE_SA_JSON", "PIXABAY_API_KEY"]}


def gha_error(title, msg):
    """In ra dạng chú thích của GitHub Actions để dễ đọc ở trang tóm tắt lần chạy."""
    print(f"::error title={title}::{msg}".replace("\n", " "))


def main():
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    names = ["refresh_images", "recent_topics", "check_videos", "stats", "affiliate", "comments", "draft_posts", "auto_approve", "tiktok_publish"] if which == "all" else [which]
    failed = []
    for n in names:
        if n not in TASKS:
            print("không có tác vụ", n)
            failed.append(n)
            continue
        missing = [k for k in NEEDS.get(n, []) if not os.environ.get(k)]
        if n == "publish_posts" and missing == ["FB_PAGE_TOKEN"]:
            print("publish_posts: chưa có FB_PAGE_TOKEN, bỏ qua (bài đăng tay)")
            continue
        if n == "tiktok_publish" and missing:
            print("tiktok_publish: chưa cấu hình TikTok, bỏ qua")
            continue
        if missing:
            gha_error(f"Thiếu secret cho {n}", "Chưa có: " + ", ".join(missing))
            failed.append(n)
            continue
        try:
            TASKS[n]()
        except Exception as e:  # một tác vụ lỗi không chặn các tác vụ còn lại
            msg = f"{type(e).__name__}: {str(e)[:300]}"
            if isinstance(e, requests.HTTPError) and e.response is not None:
                msg += " | " + e.response.text[:250]
            print(f"LỖI {n}: {msg}")
            gha_error(f"Lỗi tác vụ {n}", msg)
            failed.append(n)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
