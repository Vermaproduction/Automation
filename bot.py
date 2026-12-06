#!/usr/bin/env python3
"""AI Bytes daily automation runner."""
import json, os, re, sys, tempfile, logging, traceback, subprocess
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
from google import genai
from google.genai import types
from json_repair import repair_json

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("ai-bytes")
DOCS = Path("docs")
BASE = "https://vermaproduction.github.io/Automation"
STORE = "https://vermaproducts.gumroad.com/"
BLOGS = {
    "finance": "https://dailytrading24.blogspot.com",
    "tech": "https://vermatecho.blogspot.com",
    "general": "https://vermaproducts.blogspot.com",
}

def need(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError("Missing GitHub Secret: " + name)
    return value

def telegram(message, pdf_path=None):
    token, chat = need("TELEGRAM_BOT_TOKEN"), need("TELEGRAM_CHAT_ID")
    base = "https://api.telegram.org/bot" + token + "/"
    if pdf_path:
        with open(pdf_path, "rb") as handle:
            response = requests.post(base + "sendDocument",
                data={"chat_id": chat, "caption": message[:900]},
                files={"document": (Path(pdf_path).name, handle, "application/pdf")}, timeout=120)
        if not response.ok:
            try:
                detail = response.json().get("description", response.text[:300])
            except Exception:
                detail = response.text[:300]
            raise RuntimeError("Telegram sendDocument failed (HTTP {}): {}".format(response.status_code, detail))
        if not response.json().get("ok"):
            raise RuntimeError("Telegram API rejected document")
        return
    chunks = [message[i:i+3800] for i in range(0, len(message), 3800)] or [""]
    for index, chunk in enumerate(chunks, 1):
        suffix = "\\n[Part {}/{}]".format(index, len(chunks)) if len(chunks) > 1 else ""
        response = requests.post(base + "sendMessage",
            json={"chat_id": chat, "text": chunk + suffix}, timeout=45)
        if not response.ok:
            try:
                detail = response.json().get("description", response.text[:300])
            except Exception:
                detail = response.text[:300]
            raise RuntimeError("Telegram sendMessage failed (HTTP {}): {}".format(response.status_code, detail))
        if not response.json().get("ok"):
            raise RuntimeError("Telegram API rejected message")


def blogger_publish(blog_url, title, content, niche):
    """Send HTML post to the Blogger Email-to-Post address for this niche."""
    import smtplib
    from email.message import EmailMessage
    secret_name = {"finance":"BLOG_EMAIL_TRADING","tech":"BLOG_EMAIL_TECH","general":"BLOG_EMAIL_MAIN"}[niche]
    target, sender, password = need(secret_name), need("GMAIL_USER"), need("GMAIL_APP_PASSWORD")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, target, title
    msg.set_content(re.sub("<[^>]+>", " ", content))
    msg.add_alternative(content, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=45) as smtp:
        smtp.login(sender, password)
        smtp.send_message(msg)
    return {"blog": blog_url, "target": secret_name}


def synthesize_voice(text, output_path):
    import asyncio, edge_tts
    output_path = Path(output_path)
    try:
        asyncio.run(edge_tts.Communicate(text, "en-US-AndrewNeural").save(str(output_path)))
        return output_path
    except Exception as exc:
        log.warning("Edge TTS unavailable; using offline fallback: %s", exc)
        fallback = output_path.with_suffix(".wav")
        subprocess.run(["espeak-ng", "-v", "en-us", "-s", "148", "-w", str(fallback), text],
                       check=True, timeout=180)
        return fallback


def grounded_long_script(client, topic, short_script, tool_url, blog_url):
    config = types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())],
                                         temperature=0.35)
    prompt = ("Research this topic for a factual English YouTube explainer for a US/global audience: "
        + topic + ". Use Google Search grounding. Cross-check important factual claims; avoid invented numbers, "
        "fake quotes, unsupported claims, financial promises, medical advice, or legal advice. "
        "Write a natural 550-700 word narration with a strong hook, logical sections, practical examples, "
        "and concise conclusion. No markdown, stage directions, or citations read aloud. Qualify uncertainty. "
        "Context: " + short_script[:1500] + ". Useful tool: " + tool_url + ". Blog: " + blog_url + ".")
    response = client.models.generate_content(model="gemini-3.5-flash-lite", contents=prompt, config=config)
    script = (response.text or "").strip()
    if len(script.split()) < 450:
        raise RuntimeError("Grounded long-form script was too short")
    sources = []
    try:
        metadata = getattr(response.candidates[0], "grounding_metadata", None)
        for chunk in (getattr(metadata, "grounding_chunks", []) if metadata else []):
            web = getattr(chunk, "web", None)
            uri = getattr(web, "uri", None) if web else None
            title = getattr(web, "title", None) if web else None
            if uri:
                sources.append((title or "Research source", uri))
    except Exception as exc:
        log.warning("Grounding source extraction failed: %s", exc)
    if not sources:
        raise RuntimeError("No Google Search grounding source URLs returned; long video not uploaded")
    return script, sources


def build_video(script, topic, output_path, vertical=True):
    from PIL import Image, ImageDraw, ImageFont
    from moviepy.editor import ImageClip, AudioFileClip, concatenate_videoclips
    from io import BytesIO
    from urllib.parse import quote
    import textwrap
    width, height = (1080, 1920) if vertical else (1920, 1080)
    count = 6 if vertical else 10
    sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", script) if x.strip()]
    if not sentences:
        raise RuntimeError("Empty video narration")
    chunks = []
    for i in range(count):
        a = i * len(sentences) // count
        z = max(a + 1, (i + 1) * len(sentences) // count)
        chunks.append(" ".join(sentences[a:z]))
    voice = synthesize_voice(script, Path(output_path).with_suffix(".mp3"))
    audio = AudioFileClip(str(voice))
    clips = []
    try:
        duration = max(3.5, audio.duration / count)
        for i in range(count):
            image_path = Path(output_path).parent / ("scene_" + str(i) + "_" + str(vertical) + ".jpg")
            visual_prompt = ("Cinematic realistic documentary photography illustrating " + topic
                + ", scene " + str(i+1) + ", premium editorial lighting, no text or watermark")
            url = "https://image.pollinations.ai/prompt/" + quote(visual_prompt)
            response = requests.get(url, params={"width": width, "height": height, "nologo": "true"}, timeout=90)
            response.raise_for_status()
            Image.open(BytesIO(response.content)).convert("RGB").resize((width,height)).save(image_path, quality=92)
            im = Image.open(image_path).convert("RGB")
            draw = ImageDraw.Draw(im, "RGBA")
            try:
                bf = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 38 if vertical else 32)
                cf = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 42 if vertical else 34)
            except Exception:
                bf = cf = ImageFont.load_default()
            panel = 470 if vertical else 300
            draw.rectangle((0,height-panel,width,height), fill=(3,12,25,220))
            draw.text((55,height-panel+35), "AI BYTES  |  RESEARCH-BASED", font=bf, fill=(40,215,238,255))
            lines = textwrap.wrap(chunks[i], width=34 if vertical else 72)[:5]
            y = height-panel+110
            for line in lines:
                draw.text((55,y), line, font=cf, fill=(255,255,255,255))
                y += 58 if vertical else 48
            im.save(image_path, quality=92)
            clip = ImageClip(str(image_path)).set_duration(duration)
            clip = clip.resize(lambda t: 1.0 + 0.035 * (t / max(duration,0.1)))
            clip = clip.crop(x_center=width/2, y_center=height/2, width=width, height=height)
            clips.append(clip)
        video = concatenate_videoclips(clips, method="compose").set_audio(audio)
        video.write_videofile(str(output_path), fps=30, codec="libx264", audio_codec="aac",
                              bitrate="6500k" if vertical else "9000k", preset="medium",
                              threads=2, logger=None)
        video.close()
    finally:
        audio.close()
        for clip in clips:
            try: clip.close()
            except Exception: pass
    return Path(output_path)

def main():
    DOCS.mkdir(exist_ok=True)
    today = datetime.now(ZoneInfo("Asia/Kolkata"))
    kind = ("calculator", "game", "utility")[today.timetuple().tm_yday % 3]
    prompt = (
        "Create an original useful interactive tool for US/global users. Format: " + kind +
        ". Choose finance education, AI/technology/productivity, or general productivity. "
        "Avoid fabricated trends, statistics, financial advice or guaranteed returns. "
        "Return JSON only with keys niche, topic, title, slug, html, video_title, video_description, "
        "voiceover, blog_title, blog_article, product_title, product_description, product_bullets, "
        "suggested_price_usd, pdf_title, pdf_sections, template_title, template_sections, blog_posts. "
        "blog_posts must contain finance, tech, general objects, each with unique title and article_html. "
        "Create three distinct researched SEO articles tailored to each blog, not duplicated. html must be a fully working standalone "
        "responsive tool/game with dark premium design, inline CSS/JS, canonical placeholder "
        "__CANONICAL__, OpenGraph, JSON-LD WebApplication and Gumroad CTA " + STORE +
        ". Blog and video must include __TOOL_URL__ and __BLOG_URL__. voiceover 90-110 words."
    )
    client = genai.Client(api_key=need("GEMINI_API_KEY"))
    cfg = types.GenerateContentConfig(response_mime_type="application/json", temperature=0.6)
    response = None
    model_used = None
    model_errors = []
    for model_name in ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"):
        try:
            response = client.models.generate_content(model=model_name, contents=prompt, config=cfg)
            model_used = model_name
            break
        except Exception as model_exc:
            model_errors.append(model_name + ": " + str(model_exc)[:400])
            log.warning("Gemini model %s failed; trying fallback", model_name)
    if response is None:
        raise RuntimeError("All configured Gemini models failed: " + " | ".join(model_errors))
    raw_text = (response.text or "").strip()
    if not raw_text:
        raise RuntimeError("Gemini returned an empty response")
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        data = repair_json(raw_text, return_objects=True)
    if not isinstance(data, dict):
        raise RuntimeError("Gemini response could not be repaired into a JSON object")
    required = ("niche", "topic", "title", "slug", "html", "video_title",
                "video_description", "voiceover", "blog_title", "blog_article",
                "product_title", "product_description", "pdf_title")
    missing = [key for key in required if not isinstance(data.get(key), str) or not data.get(key).strip()]
    if missing:
        raise RuntimeError("Gemini response is missing required text fields: " + ", ".join(missing))
    if not isinstance(data.get("pdf_sections"), list):
        data["pdf_sections"] = []
    if not isinstance(data.get("product_bullets"), list):
        data["product_bullets"] = []
    log.info("Content generated and JSON validated with %s", model_used)
    raw_niche = str(data.get("niche", "")).strip().lower()
    niche_aliases = {
        "finance": "finance", "trading": "finance", "money": "finance",
        "finance/trading/money": "finance", "personal finance": "finance",
        "tech": "tech", "technology": "tech", "ai": "tech",
        "tech/ai/productivity": "tech", "productivity tech": "tech",
        "general": "general", "lifestyle": "general", "creator": "general",
        "general/lifestyle/creator": "general", "general productivity": "general"
    }
    niche = niche_aliases.get(raw_niche)
    if niche is None:
        topic_hint = (str(data.get("topic", "")) + " " + str(data.get("title", ""))).lower()
        if any(k in topic_hint for k in ("trading", "stock", "budget", "money", "saving", "interest", "debt", "invest")):
            niche = "finance"
        elif any(k in topic_hint for k in ("ai", "software", "tech", "app", "automation", "coding", "machine learning")):
            niche = "tech"
        else:
            niche = "general"
        log.warning("Normalized unexpected Gemini niche %r to %s", raw_niche, niche)
    # Release one new interactive tool on the first day of each month.
    # On other days, reuse the newest existing tool so daily content can link to a stable resource.
    existing_tools = sorted(
        [p for p in DOCS.glob("*.html") if p.name != "index.html"],
        key=lambda p: p.stat().st_mtime, reverse=True
    )
    create_monthly_tool = (today.day == 1) or not existing_tools
    blog_url = BLOGS[niche]
    if create_monthly_tool:
        slug = re.sub(r"[^a-z0-9]+", "-", data["slug"].lower()).strip("-")[:70]
        if not slug:
            raise ValueError("Empty SEO slug")
        page = DOCS / (slug + ".html")
        if page.exists():
            slug = slug + "-" + today.strftime("%Y%m%d")
            page = DOCS / (slug + ".html")
        tool_url = BASE + "/" + page.name
        tool_html = data["html"].replace("__CANONICAL__", tool_url).replace("__TOOL_URL__", tool_url).replace("__BLOG_URL__", blog_url)
        if "canonical" not in tool_html.lower() or "application/ld+json" not in tool_html.lower():
            raise ValueError("Tool HTML missing canonical or JSON-LD metadata")
        page.write_text(tool_html, encoding="utf-8")
        log.info("Monthly interactive tool released: %s", tool_url)
    else:
        page = existing_tools[0]
        tool_url = BASE + "/" + page.name
        log.info("Reusing existing tool; next planned release is monthly: %s", tool_url)

    cards = []
    for item in sorted(DOCS.glob("*.html")):
        if item.name == "index.html":
            continue
        cards.append('<a class="card" href="' + BASE + '/' + item.name + '">' + item.stem.replace("-", " ").title() + '</a>')
    links = " | ".join('<a href="' + url + '">' + label + '</a>' for label, url in [
        ("Finance", BLOGS["finance"]), ("Tech & AI", BLOGS["tech"]), ("Creator", BLOGS["general"])])
    index = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI Bytes | Free AI and Productivity Tools</title><meta name="description" content="Useful free interactive tools for AI, money education and productivity.">
<link rel="canonical" href="BASE/"><meta property="og:title" content="AI Bytes"><meta property="og:description" content="Tools for a smarter day.">
<style>body{margin:0;background:#07111f;color:#eef6ff;font:16px system-ui}main,header,footer{max-width:1100px;margin:auto;padding:25px}a{color:#5cdef2}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:15px}.card{display:block;padding:22px;border:1px solid #28435c;border-radius:18px;background:#12243a;text-decoration:none}.btn{display:inline-block;padding:12px 18px;background:#22c8e8;color:#061321;border-radius:12px}</style></head>
<body><header><h2>AI Bytes</h2><a class="btn" href="STORE">Get Pro Bundle</a></header><main><h1>Less busywork. More bright ideas.</h1><p>Practical interactive tools for technology, money education and productivity.</p><h2>Explore tools</h2><div class="grid">CARDS</div><h2>Our blogs</h2><p>BLOGLINKS</p><a class="btn" href="STORE">Get Full Pro Bundle</a></main><footer>Educational content. Not financial advice.</footer></body></html>"""
    index = index.replace("BASE", BASE).replace("STORE", STORE).replace("CARDS", "".join(cards)).replace("BLOGLINKS", links)
    (DOCS / "index.html").write_text(index, encoding="utf-8")
    urls = [BASE + "/"] + [BASE + "/" + p.name for p in DOCS.glob("*.html") if p.name != "index.html"]
    today_iso = today.date().isoformat()
    xml = '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    for url in urls:
        xml += "<url><loc>" + url + "</loc><lastmod>" + today_iso + "</lastmod></url>"
    (DOCS / "sitemap.xml").write_text(xml + "</urlset>", encoding="utf-8")
    (DOCS / "robots.txt").write_text("User-agent: *\nAllow: /\nSitemap: " + BASE + "/sitemap.xml\n", encoding="utf-8")

    # Send one distinct article to each of the three Blogger profiles.
    report_blog = []
    blog_posts = data.get("blog_posts") if isinstance(data.get("blog_posts"), dict) else {}
    if not all(isinstance(blog_posts.get(k), dict) and blog_posts[k].get("title") and blog_posts[k].get("article_html")
               for k in ("finance", "tech", "general")):
        blog_prompt = (
            "Create three distinct, useful, original, SEO-focused HTML blog articles for these properties: "
            "finance = personal finance education and risk awareness; tech = AI/technology/productivity; "
            "general = practical lifestyle/creator/productivity. Today's topic: " + data["topic"] +
            ". Do not invent statistics or unsupported claims; no personalized financial advice. "
            "Each article needs a unique angle, H2 sections, examples, conclusion, and natural links using "
            "__TOOL_URL__ and __BLOG_URL__. Return JSON only with finance, tech, general keys; each has title and article_html."
        )
        try:
            extra = client.models.generate_content(model="gemini-3.5-flash-lite", contents=blog_prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.45))
            blog_posts = json.loads((extra.text or "").strip())
        except Exception as blog_gen_exc:
            log.exception("Three-blog content generation failed")
            report_blog.append("Could not generate three distinct articles: " + str(blog_gen_exc)[:300])
            blog_posts = {}
    for blog_niche in ("finance", "tech", "general"):
        target_url = BLOGS[blog_niche]
        post = blog_posts.get(blog_niche, {}) if isinstance(blog_posts, dict) else {}
        if not isinstance(post, dict) or not post.get("title") or not post.get("article_html"):
            report_blog.append(blog_niche + ": skipped (article content unavailable)")
            continue
        article_html = str(post["article_html"]).replace("__TOOL_URL__", tool_url).replace("__BLOG_URL__", target_url)
        try:
            blogger_publish(target_url, str(post["title"])[:140], article_html, blog_niche)
            report_blog.append(blog_niche + ": email-to-post sent; verify publication in Blogger dashboard")
        except Exception as post_exc:
            log.exception("Blogger %s email-to-post failed", blog_niche)
            report_blog.append(blog_niche + ": email failed: " + str(post_exc)[:300])
    try:
        telegram("Daily Blogger status:\n" + "\n".join(report_blog))
    except Exception as notify_exc:
        log.error("Blogger status Telegram notification failed: %s", notify_exc)

    # Private PDF product creation and delivery. ReportLab is imported only when content exists.
    is_weekly_release = today.weekday() == 0
    if data.get("pdf_sections") and is_weekly_release:
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, PageBreak, KeepTogether
        from reportlab.lib.units import inch
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_LEFT, TA_CENTER
        from xml.sax.saxutils import escape
        styles = getSampleStyleSheet()
        styles.add(ParagraphStyle(name="CoverTitle", parent=styles["Title"], fontName="Helvetica-Bold",
            fontSize=27, leading=33, textColor=colors.HexColor("#10243A"), alignment=TA_LEFT, spaceAfter=18))
        styles.add(ParagraphStyle(name="CoverSub", parent=styles["Normal"], fontSize=12, leading=18,
            textColor=colors.HexColor("#486078"), spaceAfter=22))
        styles.add(ParagraphStyle(name="SectionHead", parent=styles["Heading2"], fontName="Helvetica-Bold",
            fontSize=16, leading=21, textColor=colors.HexColor("#087E8B"), spaceBefore=15, spaceAfter=8,
            keepWithNext=True))
        styles.add(ParagraphStyle(name="PremiumBody", parent=styles["BodyText"], fontSize=10.5, leading=16,
            textColor=colors.HexColor("#24364B"), spaceAfter=9))
        styles.add(ParagraphStyle(name="Callout", parent=styles["BodyText"], fontSize=10, leading=15,
            textColor=colors.HexColor("#10243A"), backColor=colors.HexColor("#EAF5F7"),
            borderColor=colors.HexColor("#B9DDE2"), borderWidth=0.7, borderPadding=10,
            spaceBefore=7, spaceAfter=12))
        def page_decor(canvas, doc):
            canvas.saveState()
            width, height = letter
            canvas.setFillColor(colors.HexColor("#10243A"))
            canvas.rect(0, height-0.18*inch, width, 0.18*inch, fill=1, stroke=0)
            canvas.setFont("Helvetica-Bold", 8)
            canvas.setFillColor(colors.HexColor("#087E8B"))
            canvas.drawString(0.72*inch, 0.48*inch, "AI BYTES  |  PRACTICAL DIGITAL GUIDES")
            canvas.setFont("Helvetica", 8)
            canvas.setFillColor(colors.HexColor("#687A8D"))
            canvas.drawRightString(width-0.72*inch, 0.48*inch, "Page " + str(doc.page))
            canvas.restoreState()
        title = escape(str(data.get("pdf_title") or data.get("product_title") or "AI Bytes Guide"))
        story = [
            Spacer(1, 0.65*inch),
            Paragraph("AI BYTES  /  PREMIUM FIELD GUIDE", styles["Kicker"] if "Kicker" in styles else styles["Subtitle"]),
            Spacer(1, 0.22*inch),
            Paragraph(title, styles["CoverTitle"]),
            Paragraph(escape(str(data.get("product_description", ""))), styles["CoverSub"]),
            Paragraph("A practical, structured guide with actionable steps and examples.", styles["Callout"]),
            Spacer(1, 0.35*inch),
            Paragraph("WHAT YOU'LL LEARN", styles["SectionHead"])
        ]
        bullets = data.get("product_bullets", [])
        for bullet in bullets[:8]:
            story.append(Paragraph("• " + escape(str(bullet)), styles["PremiumBody"]))
        story.append(PageBreak())
        for section in data["pdf_sections"]:
            if isinstance(section, dict):
                heading = str(section.get("heading", "Practical guide"))
                body = str(section.get("body", ""))
            else:
                heading, body = "Practical guide", str(section)
            safe_body = escape(body).replace("\n", "<br/>")
            story.append(KeepTogether([Paragraph(escape(heading), styles["SectionHead"]),
                                       Paragraph(safe_body, styles["PremiumBody"])]))
        story.append(Spacer(1, 0.25*inch))
        story.append(Paragraph("About AI Bytes", styles["SectionHead"]))
        story.append(Paragraph("AI Bytes creates practical educational resources and digital tools. "
            "Check facts independently and adapt every framework to your circumstances.", styles["PremiumBody"]))
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / (slug + "-private.pdf")
            SimpleDocTemplate(str(pdf), pagesize=letter, rightMargin=.72*inch, leftMargin=.72*inch,
                topMargin=.78*inch, bottomMargin=.78*inch, title=title,
                author="AI Bytes").build(story, onFirstPage=page_decor, onLaterPages=page_decor)
            bullets_text = "\n- ".join(str(x) for x in data.get("product_bullets", []))
            listing = ("WEEKLY PREMIUM PRODUCT DRAFT\nTitle: " + str(data.get("product_title", data["title"])) +
                "\nDescription: " + str(data.get("product_description", "")) +
                "\nSuggested price USD: " + str(data.get("suggested_price_usd", 9.99)) +
                "\nIncluded:\n- " + bullets_text + "\nStore: " + STORE +
                "\nStatus: REVIEW REQUIRED — do not publish without approval.")
            try:
                telegram(listing, pdf)
            except Exception as notify_exc:
                log.error("Private PDF Telegram delivery failed: %s", notify_exc)

    # Research-based YouTube production: one Short and one separate long-form video.
    report = ["AI Bytes daily run: " + today.isoformat(), "Topic: " + data["topic"], "Tool: " + tool_url, "Blog: " + blog_url]
    try:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaFileUpload
        creds = Credentials(None, refresh_token=need("YOUTUBE_REFRESH_TOKEN"),
            token_uri="https://oauth2.googleapis.com/token", client_id=need("YOUTUBE_CLIENT_ID"),
            client_secret=need("YOUTUBE_CLIENT_SECRET"),
            scopes=["https://www.googleapis.com/auth/youtube.upload"])
        creds.refresh(Request())
        yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
        privacy = os.getenv("YOUTUBE_PRIVACY_STATUS", "unlisted")
        if privacy not in ("private", "unlisted", "public"):
            privacy = "unlisted"
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            short_path = build_video(data["voiceover"], data["topic"], temp / "ai-bytes-short.mp4", True)
            outputs = [(short_path, data["video_title"][:100],
                data["video_description"].replace("__TOOL_URL__",tool_url).replace("__BLOG_URL__",blog_url),
                data.get("video_tags",[])[:20], "Short")]
            try:
                if is_weekly_release:
                    long_script, sources = grounded_long_script(client, data["topic"], data["voiceover"], tool_url, blog_url)
                    long_path = build_video(long_script, data["topic"], temp / "ai-bytes-long.mp4", False)
                    source_text = "\n\nResearch sources:\n" + "\n".join(title + ": " + uri for title,uri in sources[:8])
                    long_desc = ("Research-based AI Bytes explainer.\n\n" +
                        data["video_description"].replace("__TOOL_URL__",tool_url).replace("__BLOG_URL__",blog_url) +
                        "\n\nTool: " + tool_url + "\nBlog: " + blog_url + "\nPro Bundle: " + STORE + source_text)
                    outputs.append((long_path,(data["video_title"] + " | Full Guide")[:100],
                                    long_desc[:5000],data.get("video_tags",[])[:20],"Long-form"))
                    report.append("Long-form research sources: " + str(len(sources)))
                else:
                    report.append("Long-form video scheduled for weekly release day")
            except Exception as long_exc:
                log.exception("Long-form production failed")
                report.append("Long-form not uploaded: " + str(long_exc)[:500])
            for video_path,title,description,tags,kind in outputs:
                try:
                    req = yt.videos().insert(part="snippet,status",
                        body={"snippet":{"title":title,"description":description[:5000],"tags":tags,
                            "categoryId":"28","defaultLanguage":"en","defaultAudioLanguage":"en"},
                            "status":{"privacyStatus":privacy,"selfDeclaredMadeForKids":False}},
                        media_body=MediaFileUpload(str(video_path),mimetype="video/mp4",
                                                   resumable=True,chunksize=8*1024*1024))
                    result = None
                    while result is None:
                        status,result = req.next_chunk()
                        if status: log.info("%s upload progress: %d%%",kind,int(status.progress()*100))
                    report.append("YouTube " + kind + " upload CONFIRMED: https://www.youtube.com/watch?v=" +
                                  result["id"] + " (privacy: " + privacy + ")")
                except Exception as upload_exc:
                    log.exception("YouTube %s upload failed",kind)
                    report.append("YouTube " + kind + " upload FAILED: " + str(upload_exc)[:500])
    except Exception as exc:
        log.exception("YouTube/video stage failed")
        report.append("YouTube/video stage error: " + str(exc)[:700])
    report.append("Instagram/Facebook publishing is not configured.")
    report.append(report_blog)
    try:
        telegram("\n".join(report))
    except Exception as notify_exc:
        log.error("Final Telegram report could not be delivered: %s", notify_exc)
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log.exception("Fatal error")
        try:
            telegram("AI Bytes fatal error: " + str(exc) + "\n" + traceback.format_exc()[-1500:])
        except Exception:
            pass
        sys.exit(1)
