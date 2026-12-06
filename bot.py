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
        "suggested_price_usd, pdf_title, pdf_sections. html must be a fully working standalone "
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
    slug = re.sub(r"[^a-z0-9]+", "-", data["slug"].lower()).strip("-")[:70]
    if not slug:
        raise ValueError("Empty SEO slug")
    page = DOCS / (slug + ".html")
    if page.exists():
        raise FileExistsError("Permanent slug already exists; refusing overwrite: " + slug)
    tool_url = BASE + "/" + page.name
    blog_url = BLOGS[niche]
    tool_html = data["html"].replace("__CANONICAL__", tool_url).replace("__TOOL_URL__", tool_url).replace("__BLOG_URL__", blog_url)
    if "canonical" not in tool_html.lower() or "application/ld+json" not in tool_html.lower():
        raise ValueError("Tool HTML missing canonical or JSON-LD metadata")
    page.write_text(tool_html, encoding="utf-8")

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

    # Blogger delivery and Telegram notifications are independent.
    article_html = data["blog_article"].replace("__TOOL_URL__", tool_url).replace("__BLOG_URL__", blog_url)
    try:
        post_result = blogger_publish(blog_url, data["blog_title"], article_html, niche)
        report_blog = "Blogger email-to-post email sent to " + post_result["target"] + " for " + blog_url + ". Confirm the post appears in Blogger."
    except Exception as exc:
        log.exception("Blogger email-to-post failed")
        report_blog = "Blogger publishing failed: " + str(exc)
    try:
        telegram(report_blog)
    except Exception as notify_exc:
        log.error("Blogger status Telegram notification failed: %s", notify_exc)

    # Private PDF product creation and delivery. ReportLab is imported only when content exists.
    if data.get("pdf_sections"):
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
        from reportlab.lib.units import inch
        from reportlab.lib import colors
        styles = getSampleStyleSheet()
        story = [Paragraph(data.get("pdf_title", data["product_title"]), styles["Title"]), Spacer(1, .3 * inch)]
        for section in data["pdf_sections"]:
            if isinstance(section, dict):
                heading = str(section.get("heading", "Guide"))
                body = str(section.get("body", ""))
            else:
                heading = "Guide"
                body = str(section)
            story.append(Paragraph(heading, styles["Heading2"]))
            story.append(Paragraph(body.replace("\n", "<br/>"), styles["BodyText"]))
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / (slug + "-private.pdf")
            SimpleDocTemplate(str(pdf), pagesize=letter).build(story)
            bullets = "\n- ".join(data.get("product_bullets", []))
            listing = ("PRIVATE PRODUCT DRAFT\nTitle: " + data.get("product_title", data["title"]) +
                "\nDescription: " + data.get("product_description", "") +
                "\nSuggested price USD: " + str(data.get("suggested_price_usd", 9.99)) +
                "\nBullets:\n- " + bullets + "\nStore: " + STORE + "\nReview before publishing.")
            try:
                telegram(listing, pdf)
            except Exception as notify_exc:
                log.error("Private PDF Telegram delivery failed: %s", notify_exc)

    # Video production and publishing are isolated so content/site delivery survives optional failures.
    report = ["AI Bytes daily run: " + today.isoformat(), "Topic: " + data["topic"], "Tool: " + tool_url, "Blog: " + blog_url]
    try:
        import asyncio, edge_tts
        from PIL import Image, ImageDraw, ImageFont
        from moviepy.editor import ImageClip, AudioFileClip, concatenate_videoclips
        from io import BytesIO
        from urllib.parse import quote
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            clips = []
            for i in range(5):
                image_path = tmp / ("scene-" + str(i) + ".jpg")
                try:
                    u = "https://image.pollinations.ai/prompt/" + quote("Cinematic vertical visual about " + data["topic"] + ", premium navy cyan style, no text")
                    rr = requests.get(u, params={"width":1080,"height":1920,"nologo":"true"}, timeout=90)
                    rr.raise_for_status()
                    Image.open(BytesIO(rr.content)).convert("RGB").resize((1080,1920)).save(image_path)
                except Exception:
                    Image.new("RGB", (1080,1920), "#081525").save(image_path)
                im = Image.open(image_path).convert("RGB")
                draw = ImageDraw.Draw(im)
                draw.rectangle((35,1450,1045,1810), fill="#071321")
                try:
                    ft = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 42)
                except Exception:
                    ft = ImageFont.load_default()
                draw.text((75,1500), "AI BYTES", font=ft, fill="#22c8e8")
                words = data["voiceover"].split()
                snippet = " ".join(words[i*len(words)//5:(i+1)*len(words)//5])
                draw.text((75,1580), snippet[:90], font=ft, fill="white")
                im.save(image_path)
                clips.append(ImageClip(str(image_path)).set_duration(9))
            voice = tmp / "voice.mp3"
            try:
                asyncio.run(edge_tts.Communicate(data["voiceover"], "en-US-AndrewNeural").save(str(voice)))
                log.info("Voiceover generated with Edge TTS")
            except Exception as tts_exc:
                log.warning("Edge TTS unavailable (%s); falling back to offline espeak-ng", tts_exc)
                voice = tmp / "voice.wav"
                subprocess.run(
                    ["espeak-ng", "-v", "en-us", "-s", "155", "-w", str(voice), data["voiceover"]],
                    check=True, timeout=120
                )
                log.info("Voiceover generated with offline espeak-ng fallback")
            audio = AudioFileClip(str(voice))
            video = concatenate_videoclips(clips, method="compose").set_audio(audio)
            video.write_videofile(str(tmp / "short.mp4"), fps=24, codec="libx264", audio_codec="aac", logger=None)
            audio.close()
            video.close()
            video_path = tmp / "short.mp4"
            try:
                import cloudinary, cloudinary.uploader
                cloudinary.config(cloud_name=need("CLOUDINARY_CLOUD_NAME"), api_key=need("CLOUDINARY_API_KEY"), api_secret=need("CLOUDINARY_API_SECRET"), secure=True)
                cloud = cloudinary.uploader.upload_large(str(video_path), resource_type="video", folder="ai-bytes")["secure_url"]
                report.append("Cloudinary: " + cloud)
            except Exception as exc:
                report.append("Cloudinary error: " + str(exc))
            try:
                from google.oauth2.credentials import Credentials
                from google.auth.transport.requests import Request
                from googleapiclient.discovery import build
                from googleapiclient.http import MediaFileUpload
                creds = Credentials(None, refresh_token=need("YOUTUBE_REFRESH_TOKEN"), token_uri="https://oauth2.googleapis.com/token", client_id=need("YOUTUBE_CLIENT_ID"), client_secret=need("YOUTUBE_CLIENT_SECRET"), scopes=["https://www.googleapis.com/auth/youtube.upload"])
                creds.refresh(Request())
                yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
                description = data["video_description"].replace("__TOOL_URL__", tool_url).replace("__BLOG_URL__", blog_url) + "\n\nTool: " + tool_url + "\nBlog: " + blog_url + "\nPro Bundle: " + STORE
                request = yt.videos().insert(part="snippet,status", body={"snippet":{"title":data["video_title"][:100],"description":description[:5000],"tags":data.get("video_tags",[])[:20],"categoryId":"28","defaultLanguage":"en"},"status":{"privacyStatus":os.getenv("YOUTUBE_PRIVACY_STATUS", "unlisted"),"selfDeclaredMadeForKids":False}}, media_body=MediaFileUpload(str(video_path), resumable=True))
                result = None
                while result is None:
                    _, result = request.next_chunk()
                report.append("YouTube: https://www.youtube.com/watch?v=" + result["id"])
            except Exception as exc:
                report.append("YouTube error: " + str(exc))
            report.append("Instagram/Facebook are manual; Meta credentials are not configured.")
    except Exception as exc:
        log.exception("Video stage failed")
        report.append("Video stage error: " + str(exc))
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
