import os
import json
import datetime
import requests
import gspread
import functions_framework
import google.generativeai as genai
import feedparser
from bs4 import BeautifulSoup
from google.oauth2.service_account import Credentials
from dateutil import parser

# --- Configuration ---
SCOPES = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/drive"
]
CREDENTIALS_FILE = 'credentials.json'

# --- Global Setup ---
# Initialize clients outside the function to reuse them across warm invocations
try:
    # 1. Google Sheets Auth
    if os.path.exists(CREDENTIALS_FILE):
        creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=SCOPES)
        client = gspread.authorize(creds)
    else:
        print(f"❌ [CRITICAL_INIT_ERROR] {CREDENTIALS_FILE} not found in deployment package.")
        client = None
    
    # 2. Gemini AI Config
    GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
    if GEMINI_API_KEY:
        genai.configure(api_key=GEMINI_API_KEY)
        # Primary model choice: gemini-2.0-flash-lite
        try:
             model = genai.GenerativeModel('gemini-2.0-flash-lite')
        except:
             print("⚠️ [INIT-WARN] gemini-2.0-flash-lite init failed, using string fallback.")
             model = genai.GenerativeModel('gemini-2.0-flash') 
    else:
        print("⚠️ [WARNING] GEMINI_API_KEY not found in environment variables.")
        model = None

except Exception as e:
    print(f"❌ [CRITICAL_INIT_ERROR] Global initialization failed: {e}")
    client = None
    model = None


def get_og_image(url):
    """Scrapes the og:image from the given URL with a browser UA."""
    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'}
    try:
        response = requests.get(url, headers=headers, timeout=10)
        if response.status_code == 200:
            soup = BeautifulSoup(response.content, 'html.parser')
            og_image = soup.find("meta", property="og:image")
            if og_image and og_image.get("content"):
                return og_image["content"]
    except Exception as e:
        print(f"⚠️ [IMAGE-ERROR] Error scraping image for {url}: {e}")
    return "https://placehold.co/600x400?text=No+Image" # Placeholder


def analyze_with_gemini(title, snippet):
    """Analyzes the article using Gemini with fallback."""
    print(f"🤖 [AI] Analyzing with Gemini: {title}...")
    if not model:
        return {"summary": "Gemini API Key missing.", "score": 0, "category": "Unknown"}

    prompt = f"""
    Analyze this gaming news article:
    Title: {title}
    Snippet: {snippet}

    Return a JSON object with:
    1. "summary": A 2-sentence summary in Turkish.
    2. "score": An integer hype score (1-10) based on newsworthiness. 
    **MANDATORY FILTERS:**
    - Non-gaming topic = Score 1.
    - Hardware = Score 0 (UNLESS it is Mouse, Keyboard, Console, Controller, Headset).
    **SCORING LOGIC:**
    - **Score 8-10 (Vital):** TR-accessible major sales (Steam/Epic/Black Friday), Industry-shifting news (Xbox/Sony strategy), Big Game announcements/reviews, Viral hits (1M+ sales), Major studio layoffs.
    - **Score 7 (High):** Global sales trends (US data), Dev updates/downgrades (Arc Raiders), Famous devs announcing new projects.
    - **Score 6 (Medium):** Community drama/scandals (skins/censorship), Celebrity gaming "wishes", Big brand but niche Esports (Pokemon).
    - **Score 4-5 (Low):** Region-locked sales (Best Buy), Opinion/Editorial pieces, Niche/Unknown Esports.
    3. "category": A single generic category (e.g., "Oyun Haberleri" (Releases, updates, trailers, reviews)
    "Sektör" (Business, studios, dev diaries, layoffs, interviews)
    "Donanım" (Consoles, mouse, keyboard, headset, controllers ONLY)
    "İndirim" (Sales, free games, bundles)
    "Sinema & TV" (Movies, series, anime)
    "E-Spor" (Competitive gaming, tournaments)).
    
    Output strictly valid JSON.
    """
    
    try:
        response = model.generate_content(prompt)
        text_response = response.text.replace('```json', '').replace('```', '').strip()
        data = json.loads(text_response)
        return data
    except Exception as e:
        print(f"⚠️ [AI-ERROR] Primary model failed: {e}")
        # Fallback Logic
        try:
            print("🔄 [AI-FALLBACK] Attempting fallback to gemini-2.0-flash...")
            fallback_model = genai.GenerativeModel('gemini-2.0-flash')
            response = fallback_model.generate_content(prompt)
            if not response.text:
                raise ValueError("Empty response from fallback model")
            text_response = response.text.replace('```json', '').replace('```', '').strip()
            data = json.loads(text_response)
            return data
        except Exception as e2:
             print(f"❌ [AI-CRITICAL] Fallback model also failed: {e2}")
             return {"summary": "Analysis failed.", "score": 0, "category": "Kritik Hata"}


@functions_framework.http
def fetch_rss_feeds(request):
    """HTTP Cloud Function entry point."""
    print(f"🚀 [START] Starting RSS Fetcher (v2 - feedparser)...")
    
    SHEET_ID = os.environ.get("SHEET_ID")
    
    if not client or not SHEET_ID:
        print("❌ [CRITICAL] Server misconfigured (Credentials or Sheet ID missing).")
        return json.dumps({"status": "error", "message": "Server misconfigured"}), 500

    new_articles_count = 0
    skipped_count = 0
    
    try:
        # Open the sheet
        sh = client.open_by_key(SHEET_ID)
        sheet = sh.get_worksheet(0)
        
        # --- Duplication Check ---
        print("📊 [SHEET] Fetching existing URLs for duplication check...")
        existing_urls = set(sheet.col_values(4)) 

        feeds = [
            ("IGN", "https://feeds.feedburner.com/ign/news"),
            ("Kotaku", "https://kotaku.com/rss"),
            ("Gamespot", "https://www.gamespot.com/feeds/news/")
        ]

        rows_to_append = []

        # Browser UA for headers (feedparser supports agent param or request usage if needed, 
        # but standard feedparser usually works. For manual requests we definitely need it)
        # feedparser handles redirects and some headers, but blocked sites might need explicit handling.
        # We'll trust feedparser's robust handling for now but can wrap it if needed.
        
        for source_name, feed_url in feeds:
            try:
                print(f"🔎 [FETCH] Checking {source_name}...")
                
                # Using feedparser to fetch and parse
                feed = feedparser.parse(feed_url) #, agent='Mozilla/5.0...')
                
                if feed.bozo:
                     print(f"⚠️ [FETCH-WARN] Feed {source_name} has parsing issues (bozo=1): {feed.bozo_exception}")
                     # Often we can still use entries even if 'bozo' is 1 (malformed XML)
                
                if not feed.entries:
                    print(f"❌ [FETCH-ERROR] No entries found for {source_name}")
                    continue

                # Process ALL entries (Smart Stop will handle optimization)
                consecutive_dup_count = 0
                
                for entry in feed.entries:
                    link = entry.link.strip() if hasattr(entry, 'link') else ""
                    
                    if not link or link in existing_urls:
                        consecutive_dup_count += 1
                        print(f"⏭️ [SKIP] Duplicate #{consecutive_dup_count} found: {link}")
                        
                        if consecutive_dup_count >= 3:
                            print(f"🛑 [SMART-STOP] 3 consecutive duplicates found. Stopping scan for {source_name}.")
                            break
                        continue
                    
                    # New article found, reset duplicate counter
                    consecutive_dup_count = 0
                        
                    title = entry.title if hasattr(entry, 'title') else "No Title"
                    # Feedparser prioritizes summary/description
                    description = entry.summary if hasattr(entry, 'summary') else (entry.description if hasattr(entry, 'description') else "")
                    
                    # --- Processing ---
                    print(f"⚙️ [PROCESS] New Article found: {title}")
                    
                    # Image
                    image_url = get_og_image(link)
                    
                    # Gemini Analysis
                    analysis = analyze_with_gemini(title, description)
                    
                    # Prepare Row
                    today = datetime.datetime.now().strftime("%Y-%m-%d")
                    
                    # Row Mapping
                    # A: Tarih, B: Kaynak, C: Orijinal Başlık, D: Haber Linki, E: Puan, F: Kategori, G: Özet, H: Durum
                    row = [
                        today,                  # A
                        source_name,            # B
                        title,                  # C
                        link,                   # D
                        analysis.get("score"),  # E
                        analysis.get("category"),# F
                        analysis.get("summary"),# G
                        "BEKLIYOR",             # H
                        "", "", "", "", "",     # I-M: Başlık, Site Metni, IG, TW, LI
                        "HAYIR", "HAYIR", "HAYIR" # N-P: IG Check, TW Check, LI Check
                    ]
                    
                    rows_to_append.append(row)
                    existing_urls.add(link) 
                    new_articles_count += 1
                    
                    print(f"✅ [SUCCESS] Row prepared for: {title}")

            except Exception as e:
                print(f"❌ [ERROR] Failed processing feed {source_name}: {e}")
                continue

        # --- Batch Append ---
        print(f"📊 [DEBUG] Rows ready to write: {len(rows_to_append)}")
        if rows_to_append:
            print(f"💾 [SAVE] Writing {len(rows_to_append)} rows to Sheets now...")
            sheet.append_rows(rows_to_append)
            print(f"✅ [DONE] Successfully wrote all new rows.")
        else:
            print("ℹ️ [INFO] No new articles to append.")

        print(f"🏁 [FINISHED] Execution completed. Total added: {new_articles_count}")
        
        response_data = {
            "status": "success", 
            "added": new_articles_count,
            "skipped": skipped_count
        }
        return json.dumps(response_data), 200

    except Exception as e:
        print(f"❌ [CRITICAL] Critical execution error: {e}")
        return json.dumps({"status": "error", "message": str(e)}), 500
